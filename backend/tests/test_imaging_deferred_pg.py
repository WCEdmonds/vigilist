"""Imaging against a real session: build_pages runs in a thread, so every
column it reads (including the deferred email body) must already be loaded.
A lazy load from the thread raises MissingGreenlet and fails every email.

Skipped unless SEARCH_TEST_DATABASE_URL points at a migrated database.
"""

import asyncio
import os

import pytest

DB_URL = os.environ.get("SEARCH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="SEARCH_TEST_DATABASE_URL not set")


def test_email_imaging_reads_the_deferred_body_without_a_lazy_load(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.models import Document, Production
    from app.services import imaging

    seen = {}

    def fake_build_pages(doc, kind, names, *, ocr_fn, load_image=None):
        seen["html"] = doc.email_body_html  # read in the worker thread
        return imaging.BuiltPages(["p1.jpg"], ["p1.txt"], 1, None)

    monkeypatch.setattr(imaging, "build_pages", fake_build_pages)

    async def main():
        engine = create_async_engine(DB_URL)
        session = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session() as db:
                await db.execute(text("DELETE FROM documents WHERE production_id IN "
                                      "(SELECT id FROM productions WHERE name = 'Acme Imaging Test')"))
                await db.execute(text("DELETE FROM productions WHERE name = 'Acme Imaging Test'"))
                prod = Production(name="Acme Imaging Test")
                db.add(prod)
                await db.flush()
                doc = Document(production_id=prod.id, bates_begin="ACME 000001", bates_end="ACME 000001",
                               page_count=0, metadata_={}, image_paths=[], file_type="email",
                               email_body_html="<p>Order 7</p>", text_content="Order 7")
                db.add(doc)
                await db.commit()
                doc_id = doc.id
            async with session() as db:  # fresh session, like the worker
                await imaging.image_document(db, doc_id)
            async with session() as db:
                row = (await db.execute(text(
                    "SELECT imaging_status, imaging_error FROM documents WHERE id = :id"),
                    {"id": doc_id})).one()
                await db.execute(text("DELETE FROM documents WHERE id = :id"), {"id": doc_id})
                await db.execute(text("DELETE FROM productions WHERE name = 'Acme Imaging Test'"))
                await db.commit()
                return row
        finally:
            await engine.dispose()

    status, error = asyncio.run(main())
    assert (status, error) == ("done", None)
    assert seen["html"] == "<p>Order 7</p>"
