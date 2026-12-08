"""Tests for MatrixConfig validation."""

from __future__ import annotations

import pytest

from medre.config.adapters.matrix import MatrixConfig
from medre.config.adapters.matrix_errors import MatrixConfigError


class TestMatrixConfig:
    """MatrixConfig validation logic."""

    @pytest.fixture(autouse=True)
    def _no_sidecar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Prevent sidecar credential file from interfering with validation tests."""
        monkeypatch.setattr(
            "medre.config.adapters.matrix_credentials.load_credentials_json",
            lambda: None,
        )

    def test_valid_config(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        # No exception raised
        config.validate()

    def test_valid_config_all_fields(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            device_id="DEVICE",
            access_token="s3cret",
            room_allowlist={"!room:example.com"},
            metadata_embedding_mode="safe",
            store_path="/tmp/nio",
            sync_timeout_ms=10000,
        )
        result = config.validate()
        assert result is config

    def test_invalid_homeserver_url(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="ftp://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        with pytest.raises(MatrixConfigError, match="homeserver"):
            config.validate()

    def test_invalid_user_id_format(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="bot:example.com",
            access_token="s3cret",
        )
        with pytest.raises(MatrixConfigError, match="user_id"):
            config.validate()

    def test_empty_access_token(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="",
        )
        with pytest.raises(MatrixConfigError, match="access_token"):
            config.validate()

    def test_room_allowlist_default_none(self) -> None:
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.room_allowlist is None

    def test_http_homeserver_supported(self) -> None:
        """http:// scheme is valid for local Synapse/Conduit."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="http://localhost:8008",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        config.validate()  # no error

    def test_blank_homeserver_rejected(self) -> None:
        """Blank/whitespace-only homeserver is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="  ",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        with pytest.raises(MatrixConfigError, match="homeserver"):
            config.validate()

    def test_empty_homeserver_rejected(self) -> None:
        """Empty string homeserver is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        with pytest.raises(MatrixConfigError, match="homeserver"):
            config.validate()

    def test_blank_user_id_rejected(self) -> None:
        """Blank/whitespace-only user_id is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="  ",
            access_token="s3cret",
        )
        with pytest.raises(MatrixConfigError, match="user_id"):
            config.validate()

    def test_whitespace_access_token_rejected(self) -> None:
        """Whitespace-only access_token is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="   ",
        )
        with pytest.raises(MatrixConfigError, match="access_token"):
            config.validate()

    def test_room_allowlist_with_blank_entry_rejected(self) -> None:
        """room_allowlist with a blank string entry is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            room_allowlist={"!valid:example.com", "  "},
        )
        with pytest.raises(MatrixConfigError, match="room_allowlist"):
            config.validate()

    def test_room_allowlist_with_non_string_entry_rejected(self) -> None:
        """room_allowlist with a non-string entry is rejected."""
        # Build a set containing a non-string entry to exercise
        # runtime validation.  Construct via a kwargs dict to avoid
        # a static type conflict on the mixed set literal.
        from typing import Any

        kwargs: dict[str, Any] = {
            "adapter_id": "matrix-1",
            "homeserver": "https://matrix.example.com",
            "user_id": "@bot:example.com",
            "access_token": "s3cret",
            "room_allowlist": {"!valid:example.com", 42},
        }
        config = MatrixConfig(**kwargs)
        with pytest.raises(MatrixConfigError, match="room_allowlist"):
            config.validate()

    def test_room_allowlist_valid_set_accepted(self) -> None:
        """Valid room_allowlist passes validation."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            room_allowlist={"!room1:example.com", "!room2:example.com"},
        )
        config.validate()  # no error


# ===================================================================
# Secret safety
# ===================================================================


class TestMatrixConfigSecretSafety:
    """access_token must not leak through repr or logs."""

    def test_repr_redacts_access_token(self) -> None:
        """__repr__ must not expose the full access_token."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="supersecret12345",
        )
        r = repr(config)
        assert "supersecret12345" not in r
        assert "access_token=" in r

    def test_repr_short_token_redacted(self) -> None:
        """Very short tokens are fully masked in repr."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="ab",
        )
        r = repr(config)
        assert "ab" not in r
        assert "***" in r

    def test_repr_shows_homeserver_and_user_id(self) -> None:
        """Non-sensitive fields are visible in repr."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="tok",
        )
        r = repr(config)
        assert "matrix.example.com" in r
        assert "@bot:example.com" in r


# ===================================================================
# encryption_mode field
# ===================================================================


class TestMatrixConfigEncryptionMode:
    """encryption_mode field defaults and validation."""

    def test_default_is_e2ee_required(self) -> None:
        """Default encryption_mode is 'e2ee_required'."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.encryption_mode == "e2ee_required"

    def test_validate_defaults_to_e2ee_required(self) -> None:
        """Validation keeps the e2ee_required default when the field is omitted."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.validate().encryption_mode == "e2ee_required"

    def test_explicit_plaintext_opt_out(self) -> None:
        """Setting encryption_mode='plaintext' keeps the previous behavior."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            encryption_mode="plaintext",
        )
        assert config.validate().encryption_mode == "plaintext"

    def test_explicit_e2ee_required(self) -> None:
        """Explicitly setting encryption_mode='e2ee_required'."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            encryption_mode="e2ee_required",
        )
        assert config.encryption_mode == "e2ee_required"

    def test_explicit_e2ee_optional(self) -> None:
        """Explicitly setting encryption_mode='e2ee_optional'."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            encryption_mode="e2ee_optional",
        )
        assert config.encryption_mode == "e2ee_optional"

    def test_invalid_mode_raises(self) -> None:
        """Invalid encryption_mode raises."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            encryption_mode="invalid",
        )
        with pytest.raises(MatrixConfigError, match="encryption_mode"):
            config.validate()


# ===================================================================
# metadata_embedding_mode field
# ===================================================================


class TestMatrixConfigMetadataEmbeddingMode:
    """metadata_embedding_mode field defaults and validation."""

    def test_default_is_safe(self) -> None:
        """Default metadata_embedding_mode is 'safe'."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.metadata_embedding_mode == "safe"

    @pytest.mark.parametrize(
        "mode",
        ["off", "minimal", "safe", "full"],
    )
    def test_valid_mode_accepted(self, mode: str) -> None:
        """All schema-declared enum values are accepted."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            metadata_embedding_mode=mode,
        )
        result = config.validate()
        assert result.metadata_embedding_mode == mode

    def test_invalid_mode_typo_rejected(self) -> None:
        """Transposition typo ('sfae') is rejected like other enums."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            metadata_embedding_mode="sfae",
        )
        with pytest.raises(MatrixConfigError, match="metadata_embedding_mode"):
            config.validate()

    def test_uppercase_variant_rejected(self) -> None:
        """Casing matters — 'SAFE' (upper) is rejected; only 'safe' (lower) accepted."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            metadata_embedding_mode="SAFE",
        )
        with pytest.raises(MatrixConfigError, match="metadata_embedding_mode"):
            config.validate()


# ===================================================================
# auto_join_rooms field
# ===================================================================


class TestMatrixConfigAutoJoinRooms:
    """auto_join_rooms field defaults and validation."""

    def test_default_is_empty_tuple(self) -> None:
        """Default auto_join_rooms is an empty tuple."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.auto_join_rooms == ()

    def test_valid_rooms_accepted(self) -> None:
        """Valid canonical room IDs pass validation."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            auto_join_rooms=("!room1:example.com", "!room2:example.com"),
        )
        result = config.validate()
        assert result.auto_join_rooms == ("!room1:example.com", "!room2:example.com")

    def test_non_bang_id_rejected(self) -> None:
        """auto_join_rooms entry not starting with '!' is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            auto_join_rooms=("#room:example.com",),
        )
        with pytest.raises(MatrixConfigError, match="auto_join_rooms"):
            config.validate()

    def test_empty_string_rejected(self) -> None:
        """Empty string in auto_join_rooms is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            auto_join_rooms=("",),
        )
        with pytest.raises(MatrixConfigError, match="auto_join_rooms"):
            config.validate()

    def test_non_tuple_rejected(self) -> None:
        """Non-tuple auto_join_rooms is rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            auto_join_rooms=["!room:example.com"],  # type: ignore[arg-type]
        )
        with pytest.raises(MatrixConfigError, match="auto_join_rooms must be a tuple"):
            config.validate()

    def test_preserves_room_allowlist(self) -> None:
        """Setting auto_join_rooms does not affect room_allowlist."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            room_allowlist={"!room1:example.com"},
            auto_join_rooms=("!room2:example.com",),
        )
        result = config.validate()
        assert result.room_allowlist == {"!room1:example.com"}
        assert result.auto_join_rooms == ("!room2:example.com",)

    def test_domainless_room_id_preserved(self) -> None:
        """Room version 12 IDs remain opaque, case-sensitive join targets."""
        room_id = "!oxblTbQ931bgE5qAulpBh0L4gct4InkjAR8S1QApEsI"
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            auto_join_rooms=(room_id,),
            room_allowlist={room_id},
        )
        result = config.validate()
        assert result.auto_join_rooms == (room_id,)
        assert result.room_allowlist == {room_id}


def test_auto_join_bare_sigil_rejected() -> None:
    """A room ID must have an opaque identifier after the sigil."""
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        auto_join_rooms=("!",),
    )
    with pytest.raises(MatrixConfigError, match="auto_join_rooms"):
        config.validate()


# ===================================================================
# trusted_relays field
# ===================================================================


class TestMatrixConfigTrustedRelays:
    """trusted_relays field defaults, validation, and uniqueness."""

    @pytest.fixture(autouse=True)
    def _no_sidecar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Prevent sidecar credential file from interfering with validation tests."""
        monkeypatch.setattr(
            "medre.config.adapters.matrix_credentials.load_credentials_json",
            lambda: None,
        )

    def _config(self, **overrides: object) -> MatrixConfig:
        values: dict[str, object] = {
            "adapter_id": "matrix-1",
            "homeserver": "https://matrix.example.com",
            "user_id": "@bot:example.com",
            "access_token": "s3cret",
        }
        values.update(overrides)
        return MatrixConfig(**values)  # type: ignore[arg-type]

    def test_default_trusts_no_relays(self) -> None:
        """Default trusted_relays is an empty tuple."""
        config = self._config()
        assert config.trusted_relays == ()
        config.validate()

    def test_valid_entries_accepted(self) -> None:
        """Exact Matrix user IDs are accepted and preserved in order."""
        config = self._config(
            trusted_relays=("@relay:example.org", "@bridge:example.com"),
        )
        result = config.validate()
        assert result.trusted_relays == ("@relay:example.org", "@bridge:example.com")

    def test_missing_sigil_rejected(self) -> None:
        """An entry not starting with '@' is rejected, naming the entry."""
        config = self._config(trusted_relays=("relay:example.org",))
        with pytest.raises(MatrixConfigError, match="relay:example.org"):
            config.validate()

    def test_missing_colon_rejected(self) -> None:
        """An entry without a ':' is rejected, naming the entry."""
        config = self._config(trusted_relays=("@relay",))
        with pytest.raises(MatrixConfigError, match="@relay"):
            config.validate()

    def test_whitespace_rejected(self) -> None:
        """An entry containing whitespace is rejected, naming the entry."""
        config = self._config(trusted_relays=("@relay bot:example.org",))
        with pytest.raises(MatrixConfigError, match="@relay bot:example.org"):
            config.validate()

    def test_wildcard_rejected(self) -> None:
        """An entry containing '*' is rejected; wildcards never match."""
        config = self._config(trusted_relays=("@*:example.org",))
        with pytest.raises(MatrixConfigError, match=r"@\*:example\.org"):
            config.validate()

    def test_non_string_rejected(self) -> None:
        """A non-string entry is rejected."""
        config = self._config(trusted_relays=(42,))
        with pytest.raises(MatrixConfigError, match="trusted_relays"):
            config.validate()

    def test_non_tuple_rejected(self) -> None:
        """A non-tuple trusted_relays value is rejected."""
        config = self._config(trusted_relays=["@relay:example.org"])
        with pytest.raises(MatrixConfigError, match="trusted_relays must be a tuple"):
            config.validate()

    def test_duplicate_rejected(self) -> None:
        """A duplicated entry is rejected: the trust list stays unambiguous."""
        config = self._config(
            trusted_relays=("@relay:example.org", "@relay:example.org"),
        )
        with pytest.raises(MatrixConfigError, match="@relay:example.org"):
            config.validate()

    def test_listing_a_relay_does_not_touch_the_allowlist(self) -> None:
        """trusted_relays and room_allowlist are independent settings."""
        config = self._config(
            room_allowlist={"!room:example.org"},
            trusted_relays=("@relay:example.org",),
        )
        result = config.validate()
        assert result.room_allowlist == {"!room:example.org"}
        assert result.trusted_relays == ("@relay:example.org",)


# ===================================================================
# origin_label field
# ===================================================================


def test_matrix_origin_label_default_is_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default origin_label is empty string."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
    )
    assert config.origin_label == ""


def test_matrix_origin_label_valid_string_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-empty origin_label passes validation."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label="My Matrix Server",
    )
    assert config.validate().origin_label == "My Matrix Server"


def test_matrix_origin_label_empty_string_is_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty origin_label passes validation."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label="",
    )
    assert config.validate().origin_label == ""


def test_matrix_origin_label_bool_true_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bool origin_label is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label=True,  # type: ignore[arg-type]
    )
    with pytest.raises(MatrixConfigError, match="origin_label must be a str, got bool"):
        config.validate()


def test_matrix_origin_label_bool_false_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bool False origin_label is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label=False,  # type: ignore[arg-type]
    )
    with pytest.raises(MatrixConfigError, match="origin_label must be a str, got bool"):
        config.validate()


def test_matrix_origin_label_int_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Int origin_label is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label=42,  # type: ignore[arg-type]
    )
    with pytest.raises(MatrixConfigError, match="origin_label must be a str, got int"):
        config.validate()


def test_matrix_origin_label_none_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """None origin_label is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        origin_label=None,  # type: ignore[arg-type]
    )
    with pytest.raises(
        MatrixConfigError, match="origin_label must be a str, got NoneType"
    ):
        config.validate()


# ===================================================================
# relay_prefix field
# ===================================================================


def test_matrix_relay_prefix_default_is_automatic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omitted relay_prefix selects automatic attribution."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
    )
    assert config.relay_prefix is None


def test_matrix_relay_prefix_valid_string_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-empty relay_prefix passes validation."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        relay_prefix="[{origin_label}/{sender_id}]: ",
    )
    assert config.validate().relay_prefix == "[{origin_label}/{sender_id}]: "


def test_matrix_relay_prefix_empty_string_is_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty relay_prefix passes validation."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        relay_prefix="",
    )
    assert config.validate().relay_prefix == ""


def test_matrix_relay_prefix_bool_true_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bool relay_prefix is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        relay_prefix=True,  # type: ignore[arg-type]
    )
    with pytest.raises(
        MatrixConfigError, match="relay_prefix must be a str or None, got bool"
    ):
        config.validate()


def test_matrix_relay_prefix_bool_false_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bool False relay_prefix is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        relay_prefix=False,  # type: ignore[arg-type]
    )
    with pytest.raises(
        MatrixConfigError, match="relay_prefix must be a str or None, got bool"
    ):
        config.validate()


def test_matrix_relay_prefix_int_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Int relay_prefix is rejected."""
    monkeypatch.setattr(
        "medre.config.adapters.matrix_credentials.load_credentials_json",
        lambda: None,
    )
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.com",
        user_id="@bot:example.com",
        access_token="s3cret",
        relay_prefix=42,  # type: ignore[arg-type]
    )
    with pytest.raises(
        MatrixConfigError, match="relay_prefix must be a str or None, got int"
    ):
        config.validate()


# ===================================================================
# verification_policy field
# ===================================================================


class TestMatrixConfigVerificationPolicy:
    """verification_policy field defaults and validation."""

    def test_default_is_permissive(self) -> None:
        """Default verification_policy is 'permissive' — the historical behavior."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
        )
        assert config.verification_policy == "permissive"

    @pytest.mark.parametrize("policy", ["permissive", "strict"])
    def test_valid_policy_accepted(self, policy: str) -> None:
        """Both declared policy states are accepted."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy=policy,
        )
        result = config.validate()
        assert result.verification_policy == policy

    def test_unknown_policy_rejected(self) -> None:
        """Unknown policy value raises."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy="paranoid",
        )
        with pytest.raises(MatrixConfigError, match="verification_policy"):
            config.validate()

    def test_typo_policy_rejected(self) -> None:
        """Transposition typo ('permisive') is rejected like other enums."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy="permisive",
        )
        with pytest.raises(MatrixConfigError, match="verification_policy"):
            config.validate()

    def test_uppercase_variant_rejected(self) -> None:
        """Casing matters — 'STRICT' (upper) is rejected; only 'strict' accepted."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy="STRICT",
        )
        with pytest.raises(MatrixConfigError, match="verification_policy"):
            config.validate()

    @pytest.mark.parametrize("value", [None, True, False, 1])
    def test_non_string_policy_rejected(self, value: object) -> None:
        """Non-string policy values are rejected."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy=value,  # type: ignore[arg-type]
        )
        with pytest.raises(MatrixConfigError, match="verification_policy"):
            config.validate()

    def test_strict_policy_valid_with_plaintext_mode(self) -> None:
        """Strict policy is valid with plaintext mode (inert there, not contradictory)."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            encryption_mode="plaintext",
            verification_policy="strict",
        )
        result = config.validate()
        assert result.verification_policy == "strict"
        assert result.encryption_mode == "plaintext"

    def test_repr_shows_verification_policy(self) -> None:
        """The redacted repr surfaces the selected verification policy."""
        config = MatrixConfig(
            adapter_id="matrix-1",
            homeserver="https://matrix.example.com",
            user_id="@bot:example.com",
            access_token="s3cret",
            verification_policy="strict",
        )
        assert "verification_policy='strict'" in repr(config)


def test_runtime_yaml_accepts_the_declared_verification_policy(tmp_path, monkeypatch):
    from medre.config.loader import load_config

    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("MEDRE_CONFIG", raising=False)
    path = tmp_path / "bridge.yaml"
    path.write_text(
        """adapters:
  matrix:
    secure:
      adapter_kind: real
      homeserver: https://matrix.example.org
      user_id: "@bot:example.org"
      access_token: test-only-token
      encryption_mode: e2ee_required
      verification_policy: strict
""",
        encoding="utf-8",
    )
    config, _, _ = load_config(path)
    assert (
        config.adapters.for_transport("matrix")["secure"].config.verification_policy
        == "strict"
    )


@pytest.mark.parametrize("entry", ["@:example.org", "@relay:", "@:"])
def test_trusted_relay_requires_nonempty_user_and_server(entry: str) -> None:
    config = MatrixConfig(
        adapter_id="matrix-1",
        homeserver="https://matrix.example.org",
        user_id="@bot:example.org",
        access_token="test-only-token",
        trusted_relays=(entry,),
    )
    with pytest.raises(MatrixConfigError, match="trusted_relays"):
        config.validate()


def test_runtime_yaml_preserves_trusted_relay_ids(tmp_path, monkeypatch):
    from medre.config.loader import load_config

    monkeypatch.setenv("MEDRE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("MEDRE_CONFIG", raising=False)
    path = tmp_path / "bridge.yaml"
    path.write_text(
        """adapters:
  matrix:
    bridge:
      adapter_kind: real
      homeserver: https://matrix.example.org
      user_id: "@bot:example.org"
      access_token: test-only-token
      trusted_relays: ["@mmrelay-bot:example.org"]
""",
        encoding="utf-8",
    )
    config, _, _ = load_config(path)
    assert config.adapters.for_transport("matrix")["bridge"].config.trusted_relays == (
        "@mmrelay-bot:example.org",
    )
