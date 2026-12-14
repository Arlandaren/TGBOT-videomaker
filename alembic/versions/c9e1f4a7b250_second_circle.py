"""второй круг приглашений: доля того, кто пригласил пригласившего

Revision ID: c9e1f4a7b250
Revises: b4c7e2d9a613
Create Date: 2026-12-15 01:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c9e1f4a7b250'
down_revision: Union[str, None] = 'b4c7e2d9a613'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('payments', sa.Column('ref2_bonus', sa.Integer(), server_default='0', nullable=False))
    op.add_column('payments', sa.Column('ref2_kopecks', sa.Integer(), server_default='0', nullable=False))


def downgrade() -> None:
    op.drop_column('payments', 'ref2_kopecks')
    op.drop_column('payments', 'ref2_bonus')
