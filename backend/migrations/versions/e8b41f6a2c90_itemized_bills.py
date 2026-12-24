"""itemized bills: which model, token type and API key each charge is for

Revision ID: e8b41f6a2c90
Revises: c5f2a9e7d413
Create Date: 2026-12-24 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e8b41f6a2c90'
down_revision: Union[str, Sequence[str], None] = 'c5f2a9e7d413'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('billed_costs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('model', sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column('token_type', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('api_key_id', sa.String(length=100), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('billed_costs', schema=None) as batch_op:
        batch_op.drop_column('api_key_id')
        batch_op.drop_column('token_type')
        batch_op.drop_column('model')
