import base64
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.config import OutboxEncryptionConfig
from src.outbox.encryption import AESGCMPayloadCipher, EventMetadata
from src.outbox.models import OutboxEvent
from src.outbox.repository import OutboxRepo
from tests.conftest import TEST_DB_URI

NOW = datetime(2026, 12, 23, tzinfo=UTC)
LEASE = timedelta(seconds=30)


@pytest.fixture
def envelope():
    metadata = EventMetadata(uuid4(), "user_created", 1, NOW)
    key = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode()
    cipher = AESGCMPayloadCipher(
        OutboxEncryptionConfig(
            _env_file=None,
            outbox_active_key_version="v1",
            outbox_encryption_keys=json.dumps({"v1": key}),
        )
    )
    return metadata, cipher.encrypt(b'{"private":"payload"}', metadata)


async def seed(session, envelope, handlers=("first",), available_at=NOW):
    metadata, payload = envelope
    await OutboxRepo(session).add(
        metadata, payload, handlers, available_at=available_at
    )


@pytest.fixture
async def committed_store(setup_tables, envelope):
    # Independent transactions exercise locking, unlike savepoint-only fixtures.
    engine = create_async_engine(TEST_DB_URI, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory.begin() as session:
            await seed(session, envelope, ("first", "second"))
        yield factory
    finally:
        async with factory.begin() as session:
            await session.execute(
                delete(OutboxEvent).where(OutboxEvent.event_id == envelope[0].event_id)
            )
        await engine.dispose()
