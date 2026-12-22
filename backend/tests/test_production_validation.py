"""Fake-session tests for production validation conflicts (P2-3.5)."""

import asyncio
import base64
import re
import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest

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
                   "auto_native": [], "inline_withheld": [], "inline_designation": [],
                   "inline_omitted": [], "inline_outdated": [], "inline_kept": [],
                   "total": 0}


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


# ── Inline images drawn inside email pages ───────────────────────────────────
# An email's pages draw its inline images (signature logos); inline_drawn on
# the email lists the family attachment documents drawn there. A set may
# leave those attachments out at lock (omit_inline_attachments); an image
# that must not be produced is a conflict, since it shows inside the email.

EMAIL, LOGO, CHART = "ACME 000004", "ACME 000004 .0001", "ACME 000004 .0002"
LOGO_PATH = "productions/1/attachments/x/logo.png"


def _member(did, control, disposition="produce", native=None, has_images=True,
            imaged_from=None, drawn=(), sensitive=None, replaced=None, designation=None,
            pages=None, has_text=False, own_designation="same"):
    """replaced: of drawn, those the drawing stands in for (default: all);
    own_designation: its own tags' legend (default: its designation)."""
    return pv.InlineMember(id=did, control_number=control, disposition=disposition,
                           native=native, has_images=has_images, imaged_from=imaged_from,
                           inline_drawn=tuple(str(d) for d in drawn), sensitive=sensitive,
                           inline_replaced=tuple(str(d) for d in (drawn if replaced is None
                                                                  else replaced)),
                           designation=designation, pages=pages, has_text=has_text,
                           own_designation=designation if own_designation == "same"
                           else own_designation)


def _family(**email_kw):
    """An email that draws one logo; the logo has no pages of its own."""
    p, a = uuid4(), uuid4()
    kw = dict(imaged_from="email", drawn=[a])
    kw.update(email_kw)
    return p, a, {str(p): _member(p, EMAIL, **kw), str(a): _member(a, LOGO, has_images=False)}


def test_inline_omissions_leaves_out_a_plain_logo_drawn_in_its_produced_email():
    p, a, members = _family()
    assert pv.inline_omissions(members, omit=True) == [
        {"document_id": str(a), "control_number": LOGO, "parent_control_number": EMAIL,
         "chosen": False}]


def test_inline_omissions_keeps_the_logo_of_an_email_redacted_in_part():
    """A redaction on the email could cover the drawn image: the attachment,
    coded Produce, would then be shown nowhere."""
    _p, _a, members = _family(disposition="redact_in_part")
    assert pv.inline_omissions(members, omit=True) == []


def test_inline_omissions_keeps_an_attachment_drawn_but_not_replaced():
    """A screenshot or multi-page TIFF is drawn inside the email but the
    drawing doesn't stand in for it (inline_replaced leaves it out)."""
    _p, _a, members = _family(replaced=[])
    assert pv.inline_omissions(members, omit=True) == []


@pytest.mark.parametrize("logo_kw", [dict(pages=3), dict(has_text=True)],
                         ids=["several-pages", "has-ocr-text"])
def test_inline_omissions_keeps_an_attachment_with_pages_or_text_of_its_own(logo_kw):
    p, a, members = _family()
    members[str(a)] = _member(a, LOGO, has_images=False, **logo_kw)
    assert pv.inline_omissions(members, omit=True) == []


@pytest.mark.parametrize("email_legend, logo_legend, left_out", [
    (None, None, True),
    ("CONFIDENTIAL", None, True),
    ("CONFIDENTIAL", "CONFIDENTIAL", True),
    ("CONFIDENTIAL – ATTORNEYS' EYES ONLY", "ATTORNEYS' EYES ONLY", True),
    ("CONFIDENTIAL", "ATTORNEYS' EYES ONLY", False),
    (None, "CONFIDENTIAL", False),
], ids=["none", "email-only", "same", "email-carries-it", "stricter-logo", "email-has-none"])
def test_inline_omissions_never_lowers_the_attachments_legend(email_legend, logo_legend, left_out):
    p, a = uuid4(), uuid4()
    members = {str(p): _member(p, EMAIL, imaged_from="email", drawn=[a], designation=email_legend),
               str(a): _member(a, LOGO, has_images=False, designation=logo_legend)}
    assert bool(pv.inline_omissions(members, omit=True)) is left_out


def test_inline_omissions_reads_the_attachments_own_legend_not_the_sets_default():
    """An untagged logo is stamped with the set's default, but that is no
    legend of its own: an email with a legend of its own carries it fine."""
    p, a = uuid4(), uuid4()
    members = {str(p): _member(p, EMAIL, imaged_from="email", drawn=[a],
                               designation="ATTORNEYS' EYES ONLY"),
               str(a): _member(a, LOGO, has_images=False, designation="CONFIDENTIAL",
                               own_designation=None)}
    assert [e["document_id"] for e in pv.inline_omissions(members, omit=True)] == [str(a)]


def test_inline_omissions_needs_the_option():
    _p, _a, members = _family()
    assert pv.inline_omissions(members, omit=False) == []


@pytest.mark.parametrize("email_kw", [
    dict(disposition="withhold"),                  # withheld email: its pages aren't produced
    dict(native="chosen"),                         # native email: no pages produced
    dict(drawn=[]),                                # inline_drawn never recorded / nothing drawn
    dict(has_images=False),                        # no pages now (being re-prepared)
    dict(imaged_from="native"),                    # pages not from an email layout
], ids=["withheld-parent", "native-parent", "no-inline-drawn", "no-images", "not-email-layout"])
def test_inline_omissions_keeps_the_attachment_unless_its_email_shows_it(email_kw):
    _p, _a, members = _family(**email_kw)
    assert pv.inline_omissions(members, omit=True) == []


@pytest.mark.parametrize("logo_kw", [
    dict(sensitive="privilege-tagged", disposition="withhold"),
    dict(sensitive="privilege-tagged", disposition="produce"),   # tagged, overridden to produce
    dict(sensitive="has redactions", disposition="redact_in_part"),
    dict(sensitive="set to withhold", disposition="withhold"),
    dict(native="chosen"),                                       # the set's native types
], ids=["privileged", "privileged-produce-override", "redacted", "withhold-override", "chosen-native"])
def test_inline_omissions_never_leaves_out_anything_but_plain_produce(logo_kw):
    p, a, members = _family()
    members[str(a)] = _member(a, LOGO, has_images=False, **logo_kw)
    assert pv.inline_omissions(members, omit=True) == []


def test_inline_omissions_needs_the_attachment_to_be_a_member():
    p, a, members = _family()
    del members[str(a)]
    assert pv.inline_omissions(members, omit=True) == []


def test_inline_omissions_never_leaves_out_a_document_whose_pages_draw_others():
    p, a = uuid4(), uuid4()
    members = {str(p): _member(p, EMAIL, imaged_from="email", drawn=[a]),
               str(a): _member(a, LOGO, imaged_from="email", drawn=[p])}
    assert pv.inline_omissions(members, omit=True) == []


def test_inline_omissions_names_the_first_email_that_draws_it():
    p1, p2, a = uuid4(), uuid4(), uuid4()
    members = {str(p2): _member(p2, "ACME 000009", imaged_from="email", drawn=[a]),
               str(p1): _member(p1, EMAIL, imaged_from="email", drawn=[a]),
               str(a): _member(a, LOGO, has_images=False)}
    [entry] = pv.inline_omissions(members, omit=True)
    assert entry["parent_control_number"] == EMAIL


def _inline_db(doc_rows, inline_rows, info=(), privileged=(), red_rows=(), outside=(),
               legends=(), substance=()):
    """inline_rows: (id, imaged_from, inline_drawn[, inline_replaced]),
    replaced defaulting to drawn; outside: (id, control, override) of drawn
    attachments that aren't members; legends: (id, tag id, designation);
    substance: (id, page_count, text length) of replaced attachments."""
    rows = [tuple(r) if len(r) == 4 else (*r, r[2]) for r in inline_rows]
    return FakeSession(responders=[
        ("tags.designation", FakeResult(rows=list(legends))),
        ("length(documents.text_content)", FakeResult(rows=list(substance))),
        ("documents.inline_drawn", FakeResult(rows=rows)),
        ("documents.image_paths", FakeResult(rows=list(doc_rows))),
        ("is_privilege", FakeResult(rows=[(d,) for d in privileged])),
        ("coalesce", FakeResult(rows=list(red_rows))),
        ("redaction_qc_decisions", FakeResult(items=[])),
        ("documents.imaging_status", FakeResult(rows=list(info))),
        # After documents.image_paths: the member query selects it too.
        ("documents.privilege_disposition", FakeResult(rows=list(outside))),
    ])


class OmitPS(FakePS):
    def __init__(self, omit=True, native_file_types=()):
        super().__init__()
        self.omit_inline_attachments = omit
        self.native_file_types = list(native_file_types)


def _logo_set(omit=True, privileged=(), red_rows=(), logo_override=None):
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png", "p2.png"], None, None),
                  (a, LOGO, logo_override, [], None, None)],
        inline_rows=[(p, "email", [str(a)])],
        info=[(p, "email", None, "done", EMAIL, None),
              (a, "png", LOGO_PATH, None, EMAIL, None)],
        privileged=privileged, red_rows=red_rows)
    return p, a, asyncio.run(pv.compute_conflicts(db, OmitPS(omit), [p, a]))


def test_validation_lists_the_left_out_logo_instead_of_asking_for_its_pages():
    p, a, out = _logo_set()
    assert out["needs_pages"] == []
    assert [(c["document_id"], c["control_number"], c["parent_control_number"])
            for c in out["inline_omitted"]] == [(str(a), LOGO, EMAIL)]
    assert EMAIL in out["inline_omitted"][0]["detail"]
    assert out["total"] == 0          # informational, not a conflict
    assert "inline_omitted" in pv.INFORMATIONAL


def test_validation_without_the_option_still_needs_the_logos_pages():
    _p, a, out = _logo_set(omit=False)
    assert out["inline_omitted"] == []
    assert [c["document_id"] for c in out["needs_pages"]] == [str(a)]


def test_left_out_logo_is_in_no_other_category():
    """A received logo whose names line is redacted still only shows as left out."""
    p, a = uuid4(), uuid4()
    regions = {"attachments": {"page": 1, "x": 10.0, "y": 17.0, "w": 80.0, "h": 2.0}}
    red = type("R", (), dict(document_id=p, page_num=1, x_pct=20.0, y_pct=17.5, w_pct=30.0, h_pct=1.0))
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None),
                  (a, LOGO, None, [], "received", "ACME Corp")],
        inline_rows=[(p, "email", [str(a)])],
        info=[(p, "email", None, "done", EMAIL, regions),
              (a, "emf", "productions/1/attachments/x/logo.emf", None, EMAIL, None)])
    db.responders.insert(0, ("documents.header_regions IS NOT NULL",
                             FakeResult(rows=[(p, EMAIL, regions)])))
    db.responders.insert(0, ("redactions.reason_code", FakeResult(items=[red])))
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p, a]))
    assert [c["document_id"] for c in out["inline_omitted"]] == [str(a)]
    for key, entries in out.items():
        if key not in ("inline_omitted", "total"):
            assert str(a) not in {c["document_id"] for c in entries}, key
    assert out["total"] == 0


def test_left_out_logo_matches_option_and_parent_state_end_to_end():
    """compute_conflicts feeds inline_omissions the same states it checks."""
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None), (a, LOGO, None, [], None, None)],
        inline_rows=[(p, "email", [str(a)])],
        info=[(p, "email", None, "done", EMAIL, None), (a, "png", LOGO_PATH, None, EMAIL, None)],
        privileged=[p])   # the email is withheld: its pages aren't produced
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p, a]))
    assert out["inline_omitted"] == [] and out["inline_withheld"] == []
    assert [c["document_id"] for c in out["needs_pages"]] == [str(a)]


def test_json_null_inline_drawn_is_never_recorded():
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None), (a, LOGO, None, [], None, None)],
        inline_rows=[(p, "email", None)],
        info=[(p, "email", None, "done", EMAIL, None), (a, "png", LOGO_PATH, None, EMAIL, None)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p, a]))
    assert out["inline_omitted"] == []


# inline_withheld: an image drawn in a produced email that must not be produced.

def _withheld(*, logo_member=True, privileged=(), redacted=(), logo_override=None,
              email_privileged=False, email_override=None, outside_override=None, omit=False):
    """inline_withheld for an email that draws one logo; the flags name which
    of the two carries a privilege tag / redactions ("email", "logo")."""
    p, a = uuid4(), uuid4()
    ids = {"email": p, "logo": a}
    doc_rows = [(p, EMAIL, email_override, ["p1.png"], None, None)]
    info = [(p, "email", None, "done", EMAIL, None)]
    if logo_member:
        doc_rows.append((a, LOGO, logo_override, ["l1.png"], None, None))
        info.append((a, "png", LOGO_PATH, "done", EMAIL, None))
    db = _inline_db(
        doc_rows=doc_rows, inline_rows=[(p, "email", [str(a)])], info=info,
        privileged=[ids[k] for k in privileged] + ([p] if email_privileged else []),
        red_rows=[(ids[k], 1, TS) for k in redacted],
        outside=[] if logo_member else [(a, LOGO, outside_override)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(omit), [p, a] if logo_member else [p]))
    return p, a, out


def test_privileged_logo_drawn_in_a_produced_email_conflicts():
    p, a, out = _withheld(privileged=["logo"])
    [c] = out["inline_withheld"]
    assert (c["document_id"], c["control_number"]) == (str(p), EMAIL)
    assert (c["attachment_document_id"], c["attachment_control_number"]) == (str(a), LOGO)
    assert LOGO in c["detail"] and "privilege-tagged" in c["detail"]
    assert out["total"] == 1
    assert "inline_withheld" not in pv.NON_OVERRIDABLE   # overridable


def test_redacted_logo_drawn_in_a_produced_email_conflicts():
    _p, _a, out = _withheld(redacted=["logo"])
    assert ["has redactions" in c["detail"] for c in out["inline_withheld"]] == [True]


def test_logo_set_to_withhold_drawn_in_a_produced_email_conflicts():
    _p, _a, out = _withheld(logo_override="withhold")
    assert ["set to withhold" in c["detail"] for c in out["inline_withheld"]] == [True]


def test_redacted_email_still_shows_a_privileged_logo():
    """Produced redacted in part, the email's pages still draw the image."""
    _p, _a, out = _withheld(privileged=["logo"], redacted=["email"])
    assert len(out["inline_withheld"]) == 1


def test_privileged_logo_outside_the_set_still_conflicts():
    _p, a, out = _withheld(logo_member=False, privileged=["logo"])
    [c] = out["inline_withheld"]
    assert (c["attachment_document_id"], c["attachment_control_number"]) == (str(a), LOGO)


def test_logo_outside_the_set_set_to_redact_conflicts():
    _p, _a, out = _withheld(logo_member=False, outside_override="redact_in_part")
    assert ["set to redact in part" in c["detail"] for c in out["inline_withheld"]] == [True]


def test_plain_logo_outside_the_set_is_fine():
    _p, _a, out = _withheld(logo_member=False)
    assert out["inline_withheld"] == [] and out["total"] == 0


def test_withheld_email_drawing_a_privileged_logo_is_fine():
    _p, _a, out = _withheld(privileged=["logo"], email_privileged=True)
    assert out["inline_withheld"] == []


def test_native_email_drawing_a_privileged_logo_is_not_an_inline_conflict():
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None), (a, LOGO, None, ["l1.png"], None, None)],
        inline_rows=[(p, "email", [str(a)])],
        info=[(p, "email", "productions/1/raw/m.msg", "done", EMAIL, None),
              (a, "png", LOGO_PATH, "done", EMAIL, None)],
        privileged=[a])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(native_file_types=["email"]), [p, a]))
    assert out["inline_withheld"] == []


def test_inline_withheld_does_not_need_the_option_and_is_never_left_out():
    _p, a, out = _withheld(privileged=["logo"], omit=True)
    assert len(out["inline_withheld"]) == 1 and out["inline_omitted"] == []


def test_inline_drawn_ids_are_matched_whatever_their_spelling():
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None)],
        inline_rows=[(p, "email", [str(a).upper()])],
        info=[(p, "email", None, "done", EMAIL, None)],
        privileged=[a], outside=[(a, LOGO, None)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p]))
    assert [c["attachment_document_id"] for c in out["inline_withheld"]] == [str(a)]


# Drawn but not replaced: inline_withheld still applies, omission doesn't.

def test_validation_omits_only_what_the_drawing_replaces():
    p, a, b = uuid4(), uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None),
                  (a, LOGO, None, [], None, None), (b, CHART, None, ["c1.png"], None, None)],
        inline_rows=[(p, "email", [str(a), str(b)], [str(a)])],
        info=[(p, "email", None, "done", EMAIL, None), (a, "png", LOGO_PATH, None, EMAIL, None),
              (b, "png", "productions/1/attachments/x/chart.png", "done", EMAIL, None)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p, a, b]))
    assert [c["document_id"] for c in out["inline_omitted"]] == [str(a)]


@pytest.mark.parametrize("substance", [(3, 0), (1, 120)], ids=["three-pages", "ocr-text"])
def test_validation_keeps_a_replaced_attachment_with_pages_or_text(substance):
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None), (a, LOGO, None, ["l1.png"], None, None)],
        inline_rows=[(p, "email", [str(a)])],
        info=[(p, "email", None, "done", EMAIL, None), (a, "png", LOGO_PATH, "done", EMAIL, None)],
        substance=[(a, *substance)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p, a]))
    assert out["inline_omitted"] == []
    # It asked only about the replaced attachment.
    [q] = [q for q in db.executed if "length(documents.text_content)" in q]


def test_a_withheld_screenshot_drawn_but_not_replaced_still_conflicts():
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None)],
        inline_rows=[(p, "email", [str(a)], [])],
        info=[(p, "email", None, "done", EMAIL, None)],
        privileged=[a], outside=[(a, CHART, None)])
    out = asyncio.run(pv.compute_conflicts(db, OmitPS(), [p]))
    assert [c["attachment_document_id"] for c in out["inline_withheld"]] == [str(a)]


def test_inline_withheld_on_a_redacted_email_says_to_check_its_redactions():
    _p, _a, out = _withheld(privileged=["logo"], redacted=["email"])
    [c] = out["inline_withheld"]
    assert "redacted in part" in c["detail"] and "unredacted" not in c["detail"]


# inline_designation: an attachment's legend the email's pages don't carry.

def _legend_set(email_tags=(), logo_tags=(), set_legend=None, logo_member=True, omit=True):
    p, a = uuid4(), uuid4()
    doc_rows = [(p, EMAIL, None, ["p1.png"], None, None)]
    info = [(p, "email", None, "done", EMAIL, None)]
    if logo_member:
        doc_rows.append((a, LOGO, None, ["l1.png"], None, None))
        info.append((a, "png", LOGO_PATH, "done", EMAIL, None))
    legends = [(p, n, t) for n, t in email_tags] + [(a, n, t) for n, t in logo_tags]
    db = _inline_db(doc_rows=doc_rows, inline_rows=[(p, "email", [str(a)])], info=info,
                    legends=legends, outside=[] if logo_member else [(a, LOGO, None)])
    ps = OmitPS(omit)
    ps.designation = set_legend
    return p, a, asyncio.run(pv.compute_conflicts(db, ps, [p, a] if logo_member else [p]))


AEO, CONF = "ATTORNEYS' EYES ONLY", "CONFIDENTIAL"


def test_a_stricter_legend_on_the_logo_keeps_it_and_conflicts():
    p, a, out = _legend_set(email_tags=[(1, CONF)], logo_tags=[(2, AEO)])
    assert out["inline_omitted"] == []
    [c] = out["inline_designation"]
    assert (c["document_id"], c["attachment_document_id"]) == (str(p), str(a))
    assert AEO in c["detail"] and CONF in c["detail"]
    assert out["total"] == 1 and "inline_designation" not in pv.NON_OVERRIDABLE


def test_a_logo_legend_on_an_email_with_none_conflicts_even_outside_the_set():
    _p, a, out = _legend_set(logo_tags=[(2, CONF)], logo_member=False, omit=False)
    [c] = out["inline_designation"]
    assert c["attachment_document_id"] == str(a) and "no legend" in c["detail"]


@pytest.mark.parametrize("kw", [
    dict(email_tags=[(1, CONF)], logo_tags=[(2, CONF)]),
    dict(email_tags=[(1, CONF), (3, AEO)], logo_tags=[(3, AEO)]),
    dict(set_legend=CONF),                    # both take the set's default
    dict(email_tags=[(1, AEO)]),              # the logo has none of its own
    dict(email_tags=[(1, AEO)], set_legend=CONF),  # the default is no tag of the logo's
], ids=["same", "email-carries-it", "set-default", "logo-none", "email-own-over-default"])
def test_legends_the_email_carries_are_fine_and_the_logo_is_left_out(kw):
    _p, a, out = _legend_set(**kw)
    assert out["inline_designation"] == []
    assert [c["document_id"] for c in out["inline_omitted"]] == [str(a)]


@pytest.mark.parametrize("logo_member", [True, False], ids=["member", "outside-the-set"])
@pytest.mark.parametrize("omit", [True, False], ids=["omit", "keep"])
def test_an_untagged_logo_under_the_sets_default_never_conflicts(logo_member, omit):
    _p, a, out = _legend_set(email_tags=[(1, AEO)], set_legend=CONF,
                             logo_member=logo_member, omit=omit)
    assert out["inline_designation"] == [] and out["total"] == 0
    assert [c["document_id"] for c in out["inline_omitted"]] == \
        ([str(a)] if logo_member and omit else [])


def test_a_logo_tagged_beyond_the_sets_default_still_conflicts():
    _p, a, out = _legend_set(logo_tags=[(2, AEO)], set_legend=CONF)
    [c] = out["inline_designation"]
    assert c["attachment_document_id"] == str(a) and out["inline_omitted"] == []


def test_legend_covers():
    assert pv.legend_covers(f"{CONF} – {AEO}", AEO)
    assert pv.legend_covers(CONF, None) and pv.legend_covers(None, None)
    assert not pv.legend_covers(CONF, AEO) and not pv.legend_covers(None, CONF)


# Emails laid out before inline images were recorded (inline_drawn NULL):
# that layout drew every data: image in the body.

SECRET_PNG = b"\x89PNG\r\n\x1a\n acme secret chart"
OTHER_PNG = b"\x89PNG\r\n\x1a\n acme other image"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _body(*images):
    return "<p>See below</p>" + "".join(
        f'<img src="data:image/png;base64,{base64.b64encode(d).decode()}">' for d in images)


def _legacy_set(body, privileged_logo=True, logo_tags=(), parent=None, email_tags=(),
                logo_member=False, laid_out=True, email_override=None, omit=False,
                family=EMAIL, siblings=(), more_privileged=(), logo_type="png",
                logo_name="logo.png", logo_substance=None, logo_override=None,
                email_redactions=0, email_native=False, native_types=(), notes=0,
                chosen=()):
    p, a = uuid4(), uuid4()
    doc_rows = [(p, EMAIL, email_override, ["p1.png"], None, None)]
    info = [(p, "email", "productions/1/natives/x.msg" if email_native else None, "done",
             EMAIL, None)]
    if logo_member:
        doc_rows.append((a, LOGO, logo_override, ["l1.png"], None, None))
        info.append((a, "png", LOGO_PATH, "done", EMAIL, None))
    legends = [(p, n, t) for n, t in email_tags] + [(a, n, t) for n, t in logo_tags]
    db = _inline_db(doc_rows=doc_rows, inline_rows=[], info=info,
                    privileged=([a] if privileged_logo else []) + list(more_privileged),
                    legends=legends,
                    red_rows=[(p, email_redactions, None)] if email_redactions else (),
                    substance=[(a, *logo_substance)] if logo_substance else (),
                    outside=([] if logo_member else [(a, LOGO, None)])
                    + [(sid, ctl, None) for sid, _f, _s, _p, _t, ctl, _n in siblings])
    db.responders[:0] = [
        ("documents.imaged_from = ", FakeResult(rows=[(p, family, EMAIL)] if laid_out else [])),
        ("documents.file_hash_sha256 IS NOT NULL", FakeResult(rows=[
            (p, family, _sha(b"email"), None, "email", EMAIL, "update.msg"),
            (a, family, _sha(SECRET_PNG), parent, logo_type, LOGO, logo_name), *siblings])),
        # The database's reading of the body (production_validation._CID_REFS).
        ("regexp_matches", FakeResult(rows=[(p, "data:" in body.lower(), [
            m.lower() for m in re.findall(r"""cid:([^"'\s>)]+)""", body, re.I)])])),
        ("FROM annotations", FakeResult(rows=[(p, notes)] if notes else [])),
        ("documents.email_body_html", FakeResult(rows=[(p, body)])),
    ]
    ids = [p, a] if logo_member else [p]
    ps = OmitPS(omit, native_file_types=native_types)
    ps.omit_inline_images = list(chosen)
    return p, a, db, asyncio.run(pv.compute_conflicts(db, ps, ids))


def test_a_legacy_layout_drawing_a_privileged_image_conflicts():
    p, a, _db, out = _legacy_set(_body(OTHER_PNG, SECRET_PNG))
    [c] = out["inline_withheld"]
    assert (c["document_id"], c["attachment_document_id"]) == (str(p), str(a))
    assert "privilege-tagged" in c["detail"] and out["total"] == 1


def test_a_legacy_layout_checks_every_own_attachment_whatever_its_name_and_spelling():
    """That layout drew a data: image by its bytes, unquoted or not: an
    attachment named "attachment" (no extension) is still caught."""
    b64 = base64.b64encode(SECRET_PNG).decode()
    p, a, _db, out = _legacy_set(f"<p>x</p><img src=data:image/png;base64,{b64} width=40 height=20>")
    assert [c["attachment_document_id"] for c in out["inline_withheld"]] == [str(a)]


def test_a_legacy_layout_drawing_an_image_with_a_stricter_legend_conflicts():
    p, a, _db, out = _legacy_set(_body(SECRET_PNG), privileged_logo=False,
                                 logo_tags=[(2, AEO)], email_tags=[(1, CONF)])
    [c] = out["inline_designation"]
    assert c["attachment_document_id"] == str(a) and out["inline_withheld"] == []


@pytest.mark.parametrize("case", ["not-in-body", "plain-image", "not-own", "not-laid-out",
                                  "email-withheld"])
def test_a_legacy_layout_is_fine_when_nothing_that_matters_shows(case):
    p, a, db, out = _legacy_set(
        _body(OTHER_PNG) if case == "not-in-body" else _body(SECRET_PNG),
        privileged_logo=case != "plain-image",
        parent="ACME 000099" if case == "not-own" else None,
        laid_out=case != "not-laid-out",
        email_override="withhold" if case == "email-withheld" else None)
    assert out["inline_withheld"] == [] and out["inline_designation"] == []
    # The body is read only where an image that matters could show.
    read = any("documents.email_body_html" in q for q in db.executed)
    assert read is (case == "not-in-body")


def test_a_legacy_layout_checks_an_own_image_that_ingest_called_an_email():
    """A part named *.eml is filed as an email whatever its bytes: one
    naming its email as Parent is still its own."""
    p, a, _db, out = _legacy_set(_body(SECRET_PNG), parent=EMAIL, logo_type="email")
    assert [c["attachment_document_id"] for c in out["inline_withheld"]] == [str(a)]


def test_a_legacy_layout_in_a_zip_never_counts_the_zips_other_emails():
    """The emails a zip holds share its family with no Parent: none is an
    attachment of another, so a privileged one never has a body read."""
    box, sib = uuid4(), uuid4()
    zip_family = "ACME 000100"
    p, a, db, out = _legacy_set(
        _body(OTHER_PNG), privileged_logo=False, parent=EMAIL, family=zip_family,
        more_privileged=[sib], siblings=[
            (box, zip_family, _sha(b"zip"), None, "zip", zip_family, "box.zip"),
            (sib, zip_family, _sha(OTHER_PNG), None, "email", "ACME 000101", "sib.eml")])
    assert out["inline_withheld"] == [] and out["total"] == 0
    assert not any("documents.email_body_html" in q for q in db.executed)


def test_a_legacy_layout_never_leaves_anything_out():
    """It recorded no replacement: what it draws is still produced."""
    p, a, _db, out = _legacy_set(_body(SECRET_PNG), privileged_logo=False, logo_member=True,
                                 logo_tags=[(2, AEO)], email_tags=[(1, CONF)], omit=True)
    assert out["inline_omitted"] == []
    assert [c["attachment_document_id"] for c in out["inline_designation"]] == [str(a)]


CID_LOGO = '<p>Regards</p><img src="cid:logo.png@01DA2B3C.4D5E6F70" width="40" height="20">'


@pytest.mark.parametrize("case", ["cid", "cid-spelled-otherwise", "data-image", "data-unnamed-type"])
def test_a_legacy_email_whose_body_may_draw_a_small_image_of_its_own_blocks_lock(case):
    """Its pages record no replacement, so lock would leave none of its
    images out: validation asks for it to be re-prepared (overridable)."""
    body = {"cid": CID_LOGO,
            "cid-spelled-otherwise": '<IMG SRC="CID:<Logo.PNG>">'}.get(case, _body(OTHER_PNG))
    p, a, _db, out = _legacy_set(
        body, privileged_logo=False, logo_member=True, omit=True, notes=2,
        logo_name="attachment" if case == "data-unnamed-type" else "logo.png",
        logo_type="unknown" if case == "data-unnamed-type" else "png")
    [c] = out["inline_outdated"]
    assert (c["document_id"], c["control_number"], c["annotations"]) == (str(p), EMAIL, 2)
    assert "1 attachment " in c["detail"] and "re-prepare" in c["detail"]
    assert out["inline_omitted"] == [] and out["total"] == 1
    assert "inline_outdated" not in pv.INFORMATIONAL | pv.NON_OVERRIDABLE


@pytest.mark.parametrize("case", [
    "option-off", "not-a-member", "not-own", "unnamed", "not-laid-out",
    "cid-names-another-file", "no-image-in-body", "data-but-a-named-document",
    "cid-but-not-an-image-file",
    "email-withheld", "email-redacted-in-part", "email-redacted-set-to-produce", "email-native",
    "image-privileged-set-to-produce", "image-withheld", "image-has-text", "image-pages",
    "stricter-legend", "image-native"])
def test_a_legacy_email_is_not_asked_for_when_re_preparing_leaves_nothing_out(case):
    body = {"cid-names-another-file": CID_LOGO.replace("logo.png", "banner.png"),
            "cid-but-not-an-image-file": CID_LOGO.replace("logo.png", "logo"),
            "no-image-in-body": "<p>Regards</p>",
            "data-but-a-named-document": _body(OTHER_PNG)}.get(case, CID_LOGO)
    p, a, db, out = _legacy_set(
        body, privileged_logo=case == "image-privileged-set-to-produce",
        logo_member=case != "not-a-member", omit=case != "option-off",
        parent="ACME 000099" if case == "not-own" else None,
        # file_type "image" alone would make it an image file: without a
        # name the layout never reads it.
        logo_type={"data-but-a-named-document": "pdf", "cid-but-not-an-image-file": "unknown",
                   "unnamed": "image"}.get(case, "png"),
        logo_name={"data-but-a-named-document": "brief.pdf", "unnamed": None,
                   "cid-but-not-an-image-file": "logo"}.get(case, "logo.png"),
        email_override={"email-withheld": "withhold", "email-redacted-in-part": "redact_in_part",
                        "email-redacted-set-to-produce": "produce"}.get(case),
        email_redactions=2 if case == "email-redacted-set-to-produce" else 0,
        email_native=case == "email-native",
        native_types={"email-native": ["email"], "image-native": ["png"]}.get(case, ()),
        logo_override={"image-withheld": "withhold",
                       "image-privileged-set-to-produce": "produce"}.get(case),
        logo_substance={"image-has-text": (1, 12), "image-pages": (2, 0)}.get(case),
        logo_tags=[(2, AEO)] if case == "stricter-legend" else (),
        email_tags=[(1, CONF)] if case == "stricter-legend" else (),
        laid_out=case != "not-laid-out")
    assert out["inline_outdated"] == []


def test_a_legacy_email_flagged_reads_no_body_and_one_query_per_batch():
    """The cid: references are read in the database (a body can carry
    megabytes of data: images), and only for the emails that may matter."""
    p, a, db, out = _legacy_set(CID_LOGO, privileged_logo=False, logo_member=True, omit=True)
    assert [c["document_id"] for c in out["inline_outdated"]] == [str(p)]
    assert sum("regexp_matches" in q for q in db.executed) == 1
    assert not any("documents.email_body_html" in q and "regexp_matches" not in q
                   for q in db.executed)


def test_data_image_hashes_reads_wrapped_base64_and_skips_junk():
    b64 = base64.b64encode(SECRET_PNG).decode()
    html = (f'<img src="DATA:image/PNG;base64,{b64[:10]}\n{b64[10:]}">'
            '<img src="data:image/png;base64,@@@">')
    assert pv.data_image_hashes(html) == {_sha(SECRET_PNG)}
    assert pv.data_image_hashes(None) == set()
