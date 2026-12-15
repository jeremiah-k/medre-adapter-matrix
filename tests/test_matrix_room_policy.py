"""Encrypted-room-only policy (``require_encrypted_rooms=True``) regressions.

Consumer-visible guarantees exercised through the real
:class:`~medre.adapters.matrix.adapter.MatrixAdapter` and
:class:`~medre.adapters.matrix.session.MatrixSession` code, with only the
SDK client faked:

* Egress — a policy violation must fail closed as a permanent error
  *before* any SDK ``room_send`` call; an encrypted room with active
  crypto may send; crypto unavailability never downgrades to plaintext.
* Ingress — events from rooms not established as encrypted must never
  reach durable admission (including first-sync recovered/history
  backlog), and the drop must not stall the durable sync checkpoint.
* Flag false — ordinary adapter behavior is unchanged.

These tests are red on a baseline that ignores ``require_encrypted_rooms``
at runtime: plaintext/unknown rooms would send and be admitted.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from medre.core.contracts.adapter import AdapterPermanentError
from medre.core.ingress import AdmissionResult
from medre.core.rendering.renderer import RenderingResult
from medre_matrix_tests.helpers.matrix import matrix_send_payload
from medre_matrix_tests.helpers.matrix_adapter import (
    make_adapter_context,
    make_fake_nio_event,
    wire_mock_session,
)

from medre.adapters.matrix.adapter import MatrixAdapter
from medre.adapters.matrix.session import MatrixSession
from medre.config.adapters.matrix import MatrixConfig

_ROOM = "!room:example.com"
_ENCRYPTED_ROOM = "!enc:example.com"


def _policy_config(**overrides: Any) -> MatrixConfig:
    """Build a config with the encrypted-room-only policy enabled."""
    defaults: dict[str, Any] = {
        "adapter_id": "matrix-1",
        "homeserver": "https://matrix.example.com",
        "user_id": "@bot:example.com",
        "access_token": "tok",
        "encryption_mode": "e2ee_optional",
        "require_encrypted_rooms": True,
    }
    defaults.update(overrides)
    return MatrixConfig(**defaults)


def _make_result(room: str = _ROOM, event_id: str = "evt-1") -> RenderingResult:
    return RenderingResult(
        event_id=event_id,
        target_adapter="matrix-1",
        target_channel=room,
        payload=matrix_send_payload({"msgtype": "m.text", "body": "hello"}),
    )


def _send_client() -> MagicMock:
    client = MagicMock(name="mock_async_client")
    client.room_send = AsyncMock(
        return_value=SimpleNamespace(
            event_id="$sent-1", transport_response=SimpleNamespace(status=200)
        )
    )
    client.rooms = {}
    return client


def _wire_ingress(**config_overrides: Any) -> tuple[
    MatrixAdapter,
    MatrixSession,
    MagicMock,
    list[tuple[str, str]],
    list[tuple[str, str, str]],
]:
    config = _policy_config(**config_overrides)
    adapter = MatrixAdapter(config)
    _published, ctx = make_adapter_context()
    admitted: list[tuple[str, str]] = []

    async def _admit(
        event: Any,
        provenance: str,
        *,
        attachment: Any = None,
        attachment_limits: Any = None,
    ) -> AdmissionResult:
        assert attachment is None
        assert attachment_limits is None
        admitted.append((event.event_id, provenance))
        return AdmissionResult(
            event_id=event.event_id,
            created=True,
            provenance=provenance,  # type: ignore[arg-type]
            work_status="pending",
        )

    ctx.admit_inbound = _admit  # type: ignore[assignment]
    adapter.ctx = ctx
    adapter._started = True

    checkpoints: list[tuple[str, str, str]] = []

    async def _commit(stream: str, cursor: str, metadata: str) -> None:
        checkpoints.append((stream, cursor, metadata))

    async def _load(stream: str) -> None:
        return None

    client = MagicMock(name="mock_async_client")
    client.rooms = {}
    client.acknowledge_classic_sync = MagicMock()
    session = MatrixSession(
        config,
        message_callback=adapter._on_room_message,
        admission_callback=adapter._on_room_message,
        checkpoint_loader=_load,
        checkpoint_committer=_commit,
    )
    session._client = client
    session._live_sync_started = True
    adapter._session = session
    return adapter, session, client, admitted, checkpoints


async def test_server_confirmed_plaintext_room_refused_without_sdk_send() -> None:
    """A room whose server lookup answers plaintext must not reach room_send.

    A local ``encrypted == False`` flag is nio's default, not affirmative
    plaintext evidence, so the permanent refusal requires the room-scoped
    ``m.room.encryption`` lookup to answer ``M_NOT_FOUND`` over HTTP 404.
    """
    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.rooms = {_ROOM: SimpleNamespace(room_id=_ROOM, encrypted=False)}
    client.room_get_state_event = AsyncMock(
        return_value=SimpleNamespace(status_code="M_NOT_FOUND", http_status=404)
    )
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    with pytest.raises(AdapterPermanentError, match="not established as encrypted"):
        await adapter.deliver(_make_result())

    assert client.room_send.await_count == 0
    client.room_get_state_event.assert_awaited_once_with(_ROOM, "m.room.encryption")


async def test_server_reported_encryption_defers_not_permanent() -> None:
    """A local False with a server-side encryption event defers, never terminates.

    The join/initial-sync race: nio rooms carry ``encrypted=False`` until the
    server's ``m.room.encryption`` event is applied locally. The room IS
    encrypted server-side, so the refusal must be transient and durable work
    survives until the session's state converges.
    """
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.rooms = {_ROOM: SimpleNamespace(room_id=_ROOM, encrypted=False)}
    client.room_get_state_event = AsyncMock(
        return_value=SimpleNamespace(content={"algorithm": "m.megolm.v1.aes-sha2"})
    )
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    with pytest.raises(AdapterSendError, match="defers the send") as exc:
        await adapter.deliver(_make_result())

    assert exc.value.transient is True
    assert client.room_send.await_count == 0


async def test_unknown_lookup_verdict_defers_not_permanent() -> None:
    """An unreadable server verdict fails closed as transient, not permanent.

    Transport faults, other errcodes, and SDKs without the state-query API
    establish nothing: the immediate send is still refused (no SDK call) and
    the outcome stays retryable.
    """
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.rooms = {_ROOM: SimpleNamespace(room_id=_ROOM, encrypted=False)}
    client.room_get_state_event = AsyncMock(side_effect=RuntimeError("sync fault"))
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    with pytest.raises(AdapterSendError, match="defers the send") as exc:
        await adapter.deliver(_make_result())

    assert exc.value.transient is True
    assert client.room_send.await_count == 0


async def test_unestablished_membership_after_lookup_defers() -> None:
    """Membership re-read after the awaited lookup gates the verdict.

    A client replacement or lost membership during the state confirmation
    must defer the send, even when the lookup answered plaintext: the
    refusal evidence is only consumed for a live, joined client.
    """
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.rooms = {}
    client.room_get_state_event = AsyncMock(
        return_value=SimpleNamespace(status_code="M_NOT_FOUND", http_status=404)
    )
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    with pytest.raises(AdapterSendError, match="membership is not established") as exc:
        await adapter.deliver(_make_result())

    assert exc.value.transient is True
    assert client.room_send.await_count == 0


async def test_unknown_room_state_is_transient_not_permanent() -> None:
    """A room whose encryption state is not yet established must be retried,
    not terminated.

    Startup race (run9): a MeshCore board replays buffered group messages to
    a fresh connection, so a delivery can be attempted before the runtime's
    first sync establishes room-encryption state. Terminating that attempt
    as permanent loses durable work for a room that IS encrypted. The
    fail-closed policy still refuses the immediate send (no SDK call), but
    classifies it transient so the existing retry machinery re-attempts
    after readiness.
    """
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True
    # Room absent from client.rooms and absent from session tracking.

    with pytest.raises(AdapterSendError, match="defers the send") as exc:
        await adapter.deliver(_make_result())

    assert exc.value.transient is True
    assert client.room_send.await_count == 0


async def test_session_tracked_plaintext_room_stays_permanent() -> None:
    """A room affirmatively known to be plaintext must fail closed for good.

    Distinguishes the fail-closed contract from the startup race: this room's
    state IS established (session-tracked ``plaintext``), so the refusal is
    permanent and no retry may re-attempt it. The server lookup is not
    needed: session tracking is authoritative affirmative evidence.
    """
    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.room_get_state_event = AsyncMock()
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True
    session._room_states[_ROOM] = "plaintext"

    with pytest.raises(AdapterPermanentError, match="not established as encrypted"):
        await adapter.deliver(_make_result())

    assert client.room_send.await_count == 0
    client.room_get_state_event.assert_not_awaited()


async def test_encrypted_room_sends_with_active_crypto() -> None:
    """A room nio reports as encrypted sends when crypto is active."""
    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    client.rooms = {
        _ENCRYPTED_ROOM: SimpleNamespace(room_id=_ENCRYPTED_ROOM, encrypted=True)
    }
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    delivery = await adapter.deliver(_make_result(room=_ENCRYPTED_ROOM))

    assert delivery is not None
    assert delivery.native_message_id == "$sent-1"
    assert client.room_send.await_count == 1


async def test_crypto_unavailable_fails_closed_for_encrypted_room() -> None:
    """e2ee_optional crypto fallback must not weaken the policy.

    Even a room known to be encrypted is refused when crypto is not
    active — the adapter never silently sends plaintext instead.
    """
    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = False
    session._room_states[_ENCRYPTED_ROOM] = "encrypted"

    with pytest.raises(AdapterPermanentError, match="refusing to send"):
        await adapter.deliver(_make_result(room=_ENCRYPTED_ROOM))

    assert client.room_send.await_count == 0


async def test_flag_false_plaintext_room_still_sends() -> None:
    """Flag false keeps ordinary plaintext delivery behavior."""
    adapter = MatrixAdapter(_policy_config(require_encrypted_rooms=False))
    client = _send_client()
    client.rooms = {_ROOM: SimpleNamespace(room_id=_ROOM, encrypted=False)}
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = False

    delivery = await adapter.deliver(_make_result())

    assert delivery is not None
    assert client.room_send.await_count == 1


async def test_plaintext_room_event_never_admitted() -> None:
    """An event from a room nio reports as unencrypted is dropped."""
    _adapter, session, _client, admitted, _checkpoints = _wire_ingress()
    room = SimpleNamespace(room_id=_ROOM, encrypted=False)

    # Bounded wait proves the drop path cannot hang the sync loop.
    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )

    assert admitted == []
    assert session._recovered_event_count == 0


async def test_unknown_encryption_room_event_never_admitted() -> None:
    """An event with no room encryption evidence is dropped."""
    _adapter, session, _client, admitted, _checkpoints = _wire_ingress()
    room = SimpleNamespace(room_id=_ROOM)  # no ``encrypted`` attribute

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )

    assert admitted == []


async def test_first_sync_backlog_plaintext_never_admitted() -> None:
    """Recovered/history backlog before the first live sync is filtered too.

    The durable admission path bypasses generic startup suppression,
    so the policy itself must gate the pre-live window.
    """
    _adapter, session, _client, admitted, _checkpoints = _wire_ingress()
    session._live_sync_started = False
    room = SimpleNamespace(room_id=_ROOM, encrypted=False)

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "history"),
        timeout=2.0,
    )

    assert admitted == []
    assert session._history_event_count == 1


async def test_encrypted_room_event_admitted() -> None:
    """Events from rooms nio reports as encrypted are admitted."""
    adapter, session, _client, admitted, _checkpoints = _wire_ingress()
    room = SimpleNamespace(room_id=_ENCRYPTED_ROOM, encrypted=True)

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )

    assert len(admitted) == 1
    assert admitted[0][1] == "live"
    assert adapter.diagnostics()["inbound_published"] == 1


async def test_session_tracked_encrypted_room_event_admitted() -> None:
    """Session m.room.encryption tracking also establishes the room.

    Covers rooms whose nio room object lacks the ``encrypted`` flag
    but which the session tracked via RoomEncryptionEvent handling.
    """
    _adapter, session, _client, admitted, _checkpoints = _wire_ingress()
    session._room_states[_ROOM] = "encrypted"
    room = SimpleNamespace(room_id=_ROOM)

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )

    assert len(admitted) == 1


async def test_flag_false_plaintext_event_still_admitted() -> None:
    """Flag false keeps ordinary durable admission behavior."""
    _adapter, session, _client, admitted, _checkpoints = _wire_ingress(
        require_encrypted_rooms=False
    )
    room = SimpleNamespace(room_id=_ROOM, encrypted=False)

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )

    assert len(admitted) == 1


async def test_policy_drop_does_not_stall_sync_checkpoint() -> None:
    """A policy-dropped event is consumed and the cursor still advances.

    The drop must be a plain return — never a deferral signal — so
    nio acknowledges the sync response and the committed checkpoint
    progresses after policy drops.
    """
    _adapter, session, client, admitted, checkpoints = _wire_ingress()
    room = SimpleNamespace(room_id=_ROOM, encrypted=False)

    await asyncio.wait_for(
        session._on_nio_admission(room, make_fake_nio_event(), "live"),
        timeout=2.0,
    )
    assert admitted == []

    response = SimpleNamespace(stream_id="stream", sequence=42, completes_sync=True)
    await asyncio.wait_for(session._accept_sync_batch(response), timeout=2.0)

    assert len(checkpoints) == 1
    stream, cursor, _metadata = checkpoints[0]
    assert stream == "nio_durable"
    assert cursor == "stream:42"
    client.acknowledge_classic_sync.assert_not_called()


@pytest.mark.parametrize("evidence", ["room", "decrypted", "tracked"])
async def test_plaintext_policy_filters_encrypted_ingress_before_admission(evidence):
    """An active SDK crypto backend must not expand plaintext ingress authority."""
    adapter, session, _client, admitted, checkpoints = _wire_ingress(
        encryption_mode="plaintext", require_encrypted_rooms=False
    )
    room = SimpleNamespace(room_id=_ROOM, encrypted=evidence == "room")
    event = make_fake_nio_event()
    event.decrypted = evidence == "decrypted"
    if evidence == "tracked":
        session._room_states[_ROOM] = "encrypted"
    await session._on_nio_admission(room, event, "live")
    assert admitted == []
    assert adapter._inbound_filtered_encryption_policy == 1
    await session._accept_sync_batch(
        SimpleNamespace(stream_id="stream", sequence=1, completes_sync=True)
    )
    assert len(checkpoints) == 1


async def test_encryption_arriving_during_lookup_requires_fresh_attempt() -> None:
    """A new encryption projection must not bypass strict trust authorization."""
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config(verification_policy="strict"))
    client = _send_client()
    client.rooms = {_ROOM: SimpleNamespace(room_id=_ROOM, encrypted=False)}
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    async def lookup(*args: Any) -> Any:
        client.rooms[_ROOM].encrypted = True
        return SimpleNamespace(
            content={"algorithm": "m.megolm.v1.aes-sha2"}, http_status=200
        )

    client.room_get_state_event = AsyncMock(side_effect=lookup)
    with pytest.raises(AdapterSendError, match="changed during confirmation"):
        await adapter.deliver(_make_result())
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("change", ["crypto", "encryption", "cooldown"])
async def test_retry_revalidates_authorization_after_unconfirmed_send(
    change: str,
) -> None:
    """A retry cannot reuse authorization that expired during native backoff."""
    from medre.core.contracts.adapter import AdapterSendError

    adapter = MatrixAdapter(_policy_config())
    client = _send_client()
    room = SimpleNamespace(room_id=_ROOM, encrypted=True)
    client.rooms = {_ROOM: room}
    session = wire_mock_session(adapter, client)
    session._crypto_enabled = True

    async def first_send(**kwargs: Any) -> None:
        if change == "crypto":
            session._crypto_enabled = False
        elif change == "encryption":
            room.encrypted = False
        else:
            adapter._remember_outbound_cooldown(60)
        raise ConnectionError("response lost")

    client.room_send.side_effect = first_send
    with pytest.raises(AdapterSendError) as exc:
        await adapter.deliver(_make_result())
    assert exc.value.transient is True
    assert client.room_send.await_count == 1
    if change == "cooldown":
        assert exc.value.retry_after_seconds > 0
