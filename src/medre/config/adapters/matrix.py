"""Matrix adapter configuration.

:class:`MatrixConfig` is a frozen dataclass that holds all settings
required to connect to a Matrix homeserver.  Use :meth:`MatrixConfig.validate`
to verify the configuration before passing it to :class:`MatrixAdapter`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Literal

from medre.core.rendering.attribution import validate_relay_prefix

from medre.config.adapters.matrix_errors import MatrixConfigError

__all__ = ["MatrixConfig"]


EncryptionMode = Literal["plaintext", "e2ee_required", "e2ee_optional"]
_VALID_ENCRYPTION_MODES: frozenset[str] = frozenset(
    {"plaintext", "e2ee_required", "e2ee_optional"}
)

VerificationPolicy = Literal["permissive", "strict"]
_VALID_VERIFICATION_POLICIES: frozenset[str] = frozenset({"permissive", "strict"})

MetadataEmbeddingMode = Literal["off", "minimal", "safe", "full"]
_VALID_METADATA_EMBEDDING_MODES: frozenset[str] = frozenset(
    {"off", "minimal", "safe", "full"}
)


class _OAuthSidecarToken(str):
    """Credential text whose renewal authority came from sidecar fallback.

    Keeping provenance on the value preserves it through configuration copies,
    but replacing the token with an explicit override discards that authority.
    """


@dataclass(frozen=True)
class MatrixConfig:
    """Immutable configuration for a :class:`~medre.adapters.matrix.adapter.MatrixAdapter`.

    Attributes
    ----------
    adapter_id:
        Unique identifier for this adapter instance.
    homeserver:
        Matrix homeserver URL (must start with ``"http://"`` or
        ``"https://"``).
    user_id:
        Fully-qualified Matrix user ID (must start with ``"@"``).
    device_id:
        **Internal** — not operator-facing.  The adapter session
        discovers the device ID via ``whoami()`` on login when needed.
        Only set this when the caller already knows the device ID
        (e.g. live test harnesses).
    access_token:
        Access token for authentication.
    room_allowlist:
        Optional set of room IDs to accept messages from.  ``None``
        means all rooms are accepted.
    trusted_relays:
        Exact Matrix user IDs of peer relays and bridges whose messages
        may carry the reserved MEDRE envelope (``content.medre``).
        The empty tuple (default) trusts no peer: any allowlisted
        message carrying the envelope is dropped when its sender is
        not listed.  Entries must start with ``"@"``, contain
        ``":"``, and contain no whitespace or ``"*"``; membership is
        exact string equality with the wire sender (no case folding,
        no wildcards).  Listing a relay grants it passage through the
        gate only — an embedded claim never gains authority.
    metadata_embedding_mode:
        How metadata is embedded in messages.  Defaults to ``"safe"``.
    store_path:
        **Internal** — not operator-facing.  The runtime derives a
        default store path under the resolved state directory
        (``{state}/adapters/{adapter_id}/matrix/store``).  Only set this for
        test harnesses that need explicit control.
    sync_timeout_ms:
        Timeout in milliseconds for long-polling sync requests.
    initial_sync_timeout_seconds:
        Maximum startup wait for the first acknowledged sync, after room joins.
        ``0`` disables the wait; expiry retains degraded health and live recovery.
    sync_stale_timeout_seconds:
        Maximum seconds without durable Classic Sync progress before the
        current sync loop is recycled. ``0`` disables active stale-sync
        recovery.
    startup_backlog_suppress_seconds:
        Seconds of tolerance before the adapter start baseline: inbound
        events whose origin server timestamp predates the baseline by more
        than this window are startup history and never forward, whichever
        path delivered them. The window covers homeserver federation lag
        and minor clock drift. ``0`` disables the suppression.
    megolm_key_request_rate_limit_per_minute:
        Maximum missing-room-key to-device request attempts admitted in a
        rolling minute, including retries.
    megolm_key_request_max_inflight:
        Maximum concurrent detached missing-room-key recovery tasks.
    encryption_mode:
        Encryption policy: ``"e2ee_required"`` (default), ``"plaintext"``,
        or ``"e2ee_optional"``.  ``"e2ee_required"`` fails startup closed
        when the crypto backend or its store is unavailable; unencrypted
        rooms keep working unless ``require_encrypted_rooms`` is ``True``.
    verification_policy:
        Peer-device trust policy for encrypted sends.  ``"permissive"``
        (default) preserves normal encrypted delivery without querying
        peer trust or logging routine trust-gap warnings.
        ``"strict"`` refuses the send at the encrypted-send authorization
        point with a retryable, actionable error naming the offending
        devices and the verification remedy.  The adapter never
        auto-verifies peer devices.  The policy applies only to encrypted
        sends (crypto active and the room established as encrypted);
        plaintext delivery and ephemeral typing are out of scope.
    require_encrypted_rooms:
        When ``True``, the adapter should only operate in encrypted
        rooms.  Invalid with ``encryption_mode="plaintext"``.
    auto_join_rooms:
        Tuple of canonical Matrix room IDs (starting with ``"!"``)
        that the adapter should automatically join on startup.
        The runtime builder derives this from route configuration;
        it can also be set explicitly by the operator.
    """

    adapter_id: str
    homeserver: str
    user_id: str
    device_id: str | None = None
    access_token: str = ""
    room_allowlist: set[str] | None = None
    trusted_relays: tuple[str, ...] = ()
    metadata_embedding_mode: MetadataEmbeddingMode = "safe"
    store_path: str | None = None
    sync_timeout_ms: int = 30000
    initial_sync_timeout_seconds: float = 45.0
    sync_stale_timeout_seconds: float = 300.0
    startup_backlog_suppress_seconds: float = 60.0
    megolm_key_request_rate_limit_per_minute: int = 30
    megolm_key_request_max_inflight: int = 4
    encryption_mode: str = "e2ee_required"
    verification_policy: str = "permissive"
    require_encrypted_rooms: bool = False
    auto_join_rooms: tuple[str, ...] = ()
    origin_label: str = ""
    relay_prefix: str | None = None

    @property
    def oauth_sidecar_token(self) -> bool:
        """Whether the current token was supplied by managed OAuth fallback."""
        return isinstance(self.access_token, _OAuthSidecarToken)

    def validate(self) -> MatrixConfig:
        """Validate the configuration and return it for chaining.

        If ``homeserver``, ``user_id``, or ``access_token`` are empty in
        this config, the sidecar credentials file
        (``~/.config/medre/credentials/matrix.json``) is consulted as a
        fallback before raising a validation error.

        Raises
        ------
        MatrixConfigError
            If any required field is missing or malformed and no
            sidecar fallback is available.
        """
        resolved = self._apply_sidecar_fallback()
        return resolved._validate_fields()

    def _apply_sidecar_fallback(self) -> MatrixConfig:
        """Return a new config with empty credential fields filled from sidecar.

        If none of ``homeserver``, ``user_id``, or ``access_token`` are
        empty, returns *self* unchanged.  Otherwise loads the sidecar
        JSON and applies any missing values it contains.
        """
        needs_homeserver = not (
            isinstance(self.homeserver, str) and self.homeserver.strip()
        )
        needs_user_id = not (isinstance(self.user_id, str) and self.user_id.strip())
        needs_access_token = not (
            isinstance(self.access_token, str) and self.access_token.strip()
        )

        if not (needs_homeserver or needs_user_id or needs_access_token):
            return self

        # Import from config-owned credential helpers (not from adapters).
        from medre.config.adapters.matrix_credentials import load_credentials_json

        creds = load_credentials_json()
        if creds is None:
            return self

        # Values come straight from the credentials sidecar JSON, so the
        # keyword bag stays dynamically typed for ``dataclasses.replace``.
        overrides: dict[str, Any] = {}
        if needs_homeserver and creds.get("homeserver"):
            overrides["homeserver"] = creds["homeserver"]
        if needs_user_id and creds.get("user_id"):
            overrides["user_id"] = creds["user_id"]
        if needs_access_token and creds.get("access_token"):
            overrides["access_token"] = creds["access_token"]
            if creds.get("auth_type") == "oauth" and isinstance(
                creds["access_token"], str
            ):
                overrides["access_token"] = _OAuthSidecarToken(creds["access_token"])

        if self.device_id is None:
            device_id_val = creds.get("device_id")
            if device_id_val:
                overrides["device_id"] = device_id_val

        if not overrides:
            return self

        return replace(self, **overrides)

    def _validate_fields(self) -> MatrixConfig:
        """Pure validation of already-resolved field values."""
        if not isinstance(self.homeserver, str) or not self.homeserver.strip():
            raise MatrixConfigError("homeserver must be a non-empty string")
        if not (
            self.homeserver.startswith("http://")
            or self.homeserver.startswith("https://")
        ):
            raise MatrixConfigError(
                f"homeserver must start with 'http://' or 'https://', "
                f"got {self.homeserver!r}"
            )
        if not isinstance(self.user_id, str) or not self.user_id.strip():
            raise MatrixConfigError("user_id must be a non-empty string")
        if not self.user_id.startswith("@"):
            raise MatrixConfigError(
                f"user_id must start with '@', got {self.user_id!r}"
            )
        if not isinstance(self.access_token, str) or not self.access_token.strip():
            raise MatrixConfigError("access_token must be non-empty")
        # Validate room allowlist entries if provided.
        if self.room_allowlist is not None:
            for entry in self.room_allowlist:
                if not isinstance(entry, str) or not entry.strip():
                    raise MatrixConfigError(
                        "room_allowlist entries must be non-empty strings"
                    )

        # Validate trusted_relays entries: exact Matrix user IDs, matched
        # against the wire sender with no case folding or wildcards.
        if not isinstance(self.trusted_relays, tuple):
            raise MatrixConfigError("trusted_relays must be a tuple")
        seen_relays: set[str] = set()
        for entry in self.trusted_relays:
            if (
                not isinstance(entry, str)
                or not entry.startswith("@")
                or not entry[1:].partition(":")[0]
                or not entry.partition(":")[2]
                or any(character.isspace() for character in entry)
                or "*" in entry
            ):
                raise MatrixConfigError(
                    "trusted_relays entries must be exact Matrix user IDs "
                    "(starting with '@', containing ':', without whitespace "
                    f"or '*'), got {entry!r}"
                )
            if entry in seen_relays:
                raise MatrixConfigError(
                    f"trusted_relays entries must be unique, got {entry!r} twice"
                )
            seen_relays.add(entry)

        # Validate auto_join_rooms entries.
        if not isinstance(self.auto_join_rooms, tuple):
            raise MatrixConfigError("auto_join_rooms must be a tuple")
        for entry in self.auto_join_rooms:
            if not isinstance(entry, str) or not entry.strip():
                raise MatrixConfigError(
                    "auto_join_rooms entries must be non-empty strings"
                )
            # Room version 12 omits the domain. Treat both ID forms as
            # opaque strings; the homeserver validates their room version.
            if not entry.startswith("!") or len(entry) == 1:
                raise MatrixConfigError(
                    f"auto_join_rooms entries must be room IDs starting "
                    f"with '!' followed by an opaque identifier, got {entry!r}",
                )

        # --- Encryption-mode validation ---
        if self.encryption_mode not in _VALID_ENCRYPTION_MODES:
            raise MatrixConfigError(
                f"encryption_mode must be one of "
                f"{sorted(_VALID_ENCRYPTION_MODES)}, "
                f"got {self.encryption_mode!r}"
            )

        # --- metadata_embedding_mode validation ---
        # Case-sensitive against the schema-declared enum so a typo
        # ("sfae") or different casing ("SAFE") fails loudly at load time
        # instead of silently passing through to renderer behaviour.
        if self.metadata_embedding_mode not in _VALID_METADATA_EMBEDDING_MODES:
            raise MatrixConfigError(
                f"metadata_embedding_mode must be one of "
                f"{sorted(_VALID_METADATA_EMBEDDING_MODES)}, "
                f"got {self.metadata_embedding_mode!r}"
            )

        # --- verification_policy validation ---
        # Same case-sensitive enum discipline as the other policy modes.
        if not isinstance(self.verification_policy, str):
            raise MatrixConfigError("verification_policy must be a string")
        if self.verification_policy not in _VALID_VERIFICATION_POLICIES:
            raise MatrixConfigError(
                f"verification_policy must be one of "
                f"{sorted(_VALID_VERIFICATION_POLICIES)}, "
                f"got {self.verification_policy!r}"
            )

        if self.encryption_mode == "e2ee_required":
            pass  # device_id and store_path are derived internally
            # by the adapter session (whoami() + state dir convention).

        if self.require_encrypted_rooms and self.encryption_mode == "plaintext":
            raise MatrixConfigError(
                "require_encrypted_rooms=True is invalid with "
                "encryption_mode='plaintext'"
            )

        # --- Runtime supervision ---
        if (
            isinstance(self.sync_timeout_ms, bool)
            or not isinstance(self.sync_timeout_ms, int)
            or self.sync_timeout_ms < 0
        ):
            raise MatrixConfigError("sync_timeout_ms must be an int >= 0")

        if (
            isinstance(self.initial_sync_timeout_seconds, bool)
            or not isinstance(self.initial_sync_timeout_seconds, (int, float))
            or not math.isfinite(self.initial_sync_timeout_seconds)
            or self.initial_sync_timeout_seconds < 0
        ):
            raise MatrixConfigError(
                "initial_sync_timeout_seconds must be finite and >= 0"
            )

        history_window = self.startup_backlog_suppress_seconds
        valid_history_window = False
        if not isinstance(history_window, bool) and isinstance(
            history_window, (int, float)
        ):
            try:
                valid_history_window = (
                    math.isfinite(history_window) and history_window >= 0
                )
            except OverflowError:
                pass  # An integer outside float range is not a usable window.
        if not valid_history_window:
            raise MatrixConfigError(
                "startup_backlog_suppress_seconds must be finite and >= 0"
            )

        if isinstance(self.sync_stale_timeout_seconds, bool) or not isinstance(
            self.sync_stale_timeout_seconds, (int, float)
        ):
            raise MatrixConfigError("sync_stale_timeout_seconds must be a number")
        stale_timeout = float(self.sync_stale_timeout_seconds)
        if not math.isfinite(stale_timeout) or stale_timeout < 0:
            raise MatrixConfigError(
                "sync_stale_timeout_seconds must be finite and >= 0"
            )
        if stale_timeout > 0:
            # mindroom-nio permits a sync request to run up to 15 seconds past
            # the requested long-poll timeout before its client-side timeout;
            # with the sync timeout disabled the 15-second grace still applies
            # as a floor so in-flight requests are not recycled mid-poll.
            minimum = (self.sync_timeout_ms / 1000.0) + 15.0
            if stale_timeout <= minimum:
                raise MatrixConfigError(
                    "sync_stale_timeout_seconds must exceed sync_timeout_ms/1000 "
                    "+ 15 seconds so healthy long-poll requests are not recycled"
                )

        for name, value in (
            (
                "megolm_key_request_rate_limit_per_minute",
                self.megolm_key_request_rate_limit_per_minute,
            ),
            ("megolm_key_request_max_inflight", self.megolm_key_request_max_inflight),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise MatrixConfigError(f"{name} must be a positive int")

        # --- origin_label ---
        if isinstance(self.origin_label, bool):
            raise MatrixConfigError("origin_label must be a str, got bool")
        if not isinstance(self.origin_label, str):
            raise MatrixConfigError(
                f"origin_label must be a str, "
                f"got {type(self.origin_label).__name__}"
            )

        # --- relay_prefix ---
        if isinstance(self.relay_prefix, bool):
            raise MatrixConfigError("relay_prefix must be a str or None, got bool")
        if self.relay_prefix is not None and not isinstance(self.relay_prefix, str):
            raise MatrixConfigError(
                f"relay_prefix must be a str or None, "
                f"got {type(self.relay_prefix).__name__}"
            )

        try:
            validate_relay_prefix(self.relay_prefix)
        except ValueError as exc:
            raise MatrixConfigError(str(exc)) from exc
        return self

    def __repr__(self) -> str:
        """Return a representation with access_token redacted."""
        token_preview = (
            self.access_token[:3] + "…" if len(self.access_token) > 3 else "***"
        )
        return (
            f"MatrixConfig(adapter_id={self.adapter_id!r}, "
            f"homeserver={self.homeserver!r}, "
            f"user_id={self.user_id!r}, "
            f"access_token={token_preview!r}, "
            f"encryption_mode={self.encryption_mode!r}, "
            f"verification_policy={self.verification_policy!r}, "
            f"room_allowlist={self.room_allowlist!r}, "
            f"auto_join_rooms={self.auto_join_rooms!r})"
        )
