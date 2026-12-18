"""Fake-session tests for production validation conflicts (P2-3.5)."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import app.services.production_validation as pv
from tests.fakes import TS, FakeResult, FakeSession


class FakePS:
    def __init__(self):
        self.id = 1
        self.production_id = 1


class FakeDecision:
    def __init__(self, document_id, decision="approved", decided_at=None,
                 redaction_count=1, dec_id=1):
        self.id = dec_id
        self.document_id = document_id
        self.decision = decision
        self.decided_at = decided_at or (TS + timedelta(hours=1))
        self.redaction_count = redaction_count


def _db(doc_rows, privileged=(), red_rows=(), decisions=()):
    """doc_rows: (id, control, override, image_paths, source_type, source_party); red_rows: (id, count, changed)."""
    return FakeSession(responders=[
        ("documents.image_paths", FakeResult(rows=list(doc_rows))),
        ("is_privilege", FakeResult(rows=[(d,) for d in privileged])),
        ("coalesce", FakeResult(rows=list(red_rows))),
        ("redaction_qc_decisions", FakeResult(items=list(decisions))),
    ])


def _run(db, doc_ids):
    return asyncio.run(pv.compute_conflicts(db, FakePS(), doc_ids))


def test_clean_set_no_conflicts():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)])
    out = _run(db, [d1])
    assert out["total"] == 0
    assert out == {"qc_pending": [], "privilege_produce": [],
                   "no_images": [], "received_document": [], "needs_pages": [],
                   "redactions_overridden": [], "attachment_names_redacted": [],
                   "auto_native": [], "total": 0}


def test_redactions_without_approval_conflict():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)], red_rows=[(d1, 2, TS)])
    out = _run(db, [d1])
    assert out["total"] == 1
    assert out["qc_pending"][0]["control_number"] == "C-1"
    assert "pending" in out["qc_pending"][0]["detail"]


def test_fresh_approved_qc_no_conflict():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)],
             red_rows=[(d1, 2, TS)],
             decisions=[FakeDecision(d1, "approved", TS + timedelta(hours=1), 2)])
    out = _run(db, [d1])
    assert out["total"] == 0


def test_stale_approval_conflicts():
    # redaction changed AFTER the decision -> auto-invalidated -> pending
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)],
             red_rows=[(d1, 2, TS + timedelta(hours=2))],
             decisions=[FakeDecision(d1, "approved", TS + timedelta(hours=1), 2)])
    out = _run(db, [d1])
    assert len(out["qc_pending"]) == 1


def test_rejected_qc_conflicts():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)],
             red_rows=[(d1, 2, TS)],
             decisions=[FakeDecision(d1, "rejected", TS + timedelta(hours=1), 2)])
    out = _run(db, [d1])
    assert "rejected" in out["qc_pending"][0]["detail"]


def test_privilege_produce_override_conflicts():
    d1 = uuid4()
    db = _db([(d1, "C-1", "produce", ["p1.jpg"], None, None)], privileged=[d1])
    out = _run(db, [d1])
    assert len(out["privilege_produce"]) == 1
    assert out["total"] == 1


def test_privileged_withhold_is_fine():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, [], None, None)], privileged=[d1])  # withhold, no images OK
    out = _run(db, [d1])
    assert out["total"] == 0


def test_no_images_conflict_for_produce_doc():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, [], None, None)])
    out = _run(db, [d1])
    assert len(out["no_images"]) == 1


def test_empty_doc_ids():
    out = _run(FakeSession(), [])
    assert out["total"] == 0


def test_received_document_conflict():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], "received", "ABC Corp")])
    out = _run(db, [d1])
    assert len(out["received_document"]) == 1
    assert "ABC Corp" in out["received_document"][0]["detail"]
    assert out["total"] == 1


def test_null_source_type_not_flagged():
    d1 = uuid4()
    db = _db([(d1, "C-1", None, ["p1.jpg"], None, None)])
    out = _run(db, [d1])
    assert out["received_document"] == []


def _db2(doc_rows, info=(), parents=(), parent_reds=(), red_rows=()):
    """info: (id, file_type, native_path, imaging_status, family_id, header_regions)."""
    return FakeSession(responders=[
        ("documents.image_paths", FakeResult(rows=list(doc_rows))),
        ("is_privilege", FakeResult(rows=[])),
        ("coalesce", FakeResult(rows=list(red_rows))),
        ("redaction_qc_decisions", FakeResult(items=[])),
        ("documents.imaging_status", FakeResult(rows=list(info))),
        ("documents.header_regions", FakeResult(rows=list(parents))),
        ("redactions.reason_code", FakeResult(items=list(parent_reds))),
    ])


def test_imageable_email_without_pages_needs_pages_not_no_images():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1", None, [], None, None)],
                    info=[(d1, "email", None, None, "C-1", None)]), [d1])
    assert [c["control_number"] for c in out["needs_pages"]] == ["C-1"]
    assert out["no_images"] == []


def test_unprepared_spreadsheet_ships_natively_not_a_conflict():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1 .0001", None, [], None, None)],
                    info=[(d1, "xlsx", "productions/1/attachments/x/b.xlsx", None, "C-1", None)]), [d1])
    assert out["needs_pages"] == [] and out["no_images"] == []
    assert [c["control_number"] for c in out["auto_native"]] == ["C-1 .0001"]
    assert out["total"] == 0   # informational, not a conflict


def test_unprepared_word_doc_needs_pages():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1 .0001", None, [], None, None)],
                    info=[(d1, "docx", "productions/1/attachments/x/m.docx", None, "C-1", None)]), [d1])
    assert [c["control_number"] for c in out["needs_pages"]] == ["C-1 .0001"]
    assert out["auto_native"] == []


def test_unimageable_type_ships_natively():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1 .0001", None, [], None, None)],
                    info=[(d1, "zip", "productions/1/attachments/x/a.zip", None, "C-1", None)]), [d1])
    assert out["no_images"] == [] and out["total"] == 0
    assert out["auto_native"][0]["detail"] == ".zip files can't be imaged"


def test_failed_conversion_ships_natively_with_the_reason():
    d1 = uuid4()
    db = _db2([(d1, "C-1 .0001", None, [], None, None)],
              info=[(d1, "pptx", "productions/1/attachments/x/d.pptx", "failed", "C-1", None)])
    db.responders.insert(0, ("documents.imaging_error",
                             FakeResult(rows=[(d1, "the file is password-protected")])))
    out = _run(db, [d1])
    assert out["needs_pages"] == [] and out["no_images"] == []
    assert "password-protected" in out["auto_native"][0]["detail"]


def test_failed_email_stays_needs_pages_for_a_retry():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1", None, [], None, None)],
                    info=[(d1, "email", "productions/1/raw/box.pst", "failed", "C-1", None)]), [d1])
    assert [c["control_number"] for c in out["needs_pages"]] == ["C-1"]
    assert out["auto_native"] == []


def test_redacted_unimageable_doc_is_never_auto_native():
    """A document with redactions must not go out as an unredacted native,
    whatever its disposition: it stays a blocking no_images conflict."""
    d1, d2 = uuid4(), uuid4()
    out = _run(_db2([(d1, "C-1", None, [], None, None), (d2, "C-2", "produce", [], None, None)],
                    info=[(d1, "pptx", "productions/1/attachments/x/d.pptx", "failed", "C-1", None),
                          (d2, "zip", "productions/1/attachments/x/a.zip", None, "C-2", None)],
                    red_rows=[(d1, 1, TS), (d2, 2, TS)]), [d1, d2])
    assert out["auto_native"] == []
    assert sorted(c["control_number"] for c in out["no_images"]) == ["C-1", "C-2"]
    assert "no_images" in pv.NON_OVERRIDABLE


def test_native_mode_predicate():
    kw = dict(disposition="produce", file_type="docx", native_path="p/m.docx", has_images=False,
              imaging_status=None, redaction_count=0, native_file_types=[])
    assert pv.native_mode(**kw) is None                                   # needs pages
    assert pv.native_mode(**{**kw, "imaging_status": "failed"}) == "auto"
    assert pv.native_mode(**{**kw, "imaging_status": "running"}) is None
    assert pv.native_mode(**{**kw, "has_images": True}) is None
    assert pv.native_mode(**{**kw, "imaging_status": "failed", "redaction_count": 1}) is None
    assert pv.native_mode(**{**kw, "imaging_status": "failed", "disposition": "redact_in_part"}) is None
    assert pv.native_mode(**{**kw, "disposition": "withhold", "imaging_status": "failed"}) is None
    assert pv.native_mode(**{**kw, "native_path": None, "imaging_status": "failed"}) is None
    # Emails image from the message; their native_path may be the whole PST.
    assert pv.native_mode(**{**kw, "file_type": "email", "native_path": "p/box.pst",
                             "imaging_status": "failed"}) is None
    # Explicit native types match the category as well as the extension.
    xl = {**kw, "file_type": "xlsx", "native_path": "p/b.xlsx", "has_images": True}
    assert pv.native_mode(**{**xl, "native_file_types": ["spreadsheet"]}) == "chosen"
    assert pv.native_mode(**{**xl, "native_file_types": ["xlsx"]}) == "chosen"
    assert pv.native_mode(**xl) is None


def test_queued_imaging_needs_pages():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1", None, [], None, None)],
                    info=[(d1, "email", None, "running", "C-1", None)]), [d1])
    assert len(out["needs_pages"]) == 1


def test_redactions_with_produce_override_conflict():
    d1 = uuid4()
    out = _run(_db2([(d1, "C-1", "produce", ["p.jpg"], None, None)], red_rows=[(d1, 1, TS)]), [d1])
    assert [c["control_number"] for c in out["redactions_overridden"]] == ["C-1"]


def test_attachment_names_redacted_on_parent_conflicts_for_child():
    parent, child = uuid4(), uuid4()
    regions = {"attachments": {"page": 1, "x": 10.0, "y": 17.0, "w": 80.0, "h": 2.0}}
    red = type("R", (), dict(document_id=parent, page_num=1, x_pct=20.0, y_pct=17.5, w_pct=30.0, h_pct=1.0))
    out = _run(_db2([(child, "C-1 .0001", None, ["p.jpg"], None, None)],
                    info=[(child, "pdf", "productions/1/attachments/x/a.pdf", None, "C-1", None)],
                    parents=[(parent, "C-1", regions)], parent_reds=[red]), [child])
    assert [c["control_number"] for c in out["attachment_names_redacted"]] == ["C-1 .0001"]


def test_attachment_without_redacted_parent_line_is_fine():
    parent, child = uuid4(), uuid4()
    regions = {"attachments": {"page": 1, "x": 10.0, "y": 17.0, "w": 80.0, "h": 2.0}}
    out = _run(_db2([(child, "C-1 .0001", None, ["p.jpg"], None, None)],
                    info=[(child, "pdf", "productions/1/attachments/x/a.pdf", None, "C-1", None)],
                    parents=[(parent, "C-1", regions)], parent_reds=[]), [child])
    assert out["attachment_names_redacted"] == []


def test_native_production_member_needs_no_pages():
    """I-3: a PDF shipped natively gets a slip sheet; it needs no page images."""
    d1 = uuid4()
    ps = FakePS()
    ps.native_file_types = ["pdf"]
    db = _db2([(d1, "C-1 .0001", None, [], None, None)],
              info=[(d1, "pdf", "productions/1/attachments/x/a.pdf", None, "C-1", None)])
    out = asyncio.run(pv.compute_conflicts(db, ps, [d1]))
    assert out["needs_pages"] == [] and out["no_images"] == []


# ── "Prepare pages" state per needs_pages entry ──────────────────────────────
# The builder used to spin until needs_pages emptied, and a failed email never
# leaves needs_pages — so one failure meant a spinner forever and no retry.

from datetime import datetime, timezone

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def test_prep_state():
    fresh, stale = NOW - timedelta(minutes=5), NOW - pv.STALE_IMAGING - timedelta(minutes=1)
    assert pv.prep_state(None, None, NOW) == "not_started"
    assert pv.prep_state("done", None, NOW) == "not_started"
    assert pv.prep_state("failed", None, NOW) == "failed"
    assert pv.prep_state("queued", fresh, NOW) == "in_progress"
    assert pv.prep_state("running", fresh, NOW) == "in_progress"
    assert pv.prep_state("running", None, NOW) == "in_progress"
    # A job that died without recording a result can be retried.
    assert pv.prep_state("running", stale, NOW) == "failed"
    assert pv.prep_state("queued", stale.replace(tzinfo=None), NOW) == "failed"


def _email_db(status, error=None, requested_at=None):
    d1 = uuid4()
    db = _db2([(d1, "C-1", None, [], None, None)],
              info=[(d1, "email", "productions/1/raw/box.pst", status, "C-1", None)])
    if error is not None:
        db.responders.insert(0, ("documents.imaging_error", FakeResult(rows=[(d1, error)])))
    if requested_at is not None:
        db.responders.insert(0, ("documents.imaging_requested_at", FakeResult(rows=[(d1, requested_at)])))
    return _run(db, [d1])["needs_pages"]


def test_failed_email_entry_carries_the_reason():
    [entry] = _email_db("failed", error="could not lay out the whole email (2 words would be missing)")
    assert entry["imaging"] == "failed"
    assert entry["error"].startswith("could not lay out")


def test_email_being_prepared_is_in_progress_without_an_error():
    [entry] = _email_db("running", requested_at=datetime.now(timezone.utc))
    assert entry["imaging"] == "in_progress"
    assert "error" not in entry


def test_stalled_email_is_reported_failed_so_it_can_be_retried():
    long_ago = datetime.now(timezone.utc) - pv.STALE_IMAGING - timedelta(minutes=5)
    [entry] = _email_db("running", requested_at=long_ago)
    assert entry["imaging"] == "failed"
    assert entry["error"] == pv.STALLED_ERROR


def test_unprepared_email_is_not_started():
    [entry] = _email_db(None)
    assert entry["imaging"] == "not_started"
