"""Add encrypted outbox events and deliveries with explicit payload lifecycle.

Revision ID: f3b92d6a8e10
Revises: c84f1a7d2e90
"""

import sqlalchemy as sa

from alembic import op

revision = "f3b92d6a8e10"
down_revision = "c84f1a7d2e90"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outbox_events",
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("nonce", sa.LargeBinary(), nullable=True),
        sa.Column("key_version", sa.String(), nullable=False),
        sa.Column(
            "payload_state",
            sa.Enum("available", "purged", native_enum=False),
            nullable=False,
            server_default="available",
        ),
        sa.Column("payload_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("schema_version > 0", name="ck_outbox_event_schema_version"),
        sa.CheckConstraint("length(event_type) > 0", name="ck_outbox_event_type"),
        sa.CheckConstraint("length(key_version) > 0", name="ck_outbox_key_version"),
        sa.CheckConstraint("octet_length(nonce) = 12", name="ck_outbox_nonce_length"),
        sa.CheckConstraint(
            "octet_length(ciphertext) >= 16", name="ck_outbox_ciphertext_length"
        ),
        sa.CheckConstraint(
            "payload_state IN ('available', 'purged')",
            name="ck_outbox_payload_state",
        ),
        sa.CheckConstraint(
            "(payload_state = 'available' AND ciphertext IS NOT NULL"
            " AND nonce IS NOT NULL AND payload_purged_at IS NULL)"
            " OR (payload_state = 'purged' AND ciphertext IS NULL"
            " AND nonce IS NULL AND payload_purged_at IS NOT NULL)",
            name="ck_outbox_payload_lifecycle",
        ),
    )
    op.create_table(
        "outbox_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "event_id",
            sa.Uuid(),
            sa.ForeignKey("outbox_events.event_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("handler_name", sa.String(), nullable=False),
        sa.Column(
            "status",
            sa.Enum("pending", "processing", "done", "dead", native_enum=False),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.Uuid()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String()),
        sa.UniqueConstraint("event_id", "handler_name", name="uq_outbox_event_handler"),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'dead')",
            name="ck_outbox_delivery_status",
        ),
        sa.CheckConstraint("length(handler_name) > 0", name="ck_outbox_handler_name"),
        sa.CheckConstraint("attempts >= 0", name="ck_outbox_attempts"),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_until IS NOT NULL"
            " AND claim_token IS NOT NULL)"
            " OR (status <> 'processing' AND lease_until IS NULL AND claim_token IS NULL)",
            name="ck_outbox_delivery_lease",
        ),
        sa.CheckConstraint(
            "(status = 'done' AND completed_at IS NOT NULL)"
            " OR (status <> 'done' AND completed_at IS NULL)",
            name="ck_outbox_delivery_completion",
        ),
    )
    op.create_index(
        "ix_outbox_pending",
        "outbox_deliveries",
        ["available_at", "id"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_outbox_expired_leases",
        "outbox_deliveries",
        ["lease_until", "id"],
        postgresql_where=sa.text("status = 'processing'"),
    )


def downgrade() -> None:
    op.drop_table("outbox_deliveries")
    op.drop_table("outbox_events")
