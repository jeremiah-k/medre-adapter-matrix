# Encryption mode defaults to e2ee_required

The Matrix adapter's `encryption_mode` default is `e2ee_required`; plaintext
is no longer the default. Most private rooms and direct messages are
encrypted, and an adapter that sits in an encrypted room under the old
default read nothing while reporting healthy startup.

Migration:

- An existing configuration that omits `encryption_mode` now starts with
  encryption enabled and can decrypt messages when room keys are available.
  Set `encryption_mode: plaintext` to retain the previous room policy.
- Rooms without encryption keep working in every mode. Only
  `require_encrypted_rooms: true` narrows the adapter to encrypted rooms.
- Missing crypto dependencies prevent MEDRE's durable sync from starting
  in every mode. Install the adapter with its declared dependencies.
  `e2ee_required` also requires crypto to activate. The `e2ee_optional`
  fallback applies to sessions using the classic sync path.
- Configurations built directly as `MatrixConfig` (outside MEDRE's runtime
  builder) need `store_path` for the encrypted startup path, which the
  error names; the runtime builder derives it from the resolved state
  directory as before.

The contract is specified in `docs/spec/encryption-readiness.md`.
