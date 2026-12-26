"""Pinned mindroom-nio local device-trust surface, not peer verification UX.

This deliberately runs only in the opt-in matrix_sdk tier.  It qualifies
interfaces used by the local strict gate, not cross-signing, remote trust,
or receipt of an encrypted message by another device.
"""

from __future__ import annotations

import inspect

import pytest

pytestmark = pytest.mark.matrix_sdk


def test_pinned_nio_exposes_local_trust_and_sdk_refusal() -> None:
    import nio
    from nio.crypto import OlmDevice, TrustState

    device = OlmDevice(
        user_id="@peer:example.org",
        device_id="DEVICE",
        keys={"ed25519": "example", "curve25519": "example"},
    )
    assert device.trust_state is TrustState.unset
    assert device.verified is False
    device.trust_state = TrustState.verified
    assert device.verified is True
    device.trust_state = TrustState.blacklisted
    assert device.verified is False
    refusal = nio.OlmUnverifiedDeviceError(device)
    assert refusal.device.id == "DEVICE"
    assert refusal.device.user_id == "@peer:example.org"

    assert callable(getattr(nio.AsyncClient, "room_devices", None))
    assert callable(getattr(nio.AsyncClient, "verify_device", None))
    assert (
        "ignore_unverified_devices"
        in inspect.signature(nio.AsyncClient.room_send).parameters
    )
    assert (
        "ignore_unverified_devices"
        in inspect.signature(nio.AsyncClient.share_group_session).parameters
    )


def test_pinned_nio_room_membership_starts_incomplete() -> None:
    import nio

    room = nio.MatrixRoom("!room:example.org", "@bot:example.org", encrypted=True)
    assert room.members_synced is False
    assert room.users == {}


async def test_classic_joined_members_completes_the_preflight_view(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    import nio

    from medre.adapters.matrix.session import MatrixSession
    from medre.config.adapters.matrix import MatrixConfig

    room_id, own, peer = "!room:example.org", "@bot:example.org", "@peer:example.org"
    client = nio.AsyncClient(
        "https://example.org", config=nio.AsyncClientConfig(encryption_enabled=False)
    )
    client.restore_login(own, "BOT", "test-token")
    client.rooms[room_id] = nio.MatrixRoom(room_id, own, encrypted=True)

    async def receive_members(*args, **kwargs):
        response = nio.JoinedMembersResponse.from_dict(
            {"joined": {own: {}, peer: {}}}, room_id
        )
        await client.receive_response(response)
        return response

    request = AsyncMock(side_effect=receive_members)
    monkeypatch.setattr(client, "_send", request)
    session = MatrixSession(
        MatrixConfig(adapter_id="test", homeserver="https://example.org", user_id=own)
    )
    session._client = client
    try:
        report = await session.peer_device_trust_report(room_id)
        assert request.await_count == 1
        assert client.rooms[room_id].members_synced is True
        assert report.trust_view_available is True
        # Membership alone never turns an unknown device list into trust.
        assert [recipient.user_id for recipient in report.recipients] == [peer]
        assert report.recipients[0].devices == ()
    finally:
        await client.close()


async def test_durable_joined_members_populates_cache_not_room_projection() -> None:
    import asyncio
    import json
    from contextlib import asynccontextmanager, nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    import nio
    from nio.crypto import OlmDevice, TrustState
    from nio.crypto.device import DeviceStore
    from nio.durable.outbound import OutboundCrypto

    from medre.adapters.matrix.session import MatrixSession
    from medre.config.adapters.matrix import MatrixConfig

    room_id, own, peer = "!room:example.org", "@bot:example.org", "@peer:example.org"
    room = nio.MatrixRoom(room_id, own, encrypted=True)
    room.add_member(own, "Bot", None)
    devices = DeviceStore()
    device = OlmDevice(peer, "PEER", {"ed25519": "example", "curve25519": "example"})
    device.trust_state = TrustState.verified
    devices.add(device)
    client = SimpleNamespace(
        rooms={room_id: room},
        encrypted_rooms={room_id},
        device_store=devices,
        device_id="BOT",
        should_query_keys=False,
        should_claim_keys=False,
        _http_close_count=0,
        client_session=None,
        invalidate_outbound_session=Mock(),
    )
    if hasattr(nio.AsyncClient, "_http_binding"):
        client._http_binding = lambda: nio.AsyncClient._http_binding(client)

    @asynccontextmanager
    async def async_transaction(**kwargs):
        assert kwargs["phase"] == "crypto"
        assert owner._crypto_lock.locked()
        yield

    owner = SimpleNamespace(
        client=client,
        _crypto_lock=asyncio.Lock(),
        _assert_active=lambda: None,
        _sliding=None,
        _poison=Mock(),
        _make_durable=AsyncMock(),
        _store=SimpleNamespace(
            transaction=lambda **_: nullcontext(),
            async_transaction=async_transaction,
        ),
        _crypto=SimpleNamespace(
            olm=SimpleNamespace(
                tracked_users={own, peer},
                users_for_key_query=set(),
                wedged_devices=(),
                key_request_devices_no_session=(),
            ),
            capture=lambda: None,
        ),
        _transport=SimpleNamespace(
            request=AsyncMock(
                return_value=json.dumps({"joined": {own: {}, peer: {}}}).encode()
            )
        ),
    )
    owner._outbound = OutboundCrypto(owner)
    client._durable_session = owner
    client.joined_members = owner._outbound.joined_members
    session = MatrixSession(
        MatrixConfig(adapter_id="test", homeserver="https://example.org", user_id=own)
    )
    session._client = client
    session._durable_sync_enabled = True
    entered, release = asyncio.Event(), asyncio.Event()
    response_body = json.dumps({"joined": {own: {}, peer: {}}}).encode()

    async def membership_response(*args):
        entered.set()
        await release.wait()
        return response_body

    owner._transport.request.side_effect = membership_response
    reports = [
        asyncio.create_task(session.peer_device_trust_report(room_id)) for _ in range(2)
    ]
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        release.set()
    first, second = await asyncio.wait_for(asyncio.gather(*reports), 5)
    assert first == second
    report = first
    owner._transport.request.assert_awaited_once()
    assert room.members_synced is False and peer not in room.users
    assert owner._outbound.member_cache[room_id] == [own, peer]
    assert report.trust_view_available is True
    assert report.recipients[0].user_id == peer
    assert report.recipients[0].devices[0].verified is True


async def test_durable_two_room_membership_and_device_views_stay_room_scoped() -> None:
    """Two rooms share one durable owner and device store; views stay room-scoped.

    The locked joined-members cache path runs per room, the room projections
    stay incomplete, and each room's trust report lists only that room's
    recipients with the device trust read from the shared active device store.
    """
    import asyncio
    import json
    import re
    from contextlib import asynccontextmanager, nullcontext
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from urllib.parse import unquote

    import nio
    from nio.crypto import OlmDevice, TrustState
    from nio.crypto.device import DeviceStore
    from nio.durable.outbound import OutboundCrypto

    from medre.adapters.matrix.session import MatrixSession
    from medre.config.adapters.matrix import MatrixConfig

    own = "@bot:example.org"
    peer_a, peer_b = "@peer-a:example.org", "@peer-b:example.org"
    room_a_id, room_b_id = "!room-a:example.org", "!room-b:example.org"

    def make_room(room_id: str) -> nio.MatrixRoom:
        room = nio.MatrixRoom(room_id, own, encrypted=True)
        room.add_member(own, "Bot", None)
        return room

    room_a, room_b = make_room(room_a_id), make_room(room_b_id)
    devices = DeviceStore()
    for peer in (peer_a, peer_b):
        device = OlmDevice(
            peer, "PEERDEV", {"ed25519": "example", "curve25519": "example"}
        )
        device.trust_state = TrustState.verified
        devices.add(device)
    client = SimpleNamespace(
        rooms={room_a_id: room_a, room_b_id: room_b},
        encrypted_rooms={room_a_id, room_b_id},
        device_store=devices,
        device_id="BOT",
        should_query_keys=False,
        should_claim_keys=False,
        _http_close_count=0,
        client_session=None,
        invalidate_outbound_session=Mock(),
    )
    if hasattr(nio.AsyncClient, "_http_binding"):
        client._http_binding = lambda: nio.AsyncClient._http_binding(client)

    @asynccontextmanager
    async def async_transaction(**kwargs):
        assert kwargs["phase"] == "crypto"
        assert owner._crypto_lock.locked()
        yield

    room_members = {
        room_a_id: {own: {}, peer_a: {}},
        room_b_id: {own: {}, peer_b: {}},
    }

    async def per_room_members(method, path):
        match = re.search(r"/rooms/([^/]+)/joined_members(?:\?.*)?$", path)
        assert match is not None, path
        joined = room_members[unquote(match.group(1))]
        return json.dumps({"joined": joined}).encode()

    owner = SimpleNamespace(
        client=client,
        _crypto_lock=asyncio.Lock(),
        _assert_active=lambda: None,
        _sliding=None,
        _poison=Mock(),
        _make_durable=AsyncMock(),
        _store=SimpleNamespace(
            transaction=lambda **_: nullcontext(),
            async_transaction=async_transaction,
        ),
        _crypto=SimpleNamespace(
            olm=SimpleNamespace(
                tracked_users={own, peer_a, peer_b},
                users_for_key_query=set(),
                wedged_devices=(),
                key_request_devices_no_session=(),
            ),
            capture=lambda: None,
        ),
        _transport=SimpleNamespace(request=AsyncMock(side_effect=per_room_members)),
    )
    owner._outbound = OutboundCrypto(owner)
    client._durable_session = owner
    client.joined_members = owner._outbound.joined_members
    session = MatrixSession(
        MatrixConfig(adapter_id="test", homeserver="https://example.org", user_id=own)
    )
    session._client = client
    session._durable_sync_enabled = True

    report_a = await session.peer_device_trust_report(room_a_id)
    report_b = await session.peer_device_trust_report(room_b_id)

    # One locked joined-members lookup per room, never a cross-room fetch.
    assert owner._transport.request.await_count == 2
    assert owner._outbound.member_cache == {
        room_a_id: [own, peer_a],
        room_b_id: [own, peer_b],
    }
    # The room projections stay incomplete; the cache carries the recipients.
    assert room_a.members_synced is False and peer_b not in room_a.users
    assert room_b.members_synced is False and peer_a not in room_b.users
    assert report_a.trust_view_available is True
    assert report_b.trust_view_available is True
    assert [r.user_id for r in report_a.recipients] == [peer_a]
    assert [r.user_id for r in report_b.recipients] == [peer_b]
    assert report_a.recipients[0].devices[0].verified is True
    assert report_b.recipients[0].devices[0].verified is True
    assert report_a.recipients[0].devices[0].user_id == peer_a
    assert report_b.recipients[0].devices[0].user_id == peer_b


async def test_pinned_nio_keys_query_delegates_to_durable_locked_transaction(
    monkeypatch,
) -> None:
    """Exercise the real outbound path; lock and commit must precede sending."""
    import asyncio
    from contextlib import asynccontextmanager, contextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    import nio
    from nio.durable.outbound import OutboundCrypto

    # Preserve the public delegation guard independently of private helper names.
    assert "self._durable_session._outbound.keys_query" in inspect.getsource(
        nio.AsyncClient.keys_query
    )
    peer = "@peer:example.org"
    lock = asyncio.Lock()
    events = []
    request = object()
    response = Mock(spec=nio.KeysQueryResponse)
    client = SimpleNamespace(
        should_claim_keys=False,
        should_query_keys=True,
        _http_close_count=0,
        client_session=None,
    )
    if hasattr(nio.AsyncClient, "_http_binding"):
        client._http_binding = lambda: nio.AsyncClient._http_binding(client)

    @contextmanager
    def transaction(**kwargs):
        # The durable store scopes transactions to the crypto phase where the
        # SDK passes one; the synchronous protocol omits the keyword.
        assert kwargs.get("phase", "crypto") == "crypto"
        assert lock.locked()
        events.append("begin")
        yield
        events.append("commit")

    @asynccontextmanager
    async def async_transaction(**kwargs):
        with transaction(**kwargs):
            yield

    def enqueue(users):
        assert users == {peer}
        assert events == ["begin"]
        events.append("enqueue")
        return request

    owner = SimpleNamespace(
        client=client,
        _crypto_lock=lock,
        _assert_active=lambda: None,
        _poison=Mock(),
        _make_durable=AsyncMock(),
        _store=SimpleNamespace(
            transaction=transaction, async_transaction=async_transaction
        ),
        _crypto=SimpleNamespace(
            _pending=lambda: None,
            olm=SimpleNamespace(
                users_for_key_query={peer},
                wedged_devices=(),
                key_request_devices_no_session=(),
            ),
            enqueue_query=enqueue,
        ),
    )
    outbound = OutboundCrypto(owner)

    async def send(actual, **kwargs):
        assert actual is request
        assert lock.locked()
        assert events == ["begin", "enqueue", "commit"]
        events.append("send")
        return response

    monkeypatch.setattr(outbound, "_send", send)
    task = None
    try:
        async with lock:
            task = asyncio.create_task(outbound.keys_query({peer}))
            await asyncio.sleep(0)
            assert events == []
            assert not task.done()
        assert await asyncio.wait_for(task, 5) is response
        assert events == ["begin", "enqueue", "commit", "send"]
        assert not lock.locked()
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
