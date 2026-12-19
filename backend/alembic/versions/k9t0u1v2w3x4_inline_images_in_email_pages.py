"""inline images drawn in email pages; sets may leave those attachments out

`documents.inline_drawn` records, for an email laid out on pages, which of
its family's attachment documents are drawn inside those pages (inline
images), and `documents.inline_replaced` which of those the drawing stands
in for (small logos and icons). A production set created with
`omit_inline_attachments` leaves the replaced attachments out at lock and
records them in `omitted_items`, so unlock can put them back.

Revision ID: k9t0u1v2w3x4
Revises: j8s9t0u1v2w3
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "k9t0u1v2w3x4"
down_revision = "j8s9t0u1v2w3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("documents", sa.Column("inline_drawn", JSONB(), nullable=True))
    op.add_column("documents", sa.Column("inline_replaced", JSONB(), nullable=True))
    op.add_column("production_sets", sa.Column(
        "omit_inline_attachments", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("production_sets", sa.Column("omitted_items", JSONB(), nullable=True))


def downgrade():
    op.drop_column("production_sets", "omitted_items")
    op.drop_column("production_sets", "omit_inline_attachments")
    op.drop_column("documents", "inline_replaced")
    op.drop_column("documents", "inline_drawn")
