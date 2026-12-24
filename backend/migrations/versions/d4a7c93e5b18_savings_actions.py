"""savings_actions: savings tips that were acted on

Revision ID: d4a7c93e5b18
Revises: e8b41f6a2c90
Create Date: 2026-12-24 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd4a7c93e5b18'
down_revision: Union[str, Sequence[str], None] = 'e8b41f6a2c90'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The app creates missing tables when it starts, so this one may exist if it ran before the upgrade.
    op.create_table(
        'savings_actions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('insight_id', sa.String(length=500), nullable=False),
        sa.Column('kind', sa.String(length=30), nullable=False),
        sa.Column('title', sa.String(length=500), nullable=False),
        sa.Column('project', sa.String(length=100), nullable=False),
        sa.Column('feature', sa.String(length=100), nullable=True),
        sa.Column('teams', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('estimated_monthly_savings_usd', sa.Float(), nullable=False),
        sa.Column('applied_on', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_by', sa.String(length=254), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        if_not_exists=True,
    )
    op.create_index('ix_savings_actions_insight_id', 'savings_actions', ['insight_id'], if_not_exists=True)


def downgrade() -> None:
    op.drop_index('ix_savings_actions_insight_id', table_name='savings_actions')
    op.drop_table('savings_actions')
