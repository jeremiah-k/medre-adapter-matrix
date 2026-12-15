"""Matrix boundary enforcement tests: architectural separation between
core, rendering, and adapter layers; inbound/outbound correlation;
reply resolution; delivery contract; and nio response hardening.
"""

from __future__ import annotations

import ast
import asyncio
import sys
from datetime import datetime, timezone
from importlib.util import resolve_name
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from medre.core.contracts.adapter import (
    AdapterHandoffResult,
    AdapterPermanentError,
    AdapterSendError,
)
from medre.core.events import CanonicalEvent, EventMetadata
from medre.core.rendering.renderer import RenderingResult
from medre_matrix_tests.fixtures.matrix_packets import (
    make_room_send_error,
    make_room_send_response,
    make_room_send_response_empty_event_id,
    make_room_send_response_none_event_id,
)
from medre_matrix_tests.helpers.matrix_adapter import (
    wire_mock_session as _wire_mock_session,
)

from medre.adapters.fakes.matrix import FakeMatrixAdapter
from medre.adapters.fakes.presentation import FakePresentationAdapter
from medre.adapters.matrix.adapter import MatrixAdapter
from medre.adapters.matrix.codec import MatrixCodec
from medre.adapters.matrix.errors import MatrixSendError
from medre.adapters.matrix.outbound import MatrixOutboundOperation
from medre.adapters.matrix.renderer import MatrixRenderer
from medre.config.adapters.matrix import MatrixConfig


def _send_payload(content: dict[str, object]) -> dict[str, object]:
    """Wrap wire content in a closed send_event envelope for deliver()."""
    return MatrixOutboundOperation.send_event("m.room.message", content).to_payload()


class TestMatrixBoundaries:
    """Architectural boundary enforcement for Matrix components."""

    def test_core_does_not_import_matrix(self) -> None:
        """medre.core should not import medre.adapters.matrix at module level."""
        # Import core and check matrix adapter modules are not loaded
        import medre.core  # noqa: F401

        # No core module should contain "matrix" in its name at all.
        # MatrixRenderer is now owned by the adapter package.
        core_modules = [
            k for k in sys.modules if k.startswith("medre.core.") and "matrix" in k
        ]
        assert (
            len(core_modules) == 0
        ), f"Core modules must not reference matrix: {core_modules}"

    def test_matrix_does_not_import_other_adapters(self) -> None:
        """Matrix adapter package does not import other adapter modules."""
        import medre.adapters.matrix.adapter as adapter_mod
        import medre.adapters.matrix.codec as codec_mod
        import medre.adapters.matrix.renderer as renderer_mod
        import medre.config.adapters.matrix as config_mod

        forbidden_prefixes = (
            "from medre.adapters.meshtastic",
            "import medre.adapters.meshtastic",
            "from medre.adapters.meshcore",
            "import medre.adapters.meshcore",
            "from medre.adapters.lxmf",
            "import medre.adapters.lxmf",
        )

        for mod in (adapter_mod, codec_mod, renderer_mod, config_mod):
            assert mod.__file__ is not None
            with open(mod.__file__) as fh:
                for i, line in enumerate(fh, 1):
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    assert not any(
                        stripped.startswith(p) for p in forbidden_prefixes
                    ), f"{mod.__name__}:{i} imports another adapter: {stripped}"

    def test_matrix_adapter_does_not_route(self) -> None:
        """FakeMatrixAdapter has no route matching or routing methods."""
        adapter = FakeMatrixAdapter("m")
        assert not hasattr(adapter, "match")
        assert not hasattr(adapter, "route")

    def test_matrix_renderer_does_not_deliver(self) -> None:
        """MatrixRenderer has no deliver method."""
        renderer = MatrixRenderer()
        assert not hasattr(renderer, "deliver")

    def test_matrix_codec_does_not_route_or_plan(self) -> None:
        """MatrixCodec has decode but no route/match/plan methods."""
        config = MatrixConfig(
            adapter_id="test",
            homeserver="https://example.com",
            user_id="@bot:example.com",
            access_token="tok",
        )
        codec = MatrixCodec("test", config)
        assert hasattr(codec, "decode")
        assert not hasattr(codec, "route")
        assert not hasattr(codec, "match")
        assert not hasattr(codec, "plan")

    def test_matrix_renderer_lives_outside_core(self) -> None:
        """MatrixRenderer is in the adapter package, not core."""
        from medre.adapters.matrix.renderer import MatrixRenderer

        assert "adapters.matrix" in MatrixRenderer.__module__

    async def test_fake_matrix_rejects_raw_canonical_event(self) -> None:
        """FakeMatrixAdapter.deliver raises AdapterPermanentError for CanonicalEvent."""
        adapter = FakeMatrixAdapter("m")
        event = CanonicalEvent(
            event_id="evt-raw",
            event_kind="message.created",
            schema_version=1,
            timestamp=datetime.now(timezone.utc),
            source_adapter="src",
            source_transport_id="node-1",
            source_channel_id="ch-0",
            parent_event_id=None,
            lineage=(),
            relations=(),
            payload={"text": "raw"},
            metadata=EventMetadata(),
        )
        # Intentionally pass a CanonicalEvent to verify runtime guard.
        # Use getattr to avoid a static signature mismatch.
        deliver_fn = adapter.deliver
        with pytest.raises(AdapterPermanentError, match="RenderingResult only"):
            await deliver_fn(event)

    async def test_fake_presentation_rejects_raw_canonical_event(self) -> None:
        """FakePresentationAdapter.deliver raises TypeError for CanonicalEvent."""
        adapter = FakePresentationAdapter("p")
        event = CanonicalEvent(
            event_id="evt-raw",
            event_kind="message.created",
            schema_version=1,
            timestamp=datetime.now(timezone.utc),
            source_adapter="src",
            source_transport_id="node-1",
            source_channel_id="ch-0",
            parent_event_id=None,
            lineage=(),
            relations=(),
            payload={"text": "raw"},
            metadata=EventMetadata(),
        )
        # Intentionally pass a CanonicalEvent to verify runtime guard.
        # Use getattr to avoid a static signature mismatch.
        deliver_fn = adapter.deliver
        with pytest.raises(TypeError, match="RenderingResult only"):
            await deliver_fn(event)

    async def test_outbound_native_ref_uses_adapter_result_id(self) -> None:
        """Outbound native ref uses the adapter's actual result ID, not synthetic."""
        adapter = FakeMatrixAdapter("fake_matrix")
        result = RenderingResult(
            event_id="evt-out-001",
            target_adapter="fake_matrix",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
            metadata={"renderer": "matrix"},
        )
        delivery = await adapter.deliver(result)
        assert isinstance(delivery, AdapterHandoffResult)
        # Must use the adapter-provided ID, not a synthetic one
        assert delivery.native_message_id == "$fake_evt-out-001"
        assert delivery.native_channel_id == "!room:server"

    async def test_failed_matrix_delivery_does_not_store_outbound_ref(
        self,
        temp_storage,
    ) -> None:
        """Failed Matrix delivery must not store an outbound native ref."""
        from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
        from medre.core.events.bus import EventBus
        from medre.core.planning import FallbackResolver, RelationResolver
        from medre.core.routing import Route, Router, RouteSource, RouteTarget

        from medre.adapters.fakes.presentation import FaultyPresentationAdapter

        adapter = FaultyPresentationAdapter(
            adapter_id="failing_matrix",
            failure_mode="always_fail",
        )
        route = Route(
            id="fail-route",
            source=RouteSource(
                adapter="src", event_kinds=("message.created",), channel=None
            ),
            targets=[RouteTarget(adapter="failing_matrix")],
        )
        router = Router(routes=[route])
        config = PipelineConfig(
            storage=temp_storage,
            router=router,
            fallback_resolver=FallbackResolver(),
            relation_resolver=RelationResolver(storage=temp_storage),
            adapters={"failing_matrix": adapter},
            event_bus=EventBus(),
        )
        runner = PipelineRunner(config)
        await runner.start()

        event = CanonicalEvent(
            event_id="fail-out-001",
            event_kind="message.created",
            schema_version=1,
            timestamp=datetime.now(timezone.utc),
            source_adapter="src",
            source_transport_id="node-1",
            source_channel_id=None,
            parent_event_id=None,
            lineage=(),
            relations=(),
            payload={"text": "will fail"},
            metadata=EventMetadata(),
        )

        try:
            await runner.handle_ingress(event)
            # No outbound native ref stored
            rows = await temp_storage._read_all(
                "SELECT * FROM native_message_refs WHERE event_id = ? AND direction = 'outbound'",
                ("fail-out-001",),
            )
            assert len(rows) == 0
        finally:
            await runner.stop()


# ===================================================================
# Matrix delivery hygiene tests
# ===================================================================


def _make_matrix_config(**overrides: Any) -> MatrixConfig:
    """Build a valid MatrixConfig for testing."""
    defaults: dict[str, Any] = {
        "adapter_id": "matrix-1",
        "homeserver": "https://matrix.example.com",
        "user_id": "@bot:example.com",
        "access_token": "tok",
        "encryption_mode": "plaintext",
    }
    defaults.update(overrides)
    return MatrixConfig(**defaults)


class TestMatrixDeliveryHygiene:
    """MatrixAdapter.deliver strips room_id from sent content."""

    async def test_deliver_strips_room_id_from_content(self) -> None:
        """room_id must not leak into the Matrix event content."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        # Mock the client to capture what room_send receives.
        sent_content: dict = {}

        class _FakeResponse:
            event_id = "$sent-evt-001"
            transport_response = SimpleNamespace(status=200)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=_FakeResponse())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-1",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload(
                {
                    "msgtype": "m.text",
                    "body": "hello",
                    "room_id": "!room:server",
                }
            ),
        )
        await adapter.deliver(result)

        # room_send was called
        assert mock_client.room_send.called
        call_kwargs = mock_client.room_send.call_args
        sent_content = call_kwargs.kwargs.get("content") or call_kwargs[1].get(
            "content", {}
        )
        assert "room_id" not in sent_content
        assert sent_content["body"] == "hello"

    async def test_deliver_uses_target_channel_for_room(self) -> None:
        """target_channel is used for room selection."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        class _FakeResponse:
            event_id = "$sent-evt-002"
            transport_response = SimpleNamespace(status=200)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=_FakeResponse())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-2",
            target_adapter="matrix-1",
            target_channel="!target:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        await adapter.deliver(result)

        call_kwargs = mock_client.room_send.call_args
        room_id = call_kwargs.kwargs.get("room_id") or call_kwargs[1].get("room_id", "")
        assert room_id == "!target:server"

    async def test_deliver_missing_room_id_raises(self) -> None:
        """Missing room_id in both target_channel and payload raises error."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-3",
            target_adapter="matrix-1",
            target_channel=None,
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(
            (MatrixSendError, AdapterPermanentError), match="no room_id"
        ):
            await adapter.deliver(result)

    async def test_deliver_does_not_mutate_original_payload(self) -> None:
        """Stripping room_id creates a copy; original payload is untouched."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        class _FakeResponse:
            event_id = "$sent-evt-003"
            transport_response = SimpleNamespace(status=200)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=_FakeResponse())
        _wire_mock_session(adapter, mock_client, config=config)

        wire_content: dict[str, object] = {
            "msgtype": "m.text",
            "body": "hello",
            "room_id": "!room:server",
        }
        result = RenderingResult(
            event_id="evt-4",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload(wire_content),
        )
        await adapter.deliver(result)

        # Original wire content still has room_id
        assert "room_id" in wire_content


# ===================================================================
# Extended boundary: cross-adapter import checks
# ===================================================================


class TestMatrixBoundaryCrossImports:
    """Matrix package must not import meshtastic, meshcore, or lxmf."""

    @pytest.fixture(
        params=[
            "medre.adapters.matrix.adapter",
            "medre.adapters.matrix.codec",
            "medre.adapters.matrix.renderer",
            "medre.config.adapters.matrix",
            "medre.adapters.matrix.relations",
            "medre.adapters.matrix.metadata",
            "medre.adapters.matrix.compat",
            "medre.adapters.matrix.errors",
        ]
    )
    def matrix_module_source(self, request) -> tuple[Path, str]:
        """Yield each Matrix module's file path and package."""
        import importlib

        mod = importlib.import_module(request.param)
        assert mod.__file__ is not None
        assert mod.__package__ is not None
        return Path(mod.__file__), mod.__package__

    @pytest.mark.parametrize("transport", ["meshtastic", "meshcore", "lxmf"])
    def test_no_peer_adapter_import(
        self, matrix_module_source: tuple[Path, str], transport: str
    ) -> None:
        path, package = matrix_module_source
        prefix = f"medre.adapters.{transport}"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                names = [module] + [f"{module}.{alias.name}" for alias in node.names]
            else:
                continue
            for name in names:
                assert name != prefix and not name.startswith(
                    prefix + "."
                ), f"{path}:{node.lineno} imports {name}"


class TestMatrixCodecBoundaryMethods:
    """MatrixCodec must have no route/plan/deliver/store methods."""

    def test_codec_has_no_route(self) -> None:
        config = _make_matrix_config()
        codec = MatrixCodec("test", config)
        assert not hasattr(codec, "route")

    def test_codec_has_no_plan(self) -> None:
        config = _make_matrix_config()
        codec = MatrixCodec("test", config)
        assert not hasattr(codec, "plan")

    def test_codec_has_no_deliver(self) -> None:
        config = _make_matrix_config()
        codec = MatrixCodec("test", config)
        assert not hasattr(codec, "deliver")

    def test_codec_has_no_store(self) -> None:
        config = _make_matrix_config()
        codec = MatrixCodec("test", config)
        assert not hasattr(codec, "store")

    def test_renderer_has_no_deliver(self) -> None:
        renderer = MatrixRenderer()
        assert not hasattr(renderer, "deliver")

    def test_renderer_has_no_route(self) -> None:
        renderer = MatrixRenderer()
        assert not hasattr(renderer, "route")

    def test_renderer_has_no_store(self) -> None:
        renderer = MatrixRenderer()
        assert not hasattr(renderer, "store")


# ===================================================================
# Delivery hardening: nio response fixtures
# ===================================================================


class TestMatrixDeliveryNioResponseHardening:
    """MatrixAdapter.deliver handles success/error/missing-event-id correctly."""

    async def test_successful_response_returns_native_id(self) -> None:
        """Successful RoomSendResponse event_id persists as native_message_id."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_response("$good-evt-001")
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-ok",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        delivery = await adapter.deliver(result)
        assert isinstance(delivery, AdapterHandoffResult)
        assert delivery.native_message_id == "$good-evt-001"
        assert delivery.native_channel_id == "!room:server"

    async def test_error_response_raises_permanent(self) -> None:
        """nio error response raises AdapterPermanentError."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_error("M_FORBIDDEN")
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-err",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="M_FORBIDDEN"):
            await adapter.deliver(result)

    @pytest.mark.parametrize(
        "make_response",
        [make_room_send_response_none_event_id, make_room_send_response_empty_event_id],
    )
    async def test_malformed_event_id_is_uncertain_transient(
        self, make_response: Any
    ) -> None:
        """A success shape without a usable event ID proves nothing.

        The send may or may not have been recorded, so the outcome is
        unconfirmed: transient, never a definitive permanent failure.
        """
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=make_response())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-malformed-id",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterSendError, match="unconfirmed") as excinfo:
            await adapter.deliver(result)
        assert excinfo.value.transient is True
        assert adapter._permanent_delivery_failures == 0

    async def test_server_5xx_error_response_is_uncertain_transient(self) -> None:
        """A 5xx error response does not prove the send was rejected.

        Homeserver or gateway 5xx answers carry no evidence about whether the
        event was recorded, so the outcome surfaces transient instead of
        terminating durable delivery as permanent.
        """
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_error("M_UNKNOWN", http_status=502)
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-gateway-5xx",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterSendError, match="unconfirmed") as excinfo:
            await adapter.deliver(result)
        assert excinfo.value.transient is True
        assert mock_client.room_send.await_count == 1
        assert adapter._permanent_delivery_failures == 0

    async def test_4xx_error_response_without_permanent_errcode_is_permanent(
        self,
    ) -> None:
        """A definitive 4xx rejection is permanent even for unknown errcodes.

        The pinned SDK runs with ``max_timeouts=0``, so the 4xx cannot have
        superseded an accepted earlier attempt: the rejection is provable.
        """
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_error("M_TOO_LARGE", http_status=413)
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-too-large",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="M_TOO_LARGE"):
            await adapter.deliver(result)
        assert adapter._permanent_delivery_failures == 1

    async def test_success_shaped_response_over_5xx_is_uncertain_transient(
        self,
    ) -> None:
        """A success-shaped body over a 5xx transport response is not proof.

        The pinned SDK builds the response object from the parsed body
        regardless of transport status, so delivery confirmation must also
        require a 2xx transport response.
        """
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=SimpleNamespace(
                event_id="$evt-shape-5xx",
                transport_response=SimpleNamespace(status=503),
            )
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-shape-5xx",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterSendError, match="unconfirmed") as excinfo:
            await adapter.deliver(result)
        assert excinfo.value.transient is True
        assert adapter._permanent_delivery_failures == 0

    async def test_success_shaped_response_over_4xx_is_permanent(self) -> None:
        """A success-shaped body over a 4xx transport response is a refusal."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=SimpleNamespace(
                event_id="$evt-shape-4xx",
                transport_response=SimpleNamespace(status=403),
            )
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-shape-4xx",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="HTTP 403"):
            await adapter.deliver(result)

    async def test_response_decoding_exception_is_uncertain_transient(
        self, monkeypatch: Any
    ) -> None:
        """A decode fault after the send boundary proves nothing.

        ``UnicodeDecodeError`` while decoding the homeserver's response leaves
        the recorded outcome unknown; the retry with the same deterministic
        transaction ID is idempotent, so the outcome is transient, never a
        definitive permanent failure.
        """
        import medre.adapters.matrix.adapter as _adapter_mod

        async def _instant_sleep(_delay: float) -> None:
            return None

        monkeypatch.setattr(_adapter_mod.asyncio, "sleep", _instant_sleep)

        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            side_effect=UnicodeDecodeError("b", b"", 0, 1, "x")
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-decode-fault",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterSendError, match="unconfirmed") as excinfo:
            await adapter.deliver(result)
        assert excinfo.value.transient is True
        assert mock_client.room_send.await_count == 3
        assert adapter._permanent_delivery_failures == 0
        assert adapter._transient_delivery_failures == 3

    async def test_client_not_connected_raises(self) -> None:
        """deliver raises AdapterPermanentError when session is not initialized —
        lifecycle state missing is permanent."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        result = RenderingResult(
            event_id="evt-no-client",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="session is not initialized"):
            await adapter.deliver(result)

    async def test_delivery_without_target_room_fails(self) -> None:
        """Missing target room raises AdapterPermanentError."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-no-room",
            target_adapter="matrix-1",
            target_channel=None,
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="no room_id"):
            await adapter.deliver(result)

    async def test_failed_delivery_does_not_persist_native_ref(self) -> None:
        """When deliver() raises without confirmation, no native ref is returned."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_response_none_event_id()
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-fail-no-ref",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        # Must raise, not silently return a bad native ref
        with pytest.raises(AdapterSendError):
            await adapter.deliver(result)

    async def test_duplicate_annotation_is_permanent(self) -> None:
        """M_DUPLICATE_ANNOTATION is classified as a permanent error."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_error("M_DUPLICATE_ANNOTATION")
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-dup-annot",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="M_DUPLICATE_ANNOTATION"):
            await adapter.deliver(result)

    async def test_duplicate_annotation_message_includes_errcode(self) -> None:
        """Error message for M_DUPLICATE_ANNOTATION includes the errcode."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            return_value=make_room_send_error("M_DUPLICATE_ANNOTATION")
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-dup-annot-msg",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError) as exc_info:
            await adapter.deliver(result)
        assert "M_DUPLICATE_ANNOTATION" in str(exc_info.value)

    async def test_rate_limit_retry_reuses_transaction_id(self) -> None:
        """Pipeline retry of the same RenderingResult reuses Matrix tx_id."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)
        now = [100.0]
        adapter._clock = lambda: now[0]

        rate_limited = SimpleNamespace(
            errcode="M_LIMIT_EXCEEDED",
            status_code=429,
            retry_after_ms=250,
        )
        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            side_effect=[
                rate_limited,
                make_room_send_response("$rate-limit-retry-ok"),
            ]
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-rate-limit-retry",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )

        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(result)
        assert exc_info.value.transient is True
        first_tx_id = mock_client.room_send.call_args.kwargs["tx_id"]

        # Past the server-directed cooldown window from the 429 above, the
        # pipeline-level retry is dispatched again with the same txn_id.
        now[0] += 0.5
        delivery = await adapter.deliver(result)
        second_tx_id = mock_client.room_send.call_args.kwargs["tx_id"]

        assert mock_client.room_send.await_count == 2
        assert first_tx_id == second_tx_id
        assert delivery is not None
        assert delivery.metadata["matrix"]["txn_id"] == first_tx_id


class TestMatrixDeliveryIgnoreUnverifiedDevices:
    """room_send receives ignore_unverified_devices based on encryption_mode."""

    async def test_plaintext_mode_passes_false(self) -> None:
        """Plaintext mode (default) passes ignore_unverified_devices=False."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        class _FakeResponse:
            event_id = "$evt-iud-default"
            transport_response = SimpleNamespace(status=200)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=_FakeResponse())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-iud-default",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        await adapter.deliver(result)

        call_kwargs = mock_client.room_send.call_args
        assert call_kwargs.kwargs.get("ignore_unverified_devices") is False

    async def test_e2ee_mode_passes_true(self) -> None:
        """E2EE mode passes ignore_unverified_devices=True internally."""
        config = _make_matrix_config(
            encryption_mode="e2ee_required",
        )
        adapter = MatrixAdapter(config)

        class _FakeResponse:
            event_id = "$evt-iud-true"
            transport_response = SimpleNamespace(status=200)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(return_value=_FakeResponse())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-iud-true",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        await adapter.deliver(result)

        call_kwargs = mock_client.room_send.call_args
        assert call_kwargs.kwargs.get("ignore_unverified_devices") is True


class TestMatrixCancelledErrorPropagation:
    """CancelledError must propagate through MatrixAdapter.deliver()."""

    async def test_cancelled_error_propagates(self) -> None:
        """CancelledError raised during room_send propagates, not swallowed."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(side_effect=asyncio.CancelledError())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-cancel",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(asyncio.CancelledError):
            await adapter.deliver(result)

    async def test_cancelled_error_not_converted_to_permanent(self) -> None:
        """CancelledError must not be caught by the broad handler and
        converted to AdapterPermanentError."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(side_effect=asyncio.CancelledError())
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-cancel-not-perm",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(asyncio.CancelledError):
            await adapter.deliver(result)
        # Verify no permanent failure was recorded — CancelledError
        # bypasses the transient/permanent counters entirely.
        assert adapter._permanent_delivery_failures == 0

    async def test_not_connected_is_permanent(self) -> None:
        """Client-not-connected raises AdapterPermanentError — lifecycle state."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        result = RenderingResult(
            event_id="evt-permanent-nc",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError, match="session is not initialized"):
            await adapter.deliver(result)

    async def test_matrix_send_error_transient_converted_to_adapter_send_error(
        self,
    ) -> None:
        """MatrixSendError(transient=True) is converted to AdapterSendError at boundary."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            side_effect=MatrixSendError("timeout: network", transient=True)
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-send-transient",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterSendError) as exc_info:
            await adapter.deliver(result)
        assert exc_info.value.transient is True

    async def test_matrix_send_error_permanent_converted_to_adapter_permanent(
        self,
    ) -> None:
        """MatrixSendError(transient=False) is converted to AdapterPermanentError at boundary."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)

        mock_client = MagicMock()
        mock_client.room_send = AsyncMock(
            side_effect=MatrixSendError("forbidden: rejected", transient=False)
        )
        _wire_mock_session(adapter, mock_client, config=config)

        result = RenderingResult(
            event_id="evt-send-permanent",
            target_adapter="matrix-1",
            target_channel="!room:server",
            payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
        )
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(result)


# ===================================================================
# Matrix capabilities: native edits and deletes (binding-gated)
# ===================================================================


class TestMatrixCapabilitiesEditsDeletes:
    """Matrix adapter declares edits and deletes as native mutations.

    Native edit/delete delivery is additionally gated per destination by the
    core relation-binding authority (``bound_owned`` proof); see
    ``tests/test_matrix_native_lifecycle.py`` for the renderer fail-close
    and suppression behavior.
    """

    def test_edits_native(self) -> None:
        """edits capability is 'native'."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)
        caps = adapter._capabilities
        assert caps.edits == "native"

    def test_deletes_native(self) -> None:
        """deletes capability is 'native'."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)
        caps = adapter._capabilities
        assert caps.deletes == "native"

    def test_replies_native(self) -> None:
        """replies capability is 'native'."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)
        caps = adapter._capabilities
        assert caps.replies == "native"

    def test_reactions_fallback(self) -> None:
        """reactions capability is 'fallback' — described deliveries only."""
        config = _make_matrix_config()
        adapter = MatrixAdapter(config)
        caps = adapter._capabilities
        assert caps.reactions == "fallback"


# ---------------------------------------------------------------------------
# start() failure-path cleanup tests
# ---------------------------------------------------------------------------


class TestStartFailureCleanup:
    """Ensure ALL failure paths in MatrixAdapter.start() properly clean up
    session state and set ``_started = False``.
    """

    @staticmethod
    def _make_adapter(
        *,
        auto_join_rooms: tuple[str, ...] | None = None,
    ) -> tuple[MatrixAdapter, MatrixConfig]:
        from medre_matrix_tests.helpers.matrix_adapter import make_matrix_config

        overrides: dict[str, Any] = {}
        if auto_join_rooms is not None:
            overrides["auto_join_rooms"] = auto_join_rooms
        config = make_matrix_config(**overrides)
        return MatrixAdapter(config), config

    async def test_session_start_raises_sets_started_false(
        self, make_adapter_context: Any
    ) -> None:
        """If MatrixSession.start() raises, _started is False and _session
        is stopped."""
        import medre.adapters.matrix.adapter as _adapter_mod

        adapter, _config = self._make_adapter()
        ctx = make_adapter_context()

        mock_session = MagicMock(name="MatrixSession")
        mock_session.start = AsyncMock(side_effect=RuntimeError("boom"))
        mock_session.stop = AsyncMock()
        mock_session.closed = True
        mock_session.last_sync_error = None

        with (
            patch.object(_adapter_mod, "HAS_NIO", True),
            patch.object(_adapter_mod, "MatrixSession", return_value=mock_session),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await adapter.start(ctx)

        assert adapter._started is False

    async def test_auto_join_raises_stops_session_and_sets_started_false(
        self, make_adapter_context: Any
    ) -> None:
        """If ensure_joined_rooms() raises after a successful session.start(),
        the session is stopped, _session cleared, and _started set to False."""
        import medre.adapters.matrix.adapter as _adapter_mod

        rooms = ("!room1:example.com", "!room2:example.com")
        adapter, _config = self._make_adapter(auto_join_rooms=rooms)
        ctx = make_adapter_context()

        mock_session = MagicMock(name="MatrixSession")
        mock_session.start = AsyncMock()  # succeeds
        mock_session.stop = AsyncMock()
        mock_session.closed = False
        mock_session.connected = True
        mock_session.last_sync_error = None
        mock_session.ensure_joined_rooms = AsyncMock(
            side_effect=RuntimeError("join failed")
        )

        with (
            patch.object(_adapter_mod, "HAS_NIO", True),
            patch.object(_adapter_mod, "MatrixSession", return_value=mock_session),
        ):
            with pytest.raises(RuntimeError, match="join failed"):
                await adapter.start(ctx)

        assert adapter._started is False
        assert adapter._session is None
        mock_session.stop.assert_awaited_once()

    async def test_post_failed_start_room_callback_does_not_publish(
        self, make_adapter_context: Any, inbound_collector: Any
    ) -> None:
        """After start() fails, _on_room_message must not publish events."""
        import medre.adapters.matrix.adapter as _adapter_mod

        adapter, _config = self._make_adapter()
        ctx = make_adapter_context()

        mock_session = MagicMock(name="MatrixSession")
        mock_session.start = AsyncMock(side_effect=RuntimeError("start died"))
        mock_session.stop = AsyncMock()
        mock_session.closed = True
        mock_session.last_sync_error = None

        with (
            patch.object(_adapter_mod, "HAS_NIO", True),
            patch.object(_adapter_mod, "MatrixSession", return_value=mock_session),
        ):
            with pytest.raises(RuntimeError, match="start died"):
                await adapter.start(ctx)

        assert adapter._started is False

        # Simulate an inbound room message after the failed start.
        event_dict: dict[str, Any] = {
            "room_id": "!test:example.com",
            "sender": "@alice:example.com",
            "body": "hello",
            "event_id": "$evt-1",
            "source": {
                "content": {"msgtype": "m.text", "body": "hello"},
                "event_id": "$evt-1",
                "sender": "@alice:example.com",
                "type": "m.room.message",
            },
            "msgtype": "m.text",
            "server_timestamp": 0,
        }
        await adapter._on_room_message(event_dict)

        assert inbound_collector.events == []


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(event_id="$unconfirmed"),
        SimpleNamespace(event_id=17, http_status=200),
        SimpleNamespace(event_id="not-an-event", http_status=200),
        SimpleNamespace(event_id="$", http_status=200),
        SimpleNamespace(event_id="$bad id", http_status=200),
        SimpleNamespace(event_id="$bad\n", http_status=200),
        SimpleNamespace(event_id="$" + "x" * 255, http_status=200),
        SimpleNamespace(event_id="$limited", http_status=429, retry_after_ms=250),
        SimpleNamespace(errcode="M_FORBIDDEN", http_status=502),
    ],
)
async def test_room_handoff_requires_consistent_http_evidence(response) -> None:
    config = _make_matrix_config()
    adapter = MatrixAdapter(config)
    client = MagicMock()
    client.room_send = AsyncMock(return_value=response)
    _wire_mock_session(adapter, client, config=config)
    result = RenderingResult(
        event_id="evt-evidence",
        target_adapter="matrix-1",
        target_channel="!room:server",
        payload=_send_payload({"msgtype": "m.text", "body": "hello"}),
    )
    with pytest.raises(AdapterSendError) as exc:
        await adapter.deliver(result)
    assert exc.value.transient
    if getattr(response, "http_status", None) == 429:
        assert exc.value.retry_after_seconds == 0.25
