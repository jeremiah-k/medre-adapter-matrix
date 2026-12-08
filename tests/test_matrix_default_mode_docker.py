"""Docker qualification for the default encryption mode (omitted field).

One scenario on a real Synapse homeserver with genuine Megolm crypto: the
adapter starts through the durable pipeline with a ``MatrixConfig`` that
omits ``encryption_mode`` entirely, so the package default binds. The
scenario proves the default is ``e2ee_required`` and the encrypted path is
live end to end: crypto activates with its store loaded, startup
diagnostics name the resolved mode, an outbound Megolm delivery hands off
to the homeserver, and an encrypted message from a real peer SDK client
decrypts and admits with decrypted-content provenance.

Everything runs loopback: the Synapse container comes from the shared D2
harness (one container per test on a dynamic host port, so concurrent
qualification files never collide), both accounts are local, and the peer
client's Megolm trust is established by the scenario itself. The scenario
drives the real adapter start path with durable admission wired, never
raw nio sends from the adapter side.

Evidence classification: ``docker_encrypted_room_qualification``. The
verdict records the resolved mode and each phase's outcome with event IDs
redacted.

Running locally::

    .venv/bin/python -m pytest tests/test_matrix_default_mode_docker.py \\
        -m docker -v

Requires Docker and ``mindroom-nio[e2e]`` (``HAS_E2EE``).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from medre.core.contracts.adapter import AdapterContext
from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
from medre.core.events.bus import EventBus
from medre.core.ingress import DurableIngressWorker
from medre.core.planning import FallbackResolver, RelationResolver
from medre.core.rendering.renderer import RenderingPipeline, RenderingResult
from medre.core.rendering.text import TextRenderer
from medre.core.routing import Route, Router, RouteSource, RouteTarget
from medre.core.storage.sqlite.storage import SQLiteStorage
from medre.core.supervision.accounting import RuntimeAccounting
from medre_matrix_tests.helpers.async_utils import wait_until
from medre_matrix_tests.helpers.d2_synapse import (
    PEER_LOCALPART,
    PEER_PASSWORD,
    SynapseEnv,
)
from medre_matrix_tests.helpers.d2_synapse import d2_env as d2_env
from medre_matrix_tests.helpers.d2_synapse import init_peer_client
from medre_matrix_tests.helpers.matrix import matrix_send_payload

from medre.adapters.fakes.matrix import FakeMatrixAdapter
from medre.adapters.matrix.adapter import MatrixAdapter
from medre.adapters.matrix.renderer import MatrixRenderer
from medre.config.adapters.matrix import MatrixConfig

pytestmark = pytest.mark.docker

logger = logging.getLogger("medre.matrix.default-mode-docker")

_ADAPTER_ID = "default-mode-bot"
_FAKE_ID = "default-mode-fake-out"
_WAIT = 90.0


class _RecordingHandler(logging.Handler):
    """Capture log records for diagnostics during the scenario."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [record.getMessage() for record in self.records]


# ---------------------------------------------------------------------------
# Scenario rig: real adapter + durable pipeline wiring
# ---------------------------------------------------------------------------


@dataclass
class Rig:
    """One started MatrixAdapter plus its durable pipeline scaffolding."""

    adapter: MatrixAdapter
    runner: PipelineRunner
    worker: DurableIngressWorker
    fake: FakeMatrixAdapter
    storage: SQLiteStorage
    db_path: str
    capture_logger: logging.Logger
    handler: logging.Handler
    admitted: list[Any] = field(default_factory=list)

    async def stop(self) -> None:
        """Tear down in the mandatory order; close the nio store SQLite."""
        session = getattr(self.adapter, "_session", None)
        client = getattr(session, "_client", None) if session is not None else None
        for name, stop_coro in (
            ("default-mode-adapter", self.adapter.stop()),
            ("default-mode-worker", self.worker.stop(grace_seconds=5.0)),
            ("default-mode-fake", self.fake.stop()),
            ("default-mode-runner", self.runner.stop()),
        ):
            try:
                await stop_coro
            except Exception:
                logger.debug("%s cleanup error", name, exc_info=True)
        if client is not None:
            _close_nio_store(client)
        with suppress(Exception):
            await self.storage.close()
        self.capture_logger.removeHandler(self.handler)


def _close_nio_store(client: Any) -> None:
    """Close the nio store's SQLite connection the session stop misses."""
    store = getattr(client, "store", None)
    database = getattr(store, "database", None)
    if database is None:
        return
    try:
        from playhouse.sqliteq import SqliteQueueDatabase

        if isinstance(database, SqliteQueueDatabase) and not database.is_stopped():
            database.stop()
    except ImportError:
        pass
    with suppress(Exception):
        if not database.is_closed():
            database.close()


def _make_pipeline(storage: SQLiteStorage, env: SynapseEnv) -> PipelineConfig:
    rendering = RenderingPipeline()
    rendering.register(MatrixRenderer(), priority=50)
    rendering.register(TextRenderer(), priority=100)
    route = Route(
        id="default-mode-qual-route",
        source=RouteSource(
            adapter=_ADAPTER_ID,
            event_kinds=("message.created", "message.edited"),
            channel=env.encrypted_room_id,
        ),
        targets=[RouteTarget(adapter=_FAKE_ID)],
    )
    return PipelineConfig(
        storage=storage,  # type: ignore[arg-type]
        router=Router(routes=[route]),
        fallback_resolver=FallbackResolver(),
        relation_resolver=RelationResolver(storage=storage),
        adapters={},
        rendering_pipeline=rendering,
        runtime_accounting=RuntimeAccounting(),
        event_bus=EventBus(),
    )


async def _start_rig(env: SynapseEnv, *, store_path: str, db_path: str) -> Rig:
    """Start the adapter with durable wiring and an omitted encryption_mode."""
    storage = SQLiteStorage(db_path=db_path)
    await storage.initialize()
    fake = FakeMatrixAdapter(_FAKE_ID, channel="ch-0")
    runner = PipelineRunner(_make_pipeline(storage, env))
    worker = DurableIngressWorker(storage=storage, pipeline=runner)
    await runner.start()
    await worker.start()
    # Deliberately omit encryption_mode: the package default must bind.
    config = MatrixConfig(
        adapter_id=_ADAPTER_ID,
        homeserver=env.base_url,
        user_id=env.bot_user_id,
        access_token=env.bot_access_token,
        device_id=env.bot_device_id,
        room_allowlist={env.encrypted_room_id},
        sync_timeout_ms=5000,
        auto_join_rooms=(env.encrypted_room_id,),
        store_path=store_path,
    ).validate()
    assert config.encryption_mode == "e2ee_required"
    adapter = MatrixAdapter(config)
    capture_logger = logging.getLogger(f"test.{_ADAPTER_ID}")
    handler = _RecordingHandler()
    capture_logger.addHandler(handler)
    capture_logger.setLevel(logging.DEBUG)

    async def _publish(event: Any) -> None:
        await runner.handle_ingress(event)

    async def _admit(event: Any, provenance: Any, attachment: Any = None) -> Any:
        rig.admitted.append(event)
        return await runner.admit_ingress(event, provenance, attachment=attachment)

    async def _load_checkpoint(stream: str) -> Any:
        return await storage.get_adapter_checkpoint(_ADAPTER_ID, stream)

    async def _commit_checkpoint(stream: str, cursor: str, metadata_json: str) -> None:
        await storage.put_adapter_checkpoint(
            _ADAPTER_ID, stream, cursor, metadata_json=metadata_json
        )

    rig = Rig(
        adapter=adapter,
        runner=runner,
        worker=worker,
        fake=fake,
        storage=storage,
        db_path=db_path,
        capture_logger=capture_logger,
        handler=handler,
    )
    ctx = AdapterContext(
        adapter_id=_ADAPTER_ID,
        publish_inbound=_publish,
        admit_inbound=_admit,
        load_checkpoint=_load_checkpoint,
        commit_checkpoint=_commit_checkpoint,
        logger=capture_logger,
        clock=lambda: datetime.now(UTC),
        shutdown_event=asyncio.Event(),
    )
    await adapter.start(ctx)
    assert await wait_until(
        lambda: adapter._session is not None and adapter._session.is_live,
        timeout=_WAIT,
    ), "initial sync did not complete"
    return rig


def _make_result(room_id: str, body: str) -> RenderingResult:
    operation_payload = matrix_send_payload({"msgtype": "m.text", "body": body})
    return RenderingResult(
        event_id="default-mode-evt-1",
        target_adapter=_ADAPTER_ID,
        target_channel=room_id,
        payload=operation_payload,
        metadata={"renderer": "matrix"},
    )


async def _peer_send(client: Any, room_id: str, content: dict[str, Any]) -> str:
    """Send one room message from the peer client; return its event ID.

    The peer client is a relay, not a trust decider: like the adapter's own
    permissive send policy, its Megolm encryption ignores unverified
    recipient devices.
    """
    response = await client.room_send(
        room_id,
        message_type="m.room.message",
        content=content,
        ignore_unverified_devices=True,
    )
    event_id = getattr(response, "event_id", None)
    if not event_id:
        raise AssertionError(f"peer room_send failed: {response}")
    return str(event_id)


async def _await_bot_sees_peer_device(rig: Rig, peer_user_id: str) -> None:
    """Poll until the adapter's device store holds the peer's device keys."""

    def _peer_known() -> bool:
        session = rig.adapter._session
        client = getattr(session, "_client", None)
        device_store = getattr(client, "device_store", None)
        if device_store is None:
            return False
        try:
            return bool(list(device_store.active_user_devices(peer_user_id)))
        except Exception:
            return False

    assert await wait_until(
        _peer_known, timeout=60.0, interval=0.5
    ), f"bot device store never learned device keys for {peer_user_id}"


def _native_matrix(event: Any) -> dict[str, Any]:
    data = event.metadata.native.data
    matrix = data.get("matrix") if isinstance(data, dict) else None
    return matrix if isinstance(matrix, dict) else {}


# ---------------------------------------------------------------------------
# The qualification scenario
# ---------------------------------------------------------------------------


async def test_default_encryption_mode_docker_qualification(
    d2_env: SynapseEnv, tmp_path: Path
) -> None:
    """Omitted encryption_mode starts encrypted and decrypts real Megolm."""
    env = d2_env
    bot_store = str(tmp_path / "bot-store")
    peer_store = str(tmp_path / "peer-store")
    db_path = str(tmp_path / "default-mode-storage.db")
    for store_dir in (bot_store, peer_store):
        Path(store_dir).mkdir(parents=True, exist_ok=True)

    rig: Rig | None = None
    peer_client: Any = None
    verdict: dict[str, Any] = {
        "transport": "matrix",
        "evidence_level": "docker_encrypted_room_qualification",
        "encrypted_room_id": env.encrypted_room_id,
        "phases": {},
        "limitations": [
            "Docker loopback only — no federation, external network, or "
            "cross-signing ceremony proof.",
            "Peer decryption proves Megolm transport, not recipient-side "
            "user action or read receipts.",
        ],
    }
    try:
        rig = await _start_rig(env, store_path=bot_store, db_path=db_path)
        session = rig.adapter._session
        assert session is not None
        assert session.crypto_enabled is True
        assert session.crypto_store_loaded is True
        diag = rig.adapter.diagnostics()
        assert diag["encryption_mode"] == "e2ee_required"
        verdict["phases"]["startup"] = {
            "outcome": "crypto_active",
            "encryption_mode": diag["encryption_mode"],
        }

        peer_client = await init_peer_client(
            env, PEER_LOCALPART, PEER_PASSWORD, peer_store
        )
        await _await_bot_sees_peer_device(rig, env.peer_user_id)
        bot_device = getattr(rig.adapter._session._client, "device_id", None)
        assert bot_device == env.bot_device_id, "adapter must keep its own device"

        # Outbound Megolm deliver hands off under the default mode.
        body_a = "default-mode outbound baseline"
        delivered = await rig.adapter.deliver(
            _make_result(env.encrypted_room_id, body_a)
        )
        assert delivered.disposition == "transport_handoff"
        assert delivered.confirmation_level == "remote_service"
        assert delivered.native_message_id
        assert delivered.native_message_id.startswith("$")
        verdict["phases"]["adapter_deliver"] = {
            "outcome": "delivered",
            "event_id_redacted": delivered.native_message_id[:6] + "****",
        }

        # Inbound encrypted message decrypts and admits with provenance.
        body_b = "default-mode inbound encrypted body"
        await _peer_send(
            peer_client,
            env.encrypted_room_id,
            {"msgtype": "m.text", "body": body_b},
        )
        assert await wait_until(
            lambda: any(event.payload.get("body") == body_b for event in rig.admitted),
            timeout=_WAIT,
            interval=0.5,
        ), f"never admitted the encrypted inbound body; saw {len(rig.admitted)}"
        event = next(e for e in rig.admitted if e.payload.get("body") == body_b)
        encryption = _native_matrix(event).get("encryption")
        assert isinstance(encryption, dict) and encryption.get("decrypted") is True
        assert event.source_adapter == _ADAPTER_ID
        assert event.source_transport_id == env.peer_user_id
        verdict["phases"]["encrypted_ingress"] = {
            "outcome": "decrypted_and_admitted",
            "decrypted": True,
        }
        logger.info("default-mode verdict: %s", verdict)
    finally:
        if peer_client is not None:
            with suppress(Exception):
                await peer_client.close()
        if rig is not None:
            await rig.stop()
