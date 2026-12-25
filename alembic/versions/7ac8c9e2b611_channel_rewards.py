"""Atomic one-time channel reward ledger; no existing balance mutation.

Revision ID: 7ac8c9e2b611
Revises: 9c2a6f17d430
"""
from alembic import op
import sqlalchemy as sa

revision = "7ac8c9e2b611"
down_revision = "9c2a6f17d430"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_rewards",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("tokens = 23", name="ck_channel_reward_tokens"),
    )


def downgrade() -> None:
    # Deliberately do not debit any user. A previously granted reward is theirs.
    # Deployments should not downgrade this ledger while the reward is enabled.
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM channel_rewards)")).scalar():
        raise RuntimeError("Cannot discard granted channel rewards: preserve the ledger on rollback")
    op.drop_table("channel_rewards")
