"""Configuration pins for the live-tier Matrix config shape.

The connectivity modules construct ``MatrixConfig`` directly, so the
runtime builder never derives their state directories. These pins hold
that contract: the adapter's default ``e2ee_required`` mode refuses to
start a config without a crypto store, and the live-tier config shape
supplies a fresh store and starts. Both pins run against the mock nio
client — they pin configuration shape, not connectivity.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from medre_matrix_tests.helpers.matrix import make_live_tier_config


def _make_context(adapter_id: str):
    """Build an AdapterContext wired to a no-op inbound callback."""
    from medre.core.contracts.adapter import AdapterContext

    return AdapterContext(
        adapter_id=adapter_id,
        publish_inbound=AsyncMock(),
        logger=logging.getLogger("test.matrix-live-tier-config"),
        clock=lambda: datetime.now(timezone.utc),
        shutdown_event=asyncio.Event(),
    )


def _live_tier_config(tmp_path, *, store_path):
    """Build the live-tier config shape with a placeholder endpoint."""
    return make_live_tier_config(
        "https://matrix.example.com",
        "@bot:example.com",
        "tok_live_tier",
        room_allowlist={"!bridge:example.com"},
        store_path=store_path,
    )


class TestLiveTierStoreContract:
    """The default e2ee_required mode requires a store the config supplies."""

    async def test_store_less_config_refuses_startup(self, mock_nio, tmp_path) -> None:
        """A live-tier config without a store refuses startup."""
        import medre.adapters.matrix.compat as compat
        from medre.adapters.matrix.adapter import MatrixAdapter
        from medre.adapters.matrix.errors import MatrixConnectionError

        config = _live_tier_config(tmp_path, store_path=None)
        assert config.store_path is None
        assert config.encryption_mode == "e2ee_required"

        original = compat.HAS_E2EE
        compat.HAS_E2EE = True
        try:
            adapter = MatrixAdapter(config)
            with pytest.raises(
                MatrixConnectionError, match="E2EE requires a store_path"
            ):
                await adapter.start(_make_context("matrix-live-tier-pin"))
        finally:
            compat.HAS_E2EE = original

    async def test_fresh_store_config_starts(self, mock_nio, tmp_path) -> None:
        """A live-tier config with a fresh store starts in e2ee_required mode."""
        import medre.adapters.matrix.compat as compat
        from medre.adapters.matrix.adapter import MatrixAdapter

        config = replace(
            _live_tier_config(tmp_path, store_path=tmp_path / "e2ee-store"),
            initial_sync_timeout_seconds=1.0,
        )
        assert config.encryption_mode == "e2ee_required"

        original = compat.HAS_E2EE
        compat.HAS_E2EE = True
        try:
            adapter = MatrixAdapter(config)
            await adapter.start(_make_context("matrix-live-tier-pin"))
            try:
                diag = adapter.diagnostics()
                assert diag["store_path_configured"] is True
                assert diag["crypto_store_loaded"] is True
                assert diag["encryption_mode"] == "e2ee_required"
                assert diag["crypto_enabled"] is True
            finally:
                await adapter.stop()
        finally:
            compat.HAS_E2EE = original


@pytest.mark.usefixtures("isolated_config_env")
class TestAlphaFixtureOverrides:
    """The alpha fixture files take their real values from explicit overrides."""

    def test_run_session_fixture_loads_overridden_values(
        self, tmp_path, monkeypatch
    ) -> None:
        """The run-session fixture applies the adapter and route room overrides."""
        from medre.config.env import apply_env_overrides
        from medre.config.loader import load_config
        from medre_matrix_tests.fixtures.matrix_alpha_configs import (
            PLACEHOLDER_ACCESS_TOKEN,
            apply_alpha_env_overrides,
            apply_alpha_route_room_override,
            write_run_session_config,
        )

        config_path = write_run_session_config(tmp_path)
        text = Path(config_path).read_text(encoding="utf-8")
        assert "token_from_environment" not in text

        apply_alpha_env_overrides(
            monkeypatch,
            homeserver="https://override.example",
            user_id="@alpha:override.example",
            access_token="token_from_environment",
            room_id="!real:override.example",
        )
        apply_alpha_route_room_override(monkeypatch, dest_room="!real:override.example")

        config, _source, paths = load_config(config_path)
        config = apply_env_overrides(config, paths)

        matrix_runtime = dict(config.adapters.groups())["matrix"]["matrix_alpha"]
        assert matrix_runtime.config.homeserver == "https://override.example"
        assert matrix_runtime.config.user_id == "@alpha:override.example"
        assert matrix_runtime.config.access_token == "token_from_environment"
        assert matrix_runtime.config.access_token != PLACEHOLDER_ACCESS_TOKEN
        assert matrix_runtime.config.room_allowlist == {"!real:override.example"}

        route = next(r for r in config.routes.routes if r.route_id == "alpha_bridge")
        assert route.dest_room == "!real:override.example"

    def test_direct_adapter_fixture_loads_overridden_values(
        self, tmp_path, monkeypatch
    ) -> None:
        """The direct-adapter fixture applies the adapter and source room overrides."""
        from medre.config.env import apply_env_overrides
        from medre.config.loader import load_config
        from medre_matrix_tests.fixtures.matrix_alpha_configs import (
            PLACEHOLDER_ROOM_ID,
            apply_alpha_env_overrides,
            apply_alpha_route_room_override,
            write_direct_adapter_config,
        )

        # The fixture's fake Meshtastic peer needs that adapter installed;
        # the matrix-only environments skip this pin.
        pytest.importorskip("medre.config.adapters.meshtastic")

        config_path = write_direct_adapter_config(tmp_path)

        apply_alpha_env_overrides(
            monkeypatch,
            homeserver="https://override.example",
            user_id="@alpha:override.example",
            access_token="token_from_environment",
            room_id="!real:override.example",
        )
        apply_alpha_route_room_override(
            monkeypatch, source_room="!real:override.example"
        )

        config, _source, paths = load_config(config_path)
        config = apply_env_overrides(config, paths)

        matrix_runtime = dict(config.adapters.groups())["matrix"]["matrix_alpha"]
        assert matrix_runtime.config.homeserver == "https://override.example"
        assert matrix_runtime.config.access_token == "token_from_environment"
        assert matrix_runtime.config.room_allowlist == {"!real:override.example"}

        route = next(r for r in config.routes.routes if r.route_id == "alpha_bridge")
        assert route.source_room == "!real:override.example"
        assert route.source_room != PLACEHOLDER_ROOM_ID
