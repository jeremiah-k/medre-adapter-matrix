"""Matrix presentation adapter for the MEDRE framework.

:class:`MatrixAdapter` connects to a Matrix homeserver via the
``mindroom-nio`` async client library and bridges inbound Matrix
messages into the MEDRE canonical event stream and outbound rendered
payloads back to Matrix rooms.

All client lifecycle (creation, login, sync, teardown) is delegated to
:class:`~medre.adapters.matrix.session.MatrixSession`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any, Callable

from medre.core.contracts.adapter import (
    MAX_ADAPTER_RETRY_AFTER_SECONDS,
    AdapterCapabilities,
    AdapterContext,
    AdapterContract,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
    AdapterSendError,
)
from medre.core.contracts.delivery import AdapterHandoffResult
from medre.core.contracts.typing import TypingSnapshot, TypingUpdate
from medre.core.events.attachments import ATTACHMENT_PAYLOAD_KEY
from medre.core.events.kinds import EventKind
from medre.core.ingress import (
    AttachmentTransferPermitTimeoutError,
    DurableIngressDeferredError,
    InboundAttachmentContent,
    IngressProvenance,
)
from medre.core.ingress.content import AttachmentContentUnavailableError
from medre.core.policies.startup_backlog_suppress import (
    should_suppress_startup_backlog,
)
from medre.core.rendering.renderer import RenderingResult
from msgspec import structs as _msgspec_structs

from medre.adapters.matrix.codec import MatrixCodec
from medre.adapters.matrix.compat import HAS_NIO
from medre.adapters.matrix.device_trust import (
    evaluate_peer_device_trust,
    format_peer_device_trust_refusal,
)
from medre.adapters.matrix.errors import (
    MATRIX_ATTACHMENT_FETCH_DEFERRAL_COUNT_KEY,
    MATRIX_ATTACHMENT_FETCH_MAX_DEFERRALS,
    MATRIX_PERMANENT_ERRCODES,
    MatrixAttachmentFetchDeferredError,
    MatrixConnectionError,
    MatrixMediaTransientError,
    MatrixMediaUnavailableError,
    MatrixSendError,
)
from medre.adapters.matrix.errors import error_http_status as _error_http_status
from medre.adapters.matrix.errors import (
    is_nio_rate_limited_response as _is_nio_rate_limited_response,
)
from medre.adapters.matrix.errors import response_errcode as _response_errcode
from medre.adapters.matrix.errors import (
    retry_after_seconds_from_ms as _retry_after_seconds_from_ms,
)
from medre.adapters.matrix.event_shape import (
    MATRIX_NATIVE_SCHEMA_VERSION,
    attachment_candidate_from_matrix_media,
    matrix_relay_metadata,
)
from medre.adapters.matrix.outbound import (
    MatrixOutboundEnvelopeError,
    MatrixOutboundOperation,
)
from medre.adapters.matrix.peer_relay import (
    PeerRelayWarningLimiter,
    carries_medre_content,
)
from medre.adapters.matrix.relations import (
    MatrixRelationHandler,
    extract_matrix_relation,
    matrix_content_layers,
)
from medre.adapters.matrix.session import _MXC_URI_PATTERN, MatrixSession
from medre.adapters.matrix.startup_info import build_startup_info
from medre.config.adapters.matrix import MatrixConfig

_logger = logging.getLogger(__name__)

# Capabilities for the Matrix presentation adapter.
_MATRIX_CAPABILITIES = AdapterCapabilities(
    text=True,
    title=False,
    replies="native",
    threads="native",
    reactions="fallback",
    edits="native",
    deletes="native",
    attachments=True,
    metadata_fields=False,
    store_and_forward=False,
    direct_messages=True,
    channels=True,
    topic_rooms=True,
    typing=True,
)

# Delivery retry constants
_MAX_DELIVERY_RETRIES: int = 3
_DELIVERY_BACKOFF_BASE: float = 0.5  # 500ms
_DELIVERY_BACKOFF_JITTER: float = 0.25


class _NioUncertainOutcomeError(Exception):
    """Internal sentinel for nio error responses that prove nothing.

    Raised inside the retry loop when ``room_send``/``room_redact`` returns
    an error response whose transport evidence cannot establish whether the
    event was recorded (5xx, unparseable gateway bodies, no usable HTTP
    status). The loop converts it to
    :class:`AdapterSendError(transient=True)` so durable delivery retries
    with the same deterministic transaction ID instead of terminating.
    Not exposed outside this module.
    """


class _NioRateLimitError(Exception):
    """Internal sentinel for nio rate-limit responses.

    Raised inside the retry loop when ``room_send`` returns a response
    with ``M_LIMIT_EXCEEDED`` or HTTP 429.  Caught by an explicit
    handler that converts it to :class:`AdapterSendError(transient=True)`
    without sleeping, embedding ``retry_after_ms`` in the error message
    for diagnostic observability.  Not exposed outside this module.

    Attributes
    ----------
    retry_after_ms:
        The ``retry_after_ms`` value from the nio error response, or
        ``None`` if the homeserver did not include one.
    """

    retry_after_ms: int | None

    def __init__(self, message: str, *, retry_after_ms: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


def _is_transient_error(exc: BaseException) -> bool:
    """Classify an exception as transient (retry-able) or permanent.

    Network-level errors from nio / aiohttp are considered transient.
    ``asyncio.TimeoutError``, ``TimeoutError``, ``OSError``,
    ``ConnectionError``, and ``aiohttp.ClientError`` subclasses are
    all transient.

    ``_NioRateLimitError`` is handled by an explicit ``except`` clause
    in the retry loop and never reaches this function; the check is
    retained as a safety net.

    ``MatrixSendError`` and other application-level errors are **not**
    transient and fall through to the permanent path.
    """
    # Internal rate-limit sentinel
    if isinstance(exc, _NioRateLimitError):
        return True

    # asyncio.TimeoutError / TimeoutError
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True

    # OSError and its subclasses (ConnectionError, etc.)
    if isinstance(exc, OSError):
        return True

    # Common nio/aiohttp transient error patterns
    exc_name = type(exc).__name__
    exc_module = type(exc).__module__ or ""

    # nio network errors
    if exc_name in (
        "TransportProtocolError",
        "LocalProtocolError",
        "ClientConnectorError",
        "ServerDisconnectedError",
        "ClientOSError",
        "ServerTimeoutError",
    ):
        return True

    # All aiohttp errors on this code path are transport-related; broad matching is intentional.
    if "aiohttp" in exc_module and "Error" in exc_name:
        return True

    return False


def _is_nio_permanent_response(response: Any) -> bool:
    """Return True if a nio response carries a definitive refusal.

    Matrix application errcodes in :data:`MATRIX_PERMANENT_ERRCODES`
    (including ``M_FORBIDDEN``, ``M_NOT_FOUND``, ``M_DUPLICATE_ANNOTATION``)
    without HTTP evidence can identify a concrete rejection. When HTTP
    evidence exists it takes precedence: a non-rate-limited 4xx refuses the
    current request, while a gateway failure cannot prove rejection even if
    its body names a permanent errcode. A refusal does not settle an earlier
    uncertain attempt.
    """
    http_status = _error_http_status(response)
    if http_status is not None:
        # A contradictory body cannot turn a gateway failure into proof of refusal.
        return 400 <= http_status < 500 and http_status != 429
    return _response_errcode(response) in MATRIX_PERMANENT_ERRCODES


def _matrix_txn_id(result: RenderingResult, room_id: str) -> str:
    """Compute a deterministic Matrix transaction ID for idempotent sends.

    Deterministic inputs: ``result.event_id``, ``result.target_adapter``,
    ``result.target_channel``, ``room_id``.  Produces a ``medre_``-prefixed
    38-character identifier (6-character prefix + 32 hex chars / first 32 of sha256).

    The transaction ID does **not** include the message body, ensuring that
    content changes do not affect the idempotency key.

    .. note::
       nio's ``AsyncClient.room_send()`` accepts the transaction ID as
       ``tx_id``, not ``txn_id``.  The local variable is still named
       ``txn_id`` for readability but is passed as ``tx_id=txn_id``.
    """
    parts = [
        result.event_id,
        result.target_adapter,
        result.target_channel or "",
        room_id,
    ]
    digest = hashlib.sha256(
        "".join(f"{len(p)}:{p}|" for p in parts).encode("utf-8")
    ).hexdigest()
    return f"medre_{digest[:32]}"


def _matrix_redact_txn_id(
    result: RenderingResult, room_id: str, redacts_event_id: str
) -> str:
    """Deterministic Matrix transaction ID for redaction operations.

    Same input scheme as :func:`_matrix_txn_id`, plus the operation kind
    and ``redacts_event_id``.  Folding both in guarantees a redaction can
    never share a transaction id with a send, nor with a redaction of a
    different target, so homeserver deduplication can never collapse a
    redaction into a different operation.
    """
    parts = [
        result.event_id,
        result.target_adapter,
        result.target_channel or "",
        room_id,
        "redact_event",
        redacts_event_id,
    ]
    digest = hashlib.sha256(
        "".join(f"{len(p)}:{p}|" for p in parts).encode("utf-8")
    ).hexdigest()
    return f"medre_{digest[:32]}"


class MatrixAdapter(AdapterContract):
    """Presentation adapter for Matrix chat rooms.

    Connects to a Matrix homeserver using ``mindroom-nio``, receives
    room messages, and publishes them as canonical events.  Outbound
    rendered payloads are sent via ``room_send``.

    Client lifecycle is delegated to :class:`MatrixSession`.

    Parameters
    ----------
    config:
        Validated :class:`~medre.config.adapters.matrix.MatrixConfig`.
    """

    __slots__ = (
        "_config",
        "_capabilities",
        "_session",
        "_sync_failure_stored",
        "_last_health",
        "_health_reasons",
        "_health_epoch",
        "_startup_health_changed",
        "_reported_health",
        "_clock",
        "_codec",
        "_relation_handler",
        "_trusted_relays",
        "_relay_claim_warnings",
        "_started",
        "_starting",
        "_adapter_start_epoch",
        "ctx",
        # Delivery retry / rate-limit stats
        "_transient_delivery_failures",
        "_permanent_delivery_failures",
        "_outbound_cooldown_until",
        "_outbound_rate_limit_events",
        "_outbound_cooldown_deferrals",
        # Opt-in peer-device authorization refusals
        "_peer_device_trust_strict_refusals",
        # Inbound diagnostics counters
        "_inbound_published",
        "_inbound_duplicate_admissions",
        "_inbound_suppressed_self",
        "_inbound_suppressed_envelope",
        "_inbound_filtered_allowlist",
        "_inbound_filtered_encryption_policy",
        "_inbound_suppressed_startup",
        "_inbound_suppressed_stale",
        # Peer-relay trust gate counters
        "_inbound_filtered_untrusted_relay",
        "_inbound_filtered_invalid_relay_envelope",
        # Attachment transfer diagnostics
        "_inbound_attachment_retained",
        "_inbound_attachment_unavailable",
        "_inbound_attachment_deferred",
        "_outbound_attachment_transfers",
    )

    adapter_id: str
    platform: str = "matrix"
    role: AdapterRole = AdapterRole.PRESENTATION

    # Matrix transport timestamps (origin_server_ts) are millisecond
    # granularity; the stale guard floors accordingly.
    _event_timestamp_granularity_us = 1_000

    def __init__(self, config: MatrixConfig) -> None:
        super().__init__()
        self._config = config.validate()
        self.adapter_id = config.adapter_id
        self._capabilities = _MATRIX_CAPABILITIES
        self._session: MatrixSession | None = None
        self._sync_failure_stored: Exception | None = None
        self._last_health: str | None = None
        self._health_reasons: tuple[str, ...] = ()
        self._health_epoch = 0
        self._startup_health_changed = asyncio.Event()
        self._reported_health: tuple[str, tuple[str, ...]] | None = None
        self._clock: Callable[[], float] = time.monotonic
        self._codec = MatrixCodec(config.adapter_id, config)
        self._relation_handler = MatrixRelationHandler()
        # Peer-relay trust gate: exact validated user IDs, and the bounded
        # warning throttle keyed by (sender, reason).
        self._trusted_relays = frozenset(config.trusted_relays)
        self._relay_claim_warnings = PeerRelayWarningLimiter()
        self._started: bool = False
        self._starting: bool = False
        self._adapter_start_epoch: float | None = None
        self.ctx: AdapterContext | None = None
        # Delivery retry / server-directed cooldown stats
        self._transient_delivery_failures: int = 0
        self._permanent_delivery_failures: int = 0
        self._outbound_cooldown_until: float = 0.0
        self._outbound_rate_limit_events: int = 0
        self._outbound_cooldown_deferrals: int = 0
        # Opt-in peer-device authorization refusals
        self._peer_device_trust_strict_refusals: int = 0
        # Inbound diagnostics counters
        self._inbound_published: int = 0
        self._inbound_duplicate_admissions: int = 0
        self._inbound_suppressed_self: int = 0
        self._inbound_suppressed_envelope: int = 0
        self._inbound_filtered_allowlist: int = 0
        self._inbound_filtered_encryption_policy: int = 0
        self._inbound_suppressed_startup: int = 0
        self._inbound_suppressed_stale: int = 0
        # Peer-relay trust gate counters
        self._inbound_filtered_untrusted_relay: int = 0
        self._inbound_filtered_invalid_relay_envelope: int = 0
        # Attachment transfer diagnostics
        self._inbound_attachment_retained: int = 0
        self._inbound_attachment_unavailable: int = 0
        self._inbound_attachment_deferred: int = 0
        self._outbound_attachment_transfers: int = 0

    @property
    def _sync_failure(self) -> Exception | None:
        """Last sync error — reads from live session when available."""
        if self._session is not None and self._session.last_sync_error is not None:
            return self._session.last_sync_error
        return self._sync_failure_stored

    @_sync_failure.setter
    def _sync_failure(self, value: Exception | None) -> None:
        self._sync_failure_stored = value

    # -- Lifecycle ----------------------------------------------------------

    async def start(self, ctx: AdapterContext) -> None:
        """Connect to the Matrix homeserver and begin syncing.

        Delegates client lifecycle to :class:`MatrixSession`. Normal first-sync
        latency remains inside startup for ``initial_sync_timeout_seconds``;
        native failures and cancellation retain their ordinary health/cleanup
        semantics.

        Parameters
        ----------
        ctx:
            Runtime context supplied by the framework.

        Raises
        ------
        MatrixConnectionError
            If ``mindroom-nio`` is not installed, the client fails
            to connect, or E2EE preconditions are unmet.
        """
        self._health_epoch += 1
        self._startup_health_changed.set()
        self._reported_health = None
        self._startup_health_changed = asyncio.Event()
        health_epoch = self._health_epoch
        self._sync_failure = None  # Reset from any previous failure

        # Clear cached health at lifecycle boundary so diagnostics
        # never reports a stale health string from a previous session.
        self._last_health = None
        self._health_reasons = ()

        # Reset delivery / rate-limit stats on start
        self._transient_delivery_failures = 0
        self._permanent_delivery_failures = 0
        self._outbound_cooldown_until = 0.0
        self._outbound_rate_limit_events = 0
        self._outbound_cooldown_deferrals = 0
        # Peer-device verification policy stats — reset on start
        self._peer_device_trust_strict_refusals = 0
        # Inbound diagnostics — reset on start
        self._inbound_published = 0
        self._inbound_duplicate_admissions = 0
        self._inbound_suppressed_self = 0
        self._inbound_suppressed_envelope = 0
        self._inbound_filtered_allowlist = 0
        self._inbound_filtered_encryption_policy = 0
        self._inbound_suppressed_startup = 0
        self._inbound_suppressed_stale = 0
        # Peer-relay trust gate counters — reset on start
        self._inbound_filtered_untrusted_relay = 0
        self._inbound_filtered_invalid_relay_envelope = 0
        self._relay_claim_warnings = PeerRelayWarningLimiter()
        # Attachment transfer diagnostics — reset on start
        self._inbound_attachment_retained = 0
        self._inbound_attachment_unavailable = 0
        self._inbound_attachment_deferred = 0
        self._outbound_attachment_transfers = 0
        self.ctx = ctx

        if not HAS_NIO:
            self.ctx = None
            self._start_time = None
            raise MatrixConnectionError(
                "mindroom-nio not installed; pip install 'medre-adapter-matrix'"
            )

        # E2EE mode guards are now handled inside MatrixSession.start().
        # The adapter simply creates the session and delegates.

        # Stop previous session if still active (idempotent double-start guard).
        # Without this, calling start() twice orphans the old MatrixSession,
        # leaking its nio AsyncClient and the internal aiohttp.ClientSession.
        if self._session is not None and not self._session.closed:
            await self._session.stop()

        session_logger = ctx.logger.getChild("session")
        session = MatrixSession(
            config=self._config,
            message_callback=self._on_room_message,
            typing_callback=(
                self._on_room_typing if ctx.publish_typing is not None else None
            ),
            admission_callback=(
                self._on_room_message if ctx.admit_inbound is not None else None
            ),
            checkpoint_loader=ctx.load_checkpoint,
            checkpoint_committer=ctx.commit_checkpoint,
            logger=session_logger,
            auto_join_rooms=self._config.auto_join_rooms,
            on_health_change=lambda: self._report_native_health(health_epoch),
        )
        if health_epoch != self._health_epoch:
            raise asyncio.CancelledError("Matrix startup was stopped or superseded")
        self._session = session
        self._started = False
        self._starting = True
        # Startup history baseline: captured immediately before the first
        # sync so events that predate this process are distinguishable
        # from live traffic on every delivery path.
        self._adapter_start_epoch = time.time()
        try:
            await session.start()
            self._check_startup_lifetime(session, health_epoch)
            if self._config.auto_join_rooms:
                ctx.logger.debug("Matrix session connected; joining configured rooms")
                join_results = await session.ensure_joined_rooms(
                    self._config.auto_join_rooms
                )
                joined_count = sum(1 for value in join_results.values() if value)
                ctx.logger.info(
                    "Auto-join: %d configured, %d joined, %d failed",
                    len(self._config.auto_join_rooms),
                    joined_count,
                    len(join_results) - joined_count,
                )
            self._check_startup_lifetime(session, health_epoch)
            await self._wait_initial_sync(health_epoch)
            self._check_startup_lifetime(session, health_epoch)
            self._started = True
            self._mark_started(ctx)
            self._report_native_health(health_epoch)
            ctx.logger.info("MatrixAdapter %s started", self.adapter_id)
        except BaseException as exc:
            # A stop or replacement owns retirement after changing the epoch.
            # A stale start must neither close nor clear another lifetime.
            if health_epoch == self._health_epoch and self._session is session:
                self._starting = False
                if isinstance(exc, Exception):
                    self._sync_failure_stored = exc
                try:
                    await asyncio.shield(session.stop())
                except Exception:
                    pass
                finally:
                    if health_epoch == self._health_epoch and self._session is session:
                        self._session = None
                        self._started = False
                        self._start_time = None
                        self._adapter_start_epoch = None
                        self.ctx = None
            raise
        finally:
            if health_epoch == self._health_epoch:
                self._starting = False

    def _check_startup_lifetime(self, session: MatrixSession, epoch: int) -> None:
        """Refuse readiness after stop or replacement retires a pending start."""
        if (
            epoch != self._health_epoch
            or self._session is not session
            or not self._starting
        ):
            raise asyncio.CancelledError("Matrix startup was stopped or superseded")

    async def _wait_initial_sync(self, epoch: int) -> None:
        """Keep normal first-sync latency inside the owned startup attempt.

        Native health callbacks wake the waiter on acknowledged progress or an
        actual sync failure. Expiry leaves the existing sync owner running and
        lets the normal health calculation describe its unsettled readiness.
        No checkpoint, delivery evidence, or successful health is fabricated.
        """
        session = self._session
        changed = self._startup_health_changed
        budget = float(self._config.initial_sync_timeout_seconds)
        if session is None or self.ctx is None or budget <= 0:
            return

        def pending() -> bool:
            """Wait only for first progress while the native session can supply it."""
            return (
                session.connected
                and session.is_logged_in()
                and session.last_successful_sync is None
                and session.last_sync_error is None
                and not session.reconnecting
                and (
                    self._config.encryption_mode == "plaintext"
                    or session.crypto_enabled
                )
            )

        if not pending():
            return
        self.ctx.logger.info(
            "Waiting up to %gs for the first Matrix sync acknowledgement", budget
        )
        try:
            async with asyncio.timeout(budget):
                while pending():
                    self._check_startup_lifetime(session, epoch)
                    changed.clear()
                    await changed.wait()
                self._check_startup_lifetime(session, epoch)
        except TimeoutError:
            self._check_startup_lifetime(session, epoch)
            self.ctx.logger.warning(
                "Matrix initial sync acknowledgement exceeded %gs; "
                "continuing with native health and recovery active",
                budget,
            )

    async def stop(self, timeout: float = 5.0) -> None:
        """Stop syncing and disconnect from the homeserver.

        Idempotent: safe to call multiple times or before start().
        """
        self._health_epoch += 1
        epoch = self._health_epoch
        self._startup_health_changed.set()
        self._reported_health = None
        self._starting = False
        self._started = False
        self._start_time = None
        self._adapter_start_epoch = None
        session, ctx = self._session, self.ctx

        if session is not None:
            # Retain this lifetime's failure and close only its native owner.
            self._sync_failure_stored = session.last_sync_error
            await session.stop(timeout=timeout)
            if epoch == self._health_epoch and self._session is session:
                self._session = None

        if epoch == self._health_epoch:
            self._last_health = None
            self._health_reasons = ()

        if ctx is not None:
            ctx.logger.info("MatrixAdapter %s stopped", self.adapter_id)

    def _should_ignore_unverified_devices(self) -> bool:
        """Determine whether to pass ``ignore_unverified_devices=True`` to nio.

        MEDRE sets this to ``True`` only for permissive encrypted
        delivery; strict requests nio enforcement as an additional fence.  This is an intentional
        bot delivery flag, not a cross-signing workaround.  Cross-signing
        authenticates MEDRE's own current device to other Matrix clients;
        it does not make MEDRE trust every peer device in a room.

        Peer-device trust is governed separately by the configured
        ``verification_policy`` at the encrypted-send authorization point:
        ``permissive`` (default) delivers without a peer-device scan, while
        ``strict`` also refuses unverified devices through nio's own
        group-session sharing path, because membership and key state can
        change after the adapter preflight snapshot.
        """
        return (
            self._config.encryption_mode != "plaintext"
            and self._config.verification_policy != "strict"
        )

    async def health_check(self) -> AdapterInfo:
        """Return a snapshot of the adapter's current health.

        Returns
        -------
        AdapterInfo
            Metadata describing the adapter's state.

        Operational diagnostics
        -----------------------
        Callers that need fine-grained operational state (connected,
        logged_in, sync_task_running, last_sync_error) should extract
        it from the adapter's internal attributes and pass it as the
        ``details`` dict to
        :func:`~medre.core.supervision.health.normalize_adapter_health`.
        """
        return self._health_info()

    def _report_native_health(self, epoch: int) -> None:
        """Publish completed native readiness changes for this started lifetime only."""
        if epoch != self._health_epoch:
            return
        if self._starting:
            self._startup_health_changed.set()
        if not self._started or self.ctx is None:
            return
        info = self._health_info()
        report = getattr(self.ctx, "report_health", None)
        state = info.health, self._health_reasons
        if report is None or self._reported_health == state:
            return
        if info.health not in {"healthy", "degraded", "failed"}:
            return
        try:
            report(info)
            self._reported_health = state
        except Exception as exc:
            self.ctx.logger.warning(
                "Matrix health notification failed (%s)", type(exc).__name__
            )

    def _health_info(self) -> AdapterInfo:
        """Use one readiness calculation for explicit probes and native transitions."""
        # Check for sync failure — from adapter-level captured failure,
        # from live session, or from _sync_failure attribute.
        # Propagate session failure to adapter attribute for test access.
        if self._session is not None and self._session.last_sync_error is not None:
            self._sync_failure = self._session.last_sync_error
        sync_failure = self._sync_failure

        reasons: list[str] = []
        if sync_failure is not None:
            reasons.append("sync_failed")
            health = "failed"
        elif self._session is None or not self._session.connected:
            reasons.append("not_connected")
            health = "unknown"
        elif self._session.is_logged_in():
            health = "healthy"
        else:
            reasons.append("not_authenticated")
            health = "failed"

        # Sync readiness/watchdog: authentication alone is not enough to
        # declare the transport healthy.  Until one sync response succeeds,
        # report degraded; runtime readiness is withheld until the initial
        # Matrix sync path completes.  After first progress, the configured
        # stale bound and active reconnect state govern degradation.
        # Uses a fakeable clock (``self._clock``) so tests can control time
        # without fixed sleeps.
        if health == "healthy" and self._session is not None:
            last_sync = self._session.last_successful_sync
            if self._session.reconnecting or last_sync is None:
                if self._session.reconnecting:
                    reasons.append("reconnecting")
                if last_sync is None:
                    reasons.append("waiting_initial_sync_ack")
                health = "degraded"
            else:
                stale_timeout = float(self._config.sync_stale_timeout_seconds)
                if stale_timeout > 0:
                    now = self._clock()
                    if (now - last_sync) > stale_timeout:
                        reasons.append("sync_stale")
                        health = "degraded"

        if (
            health in {"healthy", "degraded"}
            and self._session is not None
            and self._config.encryption_mode != "plaintext"
            and not self._session.crypto_enabled
        ):
            # Optional startup preserves unencrypted-room operation, but it
            # cannot satisfy the configured encryption feature without crypto.
            reasons.append("crypto_inactive")
            health = "degraded"

        health_reasons = tuple(reasons)
        if health != self._last_health or health_reasons != self._health_reasons:
            logging.getLogger(__name__).info(
                "Matrix adapter %s health=%s reasons=%s",
                self.adapter_id,
                health,
                ",".join(health_reasons) or "none",
            )
        self._health_reasons = health_reasons
        self._last_health = health
        return AdapterInfo(
            adapter_id=self.adapter_id,
            platform=self.platform,
            role=self.role,
            version="0.3.4",
            capabilities=self._capabilities,
            health=health,
        )

    # -- Startup info -------------------------------------------------------

    def startup_info(self) -> dict[str, object]:
        """Report the held Matrix account and device without a network request."""
        session = self._session
        user_id, device_id = (
            session.client_identity() if session is not None else (None, None)
        )
        return build_startup_info(
            homeserver=self._config.homeserver,
            user_id=user_id,
            device_id=device_id,
        )

    # -- Outbound delivery --------------------------------------------------

    def _outbound_cooldown_remaining(self) -> float:
        """Return remaining server-directed outbound cooldown in seconds."""
        return max(0.0, self._outbound_cooldown_until - self._clock())

    def _remember_outbound_cooldown(self, retry_after_seconds: float | None) -> None:
        """Extend the shared outbound cooldown from a homeserver rate limit."""
        if retry_after_seconds is None or retry_after_seconds <= 0:
            return
        bounded = min(retry_after_seconds, MAX_ADAPTER_RETRY_AFTER_SECONDS)
        deadline = self._clock() + bounded
        if deadline > self._outbound_cooldown_until:
            self._outbound_cooldown_until = deadline

    def _defer_for_outbound_cooldown(self) -> None:
        """Fail fast with a retry hint while a shared Matrix cooldown is active."""
        remaining = self._outbound_cooldown_remaining()
        if remaining <= 0:
            return
        self._outbound_cooldown_deferrals += 1
        self._transient_delivery_failures += 1
        raise AdapterSendError(
            "Matrix outbound cooldown active after homeserver rate limit",
            transient=True,
            retry_after_seconds=remaining,
        )

    async def _check_encrypted_room_safety(
        self, room_id: str, *, room_encrypted: bool, peer_trust: bool = True
    ) -> None:
        """Enforce the configured room-encryption send policy for *room_id*.

        Three layers consume the caller's encryption snapshot (session
        room-state cache first, then the client's normalized room state).
        A changed snapshot during confirmation defers rather than authorizes
        delivery on the old state. Media revalidates it at upload boundaries,
        and room sends revalidate it before bounded retries.

        * Peer-device trust (``peer_trust=True``) — only an explicitly
          selected ``strict`` policy evaluates peer-device trust on encrypted
          sends (active crypto and affirmative room encryption) and refuses
          incomplete local device trust. Normal encrypted sends do not
          query peer trust or generate trust-gap warnings. Ephemeral typing
          passes ``peer_trust=False`` and does not carry encrypted content.
        * ``require_encrypted_rooms=True`` — fail closed.  The send is
          refused unless crypto is active *and* the room is affirmatively
          established as encrypted.  Session-tracked plaintext and plaintext
          confirmed by a room-scoped ``m.room.encryption`` lookup answered
          ``M_NOT_FOUND`` over HTTP 404 are rejected permanently.  A local
          ``encrypted == False`` is never affirmative plaintext evidence —
          nio rooms carry that default until the server's encryption event
          is applied — so every other unencrypted read is confirmed against
          the server, and unknown verdicts, present server-side encryption
          events, or membership lost during the awaited lookup defer the
          send transiently so durable delivery can retry after the
          session's state converges; a crypto-unavailable session
          (``e2ee_optional`` fallback) never sends at all rather than
          silently downgrading to plaintext.
        * ``require_encrypted_rooms=False`` — the inverse safeguard
          only: an encrypted room must not be sent to with inactive
          crypto.  Plaintext/unknown rooms send as before.

        Parameters
        ----------
        room_id:
            The target room ID.
        room_encrypted:
            The caller's room-encryption snapshot for this delivery,
            consumed by all policy layers below.
        peer_trust:
            Whether the peer-device verification policy applies to this
            operation.  Only non-content ephemeral requests (typing)
            pass ``False``.

        Raises
        ------
        MatrixSendError
            If policy refuses the send.  Known plaintext/crypto-unavailable
            policy failures are permanent; unknown room-encryption state
            and strict peer-device trust refusals are reported with
            ``transient=True`` so durable work can retry.
        """
        session = self._session
        if session is None:
            return

        if peer_trust and self._config.verification_policy == "strict":
            await self._check_peer_device_trust(room_id, room_encrypted=room_encrypted)
            if (
                self._session is not session
                or session.is_room_encrypted(room_id) != room_encrypted
            ):
                raise MatrixSendError(
                    "Matrix room or session changed during trust check", transient=True
                )

        if self._config.require_encrypted_rooms:
            if not session.crypto_enabled:
                raise MatrixSendError(
                    "require_encrypted_rooms=True but E2EE crypto is not "
                    "active; refusing to send",
                    transient=False,
                )
            if not room_encrypted:
                # A local False is never affirmative plaintext evidence: nio
                # rooms carry encrypted=False until the server's
                # m.room.encryption event reaches the local projection, so
                # the join/initial-sync window cannot distinguish plaintext
                # from not-yet-known. Session-tracked plaintext stays
                # authoritative; anything else is confirmed against the
                # server before a permanent refusal, and uncertainty defers.
                if session.room_state(room_id) == "plaintext":
                    raise MatrixSendError(
                        f"Matrix room {room_id} is not established as encrypted; "
                        "require_encrypted_rooms=True refuses plaintext and "
                        "unverified rooms",
                        transient=False,
                    )
                server_state = await session.room_encryption_server_state(room_id)
                if self._session is not session:
                    raise MatrixSendError(
                        "Matrix session changed during confirmation; defers the send",
                        transient=True,
                    )
                # Re-read the live client after the awaited lookup: a sync
                # landing meanwhile may establish encryption, and a client
                # replacement may have dropped membership.
                if not session.is_room_member(room_id):
                    raise MatrixSendError(
                        f"Matrix room {room_id} membership is not established "
                        "after encryption-state confirmation; "
                        "require_encrypted_rooms=True defers the send",
                        transient=True,
                    )
                if session.is_room_encrypted(room_id):
                    # Do not authorize using a stale plaintext snapshot (or
                    # skip the strict trust gate). Retry with the new state.
                    raise MatrixSendError(
                        "Matrix room encryption changed during confirmation; defers the send",
                        transient=True,
                    )
                if server_state == "plaintext":
                    raise MatrixSendError(
                        f"Matrix room {room_id} is not established as encrypted; "
                        "require_encrypted_rooms=True refuses plaintext and "
                        "unverified rooms",
                        transient=False,
                    )
                # Startup race (run9): the state is not established YET. The
                # immediate send is still refused (fail closed), but the
                # refusal is transient so durable work is retried after the
                # session establishes room state instead of being lost.
                raise MatrixSendError(
                    f"Matrix room {room_id} encryption state is not yet "
                    "established; require_encrypted_rooms=True defers the "
                    "send until room state is established",
                    transient=True,
                )
            return

        if session.crypto_enabled:
            return

        if room_encrypted:
            raise MatrixSendError(
                "Matrix room is encrypted but E2EE crypto is not active; "
                "cannot send encrypted message",
                transient=False,
            )

    async def _check_peer_device_trust(
        self, room_id: str, *, room_encrypted: bool
    ) -> None:
        """Apply the configured ``verification_policy`` to one encrypted send.

        The policy binds at the encrypted-send authorization point: it
        consults the session's fresh per-call device trust report only when
        the delivery is an encrypted send (crypto active and the room
        affirmatively encrypted).  Plaintext delivery, unknown-encryption
        rooms, and inactive crypto are out of scope.

        This check is opt-in: normal encrypted delivery has no practical
        operator peer-verification workflow and therefore does not scan or
        warn about peer trust. Under the explicitly selected strict policy,
        incomplete local trust is a retryable pre-handoff refusal; a fresh
        SDK report is required for each attempted encrypted send. The SDK's
        own unverified-device enforcement remains active as a second fence.
        """
        if self._config.verification_policy != "strict" or not room_encrypted:
            return
        session = self._session
        if session is None or not session.crypto_enabled:
            return
        report = await session.peer_device_trust_report(room_id)
        violation = evaluate_peer_device_trust(report)
        if violation is None:
            return
        self._peer_device_trust_strict_refusals += 1
        raise MatrixSendError(
            format_peer_device_trust_refusal(violation),
            transient=True,
        )

    async def _on_room_typing(self, room_id: str, users: list[str]) -> None:
        """Publish one native replacement list without maintaining an actor cache."""
        ctx = self.ctx
        if (
            ctx is None
            or ctx.publish_typing is None
            or not self._started
            or self._starting
        ):
            return
        allowed = self._config.room_allowlist
        if room_id not in (
            allowed if allowed is not None else self._config.auto_join_rooms
        ):
            return
        try:
            snapshot = TypingSnapshot(
                room_id, tuple(user for user in users if user != self._config.user_id)
            )
        except (TypeError, ValueError):
            return
        await ctx.publish_typing(snapshot)

    async def send_typing(self, update: TypingUpdate) -> None:
        """Apply relay-user activity under native room, crypto, and lifecycle guards."""
        session = self._session
        if not self._started or session is None or session.closed:
            raise AdapterPermanentError("Matrix typing session is not started")
        if update.target.adapter_id != self.adapter_id:
            raise AdapterPermanentError("Mismatched Matrix typing adapter")
        room = update.target.channel_id
        allowed = self._config.room_allowlist
        if room not in (
            allowed if allowed is not None else self._config.auto_join_rooms
        ) or not session.is_room_member(room):
            raise AdapterPermanentError("Unconfigured Matrix typing room")
        # Typing is ephemeral activity disclosure, not encrypted content
        # delivery: the peer-device verification policy does not apply.
        await self._check_encrypted_room_safety(
            room, room_encrypted=session.is_room_encrypted(room), peer_trust=False
        )
        await session.room_typing(
            room, update.typing, max(1, int(update.timeout_seconds * 1000))
        )

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        """Deliver a rendered Matrix operation to a room.

        The *result.payload* must carry a closed ``_matrix_operation``
        envelope produced by :class:`~medre.adapters.matrix.renderer.MatrixRenderer`:

        * ``send_event`` — wire ``content`` is sent with ``event_type``
          through :meth:`MatrixSession.room_send` (existing retry /
          cooldown / rate-limit / txn path, unchanged);
        * ``redact_event`` — ``redacts_event_id`` (and optional neutral
          ``reason``) is sent through :meth:`MatrixSession.room_redact`
          with the same shared guards and a redaction-specific
          deterministic txn.

        On success, returns an :class:`AdapterHandoffResult` populated
        with the ``event_id`` from the homeserver's response (for a
        redaction, the redaction event's own ID, so its native ref
        records to the canonical mutation event). A usable event ID and
        successful HTTP status are required for confirmation.

        Implements bounded retry for transient network errors:
        up to 3 attempts with exponential backoff (500ms, 1s, 2s, +-25% jitter).
        Non-transient errors raise immediately without retry.

        .. note::
            A deterministic transaction ID (tx_id) is computed once per
            delivery and reused across retries, allowing the homeserver
            to deduplicate within its transaction-ID window.  This
            reduces but does not eliminate duplicate events — duplicates
            are still possible across restarts, replay, changed delivery
            identity, or outside the dedup window.

        Parameters
        ----------
        result:
            The rendered operation to deliver.

        Returns
        -------
        AdapterHandoffResult
            Native hand-off metadata from the Matrix homeserver.

        Raises
        ------
        AdapterSendError
            If a transient error occurs (network, timeout) after
            exhausting retries.  ``transient`` is ``True``.
        AdapterPermanentError
            If a permanent error occurs (missing/invalid envelope,
            encrypted-room rejection, missing client, invalid room,
            non-transient session error).  ``transient`` is ``False``.
        asyncio.CancelledError
            Propagates without swallowing task cancellation.
        """
        if self._session is None:
            raise AdapterPermanentError("session is not initialized")

        payload_room_id = result.payload.get("room_id")
        room_id = result.target_channel or (
            payload_room_id if isinstance(payload_room_id, str) else ""
        )
        if not room_id:
            raise AdapterPermanentError("no room_id in result")

        # Closed outbound-operation envelope (contract §4).  Every native
        # Matrix render wraps its wire content under the single
        # ``_matrix_operation`` key.  Missing or malformed envelopes are
        # permanent failures — deliver() never guesses intent and never
        # leaks envelope fields to the homeserver.
        try:
            operation = MatrixOutboundOperation.from_payload(result.payload)
        except MatrixOutboundEnvelopeError as exc:
            raise AdapterPermanentError(
                f"invalid Matrix outbound operation envelope: {exc}"
            ) from exc
        if operation is None:
            raise AdapterPermanentError(
                "missing _matrix_operation envelope: Matrix deliver() "
                "requires a closed MatrixOutboundOperation payload"
            )

        if operation.kind == "send_media":
            # Binary delivery owns its own permit/deadline/upload path; it
            # never falls through to the plain room-send branch below.
            return await self._deliver_send_media(result, room_id, operation)

        is_redaction = operation.kind == "redact_event"

        # Auto-join configured target room if not already joined.
        if (
            self._config.auto_join_rooms
            and room_id in self._config.auto_join_rooms
            and self._session is not None
        ):
            already_joined = self._session.is_room_member(room_id)
            if not already_joined:
                joined = await self._session.ensure_joined(room_id)
                if not joined:
                    raise AdapterPermanentError(
                        f"Failed to auto-join configured room {room_id}"
                    )

        if is_redaction:
            # Encrypted-room safety, per actual redaction semantics: a
            # redaction event carries no message content (only the
            # ``redacts`` target and a neutral reason) and the pinned SDK
            # never encrypts the dedicated redaction endpoint, so the
            # content-leak policy enforced for room sends does not apply.
            # Membership, cooldown, retry classification, txn identity,
            # and handoff validation below are all shared with sends.
            redacts_event_id = operation.redacts_event_id or ""
            if not redacts_event_id:
                raise AdapterPermanentError(
                    "redact_event operation missing redacts_event_id"
                )
            txn_id = _matrix_redact_txn_id(result, room_id, redacts_event_id)
        else:
            wire_content = dict(operation.content or {})
            wire_content.pop("room_id", None)
            room_encrypted = (
                bool(self._session.is_room_encrypted(room_id))
                if self._session is not None
                else False
            )
            try:
                await self._check_encrypted_room_safety(
                    room_id, room_encrypted=room_encrypted
                )
            except MatrixSendError as exc:
                if exc.transient:
                    raise AdapterSendError(str(exc), transient=True) from exc
                raise AdapterPermanentError(str(exc)) from exc
            txn_id = _matrix_txn_id(result, room_id)

        # Fail fast while a shared server-directed cooldown is active: one
        # initial gate outside the retry loop; subsequent attempts check again
        # after backoff, before entering the native send boundary.
        self._defer_for_outbound_cooldown()

        return await self._dispatch_room_operation(
            room_id=room_id,
            operation=operation,
            txn_id=txn_id,
            redacts_event_id=redacts_event_id if is_redaction else None,
            wire_content=None if is_redaction else wire_content,
            room_encryption=None if is_redaction else room_encrypted,
        )

    async def _dispatch_room_operation(
        self,
        *,
        room_id: str,
        operation: MatrixOutboundOperation,
        txn_id: str,
        redacts_event_id: str | None,
        wire_content: dict[str, Any] | None,
        room_encryption: bool | None = None,
    ) -> AdapterHandoffResult:
        """Send one room operation with the shared bounded retry policy.

        The single retry loop and error classification for redactions,
        plain sends, and post-upload media sends: transport-level faults
        and send-boundary exceptions back off up to
        :data:`_MAX_DELIVERY_RETRIES` attempts with the deterministic
        transaction id; rate limits and outcomes the transport evidence
        cannot confirm (5xx, unparseable gateway bodies, success shapes
        without a usable event ID) surface immediately as transient
        unconfirmed results; definitive refusals — permanent Matrix
        errcodes, 4xx responses, success-shaped bodies over 4xx transport
        responses — raise without retry.  ``redacts_event_id`` selects the
        redaction path; ``wire_content`` is required for send paths.
        """
        is_redaction = redacts_event_id is not None
        last_exc: BaseException | None = None
        session = self._session
        if session is None:
            raise AdapterPermanentError("session is not initialized")
        for attempt in range(_MAX_DELIVERY_RETRIES):
            if self._session is not session or (
                room_encryption is not None
                and (
                    session.is_room_encrypted(room_id) != room_encryption
                    or (room_encryption and not session.crypto_enabled)
                )
            ):
                raise AdapterSendError(
                    "Matrix room or session changed before handoff; retry with fresh state",
                    transient=True,
                )
            if attempt:
                # Backoff yields to sync, trust changes and sibling sends.
                # A prior possibly accepted operation must not be followed by
                # another send under stale authorization or a new wire mode.
                if room_encryption is not None:
                    try:
                        await self._check_encrypted_room_safety(
                            room_id, room_encrypted=room_encryption
                        )
                    except MatrixSendError as exc:
                        self._transient_delivery_failures += 1
                        raise AdapterSendError(str(exc), transient=True) from exc
                    if (
                        self._session is not session
                        or session.is_room_encrypted(room_id) != room_encryption
                        or (room_encryption and not session.crypto_enabled)
                    ):
                        raise AdapterSendError(
                            "Matrix room or session changed during retry authorization",
                            transient=True,
                        )
                self._defer_for_outbound_cooldown()
            try:
                if is_redaction:
                    response = await session.room_redact(
                        room_id=room_id,
                        event_id=redacts_event_id or "",
                        reason=operation.reason,
                        tx_id=txn_id,
                    )
                else:
                    response = await session.room_send(
                        room_id=room_id,
                        message_type=operation.event_type or "m.room.message",
                        content=dict(wire_content or {}),
                        ignore_unverified_devices=self._should_ignore_unverified_devices(),
                        tx_id=txn_id,
                    )

                # Check for nio error responses (no event_id).  Shared
                # classification: RoomSendResponse and RoomRedactResponse
                # both carry event_id; RoomSendError/RoomRedactError and
                # other error responses do not.
                if _is_nio_rate_limited_response(response):
                    retry_ms = getattr(response, "retry_after_ms", None)
                    raise _NioRateLimitError(str(response), retry_after_ms=retry_ms)
                if not hasattr(response, "event_id"):

                    errcode = _response_errcode(response)
                    err_msg = str(response)
                    if errcode:
                        err_msg = f"{errcode}: {err_msg}"

                    # Definitive refusal (permanent errcode, or a 4xx the
                    # pinned SDK cannot have retried internally).
                    if _is_nio_permanent_response(response):
                        raise AdapterPermanentError(err_msg)

                    # 5xx, unparseable gateway bodies, and responses without
                    # usable transport status prove nothing about whether the
                    # event was recorded. Classify the outcome uncertain:
                    # surface transient so the durable scheduler can retry
                    # with the same deterministic transaction ID.
                    raise _NioUncertainOutcomeError(err_msg)

                event_id = response.event_id
                if (
                    not isinstance(event_id, str)
                    or not event_id.startswith("$")
                    or not 2 <= len(event_id) <= 255
                    or not event_id.isascii()
                    or not event_id.isprintable()
                    or " " in event_id
                ):
                    # A success-shaped response without a usable event ID
                    # confirms nothing: the event may or may not have been
                    # recorded. The outcome is uncertain, not definitively
                    # failed.
                    raise _NioUncertainOutcomeError(
                        "homeserver returned malformed event_id"
                    )
                transport_status = _error_http_status(response)
                if transport_status is None or not 200 <= transport_status <= 299:
                    # A success-shaped body over a non-2xx transport response
                    # is not a delivery confirmation. A 4xx proves the
                    # rejection (the pinned SDK cannot retry internally);
                    # anything else stays uncertain.
                    err_msg = str(response)
                    if transport_status is not None and 400 <= transport_status < 500:
                        raise AdapterPermanentError(
                            f"Matrix send rejected (HTTP {transport_status}): "
                            f"{err_msg}"
                        )
                    raise _NioUncertainOutcomeError(
                        f"success-shaped response over HTTP {transport_status}"
                    )
                operation_metadata: dict[str, object] = {
                    "schema_version": MATRIX_NATIVE_SCHEMA_VERSION,
                    "txn_id": txn_id,
                    "operation": operation.kind,
                }
                if is_redaction:
                    operation_metadata["redacts_event_id"] = redacts_event_id
                return AdapterHandoffResult(
                    native_message_id=event_id,
                    native_channel_id=room_id,
                    confirmation_level="remote_service",
                    metadata={
                        "matrix": operation_metadata,
                    },
                )

            except MatrixSendError as exc:
                # Session-layer error → convert to runtime boundary error.
                if exc.transient or last_exc is not None:
                    self._transient_delivery_failures += 1
                    raise AdapterSendError(str(exc), transient=True) from exc
                else:
                    self._permanent_delivery_failures += 1
                    raise AdapterPermanentError(str(exc)) from exc
            except AdapterPermanentError as exc:
                if last_exc is not None:
                    self._transient_delivery_failures += 1
                    raise AdapterSendError(
                        "Matrix retry refused after an earlier unconfirmed outcome",
                        transient=True,
                    ) from exc
                self._permanent_delivery_failures += 1
                raise
            except _NioUncertainOutcomeError as exc:
                # The homeserver answered without evidence that either proves
                # success or proves rejection. Surface transient immediately:
                # the deterministic transaction ID makes any durable retry
                # idempotent, so the durable scheduler owns the retry timing.
                self._transient_delivery_failures += 1
                raise AdapterSendError(
                    f"Matrix send outcome unconfirmed ({exc})",
                    transient=True,
                ) from exc
            except _NioRateLimitError as exc:
                # Rate-limit (M_LIMIT_EXCEEDED / HTTP 429) — do NOT sleep here.
                # Record the server-directed window for sibling deliveries and
                # surface a structured retry hint so the durable retry lifecycle
                # schedules this delivery no earlier than the homeserver allows.
                self._transient_delivery_failures += 1
                self._outbound_rate_limit_events += 1
                retry_after_seconds = _retry_after_seconds_from_ms(exc.retry_after_ms)
                self._remember_outbound_cooldown(retry_after_seconds)
                retry_msg = str(exc)
                if exc.retry_after_ms is not None:
                    retry_msg = f"{retry_msg} (retry_after_ms={exc.retry_after_ms})"
                raise AdapterSendError(
                    f"Matrix rate-limited: {retry_msg}",
                    transient=True,
                    retry_after_seconds=retry_after_seconds,
                ) from exc
            except asyncio.CancelledError:
                # CancelledError must propagate — never swallow task cancellation.
                raise
            except Exception as exc:
                last_exc = exc
                # nio may refresh device keys while preparing encryption,
                # after our earlier local trust snapshot.  An SDK refusal
                # here is pre-handoff and must remain an operator-repairable
                # trust blocker, not a permanent delivery failure or an
                # in-adapter network retry.  Never weaken the SDK flag.
                if (
                    self._config.verification_policy == "strict"
                    and type(exc).__name__ == "OlmUnverifiedDeviceError"
                ):
                    self._peer_device_trust_strict_refusals += 1
                    device = getattr(exc, "device", None)
                    user_id = getattr(device, "user_id", None)
                    device_id = getattr(device, "id", None)
                    device_ref = (
                        f"{ascii(user_id)}/{ascii(device_id)}"
                        if isinstance(user_id, str) and isinstance(device_id, str)
                        else "unknown device"
                    )
                    raise AdapterSendError(
                        f"Matrix nio rejected unverified device {device_ref} "
                        f"while preparing room encryption for {room_id!a}; "
                        "MEDRE's local nio device trust must be established before retrying",
                        transient=True,
                    ) from exc
                # Every other exception surfaced after the SDK send boundary
                # was entered — transport faults, response decoding errors
                # (including ``UnicodeDecodeError``), callback faults — is an
                # uncertain outcome: the event may still have been recorded.
                # Back off and retry with the same deterministic transaction
                # ID (the homeserver deduplicates); never claim a definitive
                # failure the evidence cannot support.
                self._transient_delivery_failures += 1
                if attempt < _MAX_DELIVERY_RETRIES - 1:
                    delay = _DELIVERY_BACKOFF_BASE * (2**attempt)
                    jitter = delay * _DELIVERY_BACKOFF_JITTER
                    actual_delay = max(0.0, delay + random.uniform(-jitter, jitter))
                    await asyncio.sleep(actual_delay)
                    continue
                # Exhausted retries — still transient so pipeline may retry
                # at its own level.  Do NOT increment the permanent-delivery
                # counter; this is an unconfirmed outcome, not a proven
                # failure.
                raise AdapterSendError(
                    f"Delivery outcome unconfirmed after {_MAX_DELIVERY_RETRIES} "
                    f"attempts: {exc}",
                    transient=True,
                ) from exc

        # Defensive fallback: exhaustion cannot establish a definitive refusal.
        raise AdapterSendError(
            f"Delivery outcome unconfirmed: {last_exc}", transient=True
        ) from last_exc

    async def _deliver_send_media(
        self,
        result: RenderingResult,
        room_id: str,
        operation: MatrixOutboundOperation,
    ) -> AdapterHandoffResult:
        """Deliver a ``send_media`` operation to THIS adapter's homeserver.

        Order of authority (each gate before any bytes move):

        1. Generic attachment policy must be enabled — disabling it also
           stops outbound transfers of previously stored files.
        2. Auto-join for configured rooms, then the encrypted-room send
           policy: an encrypted destination with inactive crypto fails
           closed *before upload*, so no plaintext bytes are ever uploaded
           to an encrypted room.
        3. One transfer permit covers loading the retained bytes (through
           the runtime-injected association-scoped seam — never generic
           database access) and uploading them; each stage also carries
           the policy transfer deadline.
        4. Upload to this session's homeserver: ordinary media upload for
           plaintext rooms; for encrypted rooms the bytes are encrypted
           client-side first and the wire ``file`` object is built from
           the transient SDK decryption info (keys never persist).
        5. Only the successful room-message handoff (shared retry loop,
           deterministic txn id, existing evidence/native-ref ownership)
           produces sent evidence.  A crash between upload and send may
           orphan an unused remote upload — a real protocol limitation;
           there is no upload-idempotency state by design.
        """
        seam = self.ctx.attachments if self.ctx is not None else None
        if seam is None or not seam.policy.enabled:
            raise AdapterPermanentError("attachment_unavailable:policy_disabled")
        if self._session is None:
            raise AdapterPermanentError("session is not initialized")

        if self._config.auto_join_rooms and room_id in self._config.auto_join_rooms:
            if not self._session.is_room_member(room_id):
                joined = await self._session.ensure_joined(room_id)
                if not joined:
                    raise AdapterPermanentError(
                        f"Failed to auto-join configured room {room_id}"
                    )

        # Bind the policy and upload to one encryption snapshot. Recheck
        # after awaited work; a changed snapshot requires a new attempt.
        session = self._session
        room_encrypted = bool(session.is_room_encrypted(room_id))
        try:
            await self._check_encrypted_room_safety(
                room_id, room_encrypted=room_encrypted
            )
        except MatrixSendError as exc:
            if exc.transient:
                raise AdapterSendError(str(exc), transient=True) from exc
            raise AdapterPermanentError(str(exc)) from exc

        self._defer_for_outbound_cooldown()

        timeout = float(seam.policy.transfer_timeout_seconds)
        upload_entered = False
        try:
            async with seam.permits.acquire():
                stored = await asyncio.wait_for(
                    seam.content.load_for_event(
                        result.event_id, operation.content_ref or ""
                    ),
                    timeout=timeout,
                )
                template = dict(operation.content or {})
                info = template.get("info")
                info = dict(info) if isinstance(info, dict) else {}
                info["size"] = stored.size_bytes
                template["info"] = info
                filename = template.get("filename")
                filename = filename if isinstance(filename, str) and filename else None
                mime = info.get("mimetype")
                content_type = (
                    mime
                    if isinstance(mime, str) and mime
                    else "application/octet-stream"
                )
                # Permit acquisition and content loading can yield to sync or
                # reconnect. Refuse a stale policy snapshot before bytes move.
                if (
                    self._session is not session
                    or session.is_room_encrypted(room_id) != room_encrypted
                    or (room_encrypted and not session.crypto_enabled)
                ):
                    raise MatrixSendError(
                        "Matrix room or session changed before upload; retry with fresh state",
                        transient=True,
                    )
                self._defer_for_outbound_cooldown()
                # Past this line the SDK upload boundary is entered: any
                # exception the upload raises leaves the storage outcome
                # unknown.
                upload_entered = True
                async with asyncio.timeout(timeout):
                    response, keys = await session.upload_media(
                        data=stored.data,
                        content_type=content_type,
                        filename=filename,
                        encrypt=room_encrypted,
                    )
        except AttachmentContentUnavailableError as exc:
            raise AdapterPermanentError(f"attachment_unavailable:{exc.reason}") from exc
        except AdapterSendError:
            # A cooldown raised before upload already carries the scheduler's
            # structured retry hint. Do not reclassify it as a seam fault.
            raise
        except AttachmentTransferPermitTimeoutError as exc:
            raise AdapterSendError(
                f"attachment transfer permit: {exc}", transient=True
            ) from exc
        except asyncio.TimeoutError as exc:
            raise AdapterSendError(
                f"attachment transfer timed out: {exc}", transient=True
            ) from exc
        except MatrixSendError as exc:
            if exc.transient:
                raise AdapterSendError(str(exc), transient=True) from exc
            raise AdapterPermanentError(str(exc)) from exc
        except Exception as exc:
            # nio may propagate an exhausted aiohttp/OS transport exception
            # from upload().  Normalize it through the same classifier as
            # ordinary Matrix sends so adapter callers never receive a raw
            # network exception and durable retry ownership stays in core.
            if _is_transient_error(exc):
                self._transient_delivery_failures += 1
                raise AdapterSendError(
                    f"media upload transport failure: {exc}", transient=True
                ) from exc
            if upload_entered:
                # Exceptions surfaced after the SDK upload boundary was
                # entered — response decoding faults, SDK contract errors —
                # prove nothing about whether the bytes were stored. Surface
                # the outcome uncertain so the durable scheduler owns the
                # retry instead of claiming a definitive failure; the room
                # handoff below still gates what any recipient ever sees.
                self._transient_delivery_failures += 1
                raise AdapterSendError(
                    f"media upload outcome unconfirmed: {exc}", transient=True
                ) from exc
            # Pre-upload seam faults (permit, content load) never moved
            # bytes, so a definitive failure claim is sound here.
            self._permanent_delivery_failures += 1
            raise AdapterPermanentError(str(exc)) from exc

        self._outbound_attachment_transfers += 1

        if _is_nio_rate_limited_response(response):
            self._transient_delivery_failures += 1
            self._outbound_rate_limit_events += 1
            retry_after_seconds = _retry_after_seconds_from_ms(
                getattr(response, "retry_after_ms", None)
            )
            self._remember_outbound_cooldown(retry_after_seconds)
            raise AdapterSendError(
                f"Matrix upload rate-limited: {response}",
                transient=True,
                retry_after_seconds=retry_after_seconds,
            )

        content_uri = getattr(response, "content_uri", None)
        transport_status = _error_http_status(response)
        if _is_nio_permanent_response(response):
            self._permanent_delivery_failures += 1
            raise AdapterPermanentError(f"media upload failed: {response}")
        if (
            transport_status is None
            or not 200 <= transport_status <= 299
            or not isinstance(content_uri, str)
            or _MXC_URI_PATTERN.fullmatch(content_uri) is None
        ):
            self._transient_delivery_failures += 1
            raise AdapterSendError(
                f"media upload outcome unconfirmed (HTTP {transport_status}); "
                "the bytes may have been stored",
                transient=True,
            )

        # An upload is not authorization to send through a replacement
        # session or with a different encryption mode.
        if (
            self._session is not session
            or session.is_room_encrypted(room_id) != room_encrypted
            or (room_encrypted and not session.crypto_enabled)
        ):
            raise AdapterSendError(
                "Matrix room or session changed after upload; retry with fresh state",
                transient=True,
            )

        # The upload and permit wait can take much longer than a native
        # retry backoff. Reauthorize the first room send as well: a fresh
        # strict trust snapshot and shared cooldown must govern that handoff.
        try:
            await self._check_encrypted_room_safety(
                room_id, room_encrypted=room_encrypted
            )
        except MatrixSendError as exc:
            self._transient_delivery_failures += 1
            raise AdapterSendError(str(exc), transient=True) from exc
        if (
            self._session is not session
            or session.is_room_encrypted(room_id) != room_encrypted
            or (room_encrypted and not session.crypto_enabled)
        ):
            raise AdapterSendError(
                "Matrix room or session changed during post-upload authorization",
                transient=True,
            )
        self._defer_for_outbound_cooldown()

        wire_content = dict(template)
        if room_encrypted:
            if not isinstance(keys, dict) or not keys:
                self._permanent_delivery_failures += 1
                raise AdapterPermanentError(
                    "encrypted media upload returned no decryption metadata"
                )
            wire_content["file"] = {
                **keys,
                "url": content_uri,
                "mimetype": info.get("mimetype"),
            }
        else:
            wire_content["url"] = content_uri
        wire_content.pop("room_id", None)

        txn_id = _matrix_txn_id(result, room_id)
        return await self._dispatch_room_operation(
            room_id=room_id,
            operation=MatrixOutboundOperation.send_event(
                "m.room.message", wire_content
            ),
            txn_id=txn_id,
            redacts_event_id=None,
            wire_content=wire_content,
            room_encryption=room_encrypted,
        )

    # -- Inbound callback ---------------------------------------------------

    def _is_startup_history(self, event: dict[str, Any]) -> bool:
        """Return True when the event predates this adapter's start.

        The start baseline is captured immediately before the first sync.
        Inbound events whose origin server timestamp predates the baseline
        by more than ``startup_backlog_suppress_seconds`` happened before
        the bridge was running and never forward, whichever path delivered
        them — live sync, durable catch-up, or gap recovery — and the check
        precedes decode so every event kind (messages, reactions, edits)
        is covered. The decision reuses the transport-neutral
        ``should_suppress_startup_backlog`` policy shared with the
        Meshtastic adapter. Events without a usable timestamp return False
        before the policy is consulted; future-dated events are treated as
        clock skew, not history, by the policy itself.
        """
        if self._config.startup_backlog_suppress_seconds <= 0:
            return False
        start_epoch = self._adapter_start_epoch
        if start_epoch is None:
            return False
        timestamp = event.get("server_timestamp")
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
            return False
        if timestamp <= 0:
            return False
        try:
            event_time = datetime.fromtimestamp(timestamp / 1000.0, tz=timezone.utc)
            adapter_start = datetime.fromtimestamp(start_epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            # Unrepresentable timestamps must not poison a durable checkpoint.
            return False
        return should_suppress_startup_backlog(
            event_time,
            adapter_start,
            float(self._config.startup_backlog_suppress_seconds),
        )

    async def _on_room_message(
        self,
        event: dict[str, Any],
        provenance: IngressProvenance | None = None,
    ) -> None:
        """Callback for inbound room events (normalized plain dict).

        Receives a normalized plain dict from the session boundary
        (per §31 §7.1) — never raw nio objects.  Decodes the event
        into a canonical event and publishes it into the framework's
        inbound stream.  Self-messages (where the sender matches
        ``config.user_id``) are suppressed to prevent echo loops.

        The peer-relay trust gate runs after self-message suppression
        and before decode: a message carrying the reserved ``medre``
        content namespace is admitted only when its wire sender is
        listed in ``config.trusted_relays``.  An unlisted sender's
        envelope-carrying message is dropped and counted; a listed
        sender's malformed, unsupported, or incoherent envelope is
        dropped and counted under a separate reason.  Messages without
        the namespace are never gated.  Among admitted envelopes, one
        whose ``source_adapter`` equals this adapter's ID is suppressed
        as a loop-origin hint, and only from this adapter's own account
        or a listed peer — a forged hint from an unlisted sender cannot
        cause a silent drop.

        Parameters
        ----------
        event:
            Normalized plain dict with keys: ``room_id``, ``sender``,
            ``body``, ``event_id``, ``source``, ``msgtype``,
            ``server_timestamp``, ``sender_display_name``, Matrix event type,
            transaction ID, room encryption state, and safe decryption provenance.
        """
        # Classic Sync may deliver resumed events from inside session.start().
        # Durable admission must precede acknowledgement even before start()
        # returns; legacy non-durable callbacks retain their startup guard.
        if self.ctx is None or not (self._started or self._starting):
            if provenance is not None:
                raise DurableIngressDeferredError(
                    str(event.get("event_id", "")), ("matrix_adapter_inactive",)
                )
            return
        if provenance is None and not self._started:
            return

        room_id = str(event.get("room_id", "") or "")
        sender = str(event.get("sender", "") or "")
        # Apply room allowlist filter
        if self._config.room_allowlist is not None:
            if room_id not in self._config.room_allowlist:
                self._inbound_filtered_allowlist += 1
                return

        # SDK storage needs crypto even under plaintext policy; backend ability
        # to decrypt must not authorize forwarding encrypted-room content.
        encrypted_ingress = (
            event.get("room_encrypted") is True
            or event.get("event_encrypted") is True
            or event.get("decrypted") is True
            or (
                self._session is not None
                and self._session.is_room_encrypted(room_id) is True
            )
        )
        if self._config.encryption_mode == "plaintext" and encrypted_ingress:
            self._inbound_filtered_encryption_policy += 1
            self.ctx.logger.debug(
                "MatrixAdapter %s: plaintext policy filtered encrypted ingress",
                self.adapter_id,
            )
            return

        # Encrypted-room-only policy: when require_encrypted_rooms is set,
        # events from rooms not established as encrypted are dropped before
        # decode or durable admission.  Room authority is the normalized
        # event's ``room_encrypted`` flag (nio room state at dispatch time)
        # or the session's encryption-state tracking — never a guess.
        # This is a plain return, never a raise, so the SDK consumes the
        # event and the durable sync checkpoint keeps advancing.
        if self._config.require_encrypted_rooms:
            room_encrypted = event.get("room_encrypted")
            established = room_encrypted is True or (
                self._session is not None and self._session.is_room_encrypted(room_id)
            )
            if not established:
                self._inbound_filtered_encryption_policy += 1
                self.ctx.logger.debug(
                    "MatrixAdapter %s: dropping event from room not "
                    "established as encrypted (require_encrypted_rooms=True)",
                    self.adapter_id,
                )
                return

        # Startup history watermark: an event whose origin server
        # timestamp predates this adapter's start is history regardless of
        # which path delivered it — live sync, durable catch-up, or gap
        # recovery. Reactions, edits, and messages are all covered because
        # the check precedes decode and applies to every event kind. This
        # is a plain return, never a raise, so the SDK consumes the event
        # and the durable sync checkpoint keeps advancing.
        if self._is_startup_history(event):
            self._inbound_suppressed_stale += 1
            self.ctx.logger.debug(
                "MatrixAdapter %s: suppressing pre-startup event from %s "
                "(server_timestamp=%s)",
                self.adapter_id,
                sender,
                event.get("server_timestamp"),
            )
            return

        # Startup history suppression: before the first successful sync,
        # inbound timeline events are considered backlog / history and are
        # dropped.  This check must happen before self-message suppression
        # so that pre-live self-messages are counted as startup-suppressed,
        # not self-suppressed.
        if (
            provenance is None
            and self._session is not None
            and not self._session.is_live
        ):
            self._inbound_suppressed_startup += 1
            self.ctx.logger.debug(
                "MatrixAdapter %s: suppressing startup backlog event from %s",
                self.adapter_id,
                sender,
            )
            return

        # Self-message suppression: skip events sent by our own user.
        if sender == self._config.user_id:
            self._inbound_suppressed_self += 1
            self.ctx.logger.debug(
                "MatrixAdapter %s: suppressing self-message from %s",
                self.adapter_id,
                sender,
            )
            return

        # Peer-relay trust gate: this adapter trusts no other relays or
        # bridges unless they are listed in trusted_relays.  Detection is a
        # raw content-namespace membership test placed BEFORE decode, so a
        # malformed or unsupported envelope can never pass through as
        # ordinary text.  Ordinary Matrix messages without the namespace are
        # never gated, in any configuration.  A plain return, never a raise,
        # so the SDK consumes the event and the durable sync checkpoint
        # keeps advancing.
        source = event.get("source")
        source = source if isinstance(source, dict) else {}
        event_type = event.get("event_type")
        if not isinstance(event_type, str) or not event_type.strip():
            event_type = source.get("type")
        relation = extract_matrix_relation(source, event_type)
        claims = tuple(
            layer
            for layer in matrix_content_layers(source, relation)
            if carries_medre_content(layer)
        )
        relay_metadata: dict[str, object] | None = None
        if claims:
            event_id = str(event.get("event_id", "") or "")
            if sender not in self._trusted_relays:
                self._inbound_filtered_untrusted_relay += 1
                if self._relay_claim_warnings.should_warn(
                    sender, "untrusted", self._clock()
                ):
                    self.ctx.logger.warning(
                        "MatrixAdapter %s: dropped MEDRE envelope from untrusted "
                        "sender %s in room %s (event %s); claimed provenance is "
                        "not authenticated. Add the exact Matrix user ID %s to "
                        "trusted_relays to accept relay traffic from this peer",
                        self.adapter_id,
                        sender,
                        room_id,
                        event_id,
                        sender,
                    )
                else:
                    self.ctx.logger.debug(
                        "MatrixAdapter %s: dropped repeated untrusted MEDRE "
                        "envelope from sender %s in room %s (event %s)",
                        self.adapter_id,
                        sender,
                        room_id,
                        event_id,
                    )
                return
            try:
                # Validate every claim, including one shadowed by a replacement.
                # Only the final (effective) claim participates in the loop hint.
                for claim in claims:
                    relay_metadata = matrix_relay_metadata(claim)
                    if relay_metadata is None:
                        break
                coherent = relay_metadata is not None
            except Exception:
                # Hostile wire content must fail closed into the drop path,
                # never break the sync callback; exception text can contain
                # attacker-supplied data and is never logged.
                coherent = False
            if not coherent:
                self._inbound_filtered_invalid_relay_envelope += 1
                if self._relay_claim_warnings.should_warn(
                    sender, "invalid", self._clock()
                ):
                    self.ctx.logger.warning(
                        "MatrixAdapter %s: dropped malformed or unsupported "
                        "MEDRE envelope from trusted sender %s in room %s "
                        "(event %s); check the peer relay's version",
                        self.adapter_id,
                        sender,
                        room_id,
                        event_id,
                    )
                else:
                    self.ctx.logger.debug(
                        "MatrixAdapter %s: dropped repeated invalid MEDRE "
                        "envelope from sender %s in room %s (event %s)",
                        self.adapter_id,
                        sender,
                        room_id,
                        event_id,
                    )
                return

        try:
            canonical = self._codec.decode(event, room_id=room_id)

            # MEDRE-origin loop hint suppression: if the event carries a
            # MEDRE envelope whose source_adapter matches this adapter,
            # skip publishing to prevent echo loops.  The hint is only an
            # unauthenticated claim, so it suppresses solely when the wire
            # sender is this adapter's own account or a listed trusted
            # peer — a forged hint from an unlisted sender cannot cause a
            # silent drop (the gate has already dropped that sender's
            # envelope-carrying message before decode).
            envelope = (
                relay_metadata.get("medre_envelope")
                if relay_metadata is not None
                else None
            )
            if (
                isinstance(envelope, dict)
                and envelope.get("source_adapter") == self.adapter_id
            ):
                self._inbound_suppressed_envelope += 1
                self.ctx.logger.debug(
                    "MatrixAdapter %s: suppressing MEDRE-origin event "
                    "from same adapter",
                    self.adapter_id,
                )
                return

            if provenance is None:
                await self.publish_inbound(canonical)
                self._inbound_published += 1
            else:
                canonical, attachment_content = await self._prepare_inbound_attachment(
                    event, canonical, provenance
                )
                result = await self.admit_inbound(
                    canonical, provenance, attachment=attachment_content
                )
                if result.created:
                    self._inbound_published += 1
                else:
                    self._inbound_duplicate_admissions += 1
                    self.ctx.logger.debug(
                        "MatrixAdapter %s: duplicate durable admission mapped to %s",
                        self.adapter_id,
                        result.event_id,
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            if provenance is not None:
                raise
            if self.ctx is not None:
                self.ctx.logger.exception(
                    "MatrixAdapter %s: error processing inbound event",
                    self.adapter_id,
                )

    # -- Inbound attachment acquisition --------------------------------------

    @staticmethod
    def _event_with_attachment_payload(
        canonical: Any, descriptor_payload: dict[str, object]
    ) -> Any:
        """Return a copy of *canonical* carrying *descriptor_payload*."""
        return _msgspec_structs.replace(
            canonical,
            payload={
                **canonical.payload,
                ATTACHMENT_PAYLOAD_KEY: descriptor_payload,
            },
        )

    @staticmethod
    def _native_media_projection(canonical: Any) -> dict[str, Any] | None:
        """Return the Matrix native media projection, if any."""
        metadata = canonical.metadata
        if metadata is None or metadata.native is None:
            return None
        matrix_ns = metadata.native.data.get("matrix")
        if not isinstance(matrix_ns, dict):
            return None
        media = matrix_ns.get("media")
        return media if isinstance(media, dict) else None

    async def _prepare_inbound_attachment(
        self,
        native_event: dict[str, Any],
        canonical: Any,
        provenance: IngressProvenance,
    ) -> tuple[Any, InboundAttachmentContent | None]:
        """Decide and acquire inbound attachment bytes before admission.

        Decision order (zero network until every gate passes):

        1. Not a ``message.file`` event, or no native media projection →
           untouched event, no descriptor.
        2. Attachment policy disabled (or no seam) → descriptor-only
           admission with ``policy_disabled``.
        3. No durable admission callable → ``not_retained``.
        4. History provenance → ``history_suppressed`` (startup backlog is
           suppressed earlier, before decode).
        5. Malformed/missing locator → ``malformed_source``.
        6. Otherwise: bounded authenticated download under one transfer
           permit and the policy deadline; encrypted sources are verified
           (structure + ciphertext SHA-256) and decrypted with the pinned
           SDK before admission.  Success yields the declared descriptor
           plus ``InboundAttachmentContent`` for atomic core admission.

        Permanent media problems admit the event descriptor-only with the
        stable reason — the sync cursor keeps advancing.  Transient
        failures (network, timeouts, permit contention) keep the native event
        pending through Matrix durable-sync ownership.  The retry budget is
        keyed by native room/event identity and persisted by the session; after
        three transient acquisition failures the event is admitted descriptor-
        only as ``fetch_exhausted`` so one unavailable object cannot block
        admission forever.
        """
        if canonical.event_kind != EventKind.MESSAGE_FILE:
            return canonical, None
        media = self._native_media_projection(canonical)
        declared = attachment_candidate_from_matrix_media(media)
        if declared is None:
            return canonical, None

        seam = self.ctx.attachments if self.ctx is not None else None
        if seam is None or not seam.policy.enabled:
            self._inbound_attachment_unavailable += 1
            return (
                self._event_with_attachment_payload(
                    canonical, declared.with_unavailable("policy_disabled").to_payload()
                ),
                None,
            )
        if self.ctx is None or self.ctx.admit_inbound is None:
            self._inbound_attachment_unavailable += 1
            return (
                self._event_with_attachment_payload(
                    canonical, declared.with_unavailable("not_retained").to_payload()
                ),
                None,
            )
        if provenance == "history":
            self._inbound_attachment_unavailable += 1
            return (
                self._event_with_attachment_payload(
                    canonical,
                    declared.with_unavailable("history_suppressed").to_payload(),
                ),
                None,
            )
        locator = media.get("mxc_uri") if media is not None else None
        encrypted = bool(media.get("encrypted")) if media is not None else False
        if not isinstance(locator, str) or not locator:
            self._inbound_attachment_unavailable += 1
            return (
                self._event_with_attachment_payload(
                    canonical,
                    declared.with_unavailable("malformed_source").to_payload(),
                ),
                None,
            )
        if self._session is None:
            self._inbound_attachment_unavailable += 1
            return (
                self._event_with_attachment_payload(
                    canonical, declared.with_unavailable("not_retained").to_payload()
                ),
                None,
            )

        timeout = float(seam.policy.transfer_timeout_seconds)
        try:
            async with seam.permits.acquire():
                data = await asyncio.wait_for(
                    self._session.download_media(
                        mxc=locator,
                        max_bytes=seam.policy.max_attachment_bytes,
                        timeout_seconds=timeout,
                    ),
                    timeout=timeout,
                )
                if encrypted:
                    source = native_event.get("source") or {}
                    content = source.get("content") or {}
                    file_info = content.get("file")
                    data = await asyncio.to_thread(
                        self._session.decrypt_media_attachment,
                        ciphertext=data,
                        file_info=file_info,
                    )
        except MatrixMediaUnavailableError as exc:
            self._inbound_attachment_unavailable += 1
            if self.ctx is not None:
                self.ctx.logger.debug(
                    "MatrixAdapter %s: attachment %s unavailable (%s)",
                    self.adapter_id,
                    canonical.event_id,
                    exc.reason,
                )
            return (
                self._event_with_attachment_payload(
                    canonical, declared.with_unavailable(exc.reason).to_payload()
                ),
                None,
            )
        except AttachmentTransferPermitTimeoutError as exc:
            return self._defer_or_exhaust_attachment_fetch(
                native_event,
                canonical,
                declared,
                f"attachment permit acquisition: {exc}",
                exc,
            )
        except asyncio.TimeoutError as exc:
            return self._defer_or_exhaust_attachment_fetch(
                native_event, canonical, declared, "attachment fetch timed out", exc
            )
        except MatrixMediaTransientError as exc:
            return self._defer_or_exhaust_attachment_fetch(
                native_event,
                canonical,
                declared,
                f"attachment fetch transient failure: {exc}",
                exc,
            )
        except MatrixConnectionError as exc:
            return self._defer_or_exhaust_attachment_fetch(
                native_event,
                canonical,
                declared,
                f"attachment fetch connection failure: {exc}",
                exc,
            )
        except OSError as exc:
            return self._defer_or_exhaust_attachment_fetch(
                native_event,
                canonical,
                declared,
                f"attachment fetch network failure: {exc}",
                exc,
            )

        self._inbound_attachment_retained += 1
        return (
            self._event_with_attachment_payload(
                canonical, declared.to_declared_payload()
            ),
            InboundAttachmentContent(data=data, declared_size=declared.size_bytes),
        )

    def _defer_or_exhaust_attachment_fetch(
        self,
        native_event: dict[str, Any],
        canonical: Any,
        declared: Any,
        reason: str,
        exc: BaseException,
    ) -> tuple[Any, None]:
        """Defer a transient fetch or admit unavailable after its durable budget."""
        raw_count = native_event.get(MATRIX_ATTACHMENT_FETCH_DEFERRAL_COUNT_KEY, 0)
        prior_count = (
            raw_count
            if (
                isinstance(raw_count, int)
                and not isinstance(raw_count, bool)
                and raw_count >= 0
            )
            else 0
        )
        if prior_count >= MATRIX_ATTACHMENT_FETCH_MAX_DEFERRALS - 1:
            self._inbound_attachment_unavailable += 1
            if self.ctx is not None:
                self.ctx.logger.warning(
                    "MatrixAdapter %s: attachment fetch retry budget exhausted",
                    self.adapter_id,
                )
            return (
                self._event_with_attachment_payload(
                    canonical, declared.with_unavailable("fetch_exhausted").to_payload()
                ),
                None,
            )
        self._inbound_attachment_deferred += 1
        raise MatrixAttachmentFetchDeferredError(canonical.event_id, (reason,)) from exc

    # -- Codec access -------------------------------------------------------

    def get_codec(self) -> MatrixCodec:
        """Return the adapter's codec.

        Returns
        -------
        MatrixCodec
            The codec instance.
        """
        return self._codec

    # -- Diagnostics --------------------------------------------------------

    def diagnostics(self) -> dict[str, Any]:
        """Return a dict of adapter diagnostics (no secrets).

        Includes session diagnostics plus adapter-level fields.
        No access tokens, room keys, session IDs, user secrets,
        or room-name dumps.  ``trusted_relay_count`` reports only how
        many peer relays are configured, never their user IDs.
        ``inbound_suppressed_envelope`` counts own-adapter envelopes
        suppressed from this adapter's own account or a listed peer —
        a forged hint from an unlisted sender never reaches this
        counter, because the trust gate drops that sender first.
        """
        if self._session is not None:
            diag = self._session.diagnostics()
            return {
                "connected": diag.connected,
                "health": self._last_health,
                "health_reasons": self._health_reasons,
                "mode": "live",
                "logged_in": diag.logged_in,
                "sync_task_running": diag.sync_task_running,
                "last_sync_error": (
                    str(diag.last_sync_error) if diag.last_sync_error else None
                ),
                # alias: matches spec common-key name for cross-adapter tooling
                "last_error": (
                    str(diag.last_sync_error) if diag.last_sync_error else None
                ),
                "store_path_configured": diag.store_path_configured,
                "device_id_configured": diag.device_id_configured,
                "encryption_mode": diag.encryption_mode,
                "verification_policy": self._config.verification_policy,
                "crypto_enabled": diag.crypto_enabled,
                "last_crypto_error": diag.last_crypto_error,
                "encrypted_room_seen": diag.encrypted_room_seen,
                "undecryptable_event_count": diag.undecryptable_event_count,
                "megolm_recovery_attempts": diag.megolm_recovery_attempts,
                "megolm_recovery_successes": diag.megolm_recovery_successes,
                "megolm_recovery_failures": diag.megolm_recovery_failures,
                "megolm_recovery_rate_limited": diag.megolm_recovery_rate_limited,
                "megolm_recovery_inflight_rejected": (
                    diag.megolm_recovery_inflight_rejected
                ),
                "megolm_recovery_inflight": diag.megolm_recovery_inflight,
                # Sync recovery
                "sync_running": diag.sync_running,
                "reconnecting": diag.reconnecting,
                "reconnect_attempts": diag.reconnect_attempts,
                "stale_sync_recoveries": diag.stale_sync_recoveries,
                "last_stale_sync_at": diag.last_stale_sync_at,
                "last_successful_sync": diag.last_successful_sync,
                "checkpoint_owned_by_medre": diag.checkpoint_owned_by_medre,
                "committed_checkpoint_present": diag.committed_checkpoint_present,
                "classic_ack_deferrals": diag.classic_ack_deferrals,
                "recovered_event_count": diag.recovered_event_count,
                "history_event_count": diag.history_event_count,
                "recovery_abandoned_room_count": (diag.recovery_abandoned_room_count),
                "recovery_last_abandonment": diag.recovery_last_abandonment,
                # Crypto-store continuity
                "crypto_store_loaded": diag.crypto_store_loaded,
                # E2EE key management diagnostics
                "olm_loaded": diag.olm_loaded,
                "store_loaded": diag.store_loaded,
                "device_keys_uploaded": diag.device_keys_uploaded,
                "key_query_needed": diag.key_query_needed,
                "device_id_in_use": diag.device_id_in_use,
                "store_path_exists": diag.store_path_exists,
                "initial_sync_completed": diag.initial_sync_completed,
                # Own-device cross-signing (separate from peer-device trust)
                "cross_signing_provider_supported": (
                    diag.cross_signing_provider_supported
                ),
                "cross_signing_local_identity_present": (
                    diag.cross_signing_local_identity_present
                ),
                "cross_signing_server_identity_present": (
                    diag.cross_signing_server_identity_present
                ),
                "cross_signing_current_device_self_signed": (
                    diag.cross_signing_current_device_self_signed
                ),
                "cross_signing_chain_status": diag.cross_signing_chain_status,
                "cross_signing_repair_required": (diag.cross_signing_repair_required),
                "cross_signing_reset_required": diag.cross_signing_reset_required,
                "cross_signing_last_failure_category": (
                    diag.cross_signing_last_failure_category
                ),
                # Room counts (no room IDs)
                "encrypted_room_count": diag.encrypted_room_count,
                "plaintext_room_count": diag.plaintext_room_count,
                # Delivery / server-directed rate-limit stats
                "transient_delivery_failures": self._transient_delivery_failures,
                "permanent_delivery_failures": self._permanent_delivery_failures,
                "outbound_rate_limit_events": self._outbound_rate_limit_events,
                "outbound_cooldown_deferrals": self._outbound_cooldown_deferrals,
                "outbound_cooldown_remaining_seconds": (
                    self._outbound_cooldown_remaining()
                ),
                # Opt-in peer-device authorization refusals
                "peer_device_trust_strict_refusals": (
                    self._peer_device_trust_strict_refusals
                ),
                # Inbound diagnostics counters
                "inbound_published": self._inbound_published,
                "inbound_duplicate_admissions": self._inbound_duplicate_admissions,
                "inbound_suppressed_self": self._inbound_suppressed_self,
                "inbound_suppressed_envelope": self._inbound_suppressed_envelope,
                "inbound_filtered_allowlist": self._inbound_filtered_allowlist,
                "inbound_filtered_encryption_policy": (
                    self._inbound_filtered_encryption_policy
                ),
                "inbound_suppressed_startup": self._inbound_suppressed_startup,
                "inbound_suppressed_stale": self._inbound_suppressed_stale,
                # Peer-relay trust gate (counts only; never relay IDs)
                "trusted_relay_count": len(self._config.trusted_relays),
                "inbound_filtered_untrusted_relay": (
                    self._inbound_filtered_untrusted_relay
                ),
                "inbound_filtered_invalid_relay_envelope": (
                    self._inbound_filtered_invalid_relay_envelope
                ),
                # Attachment transfer diagnostics
                "inbound_attachment_retained": self._inbound_attachment_retained,
                "inbound_attachment_unavailable": (
                    self._inbound_attachment_unavailable
                ),
                "inbound_attachment_deferred": self._inbound_attachment_deferred,
                "outbound_attachment_transfers": self._outbound_attachment_transfers,
            }
        return {
            "connected": False,
            "health": self._last_health,
            "health_reasons": self._health_reasons,
            "mode": "live",
            "logged_in": False,
            "sync_task_running": False,
            "last_sync_error": None,
            "last_error": None,
            "store_path_configured": self._config.store_path is not None,
            "device_id_configured": self._config.device_id is not None,
            "encryption_mode": self._config.encryption_mode,
            "verification_policy": self._config.verification_policy,
            "crypto_enabled": False,
            "last_crypto_error": None,
            "encrypted_room_seen": False,
            "undecryptable_event_count": 0,
            "megolm_recovery_attempts": 0,
            "megolm_recovery_successes": 0,
            "megolm_recovery_failures": 0,
            "megolm_recovery_rate_limited": 0,
            "megolm_recovery_inflight_rejected": 0,
            "megolm_recovery_inflight": 0,
            # Sync recovery
            "sync_running": False,
            "reconnecting": False,
            "reconnect_attempts": 0,
            "stale_sync_recoveries": 0,
            "last_stale_sync_at": None,
            "last_successful_sync": None,
            "checkpoint_owned_by_medre": False,
            "committed_checkpoint_present": False,
            "classic_ack_deferrals": 0,
            "recovered_event_count": 0,
            "history_event_count": 0,
            "recovery_abandoned_room_count": 0,
            "recovery_last_abandonment": None,
            # Crypto-store continuity
            "crypto_store_loaded": False,
            # E2EE key management diagnostics
            "olm_loaded": False,
            "store_loaded": False,
            "device_keys_uploaded": False,
            "key_query_needed": False,
            "device_id_in_use": None,
            "store_path_exists": False,
            "initial_sync_completed": False,
            # Own-device cross-signing (separate from peer-device trust)
            "cross_signing_provider_supported": False,
            "cross_signing_local_identity_present": False,
            "cross_signing_server_identity_present": None,
            "cross_signing_current_device_self_signed": None,
            "cross_signing_chain_status": "unchecked",
            "cross_signing_repair_required": False,
            "cross_signing_reset_required": False,
            "cross_signing_last_failure_category": None,
            # Room counts
            "encrypted_room_count": 0,
            "plaintext_room_count": 0,
            # Delivery / server-directed rate-limit stats
            "transient_delivery_failures": self._transient_delivery_failures,
            "permanent_delivery_failures": self._permanent_delivery_failures,
            "outbound_rate_limit_events": self._outbound_rate_limit_events,
            "outbound_cooldown_deferrals": self._outbound_cooldown_deferrals,
            "outbound_cooldown_remaining_seconds": (
                self._outbound_cooldown_remaining()
            ),
            # Opt-in peer-device authorization refusals
            "peer_device_trust_strict_refusals": (
                self._peer_device_trust_strict_refusals
            ),
            # Inbound diagnostics counters
            "inbound_published": self._inbound_published,
            "inbound_duplicate_admissions": self._inbound_duplicate_admissions,
            "inbound_suppressed_self": self._inbound_suppressed_self,
            "inbound_suppressed_envelope": self._inbound_suppressed_envelope,
            "inbound_filtered_allowlist": self._inbound_filtered_allowlist,
            "inbound_filtered_encryption_policy": (
                self._inbound_filtered_encryption_policy
            ),
            "inbound_suppressed_startup": self._inbound_suppressed_startup,
            "inbound_suppressed_stale": self._inbound_suppressed_stale,
            # Peer-relay trust gate (counts only; never relay IDs)
            "trusted_relay_count": len(self._config.trusted_relays),
            "inbound_filtered_untrusted_relay": (
                self._inbound_filtered_untrusted_relay
            ),
            "inbound_filtered_invalid_relay_envelope": (
                self._inbound_filtered_invalid_relay_envelope
            ),
            # Attachment transfer diagnostics
            "inbound_attachment_retained": self._inbound_attachment_retained,
            "inbound_attachment_unavailable": self._inbound_attachment_unavailable,
            "inbound_attachment_deferred": self._inbound_attachment_deferred,
            "outbound_attachment_transfers": self._outbound_attachment_transfers,
        }
