"""Operational metadata for activity notifications; no user content.

Revision ID: f14a8c0d5231
Revises: d6c3481e96b0
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f14a8c0d5231"
down_revision = "d6c3481e96b0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "activity_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("event_key", sa.String(128), unique=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("reference_id", postgresql.UUID(as_uuid=True)),
        sa.Column("kind", sa.String(16)),
        sa.Column("version", sa.Integer()),
        sa.Column("size_bytes", sa.BigInteger()),
        sa.Column("duration_s", sa.Float()),
        sa.Column("http_status", sa.Integer()),
        sa.Column("error_code", sa.String(48)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_activity_events_created", "activity_events", ["created_at"])
    op.create_index("ix_activity_events_unpublished", "activity_events",
                    ["published_at", "created_at", "id"])


def downgrade() -> None:
    op.drop_table("activity_events")
