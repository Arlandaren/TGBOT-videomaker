"""Audit and deduplicate administrator actions.

Revision ID: d6c3481e96b0
Revises: c9e1f4a7b250
"""

from alembic import op
import sqlalchemy as sa

revision = "d6c3481e96b0"
down_revision = "c9e1f4a7b250"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_actions",
        sa.Column("request_id", sa.String(96), primary_key=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("tokens", sa.Integer()),
        sa.Column("balance_after", sa.Integer()),
        sa.Column("outcome", sa.String(16)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("admin_actions")
