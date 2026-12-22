"""production sets may leave out chosen inline images of any size

`production_sets.omit_inline_images` lists the sha256 of images a reviewer
chose to leave out (a group logo, a person's photo): in a set that leaves
inline images out, an attachment with one of these images that its produced
email draws is left out at lock like the small ones, whatever its size.

Revision ID: l0u1v2w3x4y5
Revises: k9t0u1v2w3x4
Create Date: 2026-12-22
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "l0u1v2w3x4y5"
down_revision = "k9t0u1v2w3x4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("production_sets", sa.Column(
        "omit_inline_images", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))


def downgrade():
    op.drop_column("production_sets", "omit_inline_images")
