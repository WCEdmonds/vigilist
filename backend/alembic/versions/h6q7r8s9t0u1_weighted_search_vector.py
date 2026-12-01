"""documents: weighted search vector over every searchable field, kept by a trigger

The search vector used to hold the body text only, so Bates numbers, titles,
email subjects, senders/recipients and file names were unsearchable. It now
weights them:

  A  Bates number (as written, compacted, and split prefix/digits), title,
     email subject, file name
  B  from / to / cc / bcc
  D  body text (first 200,000 characters, as before)

"@" and "." are turned into spaces so addresses and domains are searchable by
their parts (build_tsquery splits typed tokens the same way).

A BEFORE INSERT/UPDATE trigger keeps it current whenever any of those fields
changes (AI titles, title edits, renumbering), and also whenever a caller
writes text_search_vector itself, so the older body-only writers in the app
are overridden with the full vector.

Existing rows are re-indexed by a batched backfill after deploy, not here,
so the deploy's migration step stays fast; until then they keep their
body-only vectors and search works as before.

Revision ID: h6q7r8s9t0u1
Revises: g5p6q7r8s9t0
Create Date: 2026-12-01
"""
from alembic import op

revision = "h6q7r8s9t0u1"
down_revision = "g5p6q7r8s9t0"
branch_labels = None
depends_on = None

SEARCH_VECTOR_FN = r"""
CREATE OR REPLACE FUNCTION documents_search_vector(
    p_bates text, p_title text, p_subject text, p_file text,
    p_from text, p_to text, p_cc text, p_bcc text, p_body text
) RETURNS tsvector
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT
    setweight(to_tsvector('english', concat_ws(' ',
        p_bates,
        regexp_replace(coalesce(p_bates, ''), '[\s_.-]+', '', 'g'),
        regexp_replace(coalesce(p_bates, ''), '([A-Za-z])([0-9])', '\1 \2', 'g'))), 'A')
    || setweight(to_tsvector('english', regexp_replace(
        concat_ws(' ', p_title, p_subject, p_file), '[@.]', ' ', 'g')), 'A')
    || setweight(to_tsvector('english', regexp_replace(
        concat_ws(' ', p_from, p_to, p_cc, p_bcc), '[@.<>"]', ' ', 'g')), 'B')
    || setweight(to_tsvector('english', regexp_replace(
        left(coalesce(p_body, ''), 200000), '[@.]', ' ', 'g')), 'D')
$$;
"""

TRIGGER_FN = r"""
CREATE OR REPLACE FUNCTION documents_search_vector_trg() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'INSERT'
     OR NEW.text_content IS DISTINCT FROM OLD.text_content
     OR NEW.title IS DISTINCT FROM OLD.title
     OR NEW.bates_begin IS DISTINCT FROM OLD.bates_begin
     OR NEW.file_name IS DISTINCT FROM OLD.file_name
     OR (NEW.metadata ->> 'File Name') IS DISTINCT FROM (OLD.metadata ->> 'File Name')
     OR NEW.email_subject IS DISTINCT FROM OLD.email_subject
     OR NEW.email_from IS DISTINCT FROM OLD.email_from
     OR NEW.email_to IS DISTINCT FROM OLD.email_to
     OR NEW.email_cc IS DISTINCT FROM OLD.email_cc
     OR NEW.email_bcc IS DISTINCT FROM OLD.email_bcc
     OR NEW.text_search_vector IS DISTINCT FROM OLD.text_search_vector
  THEN
    NEW.text_search_vector := documents_search_vector(
      NEW.bates_begin, NEW.title, NEW.email_subject,
      coalesce(NEW.file_name, NEW.metadata ->> 'File Name'),
      NEW.email_from, NEW.email_to, NEW.email_cc, NEW.email_bcc,
      NEW.text_content);
  END IF;
  RETURN NEW;
END
$$;
"""


def upgrade():
    op.execute(SEARCH_VECTOR_FN)
    op.execute(TRIGGER_FN)
    op.execute("DROP TRIGGER IF EXISTS documents_search_vector ON documents")
    op.execute(
        "CREATE TRIGGER documents_search_vector BEFORE INSERT OR UPDATE ON documents "
        "FOR EACH ROW EXECUTE FUNCTION documents_search_vector_trg()"
    )


def downgrade():
    op.execute("DROP TRIGGER IF EXISTS documents_search_vector ON documents")
    op.execute("DROP FUNCTION IF EXISTS documents_search_vector_trg()")
    op.execute("DROP FUNCTION IF EXISTS documents_search_vector(text, text, text, text, text, text, text, text, text)")
