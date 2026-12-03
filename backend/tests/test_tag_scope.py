"""Custom tags belong to one matter: listed only there, created only by someone
with access to it, and never applied to another matter's documents. Global
tags (production_id NULL) are the shared defaults and work everywhere."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

import app.routers.intelligence as ri
import app.routers.qc as rq
import app.routers.tags as rt
from app.schemas import (
    ApplyTagsRequest,
    BulkTagByQueryRequest,
    BulkTagRequest,
    PropagateTagRequest,
    QCDecisionCreate,
    TagCreate,
)
from app.services.tag_scope import tag_fits
from tests.fakes import FakeResult, FakeSession, FakeUser

DOC_A, DOC_B = uuid4(), uuid4()
GLOBAL = SimpleNamespace(id=1, name="Responsive", category="responsiveness",
                         is_privilege=False, production_id=None)
ACME = SimpleNamespace(id=20, name="Acme Widgets", category="custom",
                       is_privilege=False, production_id=1)
OTHER = SimpleNamespace(id=30, name="Globex Gadgets", category="custom",
                        is_privilege=False, production_id=2)
TAGS = {("Tag", t.id): t for t in (GLOBAL, ACME, OTHER)}


def _doc(doc_id=DOC_A, production_id=1):
    return SimpleNamespace(id=doc_id, production_id=production_id, family_id=None)


def _patch_access(monkeypatch, module, *, accessible=(1, 2), role="reviewer"):
    async def fake_accessible(db, user):
        return list(accessible)

    async def fake_role(db, user, production_id):
        if production_id not in accessible:
            raise HTTPException(status_code=403, detail="Access denied")
        return role

    async def fake_log(*a, **kw):
        pass

    if hasattr(module, "get_accessible_production_ids"):
        monkeypatch.setattr(module, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(module, "get_user_role_for_production", fake_role)
    monkeypatch.setattr(module, "log_action", fake_log)


def _sql(stmt):
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


class CapturingSession(FakeSession):
    async def execute(self, stmt, params=None):
        self.stmt = stmt
        return await super().execute(stmt, params)


# ── tag_fits ──

def test_global_tag_fits_any_matter():
    assert tag_fits(GLOBAL, {1, 2})


def test_matter_tag_fits_only_its_matter():
    assert tag_fits(ACME, {1})
    assert not tag_fits(ACME, {2})
    assert not tag_fits(ACME, {1, 2})


# ── GET /api/tags ──

def test_list_for_one_matter_is_global_plus_that_matter(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1, 2))
    db = CapturingSession()
    asyncio.run(rt.list_tags(category=None, production_id=1, db=db, user=FakeUser()))
    sql = _sql(db.stmt)
    assert "tags.production_id IS NULL OR tags.production_id IN (1)" in sql


def test_list_without_matter_is_global_plus_accessible_matters(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1, 2))
    db = CapturingSession()
    asyncio.run(rt.list_tags(category=None, production_id=None, db=db, user=FakeUser()))
    assert "tags.production_id IS NULL OR tags.production_id IN (1, 2)" in _sql(db.stmt)


def test_list_with_no_matters_is_global_only(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=())
    db = CapturingSession()
    asyncio.run(rt.list_tags(category="custom", production_id=None, db=db, user=FakeUser()))
    sql = _sql(db.stmt)
    assert "tags.production_id IS NULL" in sql
    assert "IN (" not in sql


def test_list_for_inaccessible_matter_403(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1,))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.list_tags(category=None, production_id=2, db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 403


# ── POST /api/tags ──

def test_create_tag_belongs_to_matter(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1,))
    db = FakeSession()
    tag = asyncio.run(rt.create_tag(
        TagCreate(name="Acme Widgets", category="custom", production_id=1), db=db, user=FakeUser()))
    assert tag.production_id == 1
    assert db.added == [tag] and db.commits == 1


def test_create_without_matter_422(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1,))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.create_tag(TagCreate(name="X", category="custom"), db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 422


def test_create_in_inaccessible_matter_403(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1,))
    db = FakeSession()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.create_tag(
            TagCreate(name="X", category="custom", production_id=2), db=db, user=FakeUser()))
    assert exc.value.status_code == 403
    assert db.added == []


def test_create_readonly_403(monkeypatch):
    _patch_access(monkeypatch, rt, accessible=(1,), role="readonly")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.create_tag(
            TagCreate(name="X", category="custom", production_id=1), db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 403


# ── POST /api/documents/{id}/tags ──

def _apply(tag_ids, doc):
    db = FakeSession(get_objects={("Document", doc.id): doc, **TAGS},
                     responders=[("FROM document_tags", FakeResult(items=[]))])
    asyncio.run(rt.apply_tags(doc.id, ApplyTagsRequest(tag_ids=tag_ids), db=db, user=FakeUser()))
    return db


def test_apply_own_matter_and_global_tags(monkeypatch):
    _patch_access(monkeypatch, rt)
    db = _apply([GLOBAL.id, ACME.id], _doc(production_id=1))
    assert {dt.tag_id for dt in db.added} == {GLOBAL.id, ACME.id}


def test_apply_other_matter_tag_rejected(monkeypatch):
    _patch_access(monkeypatch, rt)
    with pytest.raises(HTTPException) as exc:
        _apply([GLOBAL.id, OTHER.id], _doc(production_id=1))
    assert exc.value.status_code == 422


def test_apply_unknown_tag_404(monkeypatch):
    _patch_access(monkeypatch, rt)
    with pytest.raises(HTTPException) as exc:
        _apply([999], _doc())
    assert exc.value.status_code == 404


# ── POST /api/documents/bulk-tag ──

def _bulk(tag_ids, *docs):
    db = FakeSession(get_objects={**{("Document", d.id): d for d in docs}, **TAGS},
                     responders=[("FROM document_tags", FakeResult(items=[]))])
    out = asyncio.run(rt.bulk_tag(
        BulkTagRequest(doc_ids=[d.id for d in docs], tag_ids=tag_ids), db=db, user=FakeUser()))
    return out, db


def test_bulk_tag_own_matter(monkeypatch):
    _patch_access(monkeypatch, rt)
    out, _ = _bulk([ACME.id], _doc(DOC_A, 1), _doc(DOC_B, 1))
    assert out == {"tagged": 2}


def test_bulk_tag_matter_tag_across_matters_rejected(monkeypatch):
    _patch_access(monkeypatch, rt)
    with pytest.raises(HTTPException) as exc:
        _bulk([ACME.id], _doc(DOC_A, 1), _doc(DOC_B, 2))
    assert exc.value.status_code == 422


def test_bulk_tag_global_across_matters_ok(monkeypatch):
    _patch_access(monkeypatch, rt)
    out, _ = _bulk([GLOBAL.id], _doc(DOC_A, 1), _doc(DOC_B, 2))
    assert out == {"tagged": 2}


# ── POST /api/documents/bulk-tag-by-query ──

def test_bulk_by_query_other_matter_tag_rejected(monkeypatch):
    _patch_access(monkeypatch, rt)

    async def fake_explicit(db, doc_ids):
        return {DOC_A: 1}

    monkeypatch.setattr(rt.bt, "resolve_explicit_docs", fake_explicit)
    db = FakeSession(get_objects=TAGS)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.bulk_tag_by_query(
            BulkTagByQueryRequest(tag_id=OTHER.id, doc_ids=[DOC_A], include_attachments=False),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 422


# ── POST /api/qc/decisions/{bd} overturn ──

def test_qc_overturn_with_other_matter_tag_rejected_before_delete(monkeypatch):
    _patch_access(monkeypatch, rq, role="manager")
    doc = _doc(production_id=1)
    db = FakeSession(get_objects={
        ("BatchDocument", 1): SimpleNamespace(id=1, batch_id=2, document_id=doc.id),
        ("ReviewBatch", 2): SimpleNamespace(id=2, queue_id=3),
        ("ReviewQueue", 3): SimpleNamespace(id=3, production_id=1),
        ("Document", doc.id): doc,
        **TAGS,
    })
    body = QCDecisionCreate(decision="overturn", reason="wrong call", new_tag_ids=[OTHER.id])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rq.record_qc_decision(1, body, db=db, user=FakeUser()))
    assert exc.value.status_code == 422
    assert not any("DELETE" in sql for sql in db.executed)


# ── POST /api/documents/{id}/propagate-tag ──

def test_propagate_matter_tag_to_other_matter_duplicate_rejected(monkeypatch):
    _patch_access(monkeypatch, ri)
    doc = _doc(production_id=1)
    db = FakeSession(
        get_objects={("Document", doc.id): doc, **TAGS},
        responders=[
            ("document_duplicates.group_id IN", FakeResult(rows=[(DOC_B,)])),
            ("SELECT document_duplicates.group_id", FakeResult(rows=[(7,)])),
            ("SELECT documents.production_id", FakeResult(rows=[(2,)])),
        ],
    )
    body = PropagateTagRequest(tag_id=ACME.id, relationship_type="duplicate")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ri.propagate_tag(doc.id, body, db=db, user=FakeUser()))
    assert exc.value.status_code == 422
    assert db.added == []
