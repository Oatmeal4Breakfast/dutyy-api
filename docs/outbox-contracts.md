# Durable event contracts

`src/outbox/contracts.py` defines the allowlist and version-1 JSON formats for
the planned transactional outbox. It does not yet persist events or run workers.
The existing in-memory event bus remains the execution path.

## Stable identifiers

Event names are explicit snake-case strings, not Python import paths.
`schema_version` describes the JSON format; it is unrelated to the encryption
key version described in [outbox-encryption.md](outbox-encryption.md).

Current durable subscriptions:

| Event | Handler |
| --- | --- |
| `user_created` | `auth.issue_password_token` |
| `password_token_created` | `email.send_welcome` |
| `password_reset_requested` | `email.send_password_reset` |

`src/bootstrap.py` uses the same subscription definitions to bind today's
in-memory handlers. Changing a persisted name or payload format requires an
explicit compatibility/versioning decision. Renaming a Python method must not
implicitly rename a persisted handler.

## Codec and routing policy

- Use `contract_for(type(event))` to resolve an exact allowlisted event class.
- Use `serialize_event` / `deserialize_event` for validated JSON bytes.
- Existing UUIDs, event timestamps, enum values, and token IDs round-trip.
- Every declared field is required on read, including fields with Python
  defaults. Missing identity fields must not generate a new event identity.
- Unknown fields, invalid values, unknown event names/classes, and unsupported
  versions fail explicitly. There is no dynamic import or pickle fallback.
- A known contract with `has_subscribers == False` is intentionally skipped by
  future persistence code, which must count a skip metric. It is not an error.
- An unknown type is an error, not a no-subscriber skip.
- `PasswordHashCreated` is explicitly prohibited from durable serialization.
  Its existing domain definition is retained.

The email events now carry `token_id` identifying the issued token record.
Later worker changes will use it to check expiry/revocation before sending.
This first step does not change email delivery or token-validity behavior.

## Sensitive data

Serialized bytes contain personal data and bearer tokens. Never log them or
persist them unencrypted. The encryption component is documented in
[outbox-encryption.md](outbox-encryption.md); these codecs are not authorization
to write plaintext outbox records.

Contract exceptions contain sanitized descriptions rather than payload values.
Callers must not log raw decoder/validation errors or payload objects.
