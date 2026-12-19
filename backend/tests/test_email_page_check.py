"""Check email pages / re-prepare pages for a production set, and the
page-drift guard that keeps a set from rendering over changed pages."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.routers.production_sets as rps
import app.services.email_page_check as epc
from app.services.imaging import attachment_names_by_doc
from app.services.page_drift import page_drift, page_drift_message
from tests.fakes import TS, FakeResult, FakeSession, FakeUser

PS = SimpleNamespace(id=1, production_id=4, name="Vol 1", status="locked", prefix="ACME")
UNPACKAGED = "In locked set 'Vol 1', which isn't packaged"


def _doc(n=1, pages=23, **kw):
    base = dict(id=uuid4(), production_id=4, bates_begin=f"ACME {n:06d}", family_id=None,
                file_type="email", file_name=None, image_paths=[f"p{i}.jpg" for i in range(pages)],
                ocr_paths=[f"p{i}.json" for i in range(pages)], page_count=pages,
                imaged_from="email", header_regions={"subject": []}, imaging_status="done",
                imaging_error=None, imaging_requested_at=None,
                email_from="alice@acme.example", email_to="bob@acme.example", email_cc=None,
                email_bcc=None, email_subject="ACME", date_sent=None, date_received=None,
                email_body_html=None, text_content="Hello ACME.")
    base.update(kw)
    return SimpleNamespace(**base)


def _item(doc, n=1, pages=None, **kw):
    pages = len(doc.image_paths) if pages is None else pages
    base = dict(document_id=doc.id, sort_order=n, bates_begin=f"PROD{n:06d}",
                bates_end=f"PROD{n + pages - 1:06d}", pages=pages, disposition="produce",
                produce_native=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _db(docs=(), items=None, total=None, members=None, redacted=(), locked=(), names=(),
        counts=(), failed=(), notes=(), get_objects=None):
    """A session that answers each of the check's queries by its shape."""
    items = items if items is not None else [_item(d, n) for n, d in enumerate(docs, start=1)]
    members = [d.id for d in docs] if members is None else members
    # (doc id, set name, render, package[, the item's disposition])
    locked = [row if len(row) == 5 else (*row, "produce") for row in locked]

    def route(sql):
        if "WHERE documents.id = ANY" in sql:  # reprepare loads its documents
            return FakeResult(items=list(docs))
        if sql.startswith("SELECT count(*)"):
            return FakeResult(scalar=len(items) if total is None else total)
        if "ORDER BY production_set_items.sort_order" in sql:
            by_id = {d.id: d for d in docs}
            return FakeResult(rows=[(i, by_id[i.document_id]) for i in items])
        if "documents.file_name" in sql:
            # (production, family, id, name[, file_type, sha256, native_path, parent])
            return FakeResult(rows=[tuple(r) + (None,) * (8 - len(r)) for r in names])
        if "FROM redactions" in sql:
            return FakeResult(rows=[(d,) for d in redacted])
        if "FROM annotations" in sql:
            return FakeResult(rows=list(notes))
        if "JOIN production_sets" in sql:
            assert "production_sets.status = " in sql  # drafts never block
            return FakeResult(rows=list(locked))
        if sql.startswith("SELECT production_set_items.document_id"):
            return FakeResult(rows=[(m,) for m in members])
        if "count(documents.id)" in sql:
            return FakeResult(rows=list(counts))
        if "documents.imaging_error" in sql:
            return FakeResult(rows=list(failed))
        return FakeResult()

    return FakeSession(get_objects=get_objects or {}, responders=[("", route)])


def _render(pages=3, seen=None, drawn=()):
    def fake(email, names, load=None):
        if seen is not None:
            seen.append((email, names))
        return SimpleNamespace(page_count=pages(email) if callable(pages) else pages,
                               drawn=tuple(drawn), replaced=tuple(drawn))
    return fake


def _check(db, offset=0, limit=50):
    return asyncio.run(epc.check_email_pages(db, PS, offset, limit))


# --- check_email_pages ------------------------------------------------------

def test_lists_emails_whose_page_count_changed_and_skips_the_rest(monkeypatch):
    long, same = _doc(1, pages=23), _doc(2, pages=3)
    db = _db([long, same])
    seen = []

    def fake(email, names, load=None):
        seen.append(db.commits)
        return SimpleNamespace(page_count=3, drawn=(), replaced=())

    monkeypatch.setattr(epc, "render_email_pages", fake)
    out = _check(db)
    assert seen == [1, 1]  # the transaction ended before any layout ran
    assert (out["total"], out["offset"], out["checked"], out["next_offset"]) == (2, 0, 2, None)
    assert out["mismatched"] == [{
        "document_id": str(long.id), "control_number": "ACME 000001",
        "produced_begin": "PROD000001", "produced_end": "PROD000023", "disposition": "produce",
        "pages_now": 23, "pages_expected": 3, "error": None,
        "inline_now": None, "inline_expected": 0, "can_reprepare": True, "reason": None,
        "annotations": 0}]
    assert out["imaging"] == {"queued": 0, "running": 0, "failed": []}


def test_layout_gets_a_plain_snapshot_and_the_family_names(monkeypatch):
    doc = _doc(1, family_id="ACME 000001", email_body_html="<p>Hi</p>")
    db = _db([doc], names=[(4, "ACME 000001", doc.id, "self.msg"),
                           (4, "ACME 000001", uuid4(), "budget.xlsx")])
    seen = []
    monkeypatch.setattr(epc, "render_email_pages", _render(23, seen))
    _check(db)
    (email, names), = seen
    assert isinstance(email, SimpleNamespace) and email is not doc
    assert email.email_body_html == "<p>Hi</p>" and email.text_content == "Hello ACME."
    assert [a.name for a in names] == ["budget.xlsx"]
    assert any("documents.email_body_html" in q for q in db.executed if "LIMIT" in q)


def test_lists_emails_whose_inline_images_would_change_at_the_same_page_count(monkeypatch):
    """Emails prepared before inline images were drawn: same page count, but
    today's layout draws their logos (and shortens the Attachments: line)."""
    old = _doc(1, pages=3)                              # never recorded: None
    same = _doc(2, pages=3, inline_drawn=["k-logo"], inline_replaced=["k-logo"])  # already drawn
    gone = _doc(3, pages=3, inline_drawn=["k-logo"], inline_replaced=["k-logo"])  # no longer
    db = _db([old, same, gone])

    def fake(email, names, load=None):
        drawn = () if email.email_subject == "gone" else ("k-logo",)
        return SimpleNamespace(page_count=3, drawn=drawn, replaced=drawn)

    monkeypatch.setattr(epc, "render_email_pages", fake)
    for doc, subject in ((old, "old"), (same, "same"), (gone, "gone")):
        doc.email_subject = subject
    rows = {r["document_id"]: r for r in _check(db)["mismatched"]}
    assert set(rows) == {str(old.id), str(gone.id)}
    assert (rows[str(old.id)]["inline_now"], rows[str(old.id)]["inline_expected"]) == (None, 1)
    assert (rows[str(gone.id)]["inline_now"], rows[str(gone.id)]["inline_expected"]) == (1, 0)
    assert rows[str(old.id)]["pages_now"] == rows[str(old.id)]["pages_expected"] == 3


def test_lists_an_email_whose_drawn_images_would_now_stay_attachments(monkeypatch):
    """Same images drawn, but the drawing no longer stands in for one (it is
    a screenshot): the Attachments: line and what a set may leave out change."""
    doc = _doc(1, pages=3, inline_drawn=["k-shot"], inline_replaced=["k-shot"])
    db = _db([doc])
    monkeypatch.setattr(epc, "render_email_pages", lambda email, names, load=None: SimpleNamespace(
        page_count=3, drawn=("k-shot",), replaced=()))
    [row] = _check(db)["mismatched"]
    assert (row["inline_now"], row["inline_expected"]) == (1, 1)


def test_an_email_with_no_inline_images_and_none_recorded_is_not_listed(monkeypatch):
    db = _db([_doc(1, pages=3)])
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    assert _check(db)["mismatched"] == []


def test_a_layout_error_is_listed_and_cannot_be_reprepared_blindly(monkeypatch):
    doc = _doc(1, pages=3)

    def boom(email, names, load=None):
        raise ValueError("could not lay out the whole email " + "x" * 500)

    monkeypatch.setattr(epc, "render_email_pages", boom)
    row, = _check(_db([doc]))["mismatched"]
    assert row["pages_expected"] is None and len(row["error"]) == 300
    assert row["error"].startswith("could not lay out")


def test_time_budget_stops_early_but_always_checks_one(monkeypatch):
    docs = [_doc(n) for n in range(1, 4)]
    monkeypatch.setattr(epc, "CHECK_TIME_BUDGET_S", -1)
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    out = _check(_db(docs, total=8), offset=5)
    assert out["checked"] == 1 and out["next_offset"] == 6
    assert [r["control_number"] for r in out["mismatched"]] == ["ACME 000001"]


def test_next_offset_is_null_once_the_last_chunk_is_checked(monkeypatch):
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    docs = [_doc(n, pages=3) for n in range(1, 3)]
    assert _check(_db(docs, total=52), offset=50)["next_offset"] is None
    assert _check(_db(docs, total=60), offset=50)["next_offset"] == 52


def test_limit_zero_only_reports_imaging_progress(monkeypatch):
    monkeypatch.setattr(epc, "render_email_pages", lambda *a: pytest.fail("must not lay out"))
    failed_id, stalled_id = uuid4(), uuid4()
    db = _db([_doc(1)], total=4, counts=[("queued", 2), ("running", 1)],
             failed=[(failed_id, "ACME 000009", "failed", "too many pages"),
                     (stalled_id, "ACME 000010", "running", None)])
    out = _check(db, offset=0, limit=0)
    assert (out["checked"], out["mismatched"], out["next_offset"]) == (0, [], 0)
    assert not any("LIMIT" in q and "sort_order" in q for q in db.executed)
    assert out["imaging"] == {"queued": 2, "running": 1, "failed": [
        {"document_id": str(failed_id), "control_number": "ACME 000009", "error": "too many pages"},
        {"document_id": str(stalled_id), "control_number": "ACME 000010",
         "error": "preparing stopped without finishing"}]}
    assert _check(_db([], total=4), offset=4, limit=0)["next_offset"] is None


def test_the_real_renderer_collapses_blank_runs_an_old_layout_kept():
    """No monkeypatch: the per-doc path lays the email out for real."""
    doc = _doc(1, pages=23, text_content="Hello ACME.\n" + "   \n" * 400 + "Regards")
    row, = _check(_db([doc]))["mismatched"]
    assert row["pages_now"] == 23 and row["pages_expected"] == 1 and row["error"] is None


def test_mismatched_rows_carry_the_refusal(monkeypatch):
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    ok, red, locked = _doc(1), _doc(2), _doc(3)
    out = _check(_db([ok, red, locked], redacted=[red.id],
                     locked=[(locked.id, "Vol 1", "rendered", "not_started")]))
    rows = {r["control_number"]: (r["can_reprepare"], r["reason"]) for r in out["mismatched"]}
    assert rows["ACME 000001"] == (True, None)
    assert rows["ACME 000002"] == (False, "Has redactions; its pages are frozen")
    assert rows["ACME 000003"][0] is False and rows["ACME 000003"][1].startswith(UNPACKAGED)


def test_mismatched_rows_count_the_notes_a_new_layout_would_strand(monkeypatch):
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    noted, bare = _doc(1), _doc(2)
    out = _check(_db([noted, bare], notes=[(noted.id, 2)]))
    assert [r["annotations"] for r in out["mismatched"]] == [2, 0]


# --- reprepare_refusals -----------------------------------------------------

NOW = datetime.now(timezone.utc)


@pytest.mark.parametrize("doc_kw,db_kw,reason", [
    ({}, {}, None),
    ({"image_paths": [], "imaging_status": "failed"}, {}, None),  # the Retry path
    ({}, {"members": []}, "Not in this production set"),
    ({"file_type": "pdf"}, {}, "Not an email"),
    ({"imaged_from": None}, {}, "Its pages came from the source files, not from an email layout"),
    ({}, {"redacted": True}, "Has redactions; its pages are frozen"),
    ({"imaging_status": "queued", "imaging_requested_at": NOW}, {}, "Pages are already being prepared"),
    ({"imaging_status": "running", "imaging_requested_at": NOW - timedelta(minutes=40)}, {}, None),
    ({}, {"locked": ("Vol 2", "rendering", "packaged")},
     "Set 'Vol 2' is rendering; wait for it to finish"),
    ({}, {"locked": ("Vol 1", "rendered", "not_started")}, UNPACKAGED),
    ({}, {"locked": ("Vol 1", "rendered", "error")}, UNPACKAGED),
    ({}, {"locked": ("Vol 1", "not_started", None)}, UNPACKAGED),
    ({}, {"locked": ("Vol 1", "rendered", "packaged")}, None),
    ({}, {"locked": ("Vol 1", "rendered", "packaging")}, None),
    # Re-packaging builds its TEXT from the current page words.
    ({}, {"locked": ("Vol 1", "rendered", "packaged", "redact_in_part")},
     "Redacted in part in set 'Vol 1': its produced text is read from these pages"),
])
def test_reprepare_refusals(doc_kw, db_kw, reason):
    doc = _doc(1, **doc_kw)
    kw = {}
    if "members" in db_kw:
        kw["members"] = db_kw["members"]
    if db_kw.get("redacted"):
        kw["redacted"] = [doc.id]
    if "locked" in db_kw:
        kw["locked"] = [(doc.id, *db_kw["locked"])]
    got = asyncio.run(epc.reprepare_refusals(_db([doc], **kw), PS, [doc])).get(doc.id)
    if reason is None or not reason.startswith(UNPACKAGED):
        assert got == reason
    else:
        assert got.startswith(reason) and "unlock it first" in got


def test_first_refusal_wins_and_a_rendering_set_outranks_an_unpackaged_one():
    red, both = _doc(1), _doc(2)
    db = _db([red, both], redacted=[red.id],
             locked=[(red.id, "Vol 1", "rendered", "not_started"),
                     (both.id, "Vol 1", "rendered", "not_started"),
                     (both.id, "Vol 3", "rendering", "packaged")])
    out = asyncio.run(epc.reprepare_refusals(db, PS, [red, both]))
    assert out[red.id] == "Has redactions; its pages are frozen"
    assert out[both.id] == "Set 'Vol 3' is rendering; wait for it to finish"


def test_reprepare_refusals_are_batched():
    docs = [_doc(n) for n in range(1, 30)]
    db = _db(docs)
    asyncio.run(epc.reprepare_refusals(db, PS, docs))
    assert len(db.executed) == 3


# --- attachment names (shared with imaging) ---------------------------------

def test_attachment_names_by_doc_one_query_per_call():
    a = _doc(1, family_id="ACME 000001")
    b = _doc(5, family_id="ACME 000005")
    plain = _doc(9)  # no family: no names
    db = _db([a, b, plain], names=[
        (4, "ACME 000001", a.id, "a.msg"),
        (4, "ACME 000001", uuid4(), "budget.xlsx"),
        (4, "ACME 000005", uuid4(), "notes.pdf"),
        (4, "ACME 000001", uuid4(), "z.docx"),
        (5, "ACME 000001", uuid4(), "other-matter.pdf"),
    ])
    out = asyncio.run(attachment_names_by_doc(db, [a, b, plain]))
    assert out == {a.id: ["budget.xlsx", "z.docx"], b.id: ["notes.pdf"]}
    assert len(db.executed) == 1
    assert asyncio.run(attachment_names_by_doc(db, [plain])) == {}
    assert len(db.executed) == 1


# --- endpoints ----------------------------------------------------------------

def _patch(monkeypatch, role="manager"):
    state = {"audit": [], "dispatched": []}

    async def fake_accessible(db, user):
        return [4]

    async def fake_role(db, user, production_id):
        return role

    async def fake_log(db, user, action, resource_type, resource_id=None, **kw):
        state["audit"].append((action, resource_id, kw.get("details"), db.commits))

    async def fake_dispatch(ids, user_id):
        state["dispatched"].append(list(ids))

    monkeypatch.setattr(rps, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rps, "get_user_role_for_production", fake_role)
    monkeypatch.setattr(rps, "log_action", fake_log)
    monkeypatch.setattr(rps.imaging_router, "_dispatch", fake_dispatch)
    return state


def _set_db(docs=(), **kw):
    ps = SimpleNamespace(**vars(PS), render_status="rendered", package_status="packaged")
    return _db(docs, get_objects={("ProductionSet", 1): ps}, **kw)


def _reprepare(db, ids):
    from app.schemas import ProductionSetReprepareRequest
    return asyncio.run(rps.reprepare_set_email_pages(
        1, ProductionSetReprepareRequest(document_ids=ids), db=db, user=FakeUser()))


def test_reprepare_clears_pages_queues_audits_and_dispatches(monkeypatch):
    state = _patch(monkeypatch)
    doc, red = _doc(1, pages=23), _doc(2, pages=4)
    unknown = uuid4()
    db = _set_db([doc, red], redacted=[red.id], notes=[(doc.id, 2)])
    out = _reprepare(db, [doc.id, red.id, unknown, doc.id])
    assert out == {"queued": 1, "failed_to_start": 0, "refused": [
        {"document_id": str(unknown), "control_number": None, "reason": "Not in this production set"},
        {"document_id": str(red.id), "control_number": "ACME 000002",
         "reason": "Has redactions; its pages are frozen"}]}
    assert doc.image_paths == [] and doc.ocr_paths == [] and doc.header_regions is None
    assert doc.imaged_from is None and doc.imaging_status == "queued" and doc.imaging_error is None
    assert doc.imaging_requested_at is not None
    assert doc.page_count == 23  # imaging replaces it; render's guard reads it meanwhile
    assert len(red.image_paths) == 4 and red.imaging_status == "done"
    assert state["audit"] == [("production_set_pages_reprepared", "1", {
        "queued": 1, "refused": 2,
        "documents": [{"id": str(doc.id), "control": "ACME 000001", "pages_before": 23,
                       "annotations": 2}]}, 0)]
    assert state["dispatched"] == [[str(doc.id)]] and db.commits == 1
    # Another matter's documents come back as unknown, never with its control number.
    loaded, = [q for q in db.executed if "WHERE documents.id = ANY" in q]
    assert "documents.production_id = " in loaded


def test_reprepare_dispatch_failure_marks_documents_failed(monkeypatch):
    _patch(monkeypatch)

    async def boom(ids, user_id):
        raise RuntimeError("Cloud Tasks unavailable")

    monkeypatch.setattr(rps.imaging_router, "_dispatch", boom)
    doc = _doc(1)
    out = _reprepare(_set_db([doc]), [doc.id])
    assert out == {"queued": 0, "refused": [], "failed_to_start": 1}
    assert doc.imaging_status == "failed" and doc.imaging_error.startswith("could not start: Cloud Tasks")
    assert doc.image_paths == []  # listed under imaging.failed, so it can be retried


def test_reprepare_with_nothing_allowed_dispatches_nothing(monkeypatch):
    state = _patch(monkeypatch)
    doc = _doc(1)
    out = _reprepare(_set_db([doc], members=[]), [doc.id])
    assert out["queued"] == 0 and state["dispatched"] == [] and len(doc.image_paths) == 23


def test_check_endpoint_returns_the_chunk(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(epc, "render_email_pages", _render(3))
    out = asyncio.run(rps.check_set_email_pages(1, offset=0, limit=50,
                                                db=_set_db([_doc(1)]), user=FakeUser()))
    assert set(out) == {"total", "offset", "checked", "next_offset", "mismatched", "imaging"}
    assert out["mismatched"][0]["pages_expected"] == 3


@pytest.mark.parametrize("call", ["check", "reprepare"])
def test_both_endpoints_are_manager_only(monkeypatch, call):
    _patch(monkeypatch, role="reviewer")
    doc = _doc(1)
    with pytest.raises(HTTPException) as exc:
        if call == "check":
            asyncio.run(rps.check_set_email_pages(1, offset=0, limit=50,
                                                  db=_set_db([doc]), user=FakeUser()))
        else:
            _reprepare(_set_db([doc]), [doc.id])
    assert exc.value.status_code == 403
    assert len(doc.image_paths) == 23


@pytest.mark.parametrize("path,body", [
    ("/api/production-sets/1/check-email-pages?limit=201", None),
    ("/api/production-sets/1/check-email-pages?offset=-1", None),
    ("/api/production-sets/1/reprepare-pages", {"document_ids": []}),
    ("/api/production-sets/1/reprepare-pages", {"document_ids": [str(uuid4()) for _ in range(5001)]}),
])
def test_out_of_range_requests_are_422(path, body):
    from app.database import get_db
    from app.main import app
    from app.routers.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: FakeUser()
    app.dependency_overrides[get_db] = lambda: FakeSession()
    try:
        resp = TestClient(app).post(path, json=body)
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 422


# --- page drift: render refuses changed pages -------------------------------

def _drift_db(rows):
    return FakeSession(responders=[("jsonb_array_length", FakeResult(rows=rows))])


def test_page_drift_spares_unchanged_withheld_and_native_items():
    same, withheld, native = _doc(1, pages=3), _doc(2, pages=0), _doc(3, pages=0)
    redacted = _doc(4, pages=5)
    items = [_item(same, 1), _item(withheld, 4, pages=1, disposition="withhold"),
             _item(native, 5, pages=1, produce_native=True),
             _item(redacted, 6, disposition="redact_in_part")]
    rows = [(d.id, len(d.image_paths), d.page_count, d.imaging_status, None)
            for d in (same, redacted)]
    db = _drift_db(rows)
    assert asyncio.run(page_drift(db, items)) == []
    assert asyncio.run(page_drift(db, items[1:3])) == [] and len(db.executed) == 1


def test_page_drift_flags_reprepared_and_recounted_documents():
    queued, recounted, dead = _doc(1), _doc(2), _doc(3)
    items = [_item(queued, 1, pages=23), _item(recounted, 30, pages=23), _item(dead, 60, pages=2)]
    rows = [(queued.id, 0, 23, "queued", NOW), (recounted.id, 3, 3, "done", NOW),
            (dead.id, 0, 2, "failed", NOW)]
    assert asyncio.run(page_drift(_drift_db(rows), items)) == ["PROD000001", "PROD000030", "PROD000060"]


def test_page_drift_flags_pages_prepared_after_lock_even_at_the_same_count():
    """A re-prepare that lands on as many pages as before would otherwise
    let a packaged set re-render other images under its delivered Bates."""
    locked_at = datetime(2026, 7, 1, 12, 0)  # stored naive UTC
    before, after = _doc(1), _doc(2)
    items = [_item(before, 1), _item(after, 30)]
    rows = [(before.id, 23, 23, "done", datetime(2026, 7, 1, 11, 0, tzinfo=timezone.utc)),
            (after.id, 23, 23, "done", datetime(2026, 7, 1, 8, 1, tzinfo=timezone(timedelta(hours=-4))))]
    assert asyncio.run(page_drift(_drift_db(rows), items, locked_at=locked_at)) == ["PROD000030"]
    assert asyncio.run(page_drift(_drift_db(rows), items)) == []  # no lock time: count rule only


def test_page_drift_message_lists_ten():
    msg = page_drift_message([f"PROD{n:06d}" for n in range(1, 13)])
    assert msg.startswith("Pages changed after lock for: PROD000001, ")
    assert "PROD000010 and 2 more — unlock and lock again" in msg and "PROD000011" not in msg
    assert msg.endswith("or build a new set if this one has been packaged")


def test_render_refuses_a_set_whose_pages_changed(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(rps, "redaction_drift", lambda db, ps, items: asyncio.sleep(0, result=[]))
    ps = SimpleNamespace(**vars(PS), render_status="rendered", package_status="packaged")
    doc = _doc(1)
    item = _item(doc, 1)
    db = FakeSession(get_objects={("ProductionSet", 1): ps}, responders=[
        ("jsonb_array_length", FakeResult(rows=[(doc.id, 0, 23, "queued", NOW)])),
        ("production_set_items", FakeResult(items=[item])),
    ])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rps.render_production_set(set_id=1, background_tasks=None, db=db, user=FakeUser()))
    assert exc.value.status_code == 409 and "PROD000001" in exc.value.detail
    assert ps.render_status == "rendered"


# --- list sets: the Bates range of locked sets ------------------------------

def test_list_sets_fills_the_bates_range_of_locked_sets(monkeypatch):
    _patch(monkeypatch)
    sets = [SimpleNamespace(**{**vars(PS), "id": n, "name": f"Vol {n}", "status": status},
                            padding=6, start_number=1, sort_key="control_number", designation=None,
                            created_by="u1", created_at=TS, locked_by=None, locked_at=None,
                            render_status="rendered", package_status="packaged")
            for n, status in ((1, "draft"), (2, "locked"), (3, "locked"))]
    db = FakeSession(responders=[
        ("sum(production_set_items.pages)", FakeResult(rows=[
            (2, "ACME999999", "ACME1000004", 12), (3, "ACME1000005", "ACME1000005", 1)])),
        ("FROM production_set_items", FakeResult(rows=[(1, 2), (2, 6), (3, 1)])),
        ("FROM production_sets", FakeResult(items=sets)),
    ])
    out = asyncio.run(rps.list_production_sets(production_id=4, db=db, user=FakeUser()))
    assert [(o.bates_begin, o.bates_end, o.page_count) for o in out] == [
        (None, None, None), ("ACME999999", "ACME1000004", 12), ("ACME1000005", "ACME1000005", 1)]
    assert len(db.executed) == 3
    assert "min(production_set_items.sort_order)" in db.executed[2]
