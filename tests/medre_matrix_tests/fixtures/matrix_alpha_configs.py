"""Alpha-bridge YAML config fixtures for the opt-in connectivity modules.

Both files pair a fake Matrix source or peer with the ``matrix_alpha``
adapter whose ``adapter_kind`` is ``real``. Every ``matrix_alpha`` value
in the files is a non-secret placeholder: ``load_config()`` validates the
Matrix config (non-empty credentials) before environment overrides run,
and the real homeserver, identity, token, and rooms arrive through the
explicit ``MEDRE_ADAPTER__MATRIX_ALPHA__*`` and
``MEDRE_ROUTE__ALPHA_BRIDGE__*`` overrides that
:func:`apply_alpha_env_overrides` and
:func:`apply_alpha_route_room_override` set before the config loads. The
access token never appears in either file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

#: Placeholder values the environment overrides replace at load time.
PLACEHOLDER_HOMESERVER = "https://alpha.invalid"
PLACEHOLDER_USER_ID = "@alpha:alpha.invalid"
PLACEHOLDER_ROOM_ID = "!alpha:alpha.invalid"
PLACEHOLDER_ACCESS_TOKEN = "placeholder_token_for_validation_only"


def write_run_session_config(tmp_path: Path) -> str:
    """Write the YAML config for the alpha runtime-builder delivery smoke.

    The route goes from a fake Matrix source adapter (``fake_matrix``) to
    the ``matrix_alpha`` destination adapter. The destination takes its
    real homeserver, identity, token, room, and route room from the
    environment overrides set before the config loads; the route carries
    no room of its own, so the override is its only addressing authority.
    The file is written under ``tmp_path`` only and is deleted with the
    temporary directory.
    """
    db_path = (tmp_path / "alpha-session.db").as_posix()
    config_content = f"""\
runtime:
  name: matrix-alpha-run-session
  shutdown_timeout_seconds: 10

logging:
  level: WARNING
  format: text

storage:
  backend: sqlite
  path: '{db_path}'

adapters:
  matrix:
    fake_matrix:
      enabled: true
      adapter_kind: fake
      homeserver: https://fake.local
      user_id: '@fake:local'
      access_token: fake_token
      room_allowlist: ['!fake:local']
      encryption_mode: plaintext
    matrix_alpha:
      enabled: true
      adapter_kind: real
      homeserver: {PLACEHOLDER_HOMESERVER}
      user_id: '{PLACEHOLDER_USER_ID}'
      access_token: {PLACEHOLDER_ACCESS_TOKEN}
      room_allowlist: ['{PLACEHOLDER_ROOM_ID}']
      encryption_mode: plaintext

routes:
  alpha_bridge:
    source_adapters: [fake_matrix]
    dest_adapters: [matrix_alpha]
    directionality: source_to_dest
    enabled: true
"""
    config_file = tmp_path / "alpha-run-session.yaml"
    config_file.write_text(config_content, encoding="utf-8")
    return str(config_file)


def write_direct_adapter_config(tmp_path: Path) -> str:
    """Write the YAML config for the direct adapter build-and-start test.

    Pairs the ``matrix_alpha`` adapter with a fake Meshtastic peer on one
    bridge route. The ``matrix_alpha`` entries are placeholders replaced
    by the environment overrides set before the config loads; the route
    carries no source room of its own, so the override is its only
    source-context authority.
    """
    db_path = (tmp_path / "alpha-direct.db").as_posix()
    config_content = f"""\
runtime:
  name: matrix-alpha-direct-adapter
  shutdown_timeout_seconds: 10

logging:
  level: WARNING
  format: text

storage:
  backend: sqlite
  path: '{db_path}'

adapters:
  matrix:
    matrix_alpha:
      enabled: true
      adapter_kind: real
      homeserver: {PLACEHOLDER_HOMESERVER}
      user_id: '{PLACEHOLDER_USER_ID}'
      access_token: {PLACEHOLDER_ACCESS_TOKEN}
      room_allowlist: ['{PLACEHOLDER_ROOM_ID}']
      encryption_mode: plaintext
  meshtastic:
    fake_mesh:
      enabled: true
      adapter_kind: fake
      connection_type: fake
      origin_label: AlphaTest

routes:
  alpha_bridge:
    source_adapters: [matrix_alpha]
    dest_adapters: [fake_mesh]
    directionality: source_to_dest
    enabled: true
    dest_channel: '1'
"""
    config_file = tmp_path / "alpha-direct-config.yaml"
    config_file.write_text(config_content, encoding="utf-8")
    return str(config_file)


def apply_alpha_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    *,
    homeserver: str,
    user_id: str,
    access_token: str,
    room_id: str,
) -> None:
    """Set the explicit ``matrix_alpha`` overrides before the config loads.

    The values ride core's ``MEDRE_ADAPTER__`` environment override layer
    — the same mechanism an operator uses — so the placeholder file never
    carries the real endpoint, identity, room, or token.
    """
    monkeypatch.setenv("MEDRE_ADAPTER__MATRIX_ALPHA__HOMESERVER", homeserver)
    monkeypatch.setenv("MEDRE_ADAPTER__MATRIX_ALPHA__USER_ID", user_id)
    monkeypatch.setenv("MEDRE_ADAPTER__MATRIX_ALPHA__ACCESS_TOKEN", access_token)
    monkeypatch.setenv("MEDRE_ADAPTER__MATRIX_ALPHA__ROOM_ALLOWLIST", room_id)


def apply_alpha_route_room_override(
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_room: str | None = None,
    dest_room: str | None = None,
) -> None:
    """Set the ``alpha_bridge`` route room override the fixture's route uses.

    Only the room the file's route actually carries is overridden: adding
    the other room would constrain the route beyond the fixture's shape.
    """
    if source_room is not None:
        monkeypatch.setenv("MEDRE_ROUTE__ALPHA_BRIDGE__SOURCE_ROOM", source_room)
    if dest_room is not None:
        monkeypatch.setenv("MEDRE_ROUTE__ALPHA_BRIDGE__DEST_ROOM", dest_room)
