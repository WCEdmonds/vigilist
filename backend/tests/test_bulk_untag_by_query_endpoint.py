"""Fake-session tests for POST /api/documents/bulk-untag-by-query."""

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app.routers.tags as rt
from app.schemas import BulkTagQuery, BulkUntagByQueryRequest
from tests.fakes import FakeSession, FakeUser
from tests.test_bulk_tag_by_query_endpoint import A, B, C, FakeTag, _patch

D = uuid4()  # A and B are _patch's default matches
PRIV = dict(is_privilege=True, category="privilege", name="Attorney-Client")


class _Deleted:
    def __init__(self, ids):
        self._ids = list(ids)

    def scalars(self):
        return iter(self._ids)


def _session(tag, deleted=None):
    """deleted: ids the DELETE ... RETURNING reports (default: every id it
    was asked to delete, read back from the statement's bound array)."""
    db = FakeSession(get_objects={("Tag", 5): tag} if tag else {})

    def on_delete(sql):
        stmt = db.last_stmt
        if deleted is not None:
            return _Deleted(deleted)
        bound = [v for v in stmt.compile().params.values()
                 if isinstance(v, (list, tuple, set, frozenset))]
        return _Deleted(bound[0] if bound else [])

    db.responders.append(("DELETE FROM document_tags", on_delete))
    real_execute = db.execute

    async def execute(stmt, params=None):
        db.last_stmt = stmt
        return await real_execute(stmt, params)

    db.execute = execute
    return db


def _run(body, tag=None, deleted=None):
    db = _session(tag, deleted)
    out = asyncio.run(rt.bulk_untag_by_query(body=body, db=db, user=FakeUser()))
    return out, db


def _query_body(**kw):
    return BulkUntagByQueryRequest(tag_id=5, query=BulkTagQuery(email_address="jane@x.com"), **kw)


def _raises(body, tag, status):
    db = _session(tag)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rt.bulk_untag_by_query(body=body, db=db, user=FakeUser()))
    assert exc.value.status_code == status
    assert not any("DELETE" in sql for sql in db.executed)
    assert db.commits == 0
    return exc.value


def _deletes(db):
    return [sql for sql in db.executed if sql.startswith("DELETE FROM document_tags")]


def _audit_rows(db):
    return [params for sql, params in zip(db.executed, db.executed_params)
            if sql.startswith("INSERT INTO audit_logs")]


def test_unknown_tag_404(monkeypatch):
    _patch(monkeypatch)
    _raises(_query_body(), None, 404)


def test_another_matters_custom_tag_is_not_found(monkeypatch):
    _patch(monkeypatch, accessible=(1,))
    _raises(_query_body(), FakeTag(production_id=7), 404)


def test_a_matters_custom_tag_comes_off_a_search_across_matters(monkeypatch):
    _patch(monkeypatch, matched={A: 1, B: 2}, already=(A,))
    out, db = _run(_query_body(), FakeTag(production_id=1))
    assert out["removed"] == 1 and len(_deletes(db)) == 1


def test_query_without_criteria_422(monkeypatch):
    _patch(monkeypatch)

    async def raise_no_criteria(db, query, acc):
        raise rt.bt.NoCriteriaError

    monkeypatch.setattr(rt.bt, "resolve_query_docs", raise_no_criteria)
    _raises(_query_body(), FakeTag(), 422)


def test_dry_run_counts_and_writes_nothing(monkeypatch):
    _patch(monkeypatch, family={C: 1}, already=(A, C))
    out, db = _run(_query_body(dry_run=True), FakeTag())
    assert out == {"entity_id": None, "matched": 2, "attachments_added": 1, "total": 3,
                   "tagged": 2, "tagged_family": 1, "privilege_entries_kept": 0}
    assert not _deletes(db) and not _audit_rows(db) and db.commits == 0


def test_dry_run_counts_privilege_entries_only_on_docs_losing_the_tag(monkeypatch):
    _patch(monkeypatch, already=(A,), existing={A: ("withhold", None), B: ("produce", None)})
    out, _ = _run(_query_body(dry_run=True), FakeTag(**PRIV))
    assert out["tagged"] == 1 and out["privilege_entries_kept"] == 1


def test_dry_run_ignores_privilege_entries_for_other_tags(monkeypatch):
    _patch(monkeypatch, already=(A,), existing={A: ("withhold", None)})
    out, _ = _run(_query_body(dry_run=True), FakeTag())
    assert out["privilege_entries_kept"] == 0


def test_apply_removes_only_where_tagged_and_audits_each(monkeypatch):
    state = _patch(monkeypatch, matched={A: 1, B: 2}, family={C: 1}, already=(A, C))
    out, db = _run(_query_body(), FakeTag())
    assert out == {"entity_id": None, "total": 3, "removed": 2}
    assert len(_deletes(db)) == 1 and db.commits == 1

    (rows,) = _audit_rows(db)
    assert sorted(r["resource_id"] for r in rows) == sorted([str(A), str(C)])
    assert {r["action"] for r in rows} == {"tag_removed"}
    assert all(r["production_id"] == 1 for r in rows)
    assert all(r["details"] == {"tag_id": 5, "tag_name": "Not Responsive", "bulk": True}
               for r in rows)
    assert all(r["user_id"] == "u1" for r in rows)

    summaries = [(a, kw) for a, kw in state["audit"] if a == "bulk_untag_by_query"]
    assert [(kw["production_id"], kw["details"]["removed"]) for _, kw in summaries] == [(1, 2), (2, 0)]
    assert summaries[0][1]["details"]["criteria"]["email_address"] == "jane@x.com"
    assert summaries[0][1]["details"]["include_attachments"] is True


def test_apply_binds_exactly_the_tagged_ids(monkeypatch):
    _patch(monkeypatch, matched={A: 1, B: 1, D: 1}, already=(B, D))
    captured = []
    db = _session(FakeTag())
    inner = db.execute

    async def execute(stmt, params=None):
        if str(stmt).startswith("DELETE FROM document_tags"):
            captured.append(stmt.compile().params)
        return await inner(stmt, params)

    db.execute = execute
    asyncio.run(rt.bulk_untag_by_query(body=_query_body(), db=db, user=FakeUser()))
    (params,) = captured
    bound = [v for v in params.values() if isinstance(v, (list, tuple, set, frozenset))]
    assert any(set(v) == {B, D} for v in bound)
    assert 5 in params.values()
    assert "RETURNING document_tags.document_id" in next(
        sql for sql in db.executed if sql.startswith("DELETE FROM document_tags"))


def test_only_what_the_delete_removed_is_counted_and_audited(monkeypatch):
    # B's tag went in a removal that committed between the count and the delete.
    state = _patch(monkeypatch, matched={A: 1, B: 1}, already=(A, B))
    out, db = _run(_query_body(), FakeTag(), deleted=[A])
    assert out["removed"] == 1
    (rows,) = _audit_rows(db)
    assert [r["resource_id"] for r in rows] == [str(A)]
    assert [kw["details"]["removed"] for a, kw in state["audit"]] == [1]


def test_nothing_removed_writes_no_per_document_audit(monkeypatch):
    state = _patch(monkeypatch, already=(A,))
    out, db = _run(_query_body(), FakeTag(), deleted=[])
    assert out["removed"] == 0 and not _audit_rows(db)
    assert [kw["details"]["removed"] for a, kw in state["audit"]] == [0]


def test_dry_run_counts_family_members_not_selected_that_lose_the_tag(monkeypatch):
    _patch(monkeypatch, matched={A: 1}, family={B: 1, C: 1}, already=(A, B))
    out, _ = _run(_query_body(dry_run=True), FakeTag())
    assert out["tagged"] == 2 and out["tagged_family"] == 1


def test_apply_with_nothing_tagged_deletes_nothing(monkeypatch):
    state = _patch(monkeypatch)
    out, db = _run(_query_body(), FakeTag())
    assert out["removed"] == 0
    assert not _deletes(db) and not _audit_rows(db)
    assert [kw["details"]["removed"] for a, kw in state["audit"]] == [0]
    assert db.commits == 1


def test_readonly_403(monkeypatch):
    _patch(monkeypatch, roles={1: "readonly"}, already=(A,))
    _raises(_query_body(), FakeTag(), 403)


def test_role_checked_for_every_production(monkeypatch):
    _patch(monkeypatch, matched={A: 1, B: 2}, roles={1: "reviewer", 2: "readonly"}, already=(A,))
    _raises(_query_body(), FakeTag(), 403)


def test_explicit_ids_missing_404(monkeypatch):
    _patch(monkeypatch, matched={A: 1})
    _raises(BulkUntagByQueryRequest(tag_id=5, doc_ids=[A, B]), FakeTag(), 404)


def test_explicit_ids_inaccessible_403(monkeypatch):
    _patch(monkeypatch, matched={A: 9}, accessible=(1,))
    _raises(BulkUntagByQueryRequest(tag_id=5, doc_ids=[A]), FakeTag(), 403)


def test_explicit_ids_are_the_criteria(monkeypatch):
    state = _patch(monkeypatch, matched={A: 1}, already=(A,))
    _run(BulkUntagByQueryRequest(tag_id=5, doc_ids=[A]), FakeTag())
    (_, kw), = [x for x in state["audit"] if x[0] == "bulk_untag_by_query"]
    assert kw["details"]["criteria"] == {"doc_ids": [str(A)]}


def test_attachments_off_skips_expansion(monkeypatch):
    state = _patch(monkeypatch, family={C: 1})
    out, _ = _run(_query_body(include_attachments=False, dry_run=True), FakeTag())
    assert state["expanded"] is False
    assert out["total"] == 2 and out["attachments_added"] == 0


def test_over_cap_422(monkeypatch):
    _patch(monkeypatch, family={C: 1})
    monkeypatch.setattr(rt.bt, "MAX_BULK_DOCS", 2)
    _raises(_query_body(dry_run=True), FakeTag(), 422)


def test_entity_filter_is_echoed(monkeypatch):
    _patch(monkeypatch)
    ent = uuid4()
    body = BulkUntagByQueryRequest(tag_id=5, query=BulkTagQuery(entity_id=ent), dry_run=True)
    out, _ = _run(body, FakeTag())
    assert out["entity_id"] == str(ent)


@pytest.mark.parametrize("kw", [
    {},
    {"doc_ids": [A], "query": BulkTagQuery(q="x")},
    {"doc_ids": []},
])
def test_exactly_one_target(kw):
    with pytest.raises(ValidationError):
        BulkUntagByQueryRequest(tag_id=5, **kw)
