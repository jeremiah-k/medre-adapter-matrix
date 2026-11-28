"""Docker qualification for the trusted peer-relay gate in an encrypted room.

One ordered scenario on a real Synapse homeserver with real Megolm crypto
proves the ingress gate carried by ``MatrixConfig.trusted_relays`` where
the PR scope note says it must also apply: inside a Megolm-encrypted room,
where every envelope reaches the gate only after genuine decryption.  A
listed relay account's replacement edit (``m.new_content`` nested under
``m.rel_type == "m.replace"``) is admitted with its wire identity intact
and its effective replacement body; an unlisted account's replacement is
dropped with the same remedy warning as in a plaintext room; a listed
account's malformed nested claim is dropped under the invalid counter;
ordinary encrypted traffic from an unlisted account is never gated.  The
adapter then restarts on the same store and the same database and both
replacements resolve identically — session recovery neither mints a
fresh device nor bypasses the gate.

Everything runs loopback.  The adapter drives its production durable
ingress shape (storage, worker, runner, durable admission); the relay and
the unlisted sender are real ``mindroom-nio`` clients with encryption
enabled, so the adapter must genuinely decrypt every claim.  Evidence is
observed through admitted canonical events, diagnostics counters, and
captured log records.

Evidence classification: ``docker_encrypted_room_peer_relay_qualification``.

Running locally::

    .venv/bin/python -m pytest tests/test_matrix_peer_relay_encrypted_docker.py \\
        -m docker -v

Requires Docker and ``mindroom-nio[e2e]`` (``HAS_E2EE``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import urllib.error
import urllib.request
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from medre.core.contracts.adapter import AdapterContext
from medre.core.engine.pipeline import PipelineConfig, PipelineRunner
from medre.core.events import CanonicalEvent
from medre.core.events.bus import EventBus
from medre.core.events.kinds import EventKind
from medre.core.ingress import DurableIngressWorker
from medre.core.planning import FallbackResolver, RelationResolver
from medre.core.rendering.renderer import RenderingPipeline, RenderingResult
from medre.core.rendering.text import TextRenderer
from medre.core.routing import Route, Router, RouteSource, RouteTarget
from medre.core.storage.sqlite.storage import SQLiteStorage
from medre.core.supervision.accounting import RuntimeAccounting
from medre_matrix_tests.helpers.async_utils import wait_until
from medre_matrix_tests.helpers.matrix import matrix_send_payload

from medre.adapters.fakes.matrix import FakeMatrixAdapter
from medre.adapters.matrix.adapter import MatrixAdapter
from medre.adapters.matrix.compat import HAS_E2EE, HAS_NIO
from medre.adapters.matrix.renderer import MatrixRenderer
from medre.config.adapters.matrix import MatrixConfig

pytestmark = pytest.mark.docker

logger = logging.getLogger("medre.matrix-trust-enc.docker")

_SYNAPSE_IMAGE = os.environ.get("MEDRE_SYNAPSE_IMAGE", "matrixdotorg/synapse:v1.164.2")
_SYNAPSE_SERVER_NAME = "medre-trust-enc.local"
_SYNAPSE_PORT = int(os.environ.get("MEDRE_TRUST_ENC_SYNAPSE_PORT", "38473"))
_READY_TIMEOUT = 90
_CONTAINER = "medre-trust-enc-synapse"

_BOT_LOCALPART = "medre-enc-bot"
_BOT_PASSWORD = "medre-enc-bot-password"
_RELAY_LOCALPART = "medre-enc-relay"
_RELAY_PASSWORD = "medre-enc-relay-password"
_OTHER_LOCALPART = "medre-enc-other"
_OTHER_PASSWORD = "medre-enc-other-password"

_ADAPTER_ID = "trust-enc-bot"
_FAKE_ID = "trust-enc-fake-out"

_WAIT_ADMITTED = 90.0


# ---------------------------------------------------------------------------
# Docker bootstrap (trimmed port of the peer-relay and device-trust harnesses)
# ---------------------------------------------------------------------------


def _docker(*args: str, timeout: int = 60) -> str:
    result = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return result.stdout


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        _docker("info", "--format", "{{.ServerVersion}}", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = None,
    method: str = "GET",
    timeout: int = 15,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(
            req, timeout=timeout
        ) as resp:  # nosec: localhost test container
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"HTTP {exc.code} for {method} {url}: {exc.read().decode()}"
        ) from exc


def _wait_ready(base_url: str) -> None:
    import time

    deadline = time.monotonic() + _READY_TIMEOUT
    while time.monotonic() < deadline:
        try:
            _http_json(f"{base_url}/_matrix/client/versions", timeout=3)
            return
        except (RuntimeError, OSError):
            time.sleep(1.0)
    raise RuntimeError(f"Synapse did not become ready within {_READY_TIMEOUT}s")


@dataclass
class SynapseTrustEncEnv:
    """Connection details for the qualification homeserver."""

    base_url: str
    container: str
    bot_user_id: str
    bot_access_token: str
    bot_device_id: str
    relay_user_id: str
    relay_access_token: str
    relay_device_id: str
    other_user_id: str
    other_access_token: str
    other_device_id: str
    room_id: str


def _login(base_url: str, localpart: str, password: str) -> dict[str, Any]:
    return _http_json(
        f"{base_url}/_matrix/client/v3/login",
        {"type": "m.login.password", "user": localpart, "password": password},
        method="POST",
    )


@pytest.fixture(scope="session")
def trust_enc_env(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Boot one Synapse container with a Megolm-encrypted shared room."""
    if not _docker_available():
        pytest.skip("Docker is not available")
    if not HAS_NIO:
        pytest.skip("mindroom-nio is required for the encrypted peer-relay scenario")
    if not HAS_E2EE:
        pytest.skip(
            "mindroom-nio[e2e] is required for the encrypted peer-relay scenario"
        )

    container = f"{_CONTAINER}-{uuid.uuid4().hex[:12]}"
    base_url = f"http://127.0.0.1:{_SYNAPSE_PORT}"
    # Each run owns its container and bind directory. Never remove another
    # campaign's data or container to make room for this fixture.
    data_dir = tmp_path_factory.mktemp("medre-trust-enc-synapse") / "synapse"
    data_dir.mkdir()

    _docker(
        "run",
        "--rm",
        "-e",
        f"SYNAPSE_SERVER_NAME={_SYNAPSE_SERVER_NAME}",
        "-e",
        "SYNAPSE_REPORT_STATS=no",
        "-v",
        f"{data_dir}:/data",
        _SYNAPSE_IMAGE,
        "generate",
        timeout=60,
    )
    _docker(
        "run",
        "--rm",
        "--user",
        "root",
        "--entrypoint",
        "",
        "-v",
        f"{data_dir}:/data",
        _SYNAPSE_IMAGE,
        "chmod",
        "-R",
        "a+rw",
        "/data",
        timeout=30,
    )

    # CI-friendly overrides: open registration and relaxed message/login
    # rate limits for the multi-account scenario.
    homeserver_yaml = data_dir / "homeserver.yaml"
    with open(homeserver_yaml, "a", encoding="utf-8") as fh:
        fh.write("\n# medre-trust-enc qualification overrides\n")
        fh.write("enable_registration: true\n")
        fh.write("enable_registration_without_verification: true\n")
        fh.write("rc_message:\n  per_second: 25\n  burst_count: 100\n")
        fh.write(
            "rc_login:\n"
            "  account:\n    per_second: 5\n    burst_count: 100\n"
            "  address:\n    per_second: 5\n    burst_count: 100\n"
        )

    try:
        _docker(
            "run",
            "-d",
            "--name",
            container,
            "-e",
            f"SYNAPSE_SERVER_NAME={_SYNAPSE_SERVER_NAME}",
            "-e",
            "SYNAPSE_REPORT_STATS=no",
            "-p",
            f"127.0.0.1:{_SYNAPSE_PORT}:8008",
            "-v",
            f"{data_dir}:/data",
            _SYNAPSE_IMAGE,
            timeout=60,
        )
        _wait_ready(base_url)

        for localpart, password in (
            (_BOT_LOCALPART, _BOT_PASSWORD),
            (_RELAY_LOCALPART, _RELAY_PASSWORD),
            (_OTHER_LOCALPART, _OTHER_PASSWORD),
        ):
            _docker(
                "exec",
                container,
                "register_new_matrix_user",
                "-u",
                localpart,
                "-p",
                password,
                "--no-admin",
                "-c",
                "/data/homeserver.yaml",
                "http://localhost:8008",
                timeout=30,
            )

        bot_login = _login(base_url, _BOT_LOCALPART, _BOT_PASSWORD)
        relay_login = _login(base_url, _RELAY_LOCALPART, _RELAY_PASSWORD)
        other_login = _login(base_url, _OTHER_LOCALPART, _OTHER_PASSWORD)

        room = _http_json(
            f"{base_url}/_matrix/client/v3/createRoom",
            {"name": "MEDRE Trust Encrypted Qualification", "preset": "public_chat"},
            token=bot_login["access_token"],
            method="POST",
        )
        room_id = room["room_id"]
        for member_token in (relay_login["access_token"], other_login["access_token"]):
            _http_json(
                f"{base_url}/_matrix/client/v3/join/{room_id}",
                {},
                token=member_token,
                method="POST",
            )
        _http_json(
            f"{base_url}/_matrix/client/v3/rooms/{room_id}/state/m.room.encryption",
            {"algorithm": "m.megolm.v1.aes-sha2"},
            token=bot_login["access_token"],
            method="PUT",
        )

        env = SynapseTrustEncEnv(
            base_url=base_url,
            container=container,
            bot_user_id=bot_login["user_id"],
            bot_access_token=bot_login["access_token"],
            bot_device_id=bot_login.get("device_id", ""),
            relay_user_id=relay_login["user_id"],
            relay_access_token=relay_login["access_token"],
            relay_device_id=relay_login.get("device_id", ""),
            other_user_id=other_login["user_id"],
            other_access_token=other_login["access_token"],
            other_device_id=other_login.get("device_id", ""),
            room_id=room_id,
        )
        logger.info(
            "Trust-enc Synapse ready: bot=%s relay=%s other=%s room=%s",
            env.bot_user_id,
            env.relay_user_id,
            env.other_user_id,
            env.room_id,
        )
        yield env
    finally:
        with suppress(subprocess.SubprocessError, OSError):
            _docker("rm", "-f", "-v", container, timeout=30)


# ---------------------------------------------------------------------------
# Scenario rig: real adapter with durable admission wired (production shape)
# ---------------------------------------------------------------------------


class _RecordingHandler(logging.Handler):
    """Capture log records for warning assertions."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [record.getMessage() for record in self.records]


def _close_nio_store(client: Any) -> None:
    """Close the nio store's SQLite connection the session stop misses.

    The pinned nio surface closes the client but leaves the store's
    SQLite connection to the garbage collector; a restart phase that
    reopens the same store must not race that connection.
    """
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
    handler: _RecordingHandler
    admitted: list[CanonicalEvent] = field(default_factory=list)

    async def stop(self) -> None:
        """Tear down in the mandatory order; close the nio store SQLite."""
        session = getattr(self.adapter, "_session", None)
        client = getattr(session, "_client", None) if session is not None else None
        for name, stop_coro in (
            ("trust-enc-adapter", self.adapter.stop()),
            ("trust-enc-worker", self.worker.stop(grace_seconds=5.0)),
            ("trust-enc-fake", self.fake.stop()),
            ("trust-enc-runner", self.runner.stop()),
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


def _make_pipeline(storage: SQLiteStorage, env: SynapseTrustEncEnv) -> PipelineConfig:
    rendering = RenderingPipeline()
    rendering.register(MatrixRenderer(), priority=50)
    rendering.register(TextRenderer(), priority=100)
    route = Route(
        id="trust-enc-qual-route",
        source=RouteSource(
            adapter=_ADAPTER_ID,
            event_kinds=("message.created", "message.edited"),
            channel=env.room_id,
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


async def _start_rig(
    env: SynapseTrustEncEnv,
    *,
    store_path: str,
    db_path: str,
) -> Rig:
    """Start the adapter with durable sync and durable admission wired.

    The durable admission wrapper keeps the admitted canonical events so
    the scenario can assert on wire identity, effective content layers,
    and decryption provenance while the production admission path runs.
    """
    storage = SQLiteStorage(db_path=db_path)
    await storage.initialize()
    fake = FakeMatrixAdapter(_FAKE_ID, channel="ch-0")
    runner = PipelineRunner(_make_pipeline(storage, env))
    worker = DurableIngressWorker(storage=storage, pipeline=runner)
    await runner.start()
    await worker.start()
    config = MatrixConfig(
        adapter_id=_ADAPTER_ID,
        homeserver=env.base_url,
        user_id=env.bot_user_id,
        access_token=env.bot_access_token,
        device_id=env.bot_device_id,
        room_allowlist={env.room_id},
        trusted_relays=(env.relay_user_id,),
        encryption_mode="e2ee_required",
        sync_timeout_ms=5000,
        auto_join_rooms=(env.room_id,),
        store_path=store_path,
    ).validate()
    adapter = MatrixAdapter(config)
    capture_logger = logging.getLogger(f"test.{_ADAPTER_ID}")
    handler = _RecordingHandler()
    capture_logger.addHandler(handler)
    capture_logger.setLevel(logging.DEBUG)

    async def _publish(event: CanonicalEvent) -> None:
        await runner.handle_ingress(event)

    async def _admit(
        event: CanonicalEvent, provenance: Any, attachment: Any = None
    ) -> Any:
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
        timeout=_WAIT_ADMITTED,
    ), "initial sync did not complete"
    return rig


# ---------------------------------------------------------------------------
# Peer clients and content builders
# ---------------------------------------------------------------------------


async def _init_peer_client(
    env: SynapseTrustEncEnv, store_path: str, localpart: str, password: str
) -> Any:
    """Create a sending/observing nio client with genuine Megolm crypto."""
    import nio

    login = _login(env.base_url, localpart, password)
    client = nio.AsyncClient(
        homeserver=env.base_url,
        user=login["user_id"],
        device_id=login["device_id"],
        store_path=store_path,
        config=nio.AsyncClientConfig(encryption_enabled=True),
    )
    try:
        client.restore_login(
            user_id=login["user_id"],
            device_id=login["device_id"],
            access_token=login["access_token"],
        )
        await client.sync(full_state=True)
        if client.should_upload_keys:
            await client.keys_upload()
        if client.should_query_keys:
            await client.keys_query()
        if client.should_claim_keys:
            with suppress(Exception):
                users = client.get_users_for_key_claiming()
                if users:
                    await client.keys_claim(users)
        await client.send_to_device_messages()
    except BaseException:
        await client.close()
        raise
    return client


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


async def _sdk_send(client: Any, room_id: str, content: dict[str, Any]) -> str:
    """Send one room message from a peer client; return its event ID.

    The peer clients are relays, not trust deciders: like the adapter's
    own permissive bot send policy, their Megolm encryption ignores
    unverified recipient devices.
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


def _envelope_content(body: str, claim_id: str) -> dict[str, Any]:
    """Content carrying a coherent MEDRE envelope."""
    return {
        "msgtype": "m.text",
        "body": body,
        "medre": {
            "envelope": {
                "schema_version": 1,
                "canonical_event_id": claim_id,
                "source_adapter": "peer-relay",
                "source_channel": "!elsewhere:example.org",
                "metadata_mode": "safe",
            }
        },
    }


def _edit_content(
    target_event_id: str, replacement: dict[str, Any], outer_body: str
) -> dict[str, Any]:
    """A replacement edit whose claim lives only in the nested layer."""
    return {
        "msgtype": "m.text",
        "body": outer_body,
        "m.relates_to": {"rel_type": "m.replace", "event_id": target_event_id},
        "m.new_content": replacement,
    }


def _make_result(room_id: str, body: str, seq: int) -> RenderingResult:
    operation_payload = matrix_send_payload(
        {"msgtype": "m.text", "body": body},
    )
    return RenderingResult(
        event_id=f"trust-enc-evt-{seq}",
        target_adapter=_ADAPTER_ID,
        target_channel=room_id,
        payload=operation_payload,
        metadata={"renderer": "matrix"},
    )


async def _peer_decrypts(
    client: Any, room_id: str, body: str, attempts: int = 6
) -> bool:
    """Sync the peer client and look for the decrypted body in the batch.

    The pinned nio fork exposes decrypted timeline events on the sync
    response (``rooms.join[room_id].timeline.events``), not on the room
    projection.  A Megolm event only surfaces as RoomMessageText once the
    peer's olm machine genuinely decrypted it.
    """
    for _ in range(attempts):
        response = await client.sync(timeout=8000)
        join = getattr(getattr(response, "rooms", None), "join", None) or {}
        info = join.get(room_id)
        timeline = getattr(info, "timeline", None) if info is not None else None
        for event in getattr(timeline, "events", None) or []:
            if (
                type(event).__name__ == "RoomMessageText"
                and getattr(event, "body", "") == body
            ):
                return True
    return False


async def _peer_sees_nested_edit(
    client: Any,
    room_id: str,
    target_event_id: str,
    replacement_body: str,
    attempts: int = 6,
) -> bool:
    """Sync the peer client and confirm the Megolm wire really carried the
    nested replacement for *target_event_id* with *replacement_body*."""
    for _ in range(attempts):
        response = await client.sync(timeout=8000)
        join = getattr(getattr(response, "rooms", None), "join", None) or {}
        info = join.get(room_id)
        timeline = getattr(info, "timeline", None) if info is not None else None
        for event in getattr(timeline, "events", None) or []:
            source = getattr(event, "source", None)
            content = source.get("content") if isinstance(source, dict) else None
            if not isinstance(content, dict):
                continue
            relates = content.get("m.relates_to")
            new_content = content.get("m.new_content")
            if (
                isinstance(relates, dict)
                and relates.get("rel_type") == "m.replace"
                and relates.get("event_id") == target_event_id
                and isinstance(new_content, dict)
                and new_content.get("body") == replacement_body
            ):
                return True
    return False


async def _await_admitted(rig: Rig, count: int) -> None:
    assert await wait_until(
        lambda: len(rig.admitted) >= count, timeout=_WAIT_ADMITTED, interval=0.5
    ), f"expected {count} admitted canonical events, saw {len(rig.admitted)}"


def _native_matrix(event: CanonicalEvent) -> dict[str, Any]:
    data = event.metadata.native.data
    matrix = data.get("matrix") if isinstance(data, dict) else None
    return matrix if isinstance(matrix, dict) else {}


def _assert_admitted_edit(
    event: CanonicalEvent,
    *,
    sender_user_id: str,
    edit_event_id: str,
    original_event_id: str,
    effective_body: str,
) -> None:
    """The admitted replacement carries wire identity and the effective body."""
    assert event.source_adapter == _ADAPTER_ID
    assert event.source_transport_id == sender_user_id
    assert event.source_native_ref is not None
    assert event.source_native_ref.native_message_id == edit_event_id
    assert event.event_kind == EventKind.MESSAGE_EDITED
    assert event.payload["body"] == effective_body
    assert len(event.relations) == 1
    assert event.relations[0].relation_type == "edit"
    target = event.relations[0].target_native_ref
    assert target is not None
    assert target.native_message_id == original_event_id
    # The claim arrived over Megolm: the adapter genuinely decrypted it.
    encryption = _native_matrix(event).get("encryption")
    assert isinstance(encryption, dict) and encryption.get("decrypted") is True


# ---------------------------------------------------------------------------
# The qualification scenario
# ---------------------------------------------------------------------------


async def test_peer_relay_encrypted_gate_qualification(
    trust_enc_env: SynapseTrustEncEnv, tmp_path: Path
) -> None:
    """Prove the trusted peer-relay gate inside a real Megolm room.

    Phase A: the adapter delivers an outbound message into the encrypted
    room and the relay's real SDK client decrypts it — the room is
    genuinely Megolm in both directions before any gate traffic.  Phase
    B: a listed relay's envelope message and then its nested replacement
    are admitted with wire identity preserved and the effective
    replacement body published.  Phase C: a malformed nested claim from
    the listed relay drops under the invalid counter, an unlisted
    account's nested replacement drops with the remedy warning, and
    ordinary encrypted traffic from the unlisted account is never gated —
    previously admitted content stays intact throughout.  Phase D: after
    a full adapter restart on the same store and database, a listed
    replacement and an unlisted replacement resolve identically.
    """
    env = trust_enc_env
    room_id = env.room_id
    seq = 0
    claim_markers: list[str] = []
    verdict: dict[str, Any] = {
        "transport": "matrix",
        "evidence_level": "docker_encrypted_room_peer_relay_qualification",
        "encrypted_room_id": room_id,
        "phases": {},
        "limitations": [
            "Docker loopback only — no federation, external network, or "
            "cross-signing ceremony proof.",
            "Trust is the configured trusted_relays list; no interactive "
            "verification UX.",
            "Peer decryption proves Megolm transport, not recipient-side "
            "user action or read receipts.",
        ],
    }

    # nio's sqlite store lease requires every store directory to exist
    # before any client opens it.
    bot_store = str(tmp_path / "bot-store")
    relay_store = str(tmp_path / "relay-store")
    other_store = str(tmp_path / "other-store")
    db_path = str(tmp_path / "trust-enc-storage.db")
    for store_dir in (bot_store, relay_store, other_store):
        Path(store_dir).mkdir(parents=True, exist_ok=True)

    rig: Rig | None = None
    relay_client: Any = None
    other_client: Any = None
    first_run_messages: list[str] = []
    try:
        rig = await _start_rig(env, store_path=bot_store, db_path=db_path)
        diag = rig.adapter.diagnostics()
        assert diag["trusted_relay_count"] == 1
        assert diag["inbound_filtered_untrusted_relay"] == 0
        assert diag["inbound_filtered_invalid_relay_envelope"] == 0

        relay_client = await _init_peer_client(
            env, relay_store, _RELAY_LOCALPART, _RELAY_PASSWORD
        )
        other_client = await _init_peer_client(
            env, other_store, _OTHER_LOCALPART, _OTHER_PASSWORD
        )
        await _await_bot_sees_peer_device(rig, env.relay_user_id)
        await _await_bot_sees_peer_device(rig, env.other_user_id)
        bot_device = getattr(rig.adapter._session._client, "device_id", None)
        assert bot_device == env.bot_device_id, "adapter must keep its own device"

        # Phase A — outbound Megolm deliver; the relay client decrypts it.
        seq += 1
        body_a = f"trust-enc outbound baseline {seq}"
        delivered = await rig.adapter.deliver(_make_result(room_id, body_a, seq))
        assert delivered.disposition == "transport_handoff"
        assert delivered.confirmation_level == "remote_service"
        assert delivered.native_message_id
        assert delivered.native_message_id.startswith("$")
        assert await _peer_decrypts(
            relay_client, room_id, body_a
        ), "relay client never decrypted the adapter's outbound Megolm send"
        verdict["phases"]["adapter_deliver_and_peer_decrypt"] = {
            "outcome": "delivered_and_decrypted",
            "event_id_redacted": delivered.native_message_id[:6] + "****",
        }

        # Phase B — the listed relay's original claim, then its nested
        # replacement, are admitted with wire identity preserved.
        seq += 1
        claim_m1 = f"enc-claim-{seq}"
        claim_markers.append(claim_m1)
        body_m1 = f"trust-enc relay original {seq}"
        m1_id = await _sdk_send(
            relay_client, room_id, _envelope_content(body_m1, claim_m1)
        )
        await _await_admitted(rig, 1)
        original_event = rig.admitted[0]
        assert original_event.source_adapter == _ADAPTER_ID
        assert original_event.source_transport_id == env.relay_user_id
        assert original_event.source_native_ref is not None
        assert original_event.source_native_ref.native_message_id == m1_id
        assert original_event.event_kind == EventKind.MESSAGE_CREATED
        assert original_event.payload["body"] == body_m1
        assert original_event.relations == ()
        encryption = _native_matrix(original_event).get("encryption")
        assert isinstance(encryption, dict) and encryption.get("decrypted") is True

        seq += 1
        claim_e1 = f"enc-claim-{seq}"
        claim_markers.append(claim_e1)
        body_e1 = f"trust-enc relay replacement {seq}"
        replacement_e1 = _envelope_content(body_e1, claim_e1)
        e1_id = await _sdk_send(
            relay_client,
            room_id,
            _edit_content(m1_id, replacement_e1, outer_body=f"* {body_e1}"),
        )
        await _await_admitted(rig, 2)
        _assert_admitted_edit(
            rig.admitted[1],
            sender_user_id=env.relay_user_id,
            edit_event_id=e1_id,
            original_event_id=m1_id,
            effective_body=body_e1,
        )
        # The stale outer fallback body and the original body must never
        # become the published body of the edit.
        assert rig.admitted[1].payload["body"] != f"* {body_e1}"
        assert rig.admitted[1].payload["body"] != body_m1
        # Independent wire truth: the real SDK client decrypts the same
        # nested replacement the gate resolved.
        assert await _peer_sees_nested_edit(
            relay_client, room_id, m1_id, body_e1
        ), "relay client never decrypted the nested replacement on the wire"
        verdict["phases"]["listed_replacement_admitted_effective"] = {
            "outcome": "admitted_effective_layer",
            "wire_identity": env.relay_user_id,
        }

        # Phase C — the gate in the encrypted room behaves exactly like in
        # a plaintext room.
        seq += 1
        body_bad = f"trust-enc malformed replacement {seq}"
        bad_replacement = {
            "msgtype": "m.text",
            "body": body_bad,
            "medre": {"envelope": "not a dict"},
        }
        e1b_id = await _sdk_send(
            relay_client,
            room_id,
            _edit_content(m1_id, bad_replacement, outer_body=f"* {body_bad}"),
        )
        seq += 1
        barrier1 = f"trust-enc ordinary barrier {seq}"
        await _sdk_send(other_client, room_id, {"msgtype": "m.text", "body": barrier1})
        await _await_admitted(rig, 3)
        diag = rig.adapter.diagnostics()
        assert diag["inbound_filtered_invalid_relay_envelope"] == 1
        assert diag["inbound_filtered_untrusted_relay"] == 0
        assert len(rig.admitted) == 3
        assert rig.admitted[2].payload["body"] == barrier1
        assert rig.admitted[2].source_transport_id == env.other_user_id
        version_warning = [
            message
            for message in rig.handler.messages()
            if "peer relay's version" in message
        ]
        assert version_warning, "expected the version-check warning for the bad claim"
        assert env.relay_user_id in version_warning[0]
        assert e1b_id in version_warning[0]
        assert body_bad not in version_warning[0]

        seq += 1
        claim_e2 = f"enc-claim-{seq}"
        claim_markers.append(claim_e2)
        body_e2 = f"trust-enc unlisted replacement {seq}"
        replacement_e2 = _envelope_content(body_e2, claim_e2)
        e2_id = await _sdk_send(
            other_client,
            room_id,
            _edit_content(m1_id, replacement_e2, outer_body=f"* {body_e2}"),
        )
        seq += 1
        barrier2 = f"trust-enc ordinary barrier {seq}"
        await _sdk_send(other_client, room_id, {"msgtype": "m.text", "body": barrier2})
        await _await_admitted(rig, 4)
        diag = rig.adapter.diagnostics()
        assert diag["inbound_filtered_untrusted_relay"] == 1
        assert diag["inbound_filtered_invalid_relay_envelope"] == 1
        assert len(rig.admitted) == 4
        assert rig.admitted[3].payload["body"] == barrier2
        remedy = [
            message
            for message in rig.handler.messages()
            if "trusted_relays" in message and "not authenticated" in message
        ]
        assert remedy, "expected the remedy warning for the untrusted drop"
        assert env.other_user_id in remedy[0]
        assert e2_id in remedy[0]
        assert body_e2 not in remedy[0]
        assert all(
            body_e2 not in event.payload.get("body", "") for event in rig.admitted
        )
        # Previously admitted content is unaffected by either drop.
        assert rig.admitted[0].payload["body"] == body_m1
        assert rig.admitted[1].payload["body"] == body_e1
        verdict["phases"]["unlisted_replacement_dropped_with_remedy"] = {
            "outcome": "dropped",
            "invalid_nested_claim": "dropped",
            "ordinary_unlisted_traffic": "relayed",
        }

        # Phase D — restart on the same store and the same database; the
        # gate must resolve both replacements identically.
        first_run_messages = list(rig.handler.messages())
        await rig.stop()
        rig = None
        rig = await _start_rig(env, store_path=bot_store, db_path=db_path)
        assert (
            getattr(rig.adapter._session._client, "device_id", None)
            == env.bot_device_id
        ), "restart must recover the same device, not mint a fresh one"
        await _await_bot_sees_peer_device(rig, env.relay_user_id)
        await _await_bot_sees_peer_device(rig, env.other_user_id)
        diag = rig.adapter.diagnostics()
        assert diag["trusted_relay_count"] == 1
        assert diag["inbound_filtered_untrusted_relay"] == 0
        assert diag["inbound_filtered_invalid_relay_envelope"] == 0

        seq += 1
        claim_e3 = f"enc-claim-{seq}"
        claim_markers.append(claim_e3)
        body_e3 = f"trust-enc relay replacement after restart {seq}"
        replacement_e3 = _envelope_content(body_e3, claim_e3)
        e3_id = await _sdk_send(
            relay_client,
            room_id,
            _edit_content(m1_id, replacement_e3, outer_body=f"* {body_e3}"),
        )
        # The restarted rig observes admissions from its own clean slate.
        await _await_admitted(rig, 1)
        _assert_admitted_edit(
            rig.admitted[0],
            sender_user_id=env.relay_user_id,
            edit_event_id=e3_id,
            original_event_id=m1_id,
            effective_body=body_e3,
        )

        seq += 1
        claim_e4 = f"enc-claim-{seq}"
        claim_markers.append(claim_e4)
        body_e4 = f"trust-enc unlisted replacement after restart {seq}"
        replacement_e4 = _envelope_content(body_e4, claim_e4)
        e4_id = await _sdk_send(
            other_client,
            room_id,
            _edit_content(m1_id, replacement_e4, outer_body=f"* {body_e4}"),
        )
        seq += 1
        barrier3 = f"trust-enc ordinary barrier {seq}"
        await _sdk_send(other_client, room_id, {"msgtype": "m.text", "body": barrier3})
        await _await_admitted(rig, 2)
        diag = rig.adapter.diagnostics()
        assert diag["inbound_filtered_untrusted_relay"] == 1
        assert diag["inbound_filtered_invalid_relay_envelope"] == 0
        assert len(rig.admitted) == 2
        assert rig.admitted[1].payload["body"] == barrier3
        remedy_after_restart = [
            message
            for message in rig.handler.messages()
            if "trusted_relays" in message and "not authenticated" in message
        ]
        assert any(e4_id in message for message in remedy_after_restart), (
            "expected the post-restart remedy warning for the unlisted " "replacement"
        )
        assert all(
            body_e4 not in event.payload.get("body", "") for event in rig.admitted
        )
        verdict["phases"]["gate_resolution_survives_restart"] = {
            "outcome": "identical_after_restart",
            "same_device": True,
        }
    finally:
        if rig is not None:
            await rig.stop()
        for client in (relay_client, other_client):
            if client is not None:
                with suppress(Exception):
                    await client.close()
                _close_nio_store(client)

    assert set(verdict["phases"]) == {
        "adapter_deliver_and_peer_decrypt",
        "listed_replacement_admitted_effective",
        "unlisted_replacement_dropped_with_remedy",
        "gate_resolution_survives_restart",
    }
    messages = first_run_messages + (rig.handler.messages() if rig is not None else [])
    for marker in claim_markers:
        assert marker not in messages, "gate logs must never carry claim contents"
    for edit_body in (body_e2, body_e4):
        assert edit_body not in messages

    artifact_dir = os.environ.get("MEDRE_DOCKER_ARTIFACT_RUN_DIR")
    target_dir = Path(artifact_dir) if artifact_dir else tmp_path
    target_dir.mkdir(parents=True, exist_ok=True)
    verdict_path = target_dir / "matrix-trust-enc-verdict.json"
    verdict_path.write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    logger.info("Trust-enc qualification verdict written to %s", verdict_path)
