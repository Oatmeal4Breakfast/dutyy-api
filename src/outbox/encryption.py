"""Application-layer payload encryption, not yet wired into event execution."""

import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.config import OutboxEncryptionConfig


class PayloadEncryptionError(ValueError):
    """Sanitized failure; never includes keys, plaintext, or ciphertext."""


class UnknownKeyVersion(PayloadEncryptionError):
    pass


class InvalidEncryptedPayload(PayloadEncryptionError):
    pass


@dataclass(frozen=True)
class EventMetadata:
    event_id: UUID
    event_type: str
    schema_version: int
    occurred_at: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.event_id, UUID)
            or not isinstance(self.event_type, str)
            or not self.event_type
            or type(self.schema_version) is not int
            or self.schema_version < 1
            or not isinstance(self.occurred_at, datetime)
            or self.occurred_at.utcoffset() is None
        ):
            raise PayloadEncryptionError("Invalid encryption metadata")

    def authenticated_data(self, key_version: str) -> bytes:
        """Fixed envelope v1: compact UTF-8 JSON array with UTC microseconds.

        The domain separator and envelope version are independent of the event
        schema version. Preserve this encoding for the lifetime of stored rows.
        Mutable delivery fields (attempts, leases, handlers) are not included.
        """
        return json.dumps(
            [
                "dutyy.outbox",
                1,
                str(self.event_id),
                self.event_type,
                self.schema_version,
                self.occurred_at.astimezone(UTC).isoformat(timespec="microseconds"),
                key_version,
            ],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("utf-8")


@dataclass(frozen=True)
class EncryptedPayload:
    ciphertext: bytes = field(repr=False)  # Includes the AES-GCM authentication tag.
    nonce: bytes = field(repr=False)
    key_version: str


class PayloadCipher(Protocol):
    def encrypt(
        self, plaintext: bytes, metadata: EventMetadata
    ) -> EncryptedPayload: ...

    def decrypt(self, payload: EncryptedPayload, metadata: EventMetadata) -> bytes: ...


class AESGCMPayloadCipher:
    """Inject one instance per process; holds a snapshot of the configured keys."""

    def __init__(self, config: OutboxEncryptionConfig) -> None:
        self._active_version = config.outbox_active_key_version
        self._keys = {
            version: AESGCM(key) for version, key in config.decoded_keys().items()
        }

    def encrypt(self, plaintext: bytes, metadata: EventMetadata) -> EncryptedPayload:
        if not isinstance(plaintext, bytes):
            raise PayloadEncryptionError("Payload must be bytes")
        nonce = secrets.token_bytes(12)
        ciphertext = self._keys[self._active_version].encrypt(
            nonce, plaintext, metadata.authenticated_data(self._active_version)
        )
        return EncryptedPayload(ciphertext, nonce, self._active_version)

    def decrypt(self, payload: EncryptedPayload, metadata: EventMetadata) -> bytes:
        key = self._keys.get(payload.key_version)
        if key is None:
            raise UnknownKeyVersion("Payload key version is unavailable")
        if (
            not isinstance(payload.nonce, bytes)
            or len(payload.nonce) != 12
            or not isinstance(payload.ciphertext, bytes)
            or len(payload.ciphertext) < 16
        ):
            raise InvalidEncryptedPayload("Encrypted payload has invalid format")
        try:
            return key.decrypt(
                payload.nonce,
                payload.ciphertext,
                metadata.authenticated_data(payload.key_version),
            )
        except InvalidTag:
            raise InvalidEncryptedPayload(
                "Encrypted payload authentication failed"
            ) from None
