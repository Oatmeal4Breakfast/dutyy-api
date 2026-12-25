"""Transactional primitives. Callers own commit/rollback and retry policy.

Do not log statement parameters or raw database exceptions: inserts contain
ciphertext. No method decrypts data or schedules handlers.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.outbox.encryption import EncryptedPayload, EventMetadata
from src.outbox.models import OutboxDelivery, OutboxEvent
from src.outbox.retention import PayloadRetentionPolicy
from src.outbox.states import DeliveryErrorCode, DeliveryStatus, PayloadState


@dataclass(frozen=True)
class ClaimedDelivery:
    id: UUID
    handler_name: str
    attempts: int
    claim_token: UUID
    lease_until: datetime
    metadata: EventMetadata
    payload: EncryptedPayload = field(repr=False)


def _aware(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Outbox timestamps must be timezone-aware")
    return value


class OutboxRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _now(self, now: datetime | None) -> datetime:
        if now is not None:
            return _aware(now)
        result = await self._session.execute(select(func.clock_timestamp()))
        return result.scalar_one()

    async def _require_read_committed(self) -> None:
        # Purge rechecks eligibility after taking parent locks. A repeatable-read
        # snapshot could still see DEAD work that a concurrent replay requeued.
        connection = await self._session.connection()
        if await connection.get_isolation_level() != "READ COMMITTED":
            raise ValueError("Outbox purge/replay require READ COMMITTED isolation")

    async def add(
        self,
        metadata: EventMetadata,
        payload: EncryptedPayload,
        handler_names: tuple[str, ...],
        *,
        available_at: datetime | None = None,
    ) -> None:
        """Insert an event and its deliveries in the caller's transaction.

        Duplicate event/handler IDs fail rather than overwrite immutable data.
        The future producer must skip known unsubscribed events before calling.
        Any insert failure requires caller rollback, including earlier inserts.
        """
        if not handler_names or any(not name for name in handler_names):
            raise ValueError("Outbox events require named handlers")
        if len(set(handler_names)) != len(handler_names):
            raise ValueError("Outbox handler names must be unique")
        now = await self._now(available_at)
        await self._session.execute(
            insert(OutboxEvent).values(
                event_id=metadata.event_id,
                event_type=metadata.event_type,
                schema_version=metadata.schema_version,
                occurred_at=metadata.occurred_at,
                ciphertext=payload.ciphertext,
                nonce=payload.nonce,
                key_version=payload.key_version,
                payload_state=PayloadState.AVAILABLE,
            )
        )
        await self._session.execute(
            insert(OutboxDelivery),
            [
                {
                    "id": uuid4(),
                    "event_id": metadata.event_id,
                    "handler_name": name,
                    "available_at": now,
                }
                for name in handler_names
            ],
        )

    async def claim(
        self, limit: int, lease_duration: timedelta, *, now: datetime | None = None
    ) -> list[ClaimedDelivery]:
        """Claim no more than available execution capacity, then caller commits."""
        if limit < 1 or lease_duration <= timedelta(0):
            raise ValueError("Claim limit and lease duration must be positive")
        now = await self._now(now)
        rows = (
            (
                await self._session.execute(
                    select(
                        OutboxDelivery.id,
                        OutboxDelivery.event_id,
                        OutboxDelivery.handler_name,
                        OutboxDelivery.attempts,
                        OutboxEvent.event_type,
                        OutboxEvent.schema_version,
                        OutboxEvent.occurred_at,
                        OutboxEvent.ciphertext,
                        OutboxEvent.nonce,
                        OutboxEvent.key_version,
                    )
                    .join(OutboxEvent)
                    .where(
                        OutboxDelivery.status == DeliveryStatus.PENDING,
                        OutboxDelivery.available_at <= now,
                        OutboxEvent.payload_state == PayloadState.AVAILABLE,
                    )
                    .order_by(OutboxDelivery.available_at, OutboxDelivery.id)
                    .limit(limit)
                    .with_for_update(of=OutboxDelivery, skip_locked=True)
                )
            )
            .mappings()
            .all()
        )
        claimed = []
        for row in rows:
            token = uuid4()
            lease_until = now + lease_duration
            await self._session.execute(
                update(OutboxDelivery)
                .where(OutboxDelivery.id == row.id)
                .values(
                    status=DeliveryStatus.PROCESSING,
                    attempts=row.attempts + 1,
                    claim_token=token,
                    lease_until=lease_until,
                )
            )
            claimed.append(
                ClaimedDelivery(
                    row.id,
                    row.handler_name,
                    row.attempts + 1,
                    token,
                    lease_until,
                    EventMetadata(
                        row.event_id,
                        row.event_type,
                        row.schema_version,
                        row.occurred_at,
                    ),
                    EncryptedPayload(row.ciphertext, row.nonce, row.key_version),
                )
            )
        return claimed

    def _owned(self, delivery_id: UUID, claim_token: UUID, now: datetime):
        return update(OutboxDelivery).where(
            OutboxDelivery.id == delivery_id,
            OutboxDelivery.status == DeliveryStatus.PROCESSING,
            OutboxDelivery.claim_token == claim_token,
            OutboxDelivery.lease_until > now,
        )

    async def acknowledge(
        self, delivery_id: UUID, claim_token: UUID, *, now: datetime | None = None
    ) -> bool:
        now = await self._now(now)
        result = await self._session.execute(
            self._owned(delivery_id, claim_token, now)
            .values(
                status=DeliveryStatus.DONE,
                completed_at=now,
                lease_until=None,
                claim_token=None,
                error_code=None,
            )
            .returning(OutboxDelivery.id)
        )
        return result.scalar_one_or_none() is not None

    async def fail(
        self,
        delivery_id: UUID,
        claim_token: UUID,
        error_code: DeliveryErrorCode,
        *,
        retry_at: datetime | None = None,
        now: datetime | None = None,
    ) -> bool:
        """retry_at=None parks the delivery as dead; otherwise schedule a retry."""
        if not isinstance(error_code, DeliveryErrorCode):
            raise ValueError("An allowlisted outbox error code is required")
        now = await self._now(now)
        values = dict(
            status=(
                DeliveryStatus.DEAD if retry_at is None else DeliveryStatus.PENDING
            ),
            error_code=error_code.value,
            lease_until=None,
            claim_token=None,
            dead_at=now if retry_at is None else None,
        )
        if retry_at is not None:
            values["available_at"] = _aware(retry_at)
        result = await self._session.execute(
            self._owned(delivery_id, claim_token, now)
            .values(**values)
            .returning(OutboxDelivery.id)
        )
        return result.scalar_one_or_none() is not None

    async def recover_expired(self, limit: int, *, now: datetime | None = None) -> int:
        """Recover bounded expired work, skipping rows locked by other workers."""
        if limit < 1:
            raise ValueError("Recovery limit must be positive")
        now = await self._now(now)
        expired = (
            select(OutboxDelivery.id)
            .where(
                OutboxDelivery.status == DeliveryStatus.PROCESSING,
                OutboxDelivery.lease_until <= now,
            )
            .order_by(OutboxDelivery.lease_until, OutboxDelivery.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(OutboxDelivery)
            .where(OutboxDelivery.id.in_(expired))
            .values(
                status=DeliveryStatus.PENDING,
                available_at=now,
                lease_until=None,
                claim_token=None,
                error_code=DeliveryErrorCode.LEASE_EXPIRED.value,
            )
            .returning(OutboxDelivery.id)
        )
        return len(result.all())

    async def replay(self, delivery_id: UUID, *, now: datetime | None = None) -> bool:
        """Requeue DEAD work only while its payload exists; caller commits.

        Parent-first lock order serializes replay with purge. No effects are
        repeated here; completed siblings and delivery identity are unchanged.
        """
        await self._require_read_committed()
        event_id = await self._session.scalar(
            select(OutboxDelivery.event_id).where(OutboxDelivery.id == delivery_id)
        )
        if event_id is None:
            return False
        state = await self._session.scalar(
            select(OutboxEvent.payload_state)
            .where(OutboxEvent.event_id == event_id)
            .with_for_update()
        )
        if state != PayloadState.AVAILABLE:
            return False
        # Take the timestamp after acquiring the potentially contended lock.
        now = await self._now(now)
        result = await self._session.execute(
            update(OutboxDelivery)
            .where(
                OutboxDelivery.id == delivery_id,
                OutboxDelivery.status == DeliveryStatus.DEAD,
            )
            .values(
                status=DeliveryStatus.PENDING,
                available_at=now,
                dead_at=None,
            )
            .returning(OutboxDelivery.id)
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    def _purge_eligible(dead_before: datetime):
        has_deliveries = (
            select(OutboxDelivery.id)
            .where(OutboxDelivery.event_id == OutboxEvent.event_id)
            .exists()
        )
        blocked = (
            select(OutboxDelivery.id)
            .where(
                OutboxDelivery.event_id == OutboxEvent.event_id,
                or_(
                    OutboxDelivery.status.not_in(
                        (DeliveryStatus.DONE, DeliveryStatus.DEAD)
                    ),
                    and_(
                        OutboxDelivery.status == DeliveryStatus.DEAD,
                        or_(
                            OutboxDelivery.dead_at.is_(None),
                            OutboxDelivery.dead_at > dead_before,
                        ),
                    ),
                ),
            )
            .exists()
        )
        return and_(
            OutboxEvent.payload_state == PayloadState.AVAILABLE,
            has_deliveries,
            ~blocked,
        )

    async def purge_payloads(
        self,
        limit: int,
        policy: PayloadRetentionPolicy,
        *,
        now: datetime | None = None,
    ) -> int:
        """Erase bounded eligible payloads, not event/delivery history.

        All DONE: eligible immediately. Otherwise every delivery must be terminal
        and every DEAD recovery window must have expired. Lock parents first,
        skip contended events, and recheck eligibility in a fresh statement.
        """
        if limit < 1:
            raise ValueError("Purge limit must be positive")
        await self._require_read_committed()
        now = await self._now(now)
        eligible = self._purge_eligible(policy.dead_before(now))
        event_ids = (
            await self._session.scalars(
                select(OutboxEvent.event_id)
                .where(eligible)
                .order_by(OutboxEvent.occurred_at, OutboxEvent.event_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not event_ids:
            return 0
        result = await self._session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.event_id.in_(event_ids), eligible)
            .values(
                payload_state=PayloadState.PURGED,
                ciphertext=None,
                nonce=None,
                payload_purged_at=now,
            )
            .returning(OutboxEvent.event_id)
        )
        return len(result.all())
