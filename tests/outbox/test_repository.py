import asyncio
import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.config import OutboxEncryptionConfig
from src.outbox.encryption import AESGCMPayloadCipher, EventMetadata
from src.outbox.models import OutboxDelivery, OutboxEvent
from src.outbox.repository import OutboxRepo
from src.outbox.states import DeliveryErrorCode, DeliveryStatus, PayloadState
from tests.conftest import TEST_DB_URI, make_user

pytestmark = pytest.mark.integration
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


async def row_for(session, event_id):
    return (
        (
            await session.execute(
                select(OutboxDelivery).where(OutboxDelivery.event_id == event_id)
            )
        )
        .scalars()
        .one()
    )


async def test_declarative_models_round_trip(session, envelope):
    metadata, payload = envelope
    event = OutboxEvent(
        event_id=metadata.event_id,
        event_type=metadata.event_type,
        schema_version=metadata.schema_version,
        occurred_at=metadata.occurred_at,
        ciphertext=payload.ciphertext,
        nonce=payload.nonce,
        key_version=payload.key_version,
    )
    assert "ciphertext" not in repr(event)
    assert "nonce" not in repr(event)
    session.add(event)
    await session.flush()
    delivery = OutboxDelivery(
        event_id=event.event_id, handler_name="first", available_at=NOW
    )
    assert event.payload_state is PayloadState.AVAILABLE
    assert event.payload_purged_at is None
    assert delivery.status is DeliveryStatus.PENDING
    assert delivery.attempts == 0
    assert delivery.claim_token is None
    delivery_id = delivery.id
    session.add(delivery)
    await session.flush()
    session.expunge_all()

    restored_event = await session.get(OutboxEvent, metadata.event_id)
    restored_delivery = await session.get(OutboxDelivery, delivery_id)
    assert restored_event is not None
    assert restored_event.ciphertext == payload.ciphertext
    assert restored_event.nonce == payload.nonce
    assert restored_event.payload_state is PayloadState.AVAILABLE
    assert restored_delivery is not None
    assert restored_delivery.status is DeliveryStatus.PENDING
    assert restored_delivery.event_id == metadata.event_id


async def test_insert_round_trip_is_encrypted_and_not_committed(session, envelope):
    await seed(session, envelope, ("first", "second"))
    metadata, payload = envelope
    stored = (
        (
            await session.execute(
                select(OutboxEvent).where(OutboxEvent.event_id == metadata.event_id)
            )
        )
        .scalars()
        .one()
    )
    assert stored.ciphertext == payload.ciphertext
    assert stored.nonce == payload.nonce
    assert stored.key_version == payload.key_version
    assert stored.occurred_at == metadata.occurred_at
    assert stored.schema_version == metadata.schema_version
    assert stored.event_type == metadata.event_type
    assert stored.payload_state is PayloadState.AVAILABLE
    assert stored.payload_purged_at is None
    assert await session.scalar(select(func.count()).select_from(OutboxDelivery)) == 2
    await session.rollback()
    assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0
    assert await session.scalar(select(func.count()).select_from(OutboxDelivery)) == 0


async def test_business_write_and_outbox_share_rollback(session, envelope):
    from src.domain.user import User

    user = make_user()
    session.add(user)
    await session.flush()
    await seed(session, envelope)
    await session.rollback()
    assert await session.get(User, user.id) is None
    assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_duplicate_event_is_rejected(session, envelope):
    await seed(session, envelope)
    with pytest.raises(IntegrityError):
        await seed(session, envelope)
    await session.rollback()


async def test_database_rejects_duplicate_delivery(session, envelope):
    await seed(session, envelope)
    with pytest.raises(IntegrityError):
        await session.execute(
            insert(OutboxDelivery).values(
                id=uuid4(),
                event_id=envelope[0].event_id,
                handler_name="first",
                available_at=NOW,
            )
        )
    await session.rollback()


@pytest.mark.parametrize("handlers", [(), ("first", "first"), ("",)])
async def test_invalid_handlers_do_not_insert(session, envelope, handlers):
    with pytest.raises(ValueError):
        await seed(session, envelope, handlers)
    assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_invalid_ciphertext_format_rolls_back(session, envelope):
    metadata, payload = envelope
    with pytest.raises(IntegrityError):
        await seed(session, (metadata, replace(payload, nonce=b"short")))
    await session.rollback()
    assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0


@pytest.mark.parametrize(
    "values",
    [
        {"ciphertext": None},
        {"nonce": None},
        {"ciphertext": None, "nonce": None},
        {"payload_purged_at": NOW},
        {"payload_state": PayloadState.PURGED},
        {"payload_state": PayloadState.PURGED, "payload_purged_at": NOW},
        {
            "payload_state": PayloadState.PURGED,
            "ciphertext": None,
            "nonce": None,
        },
        {
            "payload_state": PayloadState.PURGED,
            "ciphertext": None,
            "payload_purged_at": NOW,
        },
        {
            "payload_state": PayloadState.PURGED,
            "nonce": None,
            "payload_purged_at": NOW,
        },
        {"payload_state": "unknown"},
        {"nonce": b"short"},
        {"ciphertext": b"short"},
    ],
)
async def test_database_rejects_inconsistent_payload_state(session, envelope, values):
    await seed(session, envelope)
    with pytest.raises(IntegrityError):
        await session.execute(update(OutboxEvent).values(**values))
    await session.rollback()


async def test_payload_can_be_erased_without_deleting_delivery_history(
    session, envelope
):
    await seed(session, envelope)
    repo = OutboxRepo(session)
    delivery = (await repo.claim(1, LEASE, now=NOW))[0]
    assert await repo.acknowledge(delivery.id, delivery.claim_token, now=NOW)
    # Exercise schema capability only. Guarded purge policy arrives in Chunk B.
    await session.execute(
        update(OutboxEvent)
        .where(OutboxEvent.event_id == envelope[0].event_id)
        .values(
            payload_state=PayloadState.PURGED,
            ciphertext=None,
            nonce=None,
            payload_purged_at=NOW,
        )
    )
    session.expunge_all()
    event = await session.get(OutboxEvent, envelope[0].event_id)
    history = await session.get(OutboxDelivery, delivery.id)
    assert event.payload_state is PayloadState.PURGED
    assert event.ciphertext is None
    assert event.nonce is None
    assert event.payload_purged_at == NOW
    assert event.key_version == envelope[1].key_version
    assert history.status is DeliveryStatus.DONE
    assert history.completed_at == NOW
    assert await repo.claim(1, LEASE, now=NOW) == []


async def test_claim_excludes_purged_events(session, envelope):
    await seed(session, envelope)
    # Raw writes can create cross-table inconsistencies. Even then, claims must
    # not return EncryptedPayload(None, None, ...) to a future worker.
    await session.execute(
        update(OutboxEvent).values(
            payload_state=PayloadState.PURGED,
            ciphertext=None,
            nonce=None,
            payload_purged_at=NOW,
        )
    )
    assert await OutboxRepo(session).claim(1, LEASE, now=NOW) == []
    assert (await row_for(session, envelope[0].event_id)).attempts == 0


async def test_enum_values_are_lowercase_in_database(session, envelope):
    from sqlalchemy import text

    await seed(session, envelope)
    stored = (
        await session.execute(
            text(
                "SELECT e.payload_state, d.status FROM outbox_events e"
                " JOIN outbox_deliveries d ON d.event_id = e.event_id"
            )
        )
    ).one()
    assert stored.payload_state == PayloadState.AVAILABLE.value
    assert stored.status == DeliveryStatus.PENDING.value


async def test_claim_respects_limit_and_availability(session, envelope):
    await seed(session, envelope, ("first", "second"))
    future = (replace(envelope[0], event_id=uuid4()), envelope[1])
    await seed(session, future, available_at=NOW + timedelta(hours=1))
    repo = OutboxRepo(session)
    first = await repo.claim(1, LEASE, now=NOW)
    second = await repo.claim(10, LEASE, now=NOW)
    assert len(first) == len(second) == 1
    assert first[0].id != second[0].id
    assert first[0].attempts == 1
    assert first[0].metadata == envelope[0]
    assert first[0].payload == envelope[1]
    assert first[0].lease_until == NOW + LEASE
    assert await repo.claim(10, LEASE, now=NOW) == []


async def test_acknowledge_requires_current_unexpired_claim(session, envelope):
    await seed(session, envelope)
    repo = OutboxRepo(session)
    delivery = (await repo.claim(1, LEASE, now=NOW))[0]
    assert not await repo.acknowledge(delivery.id, uuid4(), now=NOW)
    assert await repo.acknowledge(delivery.id, delivery.claim_token, now=NOW)
    assert not await repo.acknowledge(delivery.id, delivery.claim_token, now=NOW)
    row = await row_for(session, envelope[0].event_id)
    assert row.status is DeliveryStatus.DONE
    assert row.completed_at == NOW
    assert row.claim_token is None
    assert row.lease_until is None


async def test_expired_claim_cannot_ack_or_retry_before_recovery(session, envelope):
    await seed(session, envelope)
    repo = OutboxRepo(session)
    delivery = (await repo.claim(1, LEASE, now=NOW))[0]
    assert not await repo.acknowledge(
        delivery.id, delivery.claim_token, now=NOW + LEASE
    )
    assert not await repo.fail(
        delivery.id,
        delivery.claim_token,
        DeliveryErrorCode.HANDLER_FAILED,
        retry_at=NOW + LEASE,
        now=NOW + LEASE,
    )


async def test_retry_then_terminal_failure(session, envelope):
    await seed(session, envelope)
    repo = OutboxRepo(session)
    delivery = (await repo.claim(1, LEASE, now=NOW))[0]
    retry_at = NOW + timedelta(seconds=5)
    assert await repo.fail(
        delivery.id,
        delivery.claim_token,
        DeliveryErrorCode.HANDLER_FAILED,
        retry_at=retry_at,
        now=NOW,
    )
    assert await repo.claim(1, LEASE, now=NOW) == []
    retried = (await repo.claim(1, LEASE, now=retry_at))[0]
    assert retried.attempts == 2
    assert retried.claim_token != delivery.claim_token
    assert await repo.fail(
        retried.id, retried.claim_token, DeliveryErrorCode.INVALID_PAYLOAD, now=retry_at
    )
    row = await row_for(session, envelope[0].event_id)
    assert row.status is DeliveryStatus.DEAD
    assert row.error_code == "invalid_payload"
    assert await repo.claim(1, LEASE, now=retry_at + LEASE) == []


async def test_recovery_does_not_touch_live_or_successful_work(session, envelope):
    await seed(session, envelope, ("first", "second"))
    repo = OutboxRepo(session)
    first, second = await repo.claim(2, LEASE, now=NOW)
    assert await repo.acknowledge(first.id, first.claim_token, now=NOW)
    assert await repo.recover_expired(10, now=NOW) == 0
    assert await repo.recover_expired(10, now=NOW + LEASE) == 1
    reclaimed = (await repo.claim(1, LEASE, now=NOW + LEASE))[0]
    assert reclaimed.id == second.id
    assert reclaimed.attempts == 2
    assert reclaimed.claim_token != second.claim_token
    assert not await repo.acknowledge(second.id, second.claim_token, now=NOW + LEASE)
    assert not await repo.fail(
        second.id,
        second.claim_token,
        DeliveryErrorCode.HANDLER_FAILED,
        now=NOW + LEASE,
    )
    assert await repo.acknowledge(reclaimed.id, reclaimed.claim_token, now=NOW + LEASE)


async def test_recovery_batch_is_bounded(session, envelope):
    await seed(session, envelope, ("first", "second"))
    repo = OutboxRepo(session)
    await repo.claim(2, LEASE, now=NOW)
    assert await repo.recover_expired(1, now=NOW + LEASE) == 1
    assert await repo.recover_expired(1, now=NOW + LEASE) == 1
    assert await repo.recover_expired(1, now=NOW + LEASE) == 0


async def test_failed_sibling_does_not_rerun_successful_delivery(session, envelope):
    await seed(session, envelope, ("first", "second"))
    repo = OutboxRepo(session)
    first, second = await repo.claim(2, LEASE, now=NOW)
    assert await repo.acknowledge(first.id, first.claim_token, now=NOW)
    assert await repo.fail(
        second.id,
        second.claim_token,
        DeliveryErrorCode.HANDLER_FAILED,
        retry_at=NOW,
        now=NOW,
    )
    retried = await repo.claim(2, LEASE, now=NOW)
    assert [delivery.id for delivery in retried] == [second.id]


@pytest.mark.parametrize(
    "values",
    [
        {"status": "unknown"},
        {"attempts": -1},
        {"status": DeliveryStatus.PROCESSING},  # Requires a lease/token.
        {"status": DeliveryStatus.DONE},  # Requires a completion timestamp.
        {"claim_token": uuid4()},  # Pending cannot have a claim.
    ],
)
async def test_database_enforces_delivery_state_consistency(session, envelope, values):
    await seed(session, envelope)
    with pytest.raises(IntegrityError):
        await session.execute(update(OutboxDelivery).values(**values))
    await session.rollback()


@pytest.mark.parametrize("limit,duration", [(0, LEASE), (1, timedelta(0))])
async def test_invalid_claim_arguments_fail(session, limit, duration):
    with pytest.raises(ValueError, match="positive"):
        await OutboxRepo(session).claim(limit, duration)


async def test_naive_scheduling_timestamp_fails_before_insert(session, envelope):
    with pytest.raises(ValueError, match="timezone-aware"):
        await seed(session, envelope, available_at=NOW.replace(tzinfo=None))
    assert await session.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_default_time_comes_from_database(session, envelope):
    repo = OutboxRepo(session)
    await repo.add(*envelope, ("first",))
    claimed = (await repo.claim(1, LEASE))[0]
    assert await repo.acknowledge(claimed.id, claimed.claim_token)


async def test_unsafe_error_messages_are_rejected(session):
    with pytest.raises(ValueError, match="allowlisted"):
        await OutboxRepo(session).fail(uuid4(), uuid4(), "raw-provider-secret")


async def test_invalid_recovery_limit_fails(session):
    with pytest.raises(ValueError, match="positive"):
        await OutboxRepo(session).recover_expired(0)


@pytest.fixture
async def committed_store(setup_tables, envelope):
    # Independent real transactions are necessary to exercise SKIP LOCKED;
    # savepoint-backed session fixtures cannot do that.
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


async def test_competing_workers_skip_locked_claims(committed_store):
    async with committed_store() as first, committed_store() as second:
        a = await OutboxRepo(first).claim(1, LEASE, now=NOW)
        # First transaction remains open; second must not wait on its row lock.
        b = await asyncio.wait_for(
            OutboxRepo(second).claim(10, LEASE, now=NOW), timeout=5
        )
        assert len(a) == len(b) == 1
        assert a[0].id != b[0].id
        await first.commit()
        await second.commit()
    async with committed_store() as third:
        assert await OutboxRepo(third).claim(10, LEASE, now=NOW) == []


async def test_rolled_back_claim_is_available_again(committed_store):
    async with committed_store() as first:
        a = await OutboxRepo(first).claim(2, LEASE, now=NOW)
        await first.rollback()
    async with committed_store() as second:
        b = await OutboxRepo(second).claim(2, LEASE, now=NOW)
        assert {delivery.id for delivery in a} == {delivery.id for delivery in b}
        assert all(delivery.attempts == 1 for delivery in b)


async def test_concurrent_recovery_skips_locked_rows(committed_store):
    async with committed_store.begin() as session:
        await OutboxRepo(session).claim(2, LEASE, now=NOW)
    async with committed_store() as first, committed_store() as second:
        assert await OutboxRepo(first).recover_expired(1, now=NOW + LEASE) == 1
        assert (
            await asyncio.wait_for(
                OutboxRepo(second).recover_expired(10, now=NOW + LEASE), timeout=5
            )
            == 1
        )
        await first.commit()
        await second.commit()
