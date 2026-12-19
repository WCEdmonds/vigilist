"""review projects: a document scope and the AI batches in flight

A review project may cover a chosen set of documents (a saved search or a
query, resolved when the project is made) instead of the whole matter.
`scope` describes the choice; `scope_document_ids` is the snapshot of matching
document ids, so the set does not drift as tags and text change. `batches`
records the Message Batches submitted for the project and whether each one's
results have been applied, so a restart never loses or double-applies them.

Revision ID: j8s9t0u1v2w3
Revises: i7r8s9t0u1v2
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "j8s9t0u1v2w3"
down_revision = "i7r8s9t0u1v2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("review_projects", sa.Column("scope", JSONB(), nullable=True))
    op.add_column("review_projects", sa.Column("scope_document_ids", JSONB(), nullable=True))
    op.add_column("review_projects", sa.Column(
        "batches", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))


def downgrade():
    op.drop_column("review_projects", "batches")
    op.drop_column("review_projects", "scope_document_ids")
    op.drop_column("review_projects", "scope")
