"""wata_orders — оплата пакетов через WATA вместо PayHot

Таблица `payhot_orders` остаётся как история прежних заказов: код её больше не
читает, но зачисленные по ней оплаты лежат в `payments` и видны в «Тарифах».

Revision ID: a8d3f5c2e914
Revises: e3b7c1a9d4f2
Create Date: 2026-12-13 18:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'a8d3f5c2e914'
down_revision: Union[str, None] = 'e3b7c1a9d4f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'wata_orders',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('user_id', sa.BigInteger(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tokens', sa.Integer(), nullable=False),
        sa.Column('rub', sa.Integer(), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('link_id', sa.String(length=64), nullable=True, unique=True),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('transaction_id', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=32), server_default='created', nullable=False),
        sa.Column('credited', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_wata_orders_user_id', 'wata_orders', ['user_id'])
    op.create_index('ix_wata_orders_created_at', 'wata_orders', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_wata_orders_created_at', table_name='wata_orders')
    op.drop_index('ix_wata_orders_user_id', table_name='wata_orders')
    op.drop_table('wata_orders')
