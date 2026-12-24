"""Persisted lifecycle values, independent of SQLAlchemy and service code."""

from enum import StrEnum


class PayloadState(StrEnum):
    AVAILABLE = "available"
    PURGED = "purged"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    DEAD = "dead"


class DeliveryErrorCode(StrEnum):
    """Non-sensitive failure categories, never raw exception/provider messages."""

    HANDLER_FAILED = "handler_failed"
    HANDLER_TIMEOUT = "handler_timeout"
    LEASE_EXPIRED = "lease_expired"
    INVALID_PAYLOAD = "invalid_payload"
    UNKNOWN_KEY_VERSION = "unknown_key_version"
    TOKEN_INVALID = "token_invalid"
