"""Peer-device verification policy: opt-in strict refusal and quiet default.

Covers the ``verification_policy`` configuration binding at the encrypted-send
authorization point: mixed verified/unverified device sets, trust refresh
between sends, device resets, runtime restart re-reading policy and trust,
unknown recipients, and trust-view unavailability.  Refusals assert the SDK
send call never happens, so an independent encrypted-peer observer could
never see the delivery.  Scope boundaries (plaintext rooms, inactive crypto,
ephemeral typing) prove the policy binds only to encrypted sends.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from medre.core.contracts.adapter import (
    AdapterContext,
    AdapterPermanentError,
    AdapterSendError,
)
from medre.core.contracts.typing import TypingTarget, TypingUpdate
from medre.core.rendering.renderer import RenderingResult
from medre_matrix_tests.helpers.matrix import matrix_send_payload
from medre_matrix_tests.helpers.matrix_adapter import wire_mock_session

from medre.adapters.matrix.adapter import MatrixAdapter
from medre.adapters.matrix.device_trust import (
    PeerDevice,
    PeerDeviceTrustReport,
    PeerRecipient,
    evaluate_peer_device_trust,
    format_peer_device_trust_refusal,
)
from medre.adapters.matrix.session import MatrixSession
from medre.config.adapters.matrix import MatrixConfig

ROOM = "!trust-room:example.com"
OWN_USER = "@bot:example.com"
ALICE = "@alice:example.com"
CAROL = "@carol:example.com"
DAVE = "@dave:example.com"


def _make_config(**overrides: Any) -> MatrixConfig:
    defaults: dict[str, Any] = {
        "adapter_id": "matrix-test",
        "homeserver": "https://matrix.example.com",
        "user_id": OWN_USER,
        "access_token": "tok",
        "encryption_mode": "e2ee_required",
    }
    defaults.update(overrides)
    return MatrixConfig(**defaults)


def _make_ctx() -> AdapterContext:
    return AdapterContext(
        adapter_id="matrix-test",
        publish_inbound=AsyncMock(),
        logger=logging.getLogger("test.matrix-device-trust"),
        clock=lambda: datetime.now(timezone.utc),
        shutdown_event=asyncio.Event(),
    )


class _FakeDevice:
    """Duck-typed SDK device: trust_state enum name plus verified bool."""

    def __init__(self, verified: bool, state: str) -> None:
        self.verified = verified
        self.trust_state = SimpleNamespace(name=state)


def _make_result(room_id: str = ROOM, body: str = "trust hello") -> RenderingResult:
    return RenderingResult(
        event_id="evt-trust-1",
        target_adapter="matrix-test",
        target_channel=room_id,
        payload=matrix_send_payload({"msgtype": "m.text", "body": body}),
        metadata={"renderer": "matrix"},
    )


def _stub_client(
    room_users: dict[str, Any],
    device_view: dict[str, dict[str, _FakeDevice]] | object,
) -> MagicMock:
    """Build a duck-typed nio client with room membership and a device view."""
    client = MagicMock(name="nio_client")
    client.room_send = AsyncMock(
        return_value=SimpleNamespace(
            event_id="$evt-trust-ok", transport_response=SimpleNamespace(status=200)
        )
    )
    client.device_id = "BOTDEV"
    client.rooms = {ROOM: SimpleNamespace(users=room_users, members_synced=True)}
    client.room_devices = MagicMock(return_value=device_view)
    return client


def _pd(user_id: str, device_id: str, verified: bool, state: str) -> PeerDevice:
    """Build an adapter-owned peer device for pure policy tests."""
    return PeerDevice(
        user_id=user_id, device_id=device_id, trust_state=state, verified=verified
    )


def _mixed_device_view() -> dict[str, dict[str, _FakeDevice]]:
    """Alice has one verified device; Carol's device is never verified."""
    return {
        ALICE: {"ALICEDEV": _FakeDevice(True, "verified")},
        CAROL: {"CAROLDEV": _FakeDevice(False, "unset")},
    }


def _mixed_room_users() -> dict[str, Any]:
    return {ALICE: {}, CAROL: {}}


def _wire_encrypted_session(
    adapter: MatrixAdapter, client: MagicMock, config: MatrixConfig
) -> MatrixSession:
    """Wire a real session around the stub client with active crypto and an
    established encrypted room, so the trust stage actually runs."""
    session = wire_mock_session(adapter, client, config=config)
    session._crypto_enabled = True
    session._room_states[ROOM] = "encrypted"
    return session


# ===================================================================
# Pure policy evaluation
# ===================================================================


class TestEvaluatePeerDeviceTrust:
    """The pure evaluation over adapter-owned trust reports."""

    def test_verified_device_lists_pass(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM,
            recipients=(
                PeerRecipient(
                    user_id=ALICE,
                    devices=(
                        _pd(ALICE, "ALICEDEV", True, "verified"),
                        _pd(ALICE, "ALICEDEV-2", True, "verified"),
                    ),
                ),
            ),
        )
        assert evaluate_peer_device_trust(report) is None

    def test_empty_recipient_room_passes(self) -> None:
        report = PeerDeviceTrustReport(room_id=ROOM, recipients=())
        assert evaluate_peer_device_trust(report) is None

    def test_unverified_device_is_a_violation_with_state_named(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM,
            recipients=(
                PeerRecipient(
                    user_id=CAROL,
                    devices=(_pd(CAROL, "CAROLDEV", False, "unset"),),
                ),
            ),
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        assert violation.room_id == ROOM
        assert len(violation.unverified_devices) == 1
        assert violation.unverified_devices[0].user_id == CAROL
        assert violation.unverified_devices[0].device_id == "CAROLDEV"
        assert violation.unknown_recipients == ()
        assert violation.trust_view_available is True

    def test_blacklisted_and_ignored_devices_are_not_verified(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM,
            recipients=(
                PeerRecipient(
                    user_id=ALICE,
                    devices=(
                        _pd(ALICE, "ALICEDEV", False, "blacklisted"),
                        _pd(ALICE, "ALICEDEV-2", False, "ignored"),
                    ),
                ),
            ),
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        assert len(violation.unverified_devices) == 2

    def test_unknown_recipient_has_no_device_list(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM,
            recipients=(PeerRecipient(user_id=DAVE, devices=()),),
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        assert violation.unknown_recipients == (DAVE,)
        assert violation.unverified_devices == ()

    def test_missing_trust_view_fails_closed(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM, recipients=(), trust_view_available=False
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        assert violation.trust_view_available is False
        assert violation.unverified_devices == ()
        assert violation.unknown_recipients == ()


class TestTrustMessageFormatting:
    """Opt-in refusal messages identify room, devices, and remedy."""

    def test_refusal_names_room_devices_and_remedy(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM,
            recipients=(
                PeerRecipient(user_id=ALICE, devices=()),
                PeerRecipient(
                    user_id=CAROL,
                    devices=(_pd(CAROL, "CAROLDEV", False, "unset"),),
                ),
            ),
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        message = format_peer_device_trust_refusal(violation)
        assert "verification_policy" not in message
        assert "strict" not in message and "permissive" not in message
        assert ROOM in message
        assert f"{CAROL}/CAROLDEV (trust state: unset)" in message
        assert f"no known device list: {ALICE}" in message
        assert "Local nio device-store trust must be established" in message
        assert "does not currently offer an operator peer-verification" in message
        assert "never auto-verifies" in message
        assert "falls back to plaintext" in message

    def test_refusal_names_unavailable_trust_view(self) -> None:
        report = PeerDeviceTrustReport(
            room_id=ROOM, recipients=(), trust_view_available=False
        )
        violation = evaluate_peer_device_trust(report)
        assert violation is not None
        message = format_peer_device_trust_refusal(violation)
        assert "trust view is unavailable" in message


# ===================================================================
# Session trust report collection
# ===================================================================


class TestSessionTrustReport:
    """The session maps duck-typed SDK device state into adapter-owned values."""

    def _session_with_client(
        self,
        room_users: dict[str, Any],
        device_view: dict[str, dict[str, _FakeDevice]],
        config: MatrixConfig | None = None,
    ) -> MatrixSession:
        session = MatrixSession(config or _make_config())
        session._client = _stub_client(room_users, device_view)
        return session

    async def test_report_excludes_own_user_from_peer_trust(self) -> None:
        session = self._session_with_client(
            {ALICE: {}, OWN_USER: {}},
            {
                ALICE: {"ALICEDEV": _FakeDevice(True, "verified")},
                OWN_USER: {"BOTDEV": _FakeDevice(False, "unset")},
            },
        )
        report = await session.peer_device_trust_report(ROOM)
        assert report.room_id == ROOM
        assert report.trust_view_available is True
        assert [recipient.user_id for recipient in report.recipients] == [ALICE]

    async def test_member_without_device_entry_is_unknown_recipient(self) -> None:
        session = self._session_with_client(
            {ALICE: {}, DAVE: {}},
            {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}},
        )
        report = await session.peer_device_trust_report(ROOM)
        assert [recipient.user_id for recipient in report.recipients] == [ALICE, DAVE]
        assert report.recipients[1].devices == ()

    async def test_device_without_readable_state_maps_to_unknown(self) -> None:
        session = self._session_with_client(
            {ALICE: {}},
            {ALICE: {"ALICEDEV": SimpleNamespace()}},
        )
        report = await session.peer_device_trust_report(ROOM)
        device = report.recipients[0].devices[0]
        assert device.trust_state == "unknown"
        assert device.verified is False

    async def test_missing_client_fails_closed(self) -> None:
        session = MatrixSession(_make_config())
        report = await session.peer_device_trust_report(ROOM)
        assert report.trust_view_available is False


# ===================================================================
# Strict mode: refusal at the encrypted-send authorization point
# ===================================================================


class TestStrictVerificationRefusal:
    """Strict mode refuses encrypted sends with trust gaps before any SDK call."""

    async def test_mixed_verified_and_unverified_devices_refuse_send(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(_mixed_room_users(), _mixed_device_view())
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result())

        # The refusal is retryable so operator verification lets durable
        # delivery complete; the delivery itself never reached the SDK.
        assert exc_info.value.transient is True
        message = str(exc_info.value)
        assert "verification_policy" not in message
        assert f"{CAROL}/CAROLDEV (trust state: unset)" in message
        assert "never auto-verifies" in message
        assert client.room_send.await_count == 0

    async def test_unknown_recipient_refuses_send(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(
            {ALICE: {}, DAVE: {}},
            {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}},
        )
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result())

        assert f"no known device list: {DAVE}" in str(exc_info.value)
        assert client.room_send.await_count == 0

    async def test_unavailable_trust_view_fails_closed(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(_mixed_room_users(), object())
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result())

        assert "trust view is unavailable" in str(exc_info.value)
        assert client.room_send.await_count == 0

    async def test_all_devices_verified_delivers(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(
            _mixed_room_users(),
            {
                ALICE: {"ALICEDEV": _FakeDevice(True, "verified")},
                CAROL: {"CAROLDEV": _FakeDevice(True, "verified")},
            },
        )
        _wire_encrypted_session(adapter, client, config)

        delivery = await adapter.deliver(_make_result())

        assert client.room_send.await_count == 1
        assert delivery.native_message_id == "$evt-trust-ok"
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 0

    async def test_trust_refresh_between_sends_allows_delivery(self) -> None:
        """Devices verified between attempts are seen on the next attempt."""
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        device_view = _mixed_device_view()
        client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError):
            await adapter.deliver(_make_result())
        assert client.room_send.await_count == 0

        # MEDRE's local nio device store reports Carol verified.
        # Verifying in another Matrix client alone would not update it.
        verified = device_view[CAROL]["CAROLDEV"]
        verified.verified = True
        verified.trust_state = SimpleNamespace(name="verified")

        delivery = await adapter.deliver(_make_result())

        assert client.room_send.await_count == 1
        assert delivery.native_message_id == "$evt-trust-ok"

    async def test_device_reset_refuses_previously_verified_device(self) -> None:
        """A verified device replaced by an unverified one blocks later sends."""
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        device_view = _mixed_device_view()
        device_view[CAROL] = {"CAROLDEV": _FakeDevice(True, "verified")}
        client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(adapter, client, config)

        await adapter.deliver(_make_result())
        assert client.room_send.await_count == 1

        # Carol's device resets and re-logs in as a fresh unverified device.
        device_view[CAROL] = {"CAROL-NEW": _FakeDevice(False, "unset")}

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result())

        assert f"{CAROL}/CAROL-NEW (trust state: unset)" in str(exc_info.value)
        assert client.room_send.await_count == 1
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 1

    async def test_trust_reset_during_retry_defers_second_send(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        devices = {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
        client = _stub_client({ALICE: {}}, devices)
        _wire_encrypted_session(adapter, client, config)

        async def first_send(**kwargs: Any) -> None:
            devices[ALICE]["ALICEDEV"] = _FakeDevice(False, "unset")
            raise ConnectionError("response lost")

        client.room_send.side_effect = first_send
        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result())
        assert exc_info.value.transient is True
        assert client.room_send.await_count == 1
        assert f"{ALICE}/ALICEDEV" in str(exc_info.value)

    async def test_strict_refusal_counter_is_observable(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(_mixed_room_users(), _mixed_device_view())
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError):
            await adapter.deliver(_make_result())

        diagnostics = adapter.diagnostics()
        assert diagnostics["peer_device_trust_strict_refusals"] == 1
        assert "peer_device_trust_warnings" not in diagnostics
        assert diagnostics["verification_policy"] == "strict"


# ===================================================================
# Default mode: encrypted delivery remains quiet, with no trust scan
# ===================================================================


class TestDefaultEncryptedDelivery:
    """The default mode neither scans peer devices nor logs trust gaps."""

    @pytest.mark.parametrize("scenario", ["unverified", "verified", "unknown"])
    async def test_default_delivers_without_peer_trust_scan(
        self,
        scenario: str,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = _make_config()
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        if scenario == "unknown":
            users = {ALICE: {}, DAVE: {}}
            devices = {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
        elif scenario == "verified":
            users = _mixed_room_users()
            devices = {
                ALICE: {"ALICEDEV": _FakeDevice(True, "verified")},
                CAROL: {"CAROLDEV": _FakeDevice(True, "verified")},
            }
        else:
            users = _mixed_room_users()
            devices = _mixed_device_view()
        client = _stub_client(users, devices)
        _wire_encrypted_session(adapter, client, config)
        report = AsyncMock(
            side_effect=AssertionError("default must not query peer trust")
        )
        monkeypatch.setattr(MatrixSession, "peer_device_trust_report", report)

        with caplog.at_level(logging.WARNING, logger="test.matrix-device-trust"):
            delivery = await adapter.deliver(_make_result())

        assert delivery.native_message_id == "$evt-trust-ok"
        assert client.room_send.await_count == 1
        assert client.room_send.await_args.kwargs["ignore_unverified_devices"] is True
        report.assert_not_awaited()
        assert not caplog.records
        diagnostics = adapter.diagnostics()
        assert "peer_device_trust_warnings" not in diagnostics
        assert diagnostics["peer_device_trust_strict_refusals"] == 0


# ===================================================================
# Policy scope: binds only to encrypted sends
# ===================================================================


class TestPolicyScope:
    """Plaintext rooms, inactive crypto, and typing are outside the policy."""

    async def test_strict_policy_does_not_bind_plaintext_rooms(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(_mixed_room_users(), _mixed_device_view())
        session = wire_mock_session(adapter, client, config=config)
        session._crypto_enabled = True
        session._room_states[ROOM] = "plaintext"

        delivery = await adapter.deliver(_make_result())

        assert client.room_send.await_count == 1
        assert delivery.native_message_id == "$evt-trust-ok"
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 0
        assert "peer_device_trust_warnings" not in adapter.diagnostics()

    async def test_inactive_crypto_stays_outside_trust_policy(self) -> None:
        """Without crypto the existing encrypted-room safeguard classifies, not trust."""
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _stub_client(_mixed_room_users(), _mixed_device_view())
        session = wire_mock_session(adapter, client, config=config)
        session._crypto_enabled = False
        session._room_states[ROOM] = "encrypted"

        with pytest.raises(AdapterPermanentError) as exc_info:
            await adapter.deliver(_make_result())

        assert "E2EE crypto is not active" in str(exc_info.value)
        assert client.room_send.await_count == 0
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 0

    async def test_typing_is_outside_the_verification_policy(self) -> None:
        """Ephemeral typing carries no encrypted content and proceeds regardless."""
        config = _make_config(verification_policy="strict", room_allowlist=[ROOM])
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        adapter._started = True
        session = SimpleNamespace(
            closed=False,
            is_room_member=lambda _: True,
            is_room_encrypted=lambda _: True,
            crypto_enabled=True,
            room_typing=AsyncMock(),
        )
        adapter._session = session  # type: ignore[assignment]

        await adapter.send_typing(TypingUpdate(TypingTarget("matrix-test", ROOM), 10))

        session.room_typing.assert_awaited_once_with(ROOM, True, 10000)


# ===================================================================
# Runtime restart: policy and trust state are re-read, never cached
# ===================================================================


class TestRuntimeRestart:
    """A rebuilt adapter and session re-read the policy and the device view."""

    async def test_restart_after_verification_delivers_under_strict(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        device_view = _mixed_device_view()
        client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(adapter, client, config)

        with pytest.raises(AdapterSendError):
            await adapter.deliver(_make_result())
        assert client.room_send.await_count == 0

        # Restart with the same strict config: the fresh session reads the
        # SDK device store again, which now reports Carol's device verified.
        verified = device_view[CAROL]["CAROLDEV"]
        verified.verified = True
        verified.trust_state = SimpleNamespace(name="verified")
        restarted = MatrixAdapter(config)
        restarted.ctx = _make_ctx()
        restarted_client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(restarted, restarted_client, config)

        delivery = await restarted.deliver(_make_result())

        assert restarted_client.room_send.await_count == 1
        assert delivery.native_message_id == "$evt-trust-ok"

    async def test_restart_rebuilds_policy_from_config(self) -> None:
        """A restart selects the configured mode, not a cached one."""
        permissive_config = _make_config()
        device_view = _mixed_device_view()

        strict_adapter = MatrixAdapter(
            dc_replace(permissive_config, verification_policy="strict")
        )
        strict_adapter.ctx = _make_ctx()
        strict_client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(
            strict_adapter,
            strict_client,
            dc_replace(permissive_config, verification_policy="strict"),
        )
        with pytest.raises(AdapterSendError):
            await strict_adapter.deliver(_make_result())
        assert strict_client.room_send.await_count == 0

        permissive_adapter = MatrixAdapter(permissive_config)
        permissive_adapter.ctx = _make_ctx()
        permissive_client = _stub_client(_mixed_room_users(), device_view)
        _wire_encrypted_session(
            permissive_adapter, permissive_client, permissive_config
        )
        await permissive_adapter.deliver(_make_result())
        assert permissive_client.room_send.await_count == 1


# ===================================================================
# Delivery flag is orthogonal to the verification policy
# ===================================================================


def test_delivery_flag_unchanged_by_verification_policy() -> None:
    """Strict adds nio's own pre-handoff trust check; permissive preserves delivery."""
    strict = MatrixAdapter(_make_config(verification_policy="strict"))
    permissive = MatrixAdapter(_make_config(verification_policy="permissive"))
    assert strict._should_ignore_unverified_devices() is False
    assert permissive._should_ignore_unverified_devices() is True


async def test_strict_requires_complete_room_membership_before_sdk_send() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.rooms[ROOM].members_synced = False
    _wire_encrypted_session(adapter, client, config)

    with pytest.raises(AdapterSendError, match="trust view is unavailable"):
        await adapter.deliver(_make_result())
    client.room_send.assert_not_awaited()


async def test_strict_requires_readable_room_membership() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.rooms[ROOM].users = None
    _wire_encrypted_session(adapter, client, config)
    with pytest.raises(AdapterSendError, match="trust view is unavailable"):
        await adapter.deliver(_make_result())
    client.room_send.assert_not_awaited()


def test_verified_flag_cannot_override_blacklisted_state() -> None:
    from medre.adapters.matrix.device_trust import describe_peer_device_trust

    device = describe_peer_device_trust(
        ALICE, "ALICEDEV", _FakeDevice(True, "blacklisted")
    )
    assert device.verified is False
    assert (
        evaluate_peer_device_trust(
            PeerDeviceTrustReport(ROOM, (PeerRecipient(ALICE, (device,)),))
        )
        is not None
    )


async def test_strict_uses_nio_device_enforcement_even_after_preflight() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    _wire_encrypted_session(adapter, client, config)
    await adapter.deliver(_make_result())
    assert client.room_send.await_args.kwargs["ignore_unverified_devices"] is False


async def test_nio_new_unverified_device_blocks_after_preflight() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    _wire_encrypted_session(adapter, client, config)
    nio_error_type = type("OlmUnverifiedDeviceError", (Exception,), {})
    client.room_send.side_effect = nio_error_type("new unverified device")
    with pytest.raises(AdapterSendError, match="local nio device trust") as err:
        await adapter.deliver(_make_result())
    assert err.value.transient is True
    assert client.room_send.await_count == 1
    assert client.room_send.await_args.kwargs["ignore_unverified_devices"] is False
    assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 1


async def test_default_multiple_encrypted_sends_require_no_trust_scan(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config()
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(_mixed_room_users(), _mixed_device_view())
    _wire_encrypted_session(adapter, client, config)
    report = AsyncMock(side_effect=AssertionError("unexpected peer trust query"))
    monkeypatch.setattr(MatrixSession, "peer_device_trust_report", report)
    with caplog.at_level(logging.WARNING, logger="test.matrix-device-trust"):
        for _ in range(4):
            await adapter.deliver(_make_result())
    assert client.room_send.await_count == 4
    report.assert_not_awaited()
    assert not caplog.records
    assert "peer_device_trust_warnings" not in adapter.diagnostics()


async def test_fresh_strict_send_fetches_members_and_keys_before_authorization() -> (
    None
):
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.rooms[ROOM].members_synced = False
    client.should_query_keys = True
    order = []

    async def members(_room):
        order.append("members")
        client.rooms[ROOM].members_synced = True

    async def keys():
        order.append("keys")
        client.should_query_keys = False

    async def send(**kwargs):
        order.append("send")
        return SimpleNamespace(
            event_id="$fresh", transport_response=SimpleNamespace(status=200)
        )

    client.joined_members = AsyncMock(side_effect=members)
    client.keys_query = AsyncMock(side_effect=keys)
    client.room_send.side_effect = send
    _wire_encrypted_session(adapter, client, config)
    await adapter.deliver(_make_result())
    assert order == ["members", "keys", "send"]
    client.joined_members.assert_awaited_once_with(ROOM)
    client.keys_query.assert_awaited_once()
    assert client.room_send.await_args.kwargs["ignore_unverified_devices"] is False


@pytest.mark.parametrize("cancelled", [False, True])
async def test_membership_refresh_failure_never_sends(cancelled: bool) -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.rooms[ROOM].members_synced = False
    client.joined_members = AsyncMock(
        side_effect=(
            asyncio.CancelledError() if cancelled else RuntimeError("lookup failed")
        )
    )
    _wire_encrypted_session(adapter, client, config)
    with pytest.raises(asyncio.CancelledError if cancelled else AdapterSendError):
        await adapter.deliver(_make_result())
    client.joined_members.assert_awaited_once_with(ROOM)
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("query_fails", [False, True])
async def test_unsettled_key_query_never_authorizes_strict_send(
    query_fails: bool,
) -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.should_query_keys = True
    client.keys_query = AsyncMock(
        side_effect=RuntimeError("keys failed") if query_fails else None
    )
    _wire_encrypted_session(adapter, client, config)
    with pytest.raises(AdapterSendError, match="membership and device keys must load"):
        await adapter.deliver(_make_result())
    client.keys_query.assert_awaited_once()
    client.room_send.assert_not_awaited()


def _durable_client():
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    client.rooms[ROOM].members_synced = False
    alice = _FakeDevice(True, "verified")
    alice.id = "ALICEDEV"
    carol = _FakeDevice(False, "unset")
    carol.id = "CAROLDEV"
    store = {ALICE: [alice], CAROL: [carol], OWN_USER: []}
    client.device_store.active_user_devices.side_effect = lambda user: store[user]
    client._durable_session = SimpleNamespace(
        _outbound=SimpleNamespace(member_cache={})
    )
    client.should_query_keys = False
    return client


async def test_durable_lookup_uses_complete_sdk_cache_and_active_device_store() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _durable_client()

    async def members(_room):
        # nio's durable lookup does not mutate room.users/members_synced.
        client._durable_session._outbound.member_cache[ROOM] = [OWN_USER, ALICE, CAROL]

    client._durable_session._outbound.ensure_members = AsyncMock(side_effect=members)
    session = _wire_encrypted_session(adapter, client, config)
    session._durable_sync_enabled = True
    with pytest.raises(AdapterSendError, match="CAROLDEV"):
        await adapter.deliver(_make_result())
    assert client.rooms[ROOM].members_synced is False
    assert CAROL not in client.rooms[ROOM].users
    client._durable_session._outbound.ensure_members.assert_awaited_once_with(ROOM)
    client.room_devices.assert_not_called()
    client.room_send.assert_not_awaited()


async def test_durable_membership_invalidation_during_keys_query_fails_closed() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _durable_client()
    client._durable_session._outbound.member_cache[ROOM] = [ALICE]
    client.should_query_keys = True

    async def keys():
        client._durable_session._outbound.member_cache.clear()
        client.should_query_keys = False

    client.keys_query = AsyncMock(side_effect=keys)
    session = _wire_encrypted_session(adapter, client, config)
    session._durable_sync_enabled = True
    with pytest.raises(AdapterSendError, match="trust view is unavailable"):
        await adapter.deliver(_make_result())
    client.room_send.assert_not_awaited()


@pytest.mark.parametrize("sibling_verified", [None, False, True])
async def test_own_account_siblings_remain_recipients(sibling_verified) -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    devices = {"BOTDEV": _FakeDevice(False, "unset")}
    if sibling_verified is not None:
        devices["SIBLING"] = _FakeDevice(
            sibling_verified, "verified" if sibling_verified else "unset"
        )
    client = _stub_client({OWN_USER: {}}, {OWN_USER: devices})
    _wire_encrypted_session(adapter, client, config)
    if sibling_verified is False:
        with pytest.raises(AdapterSendError, match="SIBLING"):
            await adapter.deliver(_make_result())
        client.room_send.assert_not_awaited()
    else:
        await adapter.deliver(_make_result())
        client.room_send.assert_awaited_once()


async def test_sdk_race_refusal_names_safe_identifiers_without_key_material() -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    client = _stub_client(
        {ALICE: {}}, {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    )
    _wire_encrypted_session(adapter, client, config)
    error = type("OlmUnverifiedDeviceError", (Exception,), {})("SDK refusal")
    error.device = SimpleNamespace(
        user_id=ALICE, id="NEW\nDEVICE", keys={"ed25519": "private-key-material"}
    )
    client.room_send.side_effect = error
    with pytest.raises(AdapterSendError) as raised:
        await adapter.deliver(_make_result())
    message = str(raised.value)
    assert ALICE in message and ROOM in message and r"NEW\nDEVICE" in message
    assert "\n" not in message and "private-key-material" not in message
    assert raised.value.transient is True
    assert raised.value.__cause__ is error
    assert client.room_send.await_count == 1


@pytest.mark.parametrize("during", ["members", "keys"])
async def test_client_replacement_during_refresh_discards_stale_trust(during) -> None:
    config = _make_config(verification_policy="strict")
    adapter = MatrixAdapter(config)
    adapter.ctx = _make_ctx()
    trusted = {ALICE: {"ALICEDEV": _FakeDevice(True, "verified")}}
    client = _stub_client({ALICE: {}}, trusted)
    replacement = _stub_client({ALICE: {}}, trusted)
    session = _wire_encrypted_session(adapter, client, config)

    async def replace_client(*args):
        session._client = replacement

    if during == "members":
        client.rooms[ROOM].members_synced = False
        client.joined_members = AsyncMock(side_effect=replace_client)
    else:
        client.should_query_keys = True
        client.keys_query = AsyncMock(side_effect=replace_client)
    with pytest.raises(AdapterSendError, match="trust view is unavailable"):
        await adapter.deliver(_make_result())
    client.room_send.assert_not_awaited()
    replacement.room_send.assert_not_awaited()


def test_trust_diagnostics_escape_native_identifier_controls() -> None:
    report = PeerDeviceTrustReport(
        "!room\n:example.org",
        (
            PeerRecipient(
                "@peer:example.org",
                (PeerDevice("@peer:example.org", "DEVICE\x1b[31m", "unset", False),),
            ),
        ),
    )
    violation = evaluate_peer_device_trust(report)
    assert violation is not None
    for message in [format_peer_device_trust_refusal(violation)]:
        assert "\n" not in message and "\x1b" not in message
        assert r"\n" in message and r"\x1b" in message


# ===================================================================
# Two-room trust isolation on one adapter/session lifetime
# ===================================================================

ROOM_A = "!trust-room-a:example.com"
ROOM_B = "!trust-room-b:example.com"


def _two_room_client() -> MagicMock:
    """One stub client carrying two encrypted rooms with independent views.

    Room A repeats the mixed verified/unverified set (Alice verified,
    Carol unverified).  Room B has its own membership (Alice, Dave) and
    its own device view with distinct device IDs, all verified.
    """
    view_a = _mixed_device_view()
    view_b = {
        ALICE: {"ALICE-B": _FakeDevice(True, "verified")},
        DAVE: {"DAVEDEV": _FakeDevice(True, "verified")},
    }
    client = _stub_client(_mixed_room_users(), view_a)
    client.rooms = {
        ROOM_A: SimpleNamespace(users=_mixed_room_users(), members_synced=True),
        ROOM_B: SimpleNamespace(users={ALICE: {}, DAVE: {}}, members_synced=True),
    }
    client.room_devices = MagicMock(
        side_effect=lambda room_id: {ROOM_A: view_a, ROOM_B: view_b}[room_id]
    )
    return client


def _two_room_device_views(client: MagicMock) -> dict[str, dict[str, _FakeDevice]]:
    """Return the per-room views behind the stub's dispatching room_devices."""
    return {
        ROOM_A: client.room_devices.side_effect(ROOM_A),
        ROOM_B: client.room_devices.side_effect(ROOM_B),
    }


def _wire_two_room_session(
    adapter: MatrixAdapter, client: MagicMock, config: MatrixConfig
) -> MatrixSession:
    """Wire one real session with both rooms established as encrypted."""
    session = wire_mock_session(adapter, client, config=config)
    session._crypto_enabled = True
    session._room_states[ROOM_A] = "encrypted"
    session._room_states[ROOM_B] = "encrypted"
    return session


class TestTwoRoomTrustIsolation:
    """Two encrypted rooms share one adapter, session, counter and cooldown.

    A strict-trust refusal in room A is a pre-handoff transient for that
    room only: it never reaches the SDK send path, it leaves room B fully
    deliverable in the same adapter lifetime, and the per-room trust
    reports never leak recipients or device views across rooms.
    """

    async def test_room_a_refusal_leaves_verified_room_b_deliverable(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _two_room_client()
        session = _wire_two_room_session(adapter, client, config)
        assert session.encrypted_room_count == 2

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result(ROOM_A, "room a hello"))

        assert exc_info.value.transient is True
        message = str(exc_info.value)
        assert ROOM_A in message
        assert f"{CAROL}/CAROLDEV (trust state: unset)" in message
        assert ROOM_B not in message
        assert "DAVEDEV" not in message
        client.room_send.assert_not_awaited()
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 1

        delivery = await adapter.deliver(_make_result(ROOM_B, "room b hello"))

        assert client.room_send.await_count == 1
        assert client.room_send.await_args.kwargs["room_id"] == ROOM_B
        assert delivery.native_message_id == "$evt-trust-ok"
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 1

    async def test_per_room_trust_reports_do_not_leak_recipients(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _two_room_client()
        session = _wire_two_room_session(adapter, client, config)

        report_a = await session.peer_device_trust_report(ROOM_A)
        report_b = await session.peer_device_trust_report(ROOM_B)

        assert [r.user_id for r in report_a.recipients] == [ALICE, CAROL]
        assert [r.user_id for r in report_b.recipients] == [ALICE, DAVE]
        # Room B sees its own Alice device, never room A's device view.
        assert [d.device_id for d in report_b.recipients[0].devices] == ["ALICE-B"]
        assert [d.device_id for d in report_b.recipients[1].devices] == ["DAVEDEV"]
        violation_a = evaluate_peer_device_trust(report_a)
        violation_b = evaluate_peer_device_trust(report_b)
        assert violation_a is not None
        assert violation_a.room_id == ROOM_A
        assert [d.user_id for d in violation_a.unverified_devices] == [CAROL]
        assert violation_b is None
        assert report_a.trust_view_available is True
        assert report_b.trust_view_available is True

    async def test_refusal_counter_is_shared_but_outcome_is_room_scoped(self) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _two_room_client()
        views = _two_room_device_views(client)
        # Both rooms start with one unverified device each.
        views[ROOM_B][DAVE]["DAVEDEV"] = _FakeDevice(False, "unset")
        _wire_two_room_session(adapter, client, config)

        with pytest.raises(AdapterSendError):
            await adapter.deliver(_make_result(ROOM_A, "room a hello"))
        assert client.room_send.await_count == 0
        with pytest.raises(AdapterSendError) as exc_info_b:
            await adapter.deliver(_make_result(ROOM_B, "room b hello"))
        assert f"{DAVE}/DAVEDEV" in str(exc_info_b.value)
        assert client.room_send.await_count == 0
        # The refusal counter counts both rooms on the shared adapter.
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 2

        # Verifying only room B's device unblocks room B alone.
        views[ROOM_B][DAVE]["DAVEDEV"].verified = True
        views[ROOM_B][DAVE]["DAVEDEV"].trust_state = SimpleNamespace(name="verified")
        delivery = await adapter.deliver(_make_result(ROOM_B, "room b hello"))
        assert client.room_send.await_count == 1
        assert client.room_send.await_args.kwargs["room_id"] == ROOM_B
        assert delivery.native_message_id == "$evt-trust-ok"

        with pytest.raises(AdapterSendError) as exc_info_a:
            await adapter.deliver(_make_result(ROOM_A, "room a hello"))
        assert ROOM_A in str(exc_info_a.value)
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 3
        assert client.room_send.await_count == 1

    async def test_shared_cooldown_defers_both_rooms_outcome_stays_room_scoped(
        self,
    ) -> None:
        config = _make_config(verification_policy="strict")
        adapter = MatrixAdapter(config)
        adapter.ctx = _make_ctx()
        client = _two_room_client()
        _wire_two_room_session(adapter, client, config)
        # One homeserver-directed cooldown is adapter-shared, not per-room.
        adapter._remember_outbound_cooldown(60)

        with pytest.raises(AdapterSendError) as deferred:
            await adapter.deliver(_make_result(ROOM_B, "room b hello"))
        assert deferred.value.transient is True
        assert "cooldown" in str(deferred.value)
        client.room_send.assert_not_awaited()
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 0

        # Expiry releases room B, whose devices are verified.
        adapter._outbound_cooldown_until = adapter._clock()
        delivery = await adapter.deliver(_make_result(ROOM_B, "room b hello"))
        assert client.room_send.await_count == 1
        assert client.room_send.await_args.kwargs["room_id"] == ROOM_B
        assert delivery.native_message_id == "$evt-trust-ok"

        # Room A's trust gap survives the cooldown cycle untouched.
        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(_make_result(ROOM_A, "room a hello"))
        assert ROOM_A in str(exc_info.value)
        assert adapter.diagnostics()["peer_device_trust_strict_refusals"] == 1
        assert client.room_send.await_count == 1
