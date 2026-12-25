import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event

from src.outbox.models import OutboxDelivery, OutboxEvent
from src.outbox.repository import OutboxRepo
from src.outbox.retention import PayloadRetentionPolicy
from src.outbox.states import DeliveryErrorCode, DeliveryStatus, PayloadState
from tests.outbox.conftest import LEASE, NOW, seed

POLICY = PayloadRetentionPolicy(dead_retention=timedelta(days=1))
EXPIRES = NOW + POLICY.dead_retention


async def transition(session, statuses, *, now=NOW):
    repo = OutboxRepo(session)
    claimed = await repo.claim(len(statuses), LEASE, now=now)
    assert len(claimed) == len(statuses)
    for delivery, status in zip(claimed, statuses, strict=True):
        if status is DeliveryStatus.DONE:
            assert await repo.acknowledge(delivery.id, delivery.claim_token, now=now)
        elif status is DeliveryStatus.DEAD:
            assert await repo.fail(
                delivery.id,
                delivery.claim_token,
                DeliveryErrorCode.HANDLER_FAILED,
                now=now,
            )
        elif status is DeliveryStatus.PENDING:
            assert await repo.fail(
                delivery.id,
                delivery.claim_token,
                DeliveryErrorCode.HANDLER_FAILED,
                retry_at=now,
                now=now,
            )
    return claimed


@pytest.mark.parametrize("duration", [timedelta(0), timedelta(seconds=-1)])
def test_retention_requires_an_explicit_positive_window(duration):
    with pytest.raises(ValueError, match="positive"):
        PayloadRetentionPolicy(duration)


def test_retention_cutoff_is_timezone_aware():
    assert POLICY.dead_before(EXPIRES) == NOW
    with pytest.raises(ValueError, match="timezone-aware"):
        POLICY.dead_before(NOW.replace(tzinfo=None))


@pytest.mark.integration
class TestPayloadRetention:
    async def test_successful_payloads_purge_immediately_and_idempotently(
        self, session, envelope
    ):
        await seed(session, envelope, ("first", "second"))
        claimed = await transition(session, (DeliveryStatus.DONE,) * 2)
        repo = OutboxRepo(session)
        assert await repo.purge_payloads(1, POLICY, now=NOW) == 1
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 0
        stored = await session.get(OutboxEvent, envelope[0].event_id)
        assert stored.payload_state is PayloadState.PURGED
        assert stored.payload_purged_at == NOW
        assert stored.ciphertext is None
        assert stored.nonce is None
        assert stored.key_version == envelope[1].key_version
        for delivery in claimed:
            history = await session.get(OutboxDelivery, delivery.id)
            assert history.status is DeliveryStatus.DONE
            assert history.attempts == 1

    @pytest.mark.parametrize(
        "statuses",
        [
            (DeliveryStatus.PENDING,),
            (DeliveryStatus.PROCESSING,),
            (DeliveryStatus.DONE, DeliveryStatus.PENDING),
            (DeliveryStatus.DEAD, DeliveryStatus.PENDING),
            (DeliveryStatus.DONE, DeliveryStatus.PROCESSING),
            (DeliveryStatus.DEAD, DeliveryStatus.PROCESSING),
        ],
    )
    async def test_active_work_is_never_purged(self, session, envelope, statuses):
        await seed(
            session, envelope, tuple(f"handler-{n}" for n in range(len(statuses)))
        )
        await transition(session, statuses)
        # Expired leases are still PROCESSING until explicitly recovered.
        assert await OutboxRepo(session).purge_payloads(10, POLICY, now=EXPIRES) == 0
        stored = await session.get(OutboxEvent, envelope[0].event_id)
        assert stored.payload_state is PayloadState.AVAILABLE
        assert stored.ciphertext == envelope[1].ciphertext

    @pytest.mark.parametrize(
        "statuses",
        [(DeliveryStatus.DEAD,), (DeliveryStatus.DONE, DeliveryStatus.DEAD)],
    )
    async def test_dead_payload_gets_its_full_recovery_window(
        self, session, envelope, statuses
    ):
        await seed(
            session, envelope, tuple(f"handler-{n}" for n in range(len(statuses)))
        )
        await transition(session, statuses)
        repo = OutboxRepo(session)
        assert (
            await repo.purge_payloads(
                1, POLICY, now=EXPIRES - timedelta(microseconds=1)
            )
            == 0
        )
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 1

    async def test_each_dead_delivery_gets_its_own_window(self, session, envelope):
        await seed(session, envelope, ("first", "second"))
        repo = OutboxRepo(session)
        first, second = await repo.claim(2, LEASE, now=NOW)
        assert await repo.fail(
            first.id, first.claim_token, DeliveryErrorCode.HANDLER_FAILED, now=NOW
        )
        later = NOW + timedelta(seconds=10)
        assert await repo.fail(
            second.id, second.claim_token, DeliveryErrorCode.HANDLER_FAILED, now=later
        )
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 0
        assert (
            await repo.purge_payloads(1, POLICY, now=EXPIRES + timedelta(seconds=10))
            == 1
        )

    async def test_purge_is_bounded_and_ignores_orphan_events(self, session, envelope):
        await seed(session, envelope)
        second = (replace(envelope[0], event_id=uuid4()), envelope[1])
        await seed(session, second)
        repo = OutboxRepo(session)
        await transition(session, (DeliveryStatus.DONE,) * 2)
        assert await repo.purge_payloads(1, POLICY, now=NOW) == 1
        assert await repo.purge_payloads(1, POLICY, now=NOW) == 1
        orphan = (replace(envelope[0], event_id=uuid4()), envelope[1])
        await seed(session, orphan)
        await session.execute(
            delete(OutboxDelivery).where(OutboxDelivery.event_id == orphan[0].event_id)
        )
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 0

    async def test_replay_preserves_identity_attempts_and_successful_siblings(
        self, session, envelope
    ):
        await seed(session, envelope, ("first", "second"))
        done, dead = await transition(
            session, (DeliveryStatus.DONE, DeliveryStatus.DEAD)
        )
        repo = OutboxRepo(session)
        assert await repo.replay(dead.id, now=EXPIRES)
        assert not await repo.replay(dead.id, now=EXPIRES)
        history = await session.get(OutboxDelivery, dead.id)
        assert history.status is DeliveryStatus.PENDING
        assert history.attempts == 1
        assert history.error_code == DeliveryErrorCode.HANDLER_FAILED
        assert history.dead_at is None
        assert history.available_at == EXPIRES
        assert (
            await session.get(OutboxDelivery, done.id)
        ).status is DeliveryStatus.DONE
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 0
        retried = (await repo.claim(2, LEASE, now=EXPIRES))[0]
        assert retried.id == dead.id
        assert retried.attempts == 2

    @pytest.mark.parametrize(
        "status",
        [DeliveryStatus.PENDING, DeliveryStatus.PROCESSING, DeliveryStatus.DONE],
    )
    async def test_replay_rejects_non_dead_deliveries(self, session, envelope, status):
        await seed(session, envelope)
        claimed = await transition(session, (status,))
        assert not await OutboxRepo(session).replay(claimed[0].id, now=NOW)

    async def test_purged_or_missing_work_cannot_be_replayed(self, session, envelope):
        await seed(session, envelope)
        dead = (await transition(session, (DeliveryStatus.DEAD,)))[0]
        repo = OutboxRepo(session)
        assert not await repo.replay(uuid4(), now=NOW)
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 1
        assert not await repo.replay(dead.id, now=EXPIRES)
        assert (
            await session.get(OutboxDelivery, dead.id)
        ).status is DeliveryStatus.DEAD

    async def test_failed_replay_starts_a_new_dead_recovery_window(
        self, session, envelope
    ):
        await seed(session, envelope)
        dead = (await transition(session, (DeliveryStatus.DEAD,)))[0]
        repo = OutboxRepo(session)
        assert await repo.replay(dead.id, now=EXPIRES)
        await transition(session, (DeliveryStatus.DEAD,), now=EXPIRES)
        assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 0
        assert (
            await repo.purge_payloads(1, POLICY, now=EXPIRES + POLICY.dead_retention)
            == 1
        )

    async def test_invalid_purge_limit_is_rejected(self, session):
        with pytest.raises(ValueError, match="positive"):
            await OutboxRepo(session).purge_payloads(0, POLICY)

    async def test_database_time_is_supported(self, session, envelope):
        repo = OutboxRepo(session)
        await repo.add(*envelope, ("first",))
        claimed = (await repo.claim(1, LEASE))[0]
        assert await repo.fail(
            claimed.id, claimed.claim_token, DeliveryErrorCode.HANDLER_FAILED
        )
        assert await repo.purge_payloads(1, POLICY) == 0
        assert await repo.replay(claimed.id)
        claimed = (await repo.claim(1, LEASE))[0]
        assert await repo.acknowledge(claimed.id, claimed.claim_token)
        assert await repo.purge_payloads(1, POLICY) == 1

    async def test_replay_wins_against_purge(self, committed_store, envelope):
        async with committed_store.begin() as session:
            _, dead = await transition(
                session, (DeliveryStatus.DONE, DeliveryStatus.DEAD)
            )
        async with committed_store() as replaying, committed_store() as purging:
            assert await OutboxRepo(replaying).replay(dead.id, now=EXPIRES)
            # The parent remains locked until commit; cleanup must skip it.
            assert (
                await asyncio.wait_for(
                    OutboxRepo(purging).purge_payloads(1, POLICY, now=EXPIRES),
                    timeout=5,
                )
                == 0
            )
            await replaying.commit()
            assert await OutboxRepo(purging).purge_payloads(1, POLICY, now=EXPIRES) == 0
        async with committed_store() as session:
            stored = await session.get(OutboxEvent, envelope[0].event_id)
            assert stored.payload_state is PayloadState.AVAILABLE
            assert (
                await session.get(OutboxDelivery, dead.id)
            ).status is DeliveryStatus.PENDING

    @pytest.mark.parametrize("commit_purge", [True, False])
    async def test_replay_waits_for_purge_and_observes_its_outcome(
        self, committed_store, envelope, commit_purge
    ):
        async with committed_store.begin() as session:
            _, dead = await transition(
                session, (DeliveryStatus.DONE, DeliveryStatus.DEAD)
            )
        async with committed_store() as purging, committed_store() as replaying:
            assert await OutboxRepo(purging).purge_payloads(1, POLICY, now=EXPIRES) == 1
            connection = await replaying.connection()
            locking = asyncio.Event()

            def before_execute(conn, cursor, statement, parameters, context, many):
                if "FOR UPDATE" in statement:
                    locking.set()

            event.listen(
                connection.sync_connection, "before_cursor_execute", before_execute
            )
            task = asyncio.create_task(
                OutboxRepo(replaying).replay(dead.id, now=EXPIRES)
            )
            try:
                await asyncio.wait_for(locking.wait(), timeout=5)
                assert not task.done()
                if commit_purge:
                    await purging.commit()
                else:
                    await purging.rollback()
                assert await asyncio.wait_for(task, timeout=5) is not commit_purge
                await replaying.commit()
            finally:
                event.remove(
                    connection.sync_connection, "before_cursor_execute", before_execute
                )
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        async with committed_store() as session:
            stored = await session.get(OutboxEvent, envelope[0].event_id)
            assert stored.payload_state is (
                PayloadState.PURGED if commit_purge else PayloadState.AVAILABLE
            )

    async def test_two_purgers_do_not_process_the_same_event(self, committed_store):
        async with committed_store.begin() as session:
            await transition(session, (DeliveryStatus.DONE,) * 2)
        async with committed_store() as first, committed_store() as second:
            assert await OutboxRepo(first).purge_payloads(1, POLICY, now=NOW) == 1
            assert (
                await asyncio.wait_for(
                    OutboxRepo(second).purge_payloads(1, POLICY, now=NOW), timeout=5
                )
                == 0
            )
            await first.rollback()
            assert await OutboxRepo(second).purge_payloads(1, POLICY, now=NOW) == 1

    async def test_replay_rollback_leaves_dead_payload_eligible(self, committed_store):
        async with committed_store.begin() as session:
            _, dead = await transition(
                session, (DeliveryStatus.DONE, DeliveryStatus.DEAD)
            )
        async with committed_store() as session:
            repo = OutboxRepo(session)
            assert await repo.replay(dead.id, now=EXPIRES)
            await session.rollback()
            assert await repo.purge_payloads(1, POLICY, now=EXPIRES) == 1

    @pytest.mark.parametrize("operation", ["purge", "replay"])
    async def test_stale_snapshot_isolation_is_rejected(
        self, committed_store, operation
    ):
        async with committed_store() as session:
            await session.connection(
                execution_options={"isolation_level": "REPEATABLE READ"}
            )
            with pytest.raises(ValueError, match="READ COMMITTED"):
                repo = OutboxRepo(session)
                if operation == "purge":
                    await repo.purge_payloads(1, POLICY, now=NOW)
                else:
                    await repo.replay(uuid4(), now=NOW)
