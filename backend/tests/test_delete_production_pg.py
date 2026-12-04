"""Deleting a production against real Postgres: documents (NOT NULL FK, no
cascade) and matter-scoped tags must go, the rows must be committed before
any file is touched, and the deletion's audit entry must survive.

Skipped unless SEARCH_TEST_DATABASE_URL points at a migrated database.
"""

import asyncio
import os

import pytest

DB_URL = os.environ.get("SEARCH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="SEARCH_TEST_DATABASE_URL not set")


def test_delete_removes_rows_then_files_and_keeps_its_audit(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import app.routers.productions as rp
    from app.models import Document, DocumentTag, Production, Tag, User
    from app.services import storage

    engine = create_async_engine(DB_URL)
    session = async_sessionmaker(engine, expire_on_commit=False)
    calls = []

    def exists(pid):
        """Whether the production row is visible to another connection
        (its own engine and event loop, so it works from any thread)."""
        async def check():
            eng = create_async_engine(DB_URL)
            try:
                async with eng.connect() as conn:
                    return (await conn.execute(text("SELECT count(*) FROM productions WHERE id = :p"),
                                               {"p": pid})).scalar()
            finally:
                await eng.dispose()

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as ex:
            return ex.submit(asyncio.run, check()).result(timeout=30)

    async def no_claims(db, user):
        return None

    monkeypatch.setattr(rp, "sync_user_claims", no_claims)

    async def main():
        try:
            async with session() as db:
                # Leftovers from an interrupted run (old code failed mid-delete).
                await db.execute(text("DELETE FROM documents WHERE production_id IN "
                                      "(SELECT id FROM productions WHERE owner_id = 'acme-owner-test')"))
                await db.execute(text("DELETE FROM tags WHERE production_id IN "
                                      "(SELECT id FROM productions WHERE owner_id = 'acme-owner-test')"))
                await db.execute(text("DELETE FROM productions WHERE owner_id = 'acme-owner-test'"))
                await db.execute(text("DELETE FROM audit_logs WHERE user_id = 'acme-owner-test'"))
                await db.execute(text("DELETE FROM users WHERE id = 'acme-owner-test'"))
                owner = User(id="acme-owner-test", email="owner@acme.test")
                db.add(owner)
                prod = Production(name="Acme Delete Test", owner_id=owner.id)
                db.add(prod)
                await db.flush()
                doc = Document(production_id=prod.id, bates_begin="ACME 000001", bates_end="ACME 000001",
                               page_count=1, metadata_={}, image_paths=[], text_content="x")
                tag = Tag(name="Acme Only", category="custom", production_id=prod.id)
                db.add_all([doc, tag])
                await db.flush()
                db.add(DocumentTag(document_id=doc.id, tag_id=tag.id, applied_by=owner.id))
                await db.commit()
                pid = prod.id

            def fake_delete_prefix(prefix):
                # Files go only after the rows are committed: the row must
                # already be gone for any other connection.
                calls.append((prefix, exists(pid)))
                return 0

            monkeypatch.setattr(storage, "delete_prefix", fake_delete_prefix)
            async with session() as db:
                user = await db.get(User, "acme-owner-test")
                assert await rp.delete_production(pid, db=db, user=user) == {"ok": True}

            async with session() as db:
                left = {t: (await db.execute(text(f"SELECT count(*) FROM {t} WHERE {c} = :p"), {"p": pid})).scalar()
                        for t, c in (("productions", "id"), ("documents", "production_id"),
                                     ("tags", "production_id"))}
                audit = (await db.execute(text(
                    "SELECT count(*) FROM audit_logs WHERE action = 'production_deleted' "
                    "AND resource_id = :r"), {"r": str(pid)})).scalar()
                await db.execute(text("DELETE FROM audit_logs WHERE user_id = 'acme-owner-test'"))
                await db.execute(text("DELETE FROM users WHERE id = 'acme-owner-test'"))
                await db.commit()
            return pid, left, audit
        finally:
            await engine.dispose()

    pid, left, audit = asyncio.run(main())
    assert left == {"productions": 0, "documents": 0, "tags": 0}
    assert calls == [(f"productions/{pid}/", 0)]
    assert audit == 1
