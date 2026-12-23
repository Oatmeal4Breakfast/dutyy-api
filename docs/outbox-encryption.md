# Outbox payload encryption

`src/outbox/encryption.py` provides the encryption boundary for the planned
outbox. It uses `cryptography`'s AES-256-GCM implementation. It is not yet wired
into API startup, persistence, or handler execution.

## Configuration

Supply these through deployment secrets, not committed files or database rows:

```dotenv
OUTBOX_ACTIVE_KEY_VERSION=v1
OUTBOX_ENCRYPTION_KEYS='{"v1":"<standard-base64-encoded random 32-byte key>"}'
```

Generate each key with a cryptographically secure generator, for example
`AESGCM.generate_key(bit_length=256)`, and standard-base64 encode it. Provision
through the secret manager without exposing it in logs, tickets, or shell history.
Never reuse a version name for different key material.

Configuration is required only when explicitly constructing the encryption
component. The current in-memory event path does not require keys. There is no
generated fallback key: missing configuration, malformed keys, or an active
version absent from the keyring prevent construction.

The entire JSON keyring is a `SecretStr`, omitted from settings repr and masked
in normal model serialization. Validation error text hides input values.
Do not log structured validation errors, inspect exception locals, serialize
settings with custom secret-unwrapping serializers, or log `decoded_keys()`;
those can expose input/key material despite safe default representations.

## Payload boundary

Inject `AESGCMPayloadCipher(config)` through the `PayloadCipher` protocol.
Callers supply serialized bytes and immutable `EventMetadata`. Encryption returns:

- `ciphertext`: encrypted bytes with the 16-byte authentication tag appended.
- `nonce`: a newly generated 12-byte random nonce for each encryption.
- `key_version`: the active write version.

Do not reuse a nonce with the same key. The component generates nonces internally;
callers cannot supply them on encryption. Random nonces have probabilistic
uniqueness, so key lifetime and write volume must be bounded operationally.

Envelope v1 authenticates this compact UTF-8 JSON array as associated data:

```text
["dutyy.outbox",1,event_id,event_type,schema_version,occurred_at,key_version]
```

UUIDs use their standard lowercase string form. Timestamps normalize to UTC,
with six fractional digits and `+00:00`. JSON uses ASCII escaping and no spaces.
This encoding is pinned by a test; changing it requires compatibility handling
for existing encrypted rows. Envelope version, payload schema version, and
key version are separate concepts.

The future persistence layer must derive metadata from the event being written
and preserve it unchanged. Readers must reconstruct it from the stored envelope.
Mutable delivery fields such as leases, attempts, and handler names are excluded.

Decryption authenticates before returning plaintext. Unknown key versions and
invalid/authentication-failed payloads raise sanitized exceptions. The caller
must not invoke a handler after failure and must never fall back to plaintext.

## Rotation and recovery

1. Provision a new random key under a new version on all potential readers,
   keeping the old active version and all still-needed read keys.
2. Roll/restart those processes so every reader has the new version available.
3. Change the active write version and roll/restart writers. New events use it;
   old events remain readable using their original version.
4. Keep retired read keys while pending/dead payloads, supported replays, and
   supported backup restorations require them. Retain keys securely for restores
   even after removing them from the live application's keyring, if necessary.
5. Remove unneeded live read keys only after checking those dependencies.

Cipher instances hold a keyring snapshot; this implementation does not hot-reload
secrets or rewrite existing encrypted payloads. No automatic re-encryption is
included in this PR.

Encryption protects payloads from database-only readers and database dumps.
Routing metadata remains visible, and an application compromise with decryption
keys can expose payloads. Retention, least-privilege secret access, backups, and
log hygiene are still necessary.
