"""Fake-session tests for privilege overrides + privilege log (P1-5)."""

import asyncio
import csv
import io
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException

import app.routers.privilege as rp
from app.schemas import PrivilegeOverrideUpdate
from app.services.privilege_log import build_privilege_log_rows, privilege_log_csv
from tests.fakes import TS, FakeResult, FakeSession, FakeUser


class FakeDoc:
    def __init__(self, doc_id, production_id=1, **kw):
        self.id = doc_id
        self.production_id = production_id
        self.bates_begin = kw.get("bates_begin", "DOC-001")
        self.bates_end = kw.get("bates_end", "DOC-002")
        self.custodian = kw.get("custodian", "T. Owner")
        self.date_sent = kw.get("date_sent", TS)
        self.date_received = kw.get("date_received", None)
        self.date_created = kw.get("date_created", None)
        self.family_id = kw.get("family_id", None)
        self.email_from = kw.get("email_from", "alice@firm.com")
        self.email_to = kw.get("email_to", "bob@client.com")
        self.file_type = kw.get("file_type", "eml")
        self.privilege_disposition = kw.get("privilege_disposition", None)
        self.privilege_description = kw.get("privilege_description", None)


class FakeRedactionRow:
    def __init__(self, document_id, reason_code="pii", created_at=None, updated_at=None):
        self.document_id = document_id
        self.reason_code = reason_code
        self.created_at = created_at or TS
        self.updated_at = updated_at


class FakeDecision:
    def __init__(self, document_id, decision="approved", decided_at=None, redaction_count=1):
        self.document_id = document_id
        self.decision = decision
        self.decided_at = decided_at or (TS + timedelta(hours=1))
        self.redaction_count = redaction_count


def _log_db(tagged_rows, redactions, docs, decisions=(), override_docs=()):
    """tagged_rows: (doc_id, tag_name) tuples; docs: list[FakeDoc]."""
    return FakeSession(responders=[
        ("JOIN tags", FakeResult(rows=list(tagged_rows))),
        ("FROM redactions", FakeResult(items=list(redactions))),
        ("FROM redaction_qc_decisions", FakeResult(items=list(decisions))),
        ("privilege_disposition IS NOT NULL", FakeResult(items=list(override_docs))),
        ("FROM documents", FakeResult(items=list(docs))),
    ])


def test_log_withhold_row_for_privilege_tagged_doc():
    doc_id = uuid4()
    doc = FakeDoc(doc_id)
    db = _log_db([(doc_id, "Attorney-Client")], [], [doc])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert len(rows) == 1
    r = rows[0]
    assert r["disposition"] == "withhold"
    assert r["basis"] == ["Attorney-Client"]
    assert r["qc_status"] == "not_applicable"
    assert r["description"] == ("Email from alice@firm.com to bob@client.com "
                                "dated 2026-07-22 withheld on the basis of Attorney-Client.")


def test_log_redact_in_part_merges_tag_and_reason_basis():
    doc_id = uuid4()
    doc = FakeDoc(doc_id)
    db = _log_db(
        [(doc_id, "Attorney-Client")],
        [FakeRedactionRow(doc_id, "pii"), FakeRedactionRow(doc_id, "attorney_client")],
        [doc],
    )
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    r = rows[0]
    assert r["disposition"] == "redact_in_part"
    assert r["basis"] == ["ATTORNEY-CLIENT", "Attorney-Client", "PII"]  # deduped, sorted
    assert r["qc_status"] == "pending"


def test_log_redactions_only_doc_included_with_reason_basis():
    doc_id = uuid4()
    doc = FakeDoc(doc_id)
    db = _log_db([], [FakeRedactionRow(doc_id, "trade_secret")], [doc])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    r = rows[0]
    assert r["disposition"] == "redact_in_part"
    assert r["basis"] == ["TRADE SECRET"]


def test_log_produce_override_excluded():
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_disposition="produce")
    db = _log_db([(doc_id, "Attorney-Client")], [], [doc], override_docs=[doc])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert rows == []


def test_log_override_doc_without_tag_or_redactions_included():
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_disposition="withhold")
    db = _log_db([], [], [doc], override_docs=[doc])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert len(rows) == 1
    assert rows[0]["disposition"] == "withhold"


def test_log_manual_description_wins():
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_description="Letter re legal advice.")
    db = _log_db([(doc_id, "Attorney-Client")], [], [doc])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert rows[0]["description"] == "Letter re legal advice."


def test_log_qc_approved_reflected():
    doc_id = uuid4()
    doc = FakeDoc(doc_id)
    db = _log_db(
        [(doc_id, "Attorney-Client")],
        [FakeRedactionRow(doc_id, "pii")],
        [doc],
        decisions=[FakeDecision(doc_id, "approved", TS + timedelta(hours=1), 1)],
    )
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert rows[0]["qc_status"] == "approved"


# --- Row date: own date, else the family's root email, else date_created ---

PARENT_SENT = datetime(2025, 3, 3, 10, 15, tzinfo=timezone.utc)
CREATED = datetime(2024, 1, 2, 8, 0, tzinfo=timezone.utc)


class _TableSession(FakeSession):
    """Answers the parent-email lookup from ``table`` the way Postgres would
    (file_type = :x AND <column> = ANY(:values)), so the test checks which
    family member the query can reach, not just what a canned row says."""

    def __init__(self, table, **kw):
        super().__init__(**kw)
        self.table = list(table)

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        if "documents.file_type = " not in sql:
            return await super().execute(stmt, params)
        self.executed.append(sql)
        bound = stmt.compile().params
        col = re.search(r"documents\.(\w+) = ANY", sql).group(1)
        values = next(v for v in bound.values() if isinstance(v, list))
        hits = [d for d in self.table
                if d.file_type == bound["file_type_1"] and getattr(d, col) in values]
        return FakeResult(rows=[tuple(getattr(d, c.name) for c in stmt.selected_columns)
                                for d in hits])


def _dated_db(docs, others=()):
    """``docs`` are logged; the lookup sees them plus the production's ``others``."""
    log = _log_db([(d.id, "Attorney-Client") for d in docs], [], docs)
    return _TableSession([*docs, *others], responders=log.responders)


def _email(bates, family_id, sent=None, received=None):
    return FakeDoc(uuid4(), bates_begin=bates, family_id=family_id, file_type="email",
                   date_sent=sent, date_received=received)


def _undated(bates, family_id=None, **kw):
    return FakeDoc(uuid4(), bates_begin=bates, family_id=family_id, date_sent=None,
                   email_from=None, email_to=None, file_type="pdf", **kw)


def _parent_lookups(db):
    return [s for s in db.executed if "documents.file_type = " in s]


def test_log_attachment_takes_the_parent_email_date():
    att = _undated("ACME 000001 .0001", "ACME 000001", date_created=CREATED)
    db = _dated_db([att], [_email("ACME 000001", "ACME 000001", sent=PARENT_SENT)])
    r = asyncio.run(build_privilege_log_rows(db, 1))[0]
    assert r["doc_date"] == "2025-03-03"
    assert "dated 2025-03-03" in r["description"]
    assert r["generated_description"] == r["description"]
    lookup = _parent_lookups(db)
    assert len(lookup) == 1 and "documents.bates_begin = ANY (" in lookup[0]


def test_log_family_date_comes_only_from_the_root_email():
    later = datetime(2025, 4, 1, tzinfo=timezone.utc)
    att = _undated("ACME 000002 .0001", "ACME 000002")
    others = [
        _email("ACME 000002", "ACME 000002", received=PARENT_SENT),  # root: received only
        _email("ACME 000002 .0002", "ACME 000002", sent=later),       # embedded email
    ]
    rows = asyncio.run(build_privilege_log_rows(_dated_db([att], others), 1))
    assert rows[0]["doc_date"] == "2025-03-03"


def test_log_zip_family_member_never_takes_a_sibling_emails_date():
    # A zip container is the family root of every entry, emails included, so
    # no member email is the parent of the zip's other entries.
    att = _undated("ACME 000010 .0002 .0001", "ACME 000010")  # b.eml's attachment
    notes = _undated("ACME 000010 .0003", "ACME 000010", date_created=CREATED)
    others = [
        FakeDoc(uuid4(), bates_begin="ACME 000010", family_id="ACME 000010",
                file_type="zip", date_sent=None),
        _email("ACME 000010 .0001", "ACME 000010", sent=datetime(2023, 1, 2, tzinfo=timezone.utc)),
        _email("ACME 000010 .0002", "ACME 000010", sent=datetime(2025, 6, 30, tzinfo=timezone.utc)),
    ]
    db = _dated_db([att, notes], others)
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert [r["doc_date"] for r in rows] == [None, "2024-01-02"]
    assert "2023-01-02" not in rows[0]["description"]
    assert len(_parent_lookups(db)) == 1                     # one query for all families


def test_log_own_date_wins_over_the_family_date():
    own = datetime(2025, 5, 6, tzinfo=timezone.utc)
    sent = FakeDoc(uuid4(), bates_begin="ACME 000004 .0001", family_id="ACME 000004", date_sent=own)
    received = FakeDoc(uuid4(), bates_begin="ACME 000004 .0002", family_id="ACME 000004",
                       date_sent=None, date_received=own)
    db = _dated_db([sent, received], [_email("ACME 000004", "ACME 000004", sent=PARENT_SENT)])
    rows = asyncio.run(build_privilege_log_rows(db, 1))
    assert [r["doc_date"] for r in rows] == ["2025-05-06", "2025-05-06"]
    assert _parent_lookups(db) == []                         # nothing needed the family


def test_log_no_family_and_no_dates_falls_back_to_date_created():
    doc = FakeDoc(uuid4(), date_sent=None, date_created=CREATED)
    db = _dated_db([doc])
    r = asyncio.run(build_privilege_log_rows(db, 1))[0]
    assert r["doc_date"] == "2024-01-02"
    assert "dated 2024-01-02" in r["description"]
    assert _parent_lookups(db) == []


def test_log_family_without_a_dated_parent_falls_back_to_date_created():
    att = _undated("ACME 000005 .0001", "ACME 000005", date_created=CREATED)
    db = _dated_db([att], [_email("ACME 000005", "ACME 000005")])
    assert asyncio.run(build_privilege_log_rows(db, 1))[0]["doc_date"] == "2024-01-02"


def test_log_undated_document_has_no_date():
    att = _undated("ACME 000006 .0001", "ACME 000006")
    r = asyncio.run(build_privilege_log_rows(_dated_db([att]), 1))[0]
    assert r["doc_date"] is None
    assert "dated" not in r["description"]
    assert list(csv.reader(io.StringIO(privilege_log_csv([r]))))[1][2] == ""


# --- PUT /documents/{id}/privilege ----------------------------------------

def _patch(monkeypatch, role="manager", accessible=(1,)):
    audit_calls = []

    async def fake_accessible(db, user):
        return list(accessible)

    async def fake_role(db, user, production_id):
        return role

    async def fake_log(db, user, action, resource_type, resource_id, **kwargs):
        audit_calls.append((action, resource_type, resource_id, kwargs))

    monkeypatch.setattr(rp, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rp, "get_user_role_for_production", fake_role)
    monkeypatch.setattr(rp, "log_action", fake_log)
    return audit_calls


def test_override_set_and_clear(monkeypatch):
    audit_calls = _patch(monkeypatch)
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_disposition="withhold")
    db = FakeSession(get_objects={("Document", doc_id): doc})
    out = asyncio.run(rp.update_privilege(
        doc_id=doc_id,
        body=PrivilegeOverrideUpdate(disposition=None, description="X."),
        db=db, user=FakeUser()))
    assert doc.privilege_disposition is None      # explicit null cleared it
    assert doc.privilege_description == "X."
    assert out["disposition"] is None
    assert out["description"] == "X."
    assert audit_calls == [("privilege_override_set", "document", str(doc_id),
                            {"production_id": 1,
                             "details": {"disposition": None, "has_description": True}})]


def test_override_omitted_field_untouched(monkeypatch):
    _patch(monkeypatch)
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_disposition="withhold")
    db = FakeSession(get_objects={("Document", doc_id): doc})
    asyncio.run(rp.update_privilege(
        doc_id=doc_id, body=PrivilegeOverrideUpdate(description="Y."),
        db=db, user=FakeUser()))
    assert doc.privilege_disposition == "withhold"  # not in fields_set -> untouched


def test_override_invalid_disposition_422(monkeypatch):
    _patch(monkeypatch)
    doc_id = uuid4()
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rp.update_privilege(
            doc_id=doc_id, body=PrivilegeOverrideUpdate(disposition="bogus"),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 422


def test_override_blocked_for_reviewer(monkeypatch):
    audit_calls = _patch(monkeypatch, role="reviewer")
    doc_id = uuid4()
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rp.update_privilege(
            doc_id=doc_id, body=PrivilegeOverrideUpdate(disposition="withhold"),
            db=db, user=FakeUser()))
    assert exc.value.status_code == 403
    assert audit_calls == []


# --- CSV export ------------------------------------------------------------

def test_privilege_log_csv_shape(monkeypatch):
    import app.routers.export as re_

    async def fake_accessible(db, user):
        return [1]

    monkeypatch.setattr(re_, "get_accessible_production_ids", fake_accessible)

    async def fake_rows(db, production_id):
        return [{
            "document_id": "x", "bates_begin": "DOC-001", "bates_end": "DOC-002",
            "doc_date": "2026-07-22", "custodian": "T. Owner",
            "author": "alice@firm.com", "recipients": "bob@client.com",
            "file_type": "eml", "disposition": "withhold",
            "basis": ["Attorney-Client", "PII"],
            "description": "Email from alice@firm.com dated 2026-07-22 withheld.",
            "qc_status": "not_applicable",
        }]

    monkeypatch.setattr(re_, "build_privilege_log_rows", fake_rows)
    out = asyncio.run(re_.export_privilege_log_csv(production_id=1, db=FakeSession(), user=FakeUser()))
    text = out.body.decode()
    lines = text.strip().splitlines()
    assert lines[0] == ("Bates Begin,Bates End,Date,Custodian,Author,Recipients,"
                       "Doc Type,Disposition,Privilege Basis,Description,Redaction QC")
    assert "DOC-001" in lines[1]
    assert "Attorney-Client; PII" in lines[1]
    assert "privilege_log.csv" in out.headers["content-disposition"]


def test_log_candidate_queries_use_single_array_bind():
    # A bulk-tagged production can have >32,767 privilege candidates; an
    # expanding IN() binds one parameter per id and asyncpg rejects the query.
    doc_id = uuid4()
    db = _log_db([(doc_id, "Attorney-Client")], [], [FakeDoc(doc_id)])
    asyncio.run(build_privilege_log_rows(db, 1))
    candidate_sql = [s for s in db.executed
                     if "documents.id" in s and "WHERE documents.production_id" in s
                     and "privilege_disposition IS NOT NULL" not in s and "JOIN" not in s]
    decision_sql = [s for s in db.executed if "FROM redaction_qc_decisions" in s]
    for sql in candidate_sql + decision_sql:
        assert "= ANY (" in sql, sql
        assert "POSTCOMPILE" not in sql, sql
    assert candidate_sql and decision_sql


def test_log_rows_expose_raw_overrides_for_the_editor():
    doc_id = uuid4()
    doc = FakeDoc(doc_id, privilege_disposition="withhold", privilege_description="Letter re legal advice.")
    db = _log_db([(doc_id, "Attorney-Client")], [], [doc], override_docs=[doc])
    r = asyncio.run(build_privilege_log_rows(db, 1))[0]
    assert r["disposition_override"] == "withhold"
    assert r["description_override"] == "Letter re legal advice."
    # What the log would say without the hand-written text (editor placeholder).
    assert r["generated_description"].startswith("Email from alice@firm.com")


def test_log_rows_without_overrides_have_none():
    doc_id = uuid4()
    db = _log_db([(doc_id, "Attorney-Client")], [], [FakeDoc(doc_id)])
    r = asyncio.run(build_privilege_log_rows(db, 1))[0]
    assert r["disposition_override"] is None and r["description_override"] is None
    assert r["generated_description"] == r["description"]


# ── Production-set privilege log ─────────────────────────────────────────────
# The log served with one production: its withheld/redacted members only,
# keyed by the produced Bates numbers, true to what the lock actually produced.

import csv
import io

from app.services.privilege_log import build_set_privilege_log_rows, privilege_log_csv


class FakeSet:
    id = 6
    production_id = 1
    prefix = "PROD"


class FakeItem:
    def __init__(self, document_id, disposition=None, bates=None, sort_order=None):
        self.document_id = document_id
        self.disposition = disposition
        self.bates_begin = bates
        self.bates_end = bates
        self.sort_order = sort_order


def _set_db(items, tagged_rows, docs):
    db = _log_db(tagged_rows, [], docs)
    db.responders.insert(0, ("FROM production_set_items", FakeResult(items=list(items))))
    return db


def test_set_log_keeps_what_the_lock_withheld_even_if_the_tag_was_removed():
    a, b = uuid4(), uuid4()
    docs = [FakeDoc(a, bates_begin="ACME 000001 -0002"), FakeDoc(b, bates_begin="ACME 000001 -0001")]
    items = [FakeItem(a, "withhold", "PROD000642", 2), FakeItem(b, "withhold", "PROD000641", 1)]
    rows = asyncio.run(build_set_privilege_log_rows(_set_db(items, [], docs), FakeSet()))
    assert [r["produced_bates_begin"] for r in rows] == ["PROD000641", "PROD000642"]  # produced order
    assert all(r["disposition"] == "withhold" for r in rows)
    assert rows[0]["bates_begin"] == "ACME 000001 -0001"  # control number kept alongside


def test_set_log_leaves_off_a_document_produced_in_full_even_if_tagged_later():
    a = uuid4()
    items = [FakeItem(a, "produce", "PROD000641", 1)]
    rows = asyncio.run(build_set_privilege_log_rows(
        _set_db(items, [(a, "Attorney-Client")], [FakeDoc(a)]), FakeSet()))
    assert rows == []


def test_draft_set_derives_from_tags_and_has_no_produced_numbers_yet():
    a = uuid4()
    rows = asyncio.run(build_set_privilege_log_rows(
        _set_db([FakeItem(a)], [(a, "Attorney-Client")], [FakeDoc(a)]), FakeSet()))
    assert len(rows) == 1
    assert rows[0]["disposition"] == "withhold"
    assert rows[0]["produced_bates_begin"] is None


def test_empty_set_has_an_empty_log():
    assert asyncio.run(build_set_privilege_log_rows(_set_db([], [], []), FakeSet())) == []


def test_set_csv_uses_produced_numbers_with_the_control_number_alongside():
    row = {"bates_begin": "ACME 000001 -0001", "bates_end": "ACME 000001 -0001",
           "produced_bates_begin": "PROD000641", "produced_bates_end": "PROD000641",
           "doc_date": "2023-01-04", "custodian": "J. Doe", "author": "a@x.com",
           "recipients": "b@x.com", "file_type": "email", "disposition": "withhold",
           "basis": ["Attorney-Client"], "description": "Email withheld.", "qc_status": "not_applicable"}
    produced = list(csv.reader(io.StringIO(privilege_log_csv([row], produced=True))))
    assert produced[0][0] == "Bates Begin" and produced[0][-1] == "Control Number"
    assert produced[1][0] == "PROD000641" and produced[1][-1] == "ACME 000001 -0001"
    matter = list(csv.reader(io.StringIO(privilege_log_csv([row]))))
    assert matter[0][-1] == "Redaction QC" and matter[1][0] == "ACME 000001 -0001"
