import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError

from src.config import OutboxEncryptionConfig
from src.domain.events import PasswordTokenCreated
from src.outbox.contracts import deserialize_event, serialize_event
from src.outbox.encryption import (
    AESGCMPayloadCipher,
    EventMetadata,
    InvalidEncryptedPayload,
    PayloadEncryptionError,
    UnknownKeyVersion,
)

KEY_V1 = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii")
KEY_V2 = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii")


def config(active="v1", keys=None):
    return OutboxEncryptionConfig(
        _env_file=None,
        outbox_active_key_version=active,
        outbox_encryption_keys=json.dumps(keys if keys is not None else {"v1": KEY_V1}),
    )


@pytest.fixture
def metadata():
    return EventMetadata(
        uuid4(), "password_token_created", 1, datetime(2026, 12, 23, tzinfo=UTC)
    )


def test_encrypted_event_round_trip(metadata):
    event = PasswordTokenCreated(
        user_id=uuid4(),
        user_email="private@example.com",
        first_name="Example",
        raw_token="private-bearer-token",
        token_id=uuid4(),
        event_id=metadata.event_id,
        time_stamp=metadata.occurred_at,
    )
    cipher = AESGCMPayloadCipher(config())
    plaintext = serialize_event(event)
    encrypted = cipher.encrypt(plaintext, metadata)
    assert len(encrypted.nonce) == 12
    assert len(encrypted.ciphertext) == len(plaintext) + 16
    assert encrypted.key_version == "v1"
    restored = deserialize_event(
        metadata.event_type,
        metadata.schema_version,
        cipher.decrypt(encrypted, metadata),
    )
    assert restored == event
    assert event.raw_token not in repr(encrypted)
    assert "ciphertext" not in repr(encrypted)
    assert KEY_V1 not in repr(cipher)


def test_encrypt_uses_fresh_nonce(metadata):
    cipher = AESGCMPayloadCipher(config())
    first = cipher.encrypt(b"same payload", metadata)
    second = cipher.encrypt(b"same payload", metadata)
    assert first.nonce != second.nonce
    assert first.ciphertext != second.ciphertext
    assert cipher.decrypt(first, metadata) == cipher.decrypt(second, metadata)


def test_rotation_writes_active_version_and_reads_old_version(metadata):
    old_cipher = AESGCMPayloadCipher(config())
    old_payload = old_cipher.encrypt(b"old payload", metadata)
    rotated_cipher = AESGCMPayloadCipher(
        config(active="v2", keys={"v1": KEY_V1, "v2": KEY_V2})
    )
    new_payload = rotated_cipher.encrypt(b"new payload", metadata)
    assert new_payload.key_version == "v2"
    assert rotated_cipher.decrypt(old_payload, metadata) == b"old payload"
    assert rotated_cipher.decrypt(new_payload, metadata) == b"new payload"
    with pytest.raises(UnknownKeyVersion):
        old_cipher.decrypt(new_payload, metadata)


def test_removed_key_version_is_an_explicit_failure(metadata):
    payload = AESGCMPayloadCipher(config()).encrypt(b"payload", metadata)
    cipher = AESGCMPayloadCipher(config(active="v2", keys={"v2": KEY_V2}))
    with pytest.raises(UnknownKeyVersion):
        cipher.decrypt(payload, metadata)


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": uuid4()},
        {"event_type": "user_created"},
        {"schema_version": 2},
        {"occurred_at": datetime(2026, 12, 24, tzinfo=UTC)},
    ],
)
def test_metadata_is_authenticated(metadata, changes):
    cipher = AESGCMPayloadCipher(config())
    payload = cipher.encrypt(b"sensitive-payload", metadata)
    with pytest.raises(InvalidEncryptedPayload):
        cipher.decrypt(payload, replace(metadata, **changes))


def test_key_version_is_authenticated_even_when_versions_share_key(metadata):
    cipher = AESGCMPayloadCipher(config(keys={"v1": KEY_V1, "v2": KEY_V1}))
    payload = cipher.encrypt(b"payload", metadata)
    with pytest.raises(InvalidEncryptedPayload):
        cipher.decrypt(replace(payload, key_version="v2"), metadata)


def test_wrong_key_fails_without_exposing_secrets(metadata):
    payload = AESGCMPayloadCipher(config()).encrypt(b"sensitive-payload", metadata)
    wrong_cipher = AESGCMPayloadCipher(config(keys={"v1": KEY_V2}))
    with pytest.raises(InvalidEncryptedPayload) as error:
        wrong_cipher.decrypt(payload, metadata)
    assert str(error.value) == "Encrypted payload authentication failed"
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    "changes",
    [
        {"nonce": b"short"},
        {"nonce": b"x" * 12},
        {"ciphertext": b"short"},
        {"ciphertext": b"x" * 32},
    ],
)
def test_invalid_encrypted_payload_is_rejected(metadata, changes):
    cipher = AESGCMPayloadCipher(config())
    payload = cipher.encrypt(b"payload", metadata)
    with pytest.raises(InvalidEncryptedPayload):
        cipher.decrypt(replace(payload, **changes), metadata)


def test_authenticated_encoding_is_fixed_and_timezone_normalized(metadata):
    expected = (
        f'["dutyy.outbox",1,"{metadata.event_id}","password_token_created",1,'
        '"2026-12-23T00:00:00.000000+00:00","v1"]'
    ).encode()
    assert metadata.authenticated_data("v1") == expected
    equivalent = replace(
        metadata,
        occurred_at=metadata.occurred_at.astimezone(timezone(timedelta(hours=3))),
    )
    assert equivalent.authenticated_data("v1") == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": "invalid"},
        {"event_type": ""},
        {"schema_version": True},
        {"schema_version": 0},
        {"occurred_at": datetime(2026, 12, 23)},
    ],
)
def test_invalid_metadata_fails_explicitly(metadata, changes):
    with pytest.raises(PayloadEncryptionError):
        replace(metadata, **changes)


def test_config_and_serialized_config_do_not_expose_keys():
    settings = config()
    assert KEY_V1 not in repr(settings)
    assert KEY_V1 not in str(settings)
    assert KEY_V1 not in settings.model_dump_json()
    assert KEY_V1 not in repr(settings.model_dump())


@pytest.mark.parametrize(
    "keyring",
    [
        "secret-invalid-json",
        "[]",
        "{}",
        '{"v1":"secret-not-base64"}',
        json.dumps({"v1": base64.b64encode(b"short-key").decode()}),
        json.dumps({"v1": base64.b64encode(b"x" * 16).decode()}),
        '{"v1":123}',
        json.dumps({"v1": base64.b64encode(b"x" * 64).decode()}),
        f'{{"v1":"{KEY_V1}","v1":"{KEY_V2}"}}',
        json.dumps({"": KEY_V1}),
    ],
)
def test_invalid_keyring_configuration_is_sanitized(keyring):
    with pytest.raises(ValidationError) as error:
        OutboxEncryptionConfig(
            _env_file=None,
            outbox_active_key_version="v1",
            outbox_encryption_keys=keyring,
        )
    assert keyring not in str(error.value)
    assert "secret-not-base64" not in str(error.value)
    assert KEY_V1 not in str(error.value)


def test_active_key_must_exist():
    with pytest.raises(ValidationError, match="active key version is absent"):
        config(active="v2")


def test_missing_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("OUTBOX_ACTIVE_KEY_VERSION", raising=False)
    monkeypatch.delenv("OUTBOX_ENCRYPTION_KEYS", raising=False)
    with pytest.raises(ValidationError):
        OutboxEncryptionConfig(_env_file=None)


def test_keyring_loads_from_environment(monkeypatch):
    monkeypatch.setenv("OUTBOX_ACTIVE_KEY_VERSION", "v2")
    monkeypatch.setenv(
        "OUTBOX_ENCRYPTION_KEYS", json.dumps({"v1": KEY_V1, "v2": KEY_V2})
    )
    settings = OutboxEncryptionConfig(_env_file=None)
    assert settings.outbox_active_key_version == "v2"
    assert settings.decoded_keys()["v2"] == base64.b64decode(KEY_V2)


def test_encrypt_rejects_non_bytes_without_echoing_input(metadata):
    with pytest.raises(PayloadEncryptionError, match="Payload must be bytes"):
        AESGCMPayloadCipher(config()).encrypt("secret-plaintext", metadata)


def test_empty_payload_round_trips(metadata):
    cipher = AESGCMPayloadCipher(config())
    payload = cipher.encrypt(b"", metadata)
    assert cipher.decrypt(payload, metadata) == b""
