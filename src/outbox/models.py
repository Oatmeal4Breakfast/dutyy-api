"""Declarative persistence models for the outbox infrastructure."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.outbox.states import DeliveryStatus, PayloadState


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint("schema_version > 0", name="ck_outbox_event_schema_version"),
        CheckConstraint("length(event_type) > 0", name="ck_outbox_event_type"),
        CheckConstraint("length(key_version) > 0", name="ck_outbox_key_version"),
        CheckConstraint("octet_length(nonce) = 12", name="ck_outbox_nonce_length"),
        CheckConstraint(
            "octet_length(ciphertext) >= 16", name="ck_outbox_ciphertext_length"
        ),
        CheckConstraint(
            "(payload_state = 'available' AND ciphertext IS NOT NULL"
            " AND nonce IS NOT NULL AND payload_purged_at IS NULL)"
            " OR (payload_state = 'purged' AND ciphertext IS NULL"
            " AND nonce IS NULL AND payload_purged_at IS NOT NULL)",
            name="ck_outbox_payload_lifecycle",
        ),
    )

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ciphertext: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, repr=False
    )
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, repr=False)
    key_version: Mapped[str] = mapped_column(String, nullable=False)
    payload_state: Mapped[PayloadState] = mapped_column(
        Enum(
            PayloadState,
            native_enum=False,
            create_constraint=True,
            name="ck_outbox_payload_state",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=PayloadState.AVAILABLE,
        server_default=PayloadState.AVAILABLE.value,
    )
    payload_purged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )


class OutboxDelivery(Base):
    __tablename__ = "outbox_deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "handler_name", name="uq_outbox_event_handler"),
        CheckConstraint("length(handler_name) > 0", name="ck_outbox_handler_name"),
        CheckConstraint("attempts >= 0", name="ck_outbox_attempts"),
        CheckConstraint(
            "(status = 'processing' AND lease_until IS NOT NULL"
            " AND claim_token IS NOT NULL)"
            " OR (status <> 'processing' AND lease_until IS NULL"
            " AND claim_token IS NULL)",
            name="ck_outbox_delivery_lease",
        ),
        CheckConstraint(
            "(status = 'done' AND completed_at IS NOT NULL)"
            " OR (status <> 'done' AND completed_at IS NULL)",
            name="ck_outbox_delivery_completion",
        ),
        CheckConstraint(
            "(status = 'dead' AND dead_at IS NOT NULL)"
            " OR (status <> 'dead' AND dead_at IS NULL)",
            name="ck_outbox_delivery_dead_at",
        ),
        Index(
            "ix_outbox_pending",
            "available_at",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_outbox_expired_leases",
            "lease_until",
            "id",
            postgresql_where=text("status = 'processing'"),
        ),
    )

    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("outbox_events.event_id", ondelete="CASCADE"), nullable=False
    )
    handler_name: Mapped[str] = mapped_column(String, nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid4)
    status: Mapped[DeliveryStatus] = mapped_column(
        Enum(
            DeliveryStatus,
            native_enum=False,
            create_constraint=True,
            name="ck_outbox_delivery_status",
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=DeliveryStatus.PENDING,
        server_default=DeliveryStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    claim_token: Mapped[UUID | None] = mapped_column(nullable=True, default=None)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    dead_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    error_code: Mapped[str | None] = mapped_column(String, nullable=True, default=None)
