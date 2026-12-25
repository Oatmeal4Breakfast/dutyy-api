"""Track when dead deliveries enter their payload recovery window.

Revision ID: a74e2c09d681
Revises: 7b04612f8e3f
"""

import sqlalchemy as sa

from alembic import op

revision = "a74e2c09d681"
down_revision = "7b04612f8e3f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "outbox_deliveries",
        sa.Column("dead_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Historical failure times are unknown: give existing dead work a full
    # recovery window from migration time, rather than purging it prematurely.
    op.execute(
        sa.text(
            "UPDATE outbox_deliveries SET dead_at = statement_timestamp()"
            " WHERE status = 'dead'"
        )
    )
    op.create_check_constraint(
        "ck_outbox_delivery_dead_at",
        "outbox_deliveries",
        "(status = 'dead' AND dead_at IS NOT NULL)"
        " OR (status <> 'dead' AND dead_at IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_outbox_delivery_dead_at", "outbox_deliveries", type_="check")
    op.drop_column("outbox_deliveries", "dead_at")
