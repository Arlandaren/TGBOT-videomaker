"""партнёры: статус у пользователя и доход деньгами с оплат приглашённых

Revision ID: b4c7e2d9a613
Revises: a8d3f5c2e914
Create Date: 2026-12-14 21:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b4c7e2d9a613'
down_revision: Union[str, None] = 'a8d3f5c2e914'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('partner_since', sa.DateTime(timezone=True), nullable=True))
    op.add_column('payments', sa.Column('ref_kopecks', sa.Integer(), server_default='0', nullable=False))


def downgrade() -> None:
    op.drop_column('payments', 'ref_kopecks')
    op.drop_column('users', 'partner_since')
