"""Opt-in Matrix alpha live tests.

Two test classes exercise the Matrix adapter against a live homeserver:

- ``TestMatrixAlphaRuntimeBuilderApp`` — builds a real
  :class:`~medre.runtime.builder.RuntimeBuilder` app from the alpha
  config (a fake Matrix source adapter routed to the ``matrix_alpha``
  destination adapter) and drives it in a test-only lifecycle: start,
  one event through the source adapter's ``publish_inbound`` delivery
  callback, a bounded storage receipt check, and a ``finally`` stop.

- ``TestMatrixAlphaDirectAdapter`` — constructs
  :class:`~medre.adapters.matrix.adapter.MatrixAdapter` directly and
  exercises ``deliver`` / ``start`` / ``stop`` / ``diagnostics`` methods.
  These do **not** exercise the runtime-builder app lifecycle.

**Opt-in only.**  Skipped unless all four required ``MATRIX_*`` env vars
are set.  Also tagged with the ``live`` marker so it is excluded from
default pytest runs.

This test does NOT test Meshtastic, MeshCore, LXMF, or any non-Matrix
connectivity.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from medre_matrix_tests.fixtures.matrix_alpha_configs import (
    apply_alpha_env_overrides,
    apply_alpha_route_room_override,
    write_direct_adapter_config,
    write_run_session_config,
)
from medre_matrix_tests.helpers.matrix import make_live_tier_config, matrix_send_payload

# ---------------------------------------------------------------------------
# Module-level marker
# ---------------------------------------------------------------------------
pytestmark = pytest.mark.live

# ---------------------------------------------------------------------------
# Environment gate
# ---------------------------------------------------------------------------
MATRIX_HOMESERVER = os.environ.get("MATRIX_HOMESERVER")
MATRIX_USER_ID = os.environ.get("MATRIX_USER_ID")
MATRIX_ACCESS_TOKEN = os.environ.get("MATRIX_ACCESS_TOKEN")
MATRIX_ROOM_ID = os.environ.get("MATRIX_ROOM_ID")

_LIVE_ENV_SET = all(
    [MATRIX_HOMESERVER, MATRIX_USER_ID, MATRIX_ACCESS_TOKEN, MATRIX_ROOM_ID]
)

require_live = pytest.mark.skipif(
    not _LIVE_ENV_SET,
    reason=(
        "Set MATRIX_HOMESERVER, MATRIX_USER_ID, MATRIX_ACCESS_TOKEN, "
        "and MATRIX_ROOM_ID env vars to run Matrix alpha live tests"
    ),
)

# Timeout bounds for live operations (seconds).
_START_TIMEOUT: float = 30.0
_STOP_TIMEOUT: float = 10.0
_DELIVER_TIMEOUT: float = 15.0
_RUN_SESSION_TIMEOUT: float = 60.0


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def _apply_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the explicit ``matrix_alpha`` overrides before any config load.

    The gate variables above are inputs only: the config files carry
    non-secret placeholders, and the real homeserver, identity, token, and
    room reach the loaded config through core's environment override
    layer — the same mechanism an operator uses. The access token never
    appears in a config file.
    """
    assert MATRIX_HOMESERVER and MATRIX_USER_ID
    assert MATRIX_ACCESS_TOKEN and MATRIX_ROOM_ID

    apply_alpha_env_overrides(
        monkeypatch,
        homeserver=MATRIX_HOMESERVER,
        user_id=MATRIX_USER_ID,
        access_token=MATRIX_ACCESS_TOKEN,
        room_id=MATRIX_ROOM_ID,
    )


async def _poll_for_delivery_receipt(
    storage: Any,
    event_id: str,
    *,
    expected: set[tuple[str, str]],
    timeout: float,
    interval: float = 0.1,
) -> list[Any]:
    """Poll storage until every expected route/target pair has a receipt.

    Bounded by *timeout*; returns the latest receipt list either way, so
    the caller's assertions describe what was or was not delivered.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    receipts: list[Any] = []
    while True:
        receipts = await storage.list_receipts_for_event(event_id)
        observed = {
            (receipt.route_id, receipt.target_adapter)
            for receipt in receipts
            if receipt.status != "queued"
        }
        if expected <= observed:
            return receipts
        now = asyncio.get_running_loop().time()
        if now >= deadline:
            return receipts
        await asyncio.sleep(min(interval, deadline - now))


# ---------------------------------------------------------------------------
# Tests: the runtime-builder app smoke
# ---------------------------------------------------------------------------


@require_live
class TestMatrixAlphaRuntimeBuilderApp:
    """Matrix alpha runtime-builder app live tests.

    Builds a real ``RuntimeBuilder`` app from the alpha config — a fake
    Matrix source adapter (``fake_matrix``) routed to the ``matrix_alpha``
    destination adapter — and drives it in a test-only lifecycle: start,
    inject one event through the source adapter's ``publish_inbound``
    delivery callback, poll storage for the delivery receipt, and stop in
    a ``finally`` block.

    Requires all four ``MATRIX_*`` environment variables.
    """

    async def test_runtime_builder_app_delivers_injected_event(
        self, tmp_path, monkeypatch
    ) -> None:
        """The app delivers one injected event to the matrix_alpha adapter."""
        from medre.config.env import apply_env_overrides
        from medre.config.loader import load_config
        from medre.runtime.builder import RuntimeBuilder
        from medre.runtime.smoke_ingress import (
            make_smoke_event,
            opt_out_content_ceiling_for_direct_ingress,
        )

        _apply_env_overrides(monkeypatch)
        apply_alpha_route_room_override(monkeypatch, dest_room=MATRIX_ROOM_ID)
        config_path = write_run_session_config(tmp_path)

        config, _source, paths = load_config(config_path)
        config = apply_env_overrides(config, paths)
        config = opt_out_content_ceiling_for_direct_ingress(config)

        app = RuntimeBuilder(config, paths).build()
        assert (
            "matrix_alpha" in app.adapters
        ), f"Matrix adapter not built. Build failures: {app.build_failures}"

        message_text = "MEDRE Matrix runtime-builder test — safe to ignore"
        await asyncio.wait_for(app.start(), timeout=_RUN_SESSION_TIMEOUT)
        try:
            source = app.adapters["fake_matrix"]
            event = make_smoke_event(source, message_text)
            await source.publish_inbound(event)

            receipts = await _poll_for_delivery_receipt(
                app.storage,
                event.event_id,
                expected={("alpha_bridge", "matrix_alpha")},
                timeout=_DELIVER_TIMEOUT,
            )
            matrix_receipts = [
                r for r in receipts if r.target_adapter == "matrix_alpha"
            ]
            assert matrix_receipts, f"No matrix_alpha receipt: {receipts}"
            for receipt in matrix_receipts:
                assert (
                    receipt.route_id == "alpha_bridge"
                ), f"Unexpected route: {receipt}"
                assert receipt.status == "sent", f"Delivery did not send: {receipt}"
                assert receipt.adapter_message_id is not None and (
                    receipt.adapter_message_id.startswith("$")
                ), f"Expected a Matrix event_id starting with '$': {receipt}"
        finally:
            await asyncio.wait_for(app.stop(), timeout=_STOP_TIMEOUT)


# ---------------------------------------------------------------------------
# Tests: direct adapter (not run-session orchestration)
# ---------------------------------------------------------------------------


@require_live
class TestMatrixAlphaDirectAdapter:
    """Direct MatrixAdapter live tests (not run-session orchestration).

    These tests construct :class:`MatrixAdapter` directly and exercise its
    ``deliver`` / ``start`` / ``stop`` / ``diagnostics`` methods against a
    live Matrix homeserver.  They do **not** call ``run_bridge_session``.

    Requires all four ``MATRIX_*`` environment variables.
    """

    async def test_direct_adapter_config_builds_and_starts(
        self, tmp_path, monkeypatch
    ) -> None:
        """Config with adapter_kind='real' for Matrix builds and starts."""
        from medre.config.env import apply_env_overrides
        from medre.config.loader import load_config
        from medre.runtime.builder import RuntimeBuilder

        _apply_env_overrides(monkeypatch)
        apply_alpha_route_room_override(monkeypatch, source_room=MATRIX_ROOM_ID)
        config_path = write_direct_adapter_config(tmp_path)
        config, _source, paths = load_config(config_path)
        config = apply_env_overrides(config, paths)

        builder = RuntimeBuilder(config, paths)
        app = builder.build()

        assert (
            len(app.adapters) > 0
        ), f"No adapters built. Build failures: {app.build_failures}"
        assert (
            "matrix_alpha" in app.adapters
        ), f"Matrix adapter not built. Available: {list(app.adapters.keys())}"

        try:
            await asyncio.wait_for(app.start(), timeout=_START_TIMEOUT)

            # Verify adapter is healthy
            adapter = app.adapters["matrix_alpha"]
            info = await adapter.health_check()
            assert (
                info.health == "healthy"
            ), f"Matrix adapter not healthy after start: {info.health!r}"
        finally:
            await asyncio.wait_for(app.stop(), timeout=_STOP_TIMEOUT)

    async def test_direct_adapter_send_and_verify_event_id(self, tmp_path) -> None:
        """Send via direct MatrixAdapter.deliver() and verify event_id."""
        from medre.core.contracts.adapter import AdapterContext
        from medre.core.rendering.renderer import RenderingResult

        from medre.adapters.matrix.adapter import MatrixAdapter

        assert MATRIX_HOMESERVER is not None
        assert MATRIX_USER_ID is not None
        assert MATRIX_ACCESS_TOKEN is not None
        assert MATRIX_ROOM_ID is not None

        config = make_live_tier_config(
            MATRIX_HOMESERVER,
            MATRIX_USER_ID,
            MATRIX_ACCESS_TOKEN,
            room_allowlist={MATRIX_ROOM_ID},
            store_path=tmp_path / "e2ee-store",
            adapter_id="matrix-alpha-session",
        )

        ctx = AdapterContext(
            adapter_id="matrix-alpha-session",
            publish_inbound=AsyncMock(),
            logger=logging.getLogger("test.alpha-session"),
            clock=lambda: datetime.now(timezone.utc),
            shutdown_event=asyncio.Event(),
        )

        adapter = MatrixAdapter(config)
        await asyncio.wait_for(adapter.start(ctx), timeout=_START_TIMEOUT)
        try:
            ts = int(time.time())
            result = RenderingResult(
                event_id=f"alpha-session-{ts}",
                target_adapter="matrix-alpha-session",
                target_channel=MATRIX_ROOM_ID,
                payload=matrix_send_payload(
                    {
                        "msgtype": "m.text",
                        "body": f"MEDRE alpha session test (ts={ts}) — safe to ignore",
                    }
                ),
                metadata={"renderer": "matrix", "test": "alpha-session"},
            )
            delivery = await asyncio.wait_for(
                adapter.deliver(result), timeout=_DELIVER_TIMEOUT
            )
            assert delivery is not None, "deliver() returned None"
            assert delivery.native_message_id is not None, "native_message_id is None"
            assert delivery.native_message_id.startswith(
                "$"
            ), f"Expected event_id starting with '$', got {delivery.native_message_id!r}"
            assert delivery.native_channel_id == MATRIX_ROOM_ID
        finally:
            await asyncio.wait_for(adapter.stop(), timeout=_STOP_TIMEOUT)

    async def test_direct_adapter_diagnostics_after_send(self, tmp_path) -> None:
        """Verify MatrixAdapter diagnostics are complete after a direct send."""
        from medre.core.contracts.adapter import AdapterContext
        from medre.core.rendering.renderer import RenderingResult

        from medre.adapters.matrix.adapter import MatrixAdapter

        assert MATRIX_HOMESERVER is not None
        assert MATRIX_USER_ID is not None
        assert MATRIX_ACCESS_TOKEN is not None
        assert MATRIX_ROOM_ID is not None

        config = make_live_tier_config(
            MATRIX_HOMESERVER,
            MATRIX_USER_ID,
            MATRIX_ACCESS_TOKEN,
            room_allowlist={MATRIX_ROOM_ID},
            store_path=tmp_path / "e2ee-store",
            adapter_id="matrix-alpha-diag",
        )

        ctx = AdapterContext(
            adapter_id="matrix-alpha-diag",
            publish_inbound=AsyncMock(),
            logger=logging.getLogger("test.alpha-diag"),
            clock=lambda: datetime.now(timezone.utc),
            shutdown_event=asyncio.Event(),
        )

        adapter = MatrixAdapter(config)
        await asyncio.wait_for(adapter.start(ctx), timeout=_START_TIMEOUT)
        try:
            ts = int(time.time())
            result = RenderingResult(
                event_id=f"alpha-diag-{ts}",
                target_adapter="matrix-alpha-diag",
                target_channel=MATRIX_ROOM_ID,
                payload=matrix_send_payload(
                    {
                        "msgtype": "m.text",
                        "body": f"MEDRE alpha diag test (ts={ts}) — safe to ignore",
                    }
                ),
                metadata={"renderer": "matrix", "test": "alpha-diag"},
            )
            await asyncio.wait_for(adapter.deliver(result), timeout=_DELIVER_TIMEOUT)

            diag = adapter.diagnostics()

            # Verify connected state
            assert diag["connected"] is True
            assert diag["logged_in"] is True
            assert diag["sync_task_running"] is True

            # Verify no secrets in diagnostics output
            diag_str = str(diag)
            assert MATRIX_ACCESS_TOKEN is not None
            assert MATRIX_ACCESS_TOKEN not in diag_str

            # Verify delivery counters are integers
            assert isinstance(diag["transient_delivery_failures"], int)
            assert isinstance(diag["permanent_delivery_failures"], int)
        finally:
            await asyncio.wait_for(adapter.stop(), timeout=_STOP_TIMEOUT)
