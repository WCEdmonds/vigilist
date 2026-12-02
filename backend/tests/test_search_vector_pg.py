"""Search against a real Postgres: the documents_search_vector trigger
(migration h6q7r8s9t0u1) indexes every searchable field with weights.

Needs a migrated database; skipped unless SEARCH_TEST_DATABASE_URL is set
(e.g. postgresql+asyncpg://vigilist:vigilist_dev@localhost:5432/search_test).
"""

import asyncio
import os

import pytest

DB_URL = os.environ.get("SEARCH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="SEARCH_TEST_DATABASE_URL not set")


def _run(coro_fn):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def main():
        engine = create_async_engine(DB_URL)
        session = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session() as db:
                return await coro_fn(db)
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def _seed(db):
    from sqlalchemy import text

    from app.models import Document, Production

    await db.execute(text("DELETE FROM documents WHERE production_id IN "
                          "(SELECT id FROM productions WHERE name = 'Acme Search Test')"))
    await db.execute(text("DELETE FROM productions WHERE name = 'Acme Search Test'"))
    prod = Production(name="Acme Search Test")
    db.add(prod)
    await db.flush()

    def doc(bates, **kw):
        d = Document(production_id=prod.id, bates_begin=bates, bates_end=bates, page_count=1,
                     metadata_=kw.pop("metadata_", {}), image_paths=[], **kw)
        db.add(d)
        return d

    long_body = " ".join(["widget"] * 400 + ["filler text about many things"] * 200)
    docs = {
        "email": doc("ACME001044", file_type="email",
                     email_subject="Quarterly gasket recall – Mon 5/18, 7:00",
                     email_from="Pat O'Brien <pat.obrien@acme.com>", email_to="lee@vendorco.com",
                     text_content="Please see the attached figures."),
        "titled": doc("ACME001045", title="Widget pricing memo", text_content="Short note."),
        "file": doc("ACME001046", file_name="VoltEdge_Scorecard_Q2-2021.xlsx",
                    text_content="Numbers only 1 2 3"),
        "long": doc("ACME001047", text_content=long_body),
        "generated": doc("MATTER 000123", text_content="Unrelated content"),
    }
    await db.commit()
    return prod.id, {k: v.id for k, v in docs.items()}


def _search(q):
    from app.services.search import search_documents

    async def go(db):
        pid, ids = await _seed(db)
        results, total = await search_documents(db, q, production_id=pid)
        names = {v: k for k, v in ids.items()}
        return [names[r["id"]] for r in results], total

    return _run(go)


def test_bates_number_is_searchable():
    assert _search("ACME001044")[0] == ["email"]


def test_generated_number_matches_with_or_without_space():
    assert _search("MATTER 000123")[0] == ["generated"]
    assert _search("MATTER000123")[0] == ["generated"]
    assert _search("000123")[0] == ["generated"]


def test_email_subject_and_participants_are_searchable():
    assert _search("gasket recall")[0] == ["email"]
    assert _search("pat.obrien@acme.com")[0] == ["email"]
    assert _search("vendorco.com")[0] == ["email"]
    assert _search("O'Brien")[0] == ["email"]


def test_title_and_file_name_are_searchable():
    assert _search("pricing memo")[0] == ["titled"]
    assert _search("scorecard")[0] == ["file"]


def test_title_match_outranks_a_long_body_repeating_the_word():
    hits, _ = _search("widget")
    assert hits[0] == "titled"
    assert set(hits) == {"titled", "long"}


def test_title_edit_reindexes_the_document():
    from sqlalchemy import update

    from app.models import Document
    from app.services.search import search_documents

    async def go(db):
        pid, ids = await _seed(db)
        await db.execute(update(Document).where(Document.id == ids["generated"])
                         .values(title="Board minutes"))
        await db.commit()
        results, _ = await search_documents(db, "board minutes", production_id=pid)
        return [r["id"] for r in results] == [ids["generated"]]

    assert _run(go)


def test_body_only_vector_write_is_replaced_by_the_full_vector():
    """Older app code still writes a body-only vector after insert; the
    trigger must keep the full one."""
    from sqlalchemy import text

    from app.services.ingest import tsvector_sql
    from app.services.search import search_documents

    async def go(db):
        pid, ids = await _seed(db)
        await db.execute(text(f"UPDATE documents SET text_search_vector = {tsvector_sql()} "
                              "WHERE id = :id"), {"id": ids["email"]})
        await db.commit()
        results, _ = await search_documents(db, "gasket recall", production_id=pid)
        return [r["id"] for r in results] == [ids["email"]]

    assert _run(go)


def test_subject_with_dates_and_times_is_searchable():
    assert _search("Quarterly gasket recall – Mon 5/18, 7:00")[0] == ["email"]
