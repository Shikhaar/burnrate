"""cache_write_1h_tokens: cache writes kept for an hour, which cost more

Revision ID: a9e2f4b6c813
Revises: d4a7c93e5b18
Create Date: 2026-12-24 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a9e2f4b6c813'
down_revision: Union[str, Sequence[str], None] = 'd4a7c93e5b18'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('usage_events',
                  sa.Column('cache_write_1h_tokens', sa.Integer(), nullable=False, server_default='0'))


def downgrade() -> None:
    op.drop_column('usage_events', 'cache_write_1h_tokens')
