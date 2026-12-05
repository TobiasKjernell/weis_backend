"""add press release and tracks

Revision ID: c4f8a2d91b37
Revises: b7d2e41c9a10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c4f8a2d91b37'
down_revision: Union[str, Sequence[str], None] = 'b7d2e41c9a10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('press_releases',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('format', sa.String(length=100), nullable=False),
    sa.Column('release_date', sa.String(length=100), nullable=False),
    sa.Column('label', sa.String(length=100), nullable=False),
    sa.Column('description', sa.String(length=4000), nullable=False),
    sa.Column('press_email', sa.String(length=255), nullable=False),
    sa.Column('labels_email', sa.String(length=255), nullable=False),
    sa.Column('cover_key', sa.String(length=500), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_press_releases_user_id'), 'press_releases', ['user_id'], unique=True)
    op.create_table('press_tracks',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('duration_seconds', sa.Integer(), nullable=True),
    sa.Column('audio_key', sa.String(length=500), nullable=False),
    sa.Column('master_key', sa.String(length=500), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_press_tracks_user_id'), 'press_tracks', ['user_id'], unique=False)


def downgrade() -> None:
    op.drop_table('press_tracks')
    op.drop_table('press_releases')
