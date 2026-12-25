"""Opt-in marketing and durable attempts; every scenario off by default.

Revision ID: 9c2a6f17d430
Revises: f14a8c0d5231
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "9c2a6f17d430"
down_revision = "f14a8c0d5231"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "marketing_preferences",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("offset_minutes", sa.Integer()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("offset_minutes BETWEEN -720 AND 840", name="ck_marketing_offset"),
        sa.CheckConstraint("NOT enabled OR offset_minutes IS NOT NULL", name="ck_marketing_consent_offset"),
    )
    op.create_table(
        "marketing_control",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("enabled_scenarios", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_marketing_control_singleton"),
    )
    op.create_table(
        "marketing_attempts",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("scenario", sa.String(32), primary_key=True),
        sa.Column("trigger_key", sa.String(64), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="claimed"),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("scenario IN ('balance','inactivity','clean_trial','trial_offer')",
                           name="ck_marketing_scenario"),
        sa.CheckConstraint("state IN ('claimed','sent','failed','uncertain','refused','cancelled')",
                           name="ck_marketing_attempt_state"),
    )
    op.create_index("ix_marketing_attempts_user_time", "marketing_attempts", ["user_id", "attempted_at"])


def downgrade() -> None:
    op.drop_table("marketing_attempts")
    op.drop_table("marketing_control")
    op.drop_table("marketing_preferences")
