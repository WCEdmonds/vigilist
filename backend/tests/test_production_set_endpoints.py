"""Fake-session tests for production-set endpoints (P2-1)."""

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException

import app.routers.production_sets as rps
from app.schemas import ProductionSetCreate
from tests.fakes import TS, FakeResult, FakeSession, FakeUser


class FakePS:
    def __init__(self, set_id=1, production_id=1, status="draft", **kw):
        self.id = set_id
        self.production_id = production_id
        self.name = kw.get("name", "Vol 1")
        self.status = status
        self.prefix = kw.get("prefix", "SMITH")
        self.padding = kw.get("padding", 6)
        self.start_number = kw.get("start_number", 1)
        self.sort_key = kw.get("sort_key", "control_number")
        self.designation = kw.get("designation", None)
        self.created_by = "u1"
        self.created_at = TS
        self.locked_by = None
        self.locked_at = None
        self.render_status = kw.get("render_status", "not_started")
        self.render_error = None
        self.rendered_at = None
        self.package_status = kw.get("package_status", "not_started")
        self.package_error = None
        self.package_path = kw.get("package_path", None)
        self.packaged_at = None
        self.conflicts_overridden_by = None
        self.conflicts_overridden_at = None
        self.image_format = kw.get("image_format", "pdf")
        self.native_file_types = kw.get("native_file_types", [])
        self.volume_max_mb = kw.get("volume_max_mb", None)


class FakeItem:
    def __init__(self, document_id, **kw):
        self.id = kw.get("item_id", None)
        self.document_id = document_id
        self.sort_order = kw.get("sort_order", None)
        self.bates_begin = kw.get("bates_begin", None)
        self.bates_end = kw.get("bates_end", None)
        self.pages = kw.get("pages", None)
        self.disposition = kw.get("disposition", None)
        self.designation = kw.get("designation", None)
        self.output_path = kw.get("output_path", None)
        self.produce_native = kw.get("produce_native", False)


def _patch(monkeypatch, role="manager", accessible=(1,)):
    async def fake_accessible(db, user):
        return list(accessible)

    async def fake_role(db, user, production_id):
        return role

    async def fake_log(*args, **kwargs):
        pass

    monkeypatch.setattr(rps, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rps, "get_user_role_for_production", fake_role)
    monkeypatch.setattr(rps, "log_action", fake_log)


# --- POST /productions/{id}/production-sets --------------------------------

def test_create_draft_set(monkeypatch):
    _patch(monkeypatch, role="manager")
    db = FakeSession()
    out = asyncio.run(rps.create_production_set(
        production_id=1,
        body=ProductionSetCreate(name="Vol 1", prefix="SMITH"),
        db=db, user=FakeUser()))
    assert out.status == "draft"
    assert out.prefix == "SMITH"
    assert out.padding == 6
    assert out.doc_count == 0
    assert len(db.added) == 1


def test_create_blocked_for_reviewer(monkeypatch):
    _patch(monkeypatch, role="reviewer")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1, body=ProductionSetCreate(name="V", prefix="P"),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 403


def test_create_403_outside_accessible(monkeypatch):
    _patch(monkeypatch, accessible=(2,))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1, body=ProductionSetCreate(name="V", prefix="P"),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 403


def test_create_rejects_whitespace_prefix(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1, body=ProductionSetCreate(name="V", prefix="SMITH VOL"),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 422


def test_create_rejects_unknown_sort_key(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1,
            body=ProductionSetCreate(name="V", prefix="P", sort_key="bogus"),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 422


def test_create_duplicate_name_409(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(responders=[("FROM production_sets", FakeResult(scalar=7))])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1, body=ProductionSetCreate(name="Vol 1", prefix="P"),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 409


# --- GET list / detail ------------------------------------------------------

def test_list_sets_with_doc_counts(monkeypatch):
    _patch(monkeypatch)
    s1, s2 = FakePS(set_id=1), FakePS(set_id=2, name="Vol 2", status="locked")
    db = FakeSession(responders=[
        ("sum(production_set_items.pages)", FakeResult(rows=[])),
        ("FROM production_set_items", FakeResult(rows=[(1, 3)])),
        ("FROM production_sets", FakeResult(items=[s1, s2])),
    ])
    out = asyncio.run(rps.list_production_sets(production_id=1, db=db, user=FakeUser()))
    assert [o.doc_count for o in out] == [3, 0]


def test_detail_locked_set_aggregates(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    ps = FakePS(status="locked")
    items = [
        FakeItem(d1, item_id=1, sort_order=1, bates_begin="SMITH000001",
                 bates_end="SMITH000003", pages=3, disposition="produce"),
        FakeItem(d2, item_id=2, sort_order=2, bates_begin="SMITH000004",
                 bates_end="SMITH000004", pages=1, disposition="withhold"),
    ]
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("FROM production_set_items", FakeResult(items=items))],
    )
    out = asyncio.run(rps.get_production_set(set_id=1, db=db, user=FakeUser()))
    assert out.doc_count == 2
    assert out.page_count == 4
    assert out.bates_begin == "SMITH000001"
    assert out.bates_end == "SMITH000004"


def test_detail_404(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.get_production_set(set_id=9, db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 404


# --- GET members ------------------------------------------------------------

def test_members_list_maps_rows(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    ps = FakePS()
    item = FakeItem(d1, item_id=1)
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("JOIN documents", FakeResult(rows=[(item, "C-001", None, None, None, None)]))],
    )
    out = asyncio.run(rps.list_production_set_documents(set_id=1, db=db, user=FakeUser()))
    assert len(out) == 1
    assert out[0].document_id == d1
    assert out[0].control_number == "C-001"
    assert out[0].bates_begin is None  # draft: not yet assigned


def _member_rows(*specs):
    """(control, family, custodian, day) -> member rows, control order."""
    from datetime import datetime
    rows = []
    for i, (control, family, custodian, day) in enumerate(specs):
        item = FakeItem(uuid4(), item_id=i + 1)
        rows.append((item, control, family, custodian,
                     datetime(2024, 1, day) if day else None, None))
    return rows


def test_a_draft_lists_its_documents_in_the_order_lock_numbers_them(monkeypatch):
    """By custodian then date, families kept together: a reviewer steps
    through the proposed production as it will go out."""
    _patch(monkeypatch)
    rows = _member_rows(("ACME 000001", "ACME 000001", "Bob", 5),
                        ("ACME 000001 .0001", "ACME 000001", "Bob", None),
                        ("ACME 000002", "ACME 000002", "Alice", 9),
                        ("ACME 000003", None, "Alice", 2))
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(sort_key="custodian_date")},
                     responders=[("JOIN documents", FakeResult(rows=rows))])
    out = asyncio.run(rps.list_production_set_documents(set_id=1, db=db, user=FakeUser()))
    assert [m.control_number for m in out] == [
        "ACME 000003", "ACME 000002", "ACME 000001", "ACME 000001 .0001"]


def test_a_locked_set_lists_its_documents_by_the_numbers_lock_gave(monkeypatch):
    _patch(monkeypatch)
    rows = _member_rows(("ACME 000002", None, "Alice", 9), ("ACME 000001", None, "Bob", 5))
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked",
                                                               sort_key="custodian_date")},
                     responders=[("JOIN documents", FakeResult(rows=rows))])
    out = asyncio.run(rps.list_production_set_documents(set_id=1, db=db, user=FakeUser()))
    assert [m.control_number for m in out] == ["ACME 000002", "ACME 000001"]


# --- DELETE set -------------------------------------------------------------

def test_delete_draft_set(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS()
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    out = asyncio.run(rps.delete_production_set(set_id=1, db=db, user=FakeUser()))
    assert out == {"ok": True}


def test_delete_locked_set_409(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.delete_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 409


# --- POST /production-sets/{id}/documents ----------------------------------
# FakeSession dispatches on the FIRST matching substring, so register
# responders in this order: "document_tags", "family_id IN",
# "document_duplicates", "production_set_items", "documents.production_id"
# (the last is a substring of several queries' WHERE clauses).

from app.schemas import ProductionSetAddDocuments, ProductionSetRemoveDocuments


def test_add_explicit_docs(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None), (d2, 1, None, None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1, body=ProductionSetAddDocuments(document_ids=[d1, d2]),
        db=db, user=FakeUser()))
    assert out == {"added": 2, "skipped_existing": 0,
                   "skipped_duplicates": 0, "families_added": 0,
                   "skipped_received": 0}
    assert len(db.added) == 2


def test_add_by_tag(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("document_tags", FakeResult(rows=[(d1,), (d2,)])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None), (d2, 1, None, None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1, body=ProductionSetAddDocuments(tag_id=5), db=db, user=FakeUser()))
    assert out["added"] == 2


def test_add_doc_from_other_matter_422(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("documents.production_id", FakeResult(rows=[(d1, 2, None, None)])),
        ],
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.add_documents(
            set_id=1, body=ProductionSetAddDocuments(document_ids=[d1]),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_add_unknown_doc_422(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.add_documents(
            set_id=1, body=ProductionSetAddDocuments(document_ids=[uuid4()]),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_add_nothing_specified_422(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.add_documents(
            set_id=1, body=ProductionSetAddDocuments(), db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_add_include_families_pulls_family_members(monkeypatch):
    _patch(monkeypatch)
    d1, d3 = uuid4(), uuid4()  # d1 explicit (family F1); d3 = its attachment
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("family_id = ANY", FakeResult(rows=[(d1,), (d3,)])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, "F1", None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1,
        body=ProductionSetAddDocuments(document_ids=[d1], include_families=True),
        db=db, user=FakeUser()))
    assert out["added"] == 2
    assert out["families_added"] == 1


def test_add_exclude_duplicates_keeps_primary(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()  # same hash group; d2 has the lower control -> primary
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("document_tags", FakeResult(rows=[(d1,), (d2,)])),
            ("document_duplicates", FakeResult(rows=[(10, d1, "C-2"), (10, d2, "C-1")])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None), (d2, 1, None, None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1,
        body=ProductionSetAddDocuments(tag_id=5, exclude_duplicates=True),
        db=db, user=FakeUser()))
    assert out["added"] == 1
    assert out["skipped_duplicates"] == 1


def test_add_exclude_duplicates_never_drops_explicit_ids(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()  # d1 explicitly listed but NOT the primary
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("document_duplicates", FakeResult(rows=[(10, d1, "C-2"), (10, d2, "C-1")])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1,
        body=ProductionSetAddDocuments(document_ids=[d1], exclude_duplicates=True),
        db=db, user=FakeUser()))
    assert out["added"] == 1
    assert out["skipped_duplicates"] == 0


def test_add_skips_existing_members(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("production_set_items", FakeResult(rows=[(d1,)])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None), (d2, 1, None, None)])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1, body=ProductionSetAddDocuments(document_ids=[d1, d2]),
        db=db, user=FakeUser()))
    assert out["added"] == 1
    assert out["skipped_existing"] == 1


def test_add_to_locked_set_409(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.add_documents(
            set_id=1, body=ProductionSetAddDocuments(document_ids=[uuid4()]),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_add_blocked_for_reviewer(monkeypatch):
    _patch(monkeypatch, role="reviewer")
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.add_documents(
            set_id=1, body=ProductionSetAddDocuments(document_ids=[uuid4()]),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 403


# --- DELETE /production-sets/{id}/documents --------------------------------

def test_remove_documents_draft(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    out = asyncio.run(rps.remove_documents(
        set_id=1, body=ProductionSetRemoveDocuments(document_ids=[d1]),
        db=db, user=FakeUser()))
    assert out == {"removed": 1}


def test_remove_documents_locked_409(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.remove_documents(
            set_id=1, body=ProductionSetRemoveDocuments(document_ids=[uuid4()]),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 409


# --- POST /production-sets/{id}/lock ---------------------------------------
# Responder order for lock tests: "is_privilege", "redactions",
# "production_set_items", "documents.page_count".


def test_lock_assigns_and_snapshots(monkeypatch):
    _patch(monkeypatch)
    d1, d2, d3 = uuid4(), uuid4(), uuid4()
    items = [FakeItem(d1, item_id=1), FakeItem(d2, item_id=2), FakeItem(d3, item_id=3)]
    ps = FakePS()
    doc_rows = [
        # (id, control, family_id, custodian, date_sent, date_received,
        #  page_count, privilege_disposition)
        (d1, "C-1", None, "Alice", TS, None, 5, None, "email", None),  # privilege tag -> withhold, 1 page
        (d2, "C-2", None, "Bob", TS, None, 3, None, "email", None),    # redactions -> redact_in_part
        (d3, "C-3", None, "Cara", TS, None, 2, None, "email", None),   # nothing -> produce
    ]
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("is_privilege", FakeResult(rows=[(d1,)])),
            ("redactions", FakeResult(rows=[(d2, 4)])),
            ("production_set_items", FakeResult(items=items)),
            ("documents.page_count", FakeResult(rows=doc_rows)),
        ],
    )
    out = asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    assert out.doc_count == 3
    assert out.page_count == 1 + 3 + 2
    assert out.bates_begin == "SMITH000001"
    assert out.bates_end == "SMITH000006"
    by_doc = {i.document_id: i for i in items}
    assert by_doc[d1].disposition == "withhold"
    assert by_doc[d1].pages == 1
    assert (by_doc[d1].bates_begin, by_doc[d1].bates_end) == ("SMITH000001", "SMITH000001")
    assert by_doc[d2].disposition == "redact_in_part"
    assert (by_doc[d2].bates_begin, by_doc[d2].bates_end) == ("SMITH000002", "SMITH000004")
    assert by_doc[d3].disposition == "produce"
    assert (by_doc[d3].bates_begin, by_doc[d3].bates_end) == ("SMITH000005", "SMITH000006")
    assert [by_doc[d].sort_order for d in (d1, d2, d3)] == [1, 2, 3]
    assert ps.status == "locked"
    assert ps.locked_by == "u1"
    assert ps.locked_at is not None


def test_lock_produce_override_keeps_full_pages(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    ps = FakePS()
    doc_rows = [(d1, "C-1", None, None, None, None, 4, "produce", "email", None)]
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("is_privilege", FakeResult(rows=[(d1,)])),  # tagged, but override wins
            ("redactions", FakeResult(rows=[])),
            ("production_set_items", FakeResult(items=items)),
            ("documents.page_count", FakeResult(rows=doc_rows)),
        ],
    )
    out = asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    assert items[0].disposition == "produce"
    assert items[0].pages == 4
    assert out.page_count == 4


def test_lock_empty_set_422(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_lock_already_locked_409(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_lock_blocked_for_reviewer(monkeypatch):
    _patch(monkeypatch, role="reviewer")
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 403


# --- render endpoints (P2-2) ------------------------------------------------

class FakeBackgroundTasks:
    def __init__(self):
        self.tasks = []

    def add_task(self, fn, *args, **kwargs):
        self.tasks.append((fn, args, kwargs))


def test_render_trigger_requires_locked(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="draft")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.render_production_set(
            set_id=1, background_tasks=FakeBackgroundTasks(), db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_render_trigger_409_while_running(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked", render_status="rendering")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.render_production_set(
            set_id=1, background_tasks=FakeBackgroundTasks(), db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_render_trigger_batches_and_fallback(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps.tasks, "is_configured", lambda: False)
    monkeypatch.setattr(rps, "page_drift", lambda db, items, **kw: asyncio.sleep(0, result=[]))
    ps = FakePS(status="locked")
    items = [FakeItem(uuid4(), item_id=n) for n in range(30)]
    bg = FakeBackgroundTasks()
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("production_set_items", FakeResult(items=items))],
    )
    out = asyncio.run(rps.render_production_set(
        set_id=1, background_tasks=bg, db=db, user=FakeUser()))
    assert out == {"documents": 30, "batches": 2}  # 25 + 5
    assert ps.render_status == "rendering"
    assert len(bg.tasks) == 1  # one inline runner covering all batches


def test_render_trigger_empty_set_422(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.render_production_set(
            set_id=1, background_tasks=FakeBackgroundTasks(), db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_render_worker_calls_pipeline(monkeypatch):
    calls = {}

    async def fake_render_batch(db, set_id, document_ids):
        calls["batch"] = (set_id, len(document_ids))
        return len(document_ids)

    async def fake_finalize(db, set_id):
        calls["finalized"] = set_id
        return True

    monkeypatch.setattr(rps, "render_batch", fake_render_batch)
    monkeypatch.setattr(rps, "finalize_if_complete", fake_finalize)
    d1, d2 = uuid4(), uuid4()
    out = asyncio.run(rps.render_batch_handler(
        body={"set_id": 1, "document_ids": [str(d1), str(d2)]},
        db=FakeSession(), _verified=None))
    assert out == {"rendered": 2}
    assert calls == {"batch": (1, 2), "finalized": 1}


def test_produced_pdf_404_before_render(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS(status="locked")},
        responders=[("production_set_items", FakeResult(items=[FakeItem(d1)]))],
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.get_produced_pdf(set_id=1, document_id=d1, db=db, user=FakeUser()))
    assert exc.value.status_code == 404


def test_produced_pdf_redirects_to_signed_url(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "get_signed_url",
                        lambda path, **kw: f"https://signed.example/{path}")
    d1 = uuid4()
    item = FakeItem(d1, bates_begin="SMITH000004")
    item.output_path = "productions/1/production_sets/1/SMITH000004.pdf"
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS(status="locked")},
        responders=[("production_set_items", FakeResult(items=[item]))],
    )
    out = asyncio.run(rps.get_produced_pdf(set_id=1, document_id=d1, db=db, user=FakeUser()))
    assert out.status_code == 307
    assert out.headers["location"].endswith("SMITH000004.pdf")


def test_detail_includes_render_progress(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    ps = FakePS(status="locked", render_status="rendering")
    i1 = FakeItem(d1, item_id=1, sort_order=1, bates_begin="SMITH000001",
                  bates_end="SMITH000001", pages=1)
    i1.output_path = "productions/1/production_sets/1/SMITH000001.pdf"
    i2 = FakeItem(d2, item_id=2, sort_order=2, bates_begin="SMITH000002",
                  bates_end="SMITH000002", pages=1)
    i2.output_path = None
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("FROM production_set_items", FakeResult(items=[i1, i2]))],
    )
    out = asyncio.run(rps.get_production_set(set_id=1, db=db, user=FakeUser()))
    assert out.render_status == "rendering"
    assert out.rendered_count == 1


# --- manifest + packaging endpoints (P2-3) ---------------------------------

def test_manifest_requires_locked(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="draft")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.get_manifest(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_manifest_returns_continuity(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    item = FakeItem(d1, item_id=1, sort_order=1, bates_begin="SMITH000001",
                    bates_end="SMITH000002", pages=2, disposition="produce")
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS(status="locked")},
        responders=[("FROM production_set_items", FakeResult(items=[item]))],
    )
    out = asyncio.run(rps.get_manifest(set_id=1, db=db, user=FakeUser()))
    assert out["continuity"]["ok"] is True
    assert out["counts"]["documents"] == 1


def test_package_requires_rendered(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked", render_status="rendering")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.package_production_set(
            set_id=1, background_tasks=FakeBackgroundTasks(), db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_package_409_while_packaging(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked", render_status="rendered", package_status="packaging")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.package_production_set(
            set_id=1, background_tasks=FakeBackgroundTasks(), db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_package_trigger_fallback(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps.tasks, "is_configured", lambda: False)
    ps = FakePS(status="locked", render_status="rendered")
    bg = FakeBackgroundTasks()
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("count", FakeResult(scalar=4))],
    )
    out = asyncio.run(rps.package_production_set(
        set_id=1, background_tasks=bg, db=db, user=FakeUser()))
    assert out == {"documents": 4}
    assert ps.package_status == "packaging"
    assert len(bg.tasks) == 1


def test_package_worker_delegates(monkeypatch):
    called = {}

    async def fake_package_set(db, set_id):
        called["set"] = set_id

    monkeypatch.setattr(rps, "package_set", fake_package_set)
    out = asyncio.run(rps.package_worker_handler(
        body={"set_id": 5}, db=FakeSession(), _verified=None))
    assert out == {"ok": True}
    assert called == {"set": 5}


def test_package_download_404_until_packaged(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.download_package(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 404


def test_package_download_redirects(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "get_signed_url",
                        lambda path, **kw: f"https://signed.example/{path}")
    ps = FakePS(status="locked", package_status="packaged",
                package_path="productions/1/production_sets/1/package/SMITH_production.zip")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    out = asyncio.run(rps.download_package(set_id=1, db=db, user=FakeUser()))
    assert out.status_code == 307
    assert out.headers["location"].endswith("SMITH_production.zip")


# --- validation + lock gating (P2-3.5) -------------------------------------

def test_validation_endpoint_reports_conflicts(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    item = FakeItem(d1, item_id=1)
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("coalesce", FakeResult(rows=[(d1, 2, TS)])),
            ("production_set_items", FakeResult(items=[item])),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
        ],
    )
    out = asyncio.run(rps.get_validation(set_id=1, db=db, user=FakeUser()))
    assert out["total"] == 1
    assert out["qc_pending"][0]["control_number"] == "C-1"


def test_lock_409_on_conflicts_without_override(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("coalesce", FakeResult(rows=[(d1, 2, TS)])),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
        ],
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409
    assert "qc_pending=1" in exc.value.detail


def test_lock_override_proceeds_and_stamps_audit(monkeypatch):
    _patch(monkeypatch)
    from app.schemas import ProductionSetLockRequest
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    ps = FakePS()
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult(rows=[(d1, 2, TS)])),
            ("redaction_qc_decisions", FakeResult()),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
            ("is_privilege", FakeResult()),
            ("redactions", FakeResult(rows=[(d1, 2)])),
            ("documents.page_count", FakeResult(rows=[(d1, "C-1", None, None, TS, None, 3, None, "email", None)])),
        ],
    )
    out = asyncio.run(rps.lock_production_set(
        set_id=1, body=ProductionSetLockRequest(override_conflicts=True),
        db=db, user=FakeUser()))
    assert out.doc_count == 1
    assert ps.status == "locked"
    assert ps.conflicts_overridden_by == "u1"
    assert ps.conflicts_overridden_at is not None


def test_clean_lock_leaves_override_null(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    ps = FakePS()
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
            ("is_privilege", FakeResult()),
            ("redactions", FakeResult()),
            ("documents.page_count", FakeResult(rows=[(d1, "C-1", None, None, TS, None, 3, None, "email", None)])),
        ],
    )
    asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert ps.status == "locked"
    assert ps.conflicts_overridden_by is None


# --- exclude_received (P0-SP5) ----------------------------------------------

def test_add_exclude_received_drops_received_docs(monkeypatch):
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("document_tags", FakeResult(rows=[(d1,), (d2,)])),
            ("source_type =", FakeResult(rows=[(d2,)])),  # d2 is received
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, None), (d2, 1, None, "received")])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1,
        body=ProductionSetAddDocuments(tag_id=5, exclude_received=True),
        db=db, user=FakeUser()))
    assert out["added"] == 1
    assert out["skipped_received"] == 1


def test_add_exclude_received_never_drops_explicit(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("source_type =", FakeResult(rows=[(d1,)])),
            ("documents.production_id", FakeResult(rows=[(d1, 1, None, "received")])),
        ],
    )
    out = asyncio.run(rps.add_documents(
        set_id=1,
        body=ProductionSetAddDocuments(document_ids=[d1], exclude_received=True),
        db=db, user=FakeUser()))
    assert out["added"] == 1
    assert out["skipped_received"] == 0


# --- P2-5: output options ---------------------------------------------------

def test_create_rejects_bad_image_format(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1,
            body=ProductionSetCreate(name="V", prefix="P", image_format="bmp"),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 422


def test_create_rejects_tiny_volume_cap(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.create_production_set(
            production_id=1,
            body=ProductionSetCreate(name="V", prefix="P", volume_max_mb=5),
            db=FakeSession(), user=FakeUser()))
    assert exc.value.status_code == 422


def test_lock_snapshots_produce_native(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    ps = FakePS(native_file_types=["spreadsheet"])
    doc_rows = [(d1, "C-1", None, None, TS, None, 7, None,
                 "spreadsheet", "productions/1/raw/loads/x/book.xlsx")]
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
            ("is_privilege", FakeResult()),
            ("redactions", FakeResult()),
            ("documents.page_count", FakeResult(rows=doc_rows)),
        ],
    )
    out = asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert items[0].produce_native is True
    assert items[0].pages == 1          # native docs image side = one slip-sheet
    assert out.page_count == 1


def _lock_db(ps, items, validation_rows, info_rows, doc_rows, red_rows=()):
    return FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult(rows=[(d, n, TS) for d, n in red_rows])),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=validation_rows)),
            ("documents.imaging_status", FakeResult(rows=info_rows)),
            ("is_privilege", FakeResult()),
            ("count(redactions.id)", FakeResult(rows=list(red_rows))),
            ("documents.page_count", FakeResult(rows=doc_rows)),
        ],
    )


def test_lock_auto_natives_documents_that_cant_be_imaged(monkeypatch):
    """A produce doc with no way to be imaged (unsupported type, failed
    conversion, unprepared spreadsheet) ships natively with a slip sheet
    instead of blocking the lock."""
    _patch(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    items = [FakeItem(d1, item_id=1), FakeItem(d2, item_id=2)]
    zip_path, xlsx_path = "productions/1/attachments/x/a.zip", "productions/1/attachments/x/b.xlsx"
    db = _lock_db(
        FakePS(), items,
        validation_rows=[(d1, "C-1", None, [], None, None), (d2, "C-2", None, [], None, None)],
        info_rows=[(d1, "zip", zip_path, None, "C-1", None), (d2, "xlsx", xlsx_path, None, "C-2", None)],
        doc_rows=[(d1, "C-1", None, None, TS, None, 1, None, "zip", zip_path),
                  (d2, "C-2", None, None, TS, None, 40, None, "xlsx", xlsx_path)])
    out = asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert [i.produce_native for i in items] == [True, True]
    assert [i.pages for i in items] == [1, 1]   # one slip sheet each
    assert out.page_count == 2


def test_lock_refuses_redacted_document_without_images_even_with_override(monkeypatch):
    """Redactions + no page images: never shipped as an unredacted native."""
    _patch(monkeypatch)
    from app.schemas import ProductionSetLockRequest
    d1 = uuid4()
    items = [FakeItem(d1, item_id=1)]
    path = "productions/1/attachments/x/d.pptx"
    ps = FakePS()
    db = _lock_db(
        ps, items,
        validation_rows=[(d1, "C-1", "produce", [], None, None)],
        info_rows=[(d1, "pptx", path, "failed", "C-1", None)],
        doc_rows=[(d1, "C-1", None, None, TS, None, 1, "produce", "pptx", path)],
        red_rows=[(d1, 2)])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(
            set_id=1, body=ProductionSetLockRequest(override_conflicts=True), db=db, user=FakeUser()))
    assert exc.value.status_code == 409
    assert "can't be produced natively" in exc.value.detail
    assert ps.status == "draft" and items[0].produce_native is not True


def test_produced_pdf_409_for_tiff_set(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    item = FakeItem(d1, output_path="productions/1/production_sets/1/tiff/X.tif")
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS(status="locked", image_format="tiff")},
        responders=[("production_set_items", FakeResult(items=[item]))],
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.get_produced_pdf(set_id=1, document_id=d1, db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_lock_takes_each_documents_designation_from_its_tags(monkeypatch):
    _patch(monkeypatch)
    d1, d2, d3 = uuid4(), uuid4(), uuid4()
    items = [FakeItem(d1, item_id=1), FakeItem(d2, item_id=2), FakeItem(d3, item_id=3)]
    ps = FakePS()
    doc_rows = [(d, f"C-{n}", None, None, TS, None, 1, None, "email", None)
                for n, d in enumerate((d1, d2, d3), start=1)]
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("tags.designation IS NOT NULL", FakeResult(rows=[
                (d1, 7, "CONFIDENTIAL"),
                (d2, 8, "ATTORNEYS' EYES ONLY"), (d2, 7, "CONFIDENTIAL"),
            ])),
            ("is_privilege", FakeResult()),
            ("redactions", FakeResult(rows=[])),
            ("production_set_items", FakeResult(items=items)),
            ("documents.page_count", FakeResult(rows=doc_rows)),
        ],
    )
    asyncio.run(rps.lock_production_set(set_id=1, db=db, user=FakeUser()))
    by_doc = {i.document_id: i for i in items}
    assert by_doc[d1].designation == "CONFIDENTIAL"
    assert by_doc[d2].designation == "CONFIDENTIAL – ATTORNEYS' EYES ONLY"
    assert by_doc[d3].designation is None   # falls back to the set's default at render


def test_lock_refuses_needs_pages_even_with_override(monkeypatch):
    _patch(monkeypatch)
    from app.schemas import ProductionSetLockRequest
    d1 = uuid4()

    async def fake_conflicts(db, ps, doc_ids):
        return {"needs_pages": [{"document_id": str(d1), "control_number": "C-1", "detail": "x"}],
                "qc_pending": [], "total": 1}

    monkeypatch.setattr(rps, "compute_conflicts", fake_conflicts)
    ps = FakePS()
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[FakeItem(d1, item_id=1)]))])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, body=ProductionSetLockRequest(override_conflicts=True),
                                            db=db, user=FakeUser()))
    assert exc.value.status_code == 409
    assert "Prepare pages for 1 document" in exc.value.detail
    assert ps.status == "draft"


def test_lock_snapshots_redaction_count(monkeypatch):
    _patch(monkeypatch)
    from app.schemas import ProductionSetLockRequest
    d1, d2 = uuid4(), uuid4()
    items = [FakeItem(d1, item_id=1), FakeItem(d2, item_id=2)]
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS()},
        responders=[
            ("coalesce", FakeResult(rows=[(d1, 2, TS)])),
            ("redaction_qc_decisions", FakeResult()),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None),
                                                       (d2, "C-2", None, ["p1.jpg"], None, None)])),
            ("is_privilege", FakeResult()),
            ("redactions", FakeResult(rows=[(d1, 2)])),
            ("documents.page_count", FakeResult(rows=[
                (d1, "C-1", None, None, TS, None, 3, None, "email", None),
                (d2, "C-2", None, None, TS, None, 1, None, "email", None)])),
        ],
    )
    asyncio.run(rps.lock_production_set(set_id=1, body=ProductionSetLockRequest(override_conflicts=True),
                                        db=db, user=FakeUser()))
    by_doc = {i.document_id: i for i in items}
    assert by_doc[d1].redaction_count == 2 and by_doc[d2].redaction_count == 0


def test_render_refuses_on_redaction_drift(monkeypatch):
    _patch(monkeypatch)

    async def fake_drift(db, ps, items):
        return ["SMITH000001", "SMITH000004"]

    monkeypatch.setattr(rps, "redaction_drift", fake_drift)
    ps = FakePS(status="locked")
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[FakeItem(uuid4(), item_id=1)]))])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.render_production_set(set_id=1, background_tasks=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409
    assert "SMITH000001, SMITH000004" in exc.value.detail and "unlock" in exc.value.detail
    assert ps.render_status == "not_started"


def test_render_item_refuses_on_drift(monkeypatch):
    import app.services.production_render as pr

    async def fake_drift(db, ps, items):
        return ["SMITH000001"]

    monkeypatch.setattr(pr, "redaction_drift", fake_drift)
    item = FakeItem(uuid4(), bates_begin="SMITH000001", disposition="redact_in_part")
    item.redaction_count = 2
    db = FakeSession(get_objects={("Document", item.document_id): object()})
    with pytest.raises(RuntimeError, match="changed after lock"):
        asyncio.run(pr.render_item(db, FakePS(status="locked"), item))


def test_unlock_releases_bates_and_clears_render(monkeypatch):
    _patch(monkeypatch)
    deleted = []
    monkeypatch.setattr(rps, "delete_prefix", lambda prefix: deleted.append(prefix) or 0)
    ps = FakePS(status="locked", render_status="rendered")
    ps.locked_by, ps.locked_at = "u1", TS
    ps.conflicts_overridden_by = "u1"
    item = FakeItem(uuid4(), item_id=1, sort_order=1, bates_begin="SMITH000001",
                    bates_end="SMITH000003", pages=3, disposition="produce",
                    output_path="productions/1/production_sets/1/SMITH000001.pdf")
    item.redaction_count = 0
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[item]))])
    out = asyncio.run(rps.unlock_production_set(set_id=1, db=db, user=FakeUser()))
    assert ps.status == "draft" and ps.locked_at is None and ps.render_status == "not_started"
    assert ps.conflicts_overridden_by is None
    assert (item.bates_begin, item.pages, item.disposition, item.output_path, item.redaction_count) == \
        (None, None, None, None, None)
    assert deleted == ["productions/1/production_sets/1/"]
    assert out.status == "draft"


def test_unlock_refused_once_packaged(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked", package_status="packaged")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.unlock_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 409


def test_unlock_requires_manager(monkeypatch):
    _patch(monkeypatch, role="reviewer")
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS(status="locked")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.unlock_production_set(set_id=1, db=db, user=FakeUser()))
    assert exc.value.status_code == 403


def test_package_refuses_on_redaction_drift(monkeypatch):
    """C-1: a box deleted after render must not let packaging ship its text."""
    _patch(monkeypatch)

    async def fake_drift(db, ps, items):
        return ["SMITH000001"]

    monkeypatch.setattr(rps, "redaction_drift", fake_drift)
    ps = FakePS(status="locked", render_status="rendered")
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[FakeItem(uuid4(), item_id=1)]))])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.package_production_set(set_id=1, background_tasks=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409 and "SMITH000001" in exc.value.detail
    assert ps.package_status == "not_started"


def test_package_download_link_mode_returns_the_url_for_the_browser(monkeypatch):
    """fetch() can't follow the 307 cross-origin to Storage ("Failed to
    fetch"); the UI asks for the link and navigates to it."""
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "get_signed_url",
                        lambda path, **kw: f"https://signed.example/{path}")
    ps = FakePS(status="locked", package_status="packaged",
                package_path="productions/1/production_sets/1/package/SMITH_production.zip")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    out = asyncio.run(rps.download_package(set_id=1, link=True, db=db, user=FakeUser()))
    assert out == {"url": "https://signed.example/productions/1/production_sets/1/package/SMITH_production.zip"}


def test_produced_pdf_link_mode_returns_the_url(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "get_signed_url",
                        lambda path, **kw: f"https://signed.example/{path}")
    d1 = uuid4()
    item = FakeItem(d1, bates_begin="SMITH000004")
    item.output_path = "productions/1/production_sets/1/SMITH000004.pdf"
    db = FakeSession(
        get_objects={("ProductionSet", 1): FakePS(status="locked")},
        responders=[("production_set_items", FakeResult(items=[item]))],
    )
    out = asyncio.run(rps.get_produced_pdf(set_id=1, document_id=d1, link=True, db=db, user=FakeUser()))
    assert out["url"].endswith("SMITH000004.pdf")


# --- inline images drawn inside email pages ----------------------------------
# An email's pages draw its inline images (signature logos); the email's
# inline_drawn lists the family attachments drawn there. A set created with
# omit_inline_attachments leaves those attachments out at lock.

from types import SimpleNamespace

EMAIL, LOGO, REPORT = "ACME 000004", "ACME 000004 .0001", "ACME 000004 .0002"
LOGO_PATH = "productions/1/attachments/x/logo.png"


def _audit(monkeypatch):
    calls = []

    async def fake_log(db, user, action, resource_type, resource_id=None, **kw):
        calls.append((action, kw.get("details")))

    monkeypatch.setattr(rps, "log_action", fake_log)
    return calls


def test_create_stores_the_omit_inline_option(monkeypatch):
    _patch(monkeypatch)
    audit = _audit(monkeypatch)
    db = FakeSession()
    out = asyncio.run(rps.create_production_set(
        production_id=1,
        body=ProductionSetCreate(name="Vol 1", prefix="ACME", omit_inline_attachments=True),
        db=db, user=FakeUser()))
    [ps] = db.added
    assert ps.omit_inline_attachments is True and ps.omitted_items is None
    assert out.omit_inline_attachments is True and out.omitted_count == 0
    assert audit == [("production_set_created",
                      {"name": "Vol 1", "prefix": "ACME", "omit_inline_attachments": True})]


def test_create_defaults_to_keeping_inline_attachments(monkeypatch):
    _patch(monkeypatch)
    db = FakeSession()
    out = asyncio.run(rps.create_production_set(
        production_id=1, body=ProductionSetCreate(name="Vol 1", prefix="ACME"),
        db=db, user=FakeUser()))
    assert db.added[0].omit_inline_attachments is False and out.omit_inline_attachments is False


def test_detail_and_list_report_the_option_and_omitted_count(monkeypatch):
    _patch(monkeypatch)
    ps = FakePS(status="locked")
    ps.omit_inline_attachments = True
    ps.omitted_items = [{"document_id": str(uuid4())}, {"document_id": str(uuid4())}]
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("sum(production_set_items.pages)", FakeResult(rows=[])),
                                 ("FROM production_set_items", FakeResult(items=[])),
                                 ("FROM production_sets", FakeResult(items=[ps, FakePS(set_id=2)]))])
    out = asyncio.run(rps.get_production_set(set_id=1, db=db, user=FakeUser()))
    assert (out.omit_inline_attachments, out.omitted_count) == (True, 2)
    listed = asyncio.run(rps.list_production_sets(production_id=1, db=db, user=FakeUser()))
    # A set object without the columns (older fakes) reads as off / none.
    assert [(o.omit_inline_attachments, o.omitted_count) for o in listed] == [(True, 2), (False, 0)]


def _inline_set(omit=True, logo_privileged=False):
    """An email (2 pages) drawing a logo that has no pages of its own, and a
    3-page report attached to the same email."""
    p, a, b = uuid4(), uuid4(), uuid4()
    items = [FakeItem(p, item_id=1), FakeItem(a, item_id=2), FakeItem(b, item_id=3)]
    ps = FakePS(prefix="ACME")
    ps.omit_inline_attachments, ps.omitted_items = omit, None
    logo_images = ["l1.png"] if logo_privileged else []
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("tags.designation", FakeResult()),
            ("length(documents.text_content)", FakeResult()),
            ("documents.inline_drawn", FakeResult(rows=[(p, "email", [str(a)], [str(a)])])),
            ("coalesce", FakeResult()),
            ("production_set_items", FakeResult(items=items)),
            ("documents.image_paths", FakeResult(rows=[
                (p, EMAIL, None, ["p1.png", "p2.png"], None, None),
                (a, LOGO, None, logo_images, None, None),
                (b, REPORT, None, ["r1.png", "r2.png", "r3.png"], None, None)])),
            ("documents.imaging_status", FakeResult(rows=[
                (p, "email", None, "done", EMAIL, None),
                (a, "png", LOGO_PATH, None, EMAIL, None),
                (b, "pdf", "productions/1/attachments/x/r.pdf", "done", EMAIL, None)])),
            ("is_privilege", FakeResult(rows=[(a,)] if logo_privileged else [])),
            ("count(redactions.id)", FakeResult()),
            ("documents.page_count", FakeResult(rows=[
                (p, EMAIL, EMAIL, None, TS, None, 2, None, "email", None),
                (a, LOGO, EMAIL, None, None, None, 1, None, "png", LOGO_PATH),
                (b, REPORT, EMAIL, None, None, None, 3, None, "pdf",
                 "productions/1/attachments/x/r.pdf")])),
        ],
    )
    return ps, items, db, (p, a, b)


def test_lock_leaves_out_the_inline_logo_and_numbers_without_a_gap(monkeypatch):
    _patch(monkeypatch)
    audit = _audit(monkeypatch)
    ps, items, db, (p, a, b) = _inline_set()
    out = asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    by_doc = {i.document_id: i for i in items}
    assert (by_doc[p].bates_begin, by_doc[p].bates_end) == ("ACME000001", "ACME000002")
    assert (by_doc[b].bates_begin, by_doc[b].bates_end) == ("ACME000003", "ACME000005")
    assert [by_doc[d].sort_order for d in (p, b)] == [1, 2]
    assert by_doc[a].bates_begin is None and by_doc[a].sort_order is None
    assert (out.doc_count, out.page_count, out.bates_end, out.omitted_count) == (2, 5, "ACME000005", 1)
    assert ps.status == "locked" and ps.conflicts_overridden_by is None
    assert ps.omitted_items == [
        {"document_id": str(a), "control_number": LOGO, "parent_control_number": EMAIL}]
    # Its item row is gone, as if removed: render, export and the log never see it.
    [delete] = [q for q in db.executed if q.startswith("DELETE FROM production_set_items")]
    assert "production_set_items.document_id = ANY" in delete
    [(action, details)] = [c for c in audit if c[0] == "production_set_locked"]
    assert details["omitted_count"] == 1 and details["omitted_document_ids"] == [str(a)]


def test_validation_preview_matches_what_lock_leaves_out(monkeypatch):
    _patch(monkeypatch)
    ps, items, db, (p, a, b) = _inline_set()
    preview = asyncio.run(rps.get_validation(set_id=1, db=db, user=FakeUser()))
    assert preview["total"] == 0 and preview["needs_pages"] == []
    asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert [{k: c[k] for k in ("document_id", "control_number", "parent_control_number")}
            for c in preview["inline_omitted"]] == ps.omitted_items


def test_lock_without_the_option_keeps_the_logo_and_needs_its_pages(monkeypatch):
    _patch(monkeypatch)
    ps, items, db, _ids = _inline_set(omit=False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409 and "Prepare pages for 1 document" in exc.value.detail
    assert not any(q.startswith("DELETE") for q in db.executed)


def test_lock_with_the_option_off_records_nothing_left_out(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()
    ps = FakePS()
    ps.omit_inline_attachments, ps.omitted_items = False, None
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("coalesce", FakeResult()),
            ("production_set_items", FakeResult(items=[FakeItem(d1, item_id=1)])),
            ("documents.image_paths", FakeResult(rows=[(d1, "C-1", None, ["p1.jpg"], None, None)])),
            ("documents.page_count", FakeResult(rows=[(d1, "C-1", None, None, TS, None, 3, None, "email", None)])),
        ],
    )
    out = asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert out.omitted_count == 0 and ps.omitted_items is None


def test_privileged_logo_drawn_in_the_email_needs_an_override(monkeypatch):
    _patch(monkeypatch)
    audit = _audit(monkeypatch)
    from app.schemas import ProductionSetLockRequest
    ps, items, db, (p, a, b) = _inline_set(logo_privileged=True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409 and "inline_withheld=1" in exc.value.detail
    assert "inline_omitted" not in exc.value.detail and "auto_native" not in exc.value.detail
    out = asyncio.run(rps.lock_production_set(
        set_id=1, body=ProductionSetLockRequest(override_conflicts=True), db=db, user=FakeUser()))
    # Never left out: it's withheld on its own slip sheet.
    by_doc = {i.document_id: i for i in items}
    assert by_doc[a].disposition == "withhold" and by_doc[a].pages == 1
    assert out.omitted_count == 0 and ps.omitted_items == [] and out.doc_count == 3
    [(_, details)] = [c for c in audit if c[0] == "production_set_conflicts_overridden"]
    assert details["inline_withheld"] == 1 and details["total"] == 1
    assert "inline_omitted" not in details and "auto_native" not in details


def test_lock_refuses_when_nothing_would_be_left_to_produce(monkeypatch):
    _patch(monkeypatch)
    d1 = uuid4()

    async def fake_conflicts(db, ps, doc_ids):
        return {"inline_omitted": [{"document_id": str(d1), "control_number": LOGO,
                                    "parent_control_number": EMAIL, "detail": "x"}],
                "total": 0}

    monkeypatch.setattr(rps, "compute_conflicts", fake_conflicts)
    ps = FakePS()
    ps.omit_inline_attachments = True
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[FakeItem(d1, item_id=1)]))])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.lock_production_set(set_id=1, body=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 422 and ps.status == "draft"


def test_unlock_puts_left_out_documents_back(monkeypatch):
    _patch(monkeypatch)
    audit = _audit(monkeypatch)
    monkeypatch.setattr(rps, "delete_prefix", lambda prefix: 0)
    p, a, gone = uuid4(), uuid4(), uuid4()
    ps = FakePS(status="locked", render_status="rendered")
    ps.omit_inline_attachments = True
    ps.omitted_items = [
        {"document_id": str(a), "control_number": LOGO, "parent_control_number": EMAIL},
        {"document_id": str(gone), "control_number": REPORT, "parent_control_number": EMAIL},
        {"document_id": str(p), "control_number": EMAIL, "parent_control_number": EMAIL},
    ]
    item = FakeItem(p, item_id=1, sort_order=1, bates_begin="ACME000001",
                    bates_end="ACME000002", pages=2, disposition="produce")
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("FROM documents", FakeResult(rows=[(a,), (p,)])),
                                 ("production_set_items", FakeResult(items=[item]))])
    out = asyncio.run(rps.unlock_production_set(set_id=1, db=db, user=FakeUser()))
    # Only what still exists and isn't already a member comes back.
    assert [(i.production_set_id, i.document_id) for i in db.added] == [(1, a)]
    assert ps.omitted_items is None and ps.status == "draft" and out.omitted_count == 0
    [(_, details)] = [c for c in audit if c[0] == "production_set_unlocked"]
    assert details["restored"] == 1
    [q] = [q for q in db.executed if "FROM documents" in q]
    assert "documents.production_id = " in q


def test_unlock_without_left_out_documents_restores_nothing(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "delete_prefix", lambda prefix: 0)
    ps = FakePS(status="locked", render_status="rendered")
    ps.omitted_items = []
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("production_set_items", FakeResult(items=[]))])
    asyncio.run(rps.unlock_production_set(set_id=1, db=db, user=FakeUser()))
    assert db.added == [] and ps.omitted_items is None
    assert not any("FROM documents" in q for q in db.executed)


def test_reprepare_clears_inline_drawn(monkeypatch):
    _patch(monkeypatch)

    async def no_refusals(db, ps, docs):
        return {}

    async def no_notes(db, ids):
        return {}

    async def fake_dispatch(ids, user_id):
        pass

    monkeypatch.setattr(rps, "reprepare_refusals", no_refusals)
    monkeypatch.setattr(rps, "annotation_counts", no_notes)
    monkeypatch.setattr(rps.imaging_router, "_dispatch", fake_dispatch)
    from app.schemas import ProductionSetReprepareRequest
    doc = SimpleNamespace(id=uuid4(), production_id=1, bates_begin=EMAIL, file_type="email",
                          image_paths=["p1.png"], ocr_paths=["p1.json"], header_regions={},
                          imaged_from="email", inline_drawn=[str(uuid4())],
                          imaging_status="done", imaging_error=None, imaging_requested_at=None)
    db = FakeSession(get_objects={("ProductionSet", 1): FakePS()},
                     responders=[("WHERE documents.id = ANY", FakeResult(items=[doc]))])
    out = asyncio.run(rps.reprepare_set_email_pages(
        1, ProductionSetReprepareRequest(document_ids=[doc.id]), db=db, user=FakeUser()))
    assert out["queued"] == 1
    assert doc.inline_drawn is None and doc.image_paths == [] and doc.imaged_from is None
