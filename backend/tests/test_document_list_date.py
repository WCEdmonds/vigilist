"""The document list returns each document's date (sent date, else created date)."""

import asyncio
import uuid
from datetime import datetime, timezone

import app.routers.documents as rd
from app.models import Document
from app.schemas import DocumentSummary
from app.services.search import document_date_of
from tests.fakes import FakeResult, FakeSession, FakeUser

SENT = datetime(2024, 3, 5, 14, 30, tzinfo=timezone.utc)
CREATED = datetime(2023, 11, 2, 9, 0, tzinfo=timezone.utc)


def _doc(**kw):
    d = Document(id=uuid.uuid4(), production_id=1, bates_begin="ACME 000001",
                 bates_end="ACME 000001", page_count=1, metadata_={}, native_path=None,
                 processing_status="complete")
    d.tags = []
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def test_document_date_prefers_sent_over_created():
    assert document_date_of(_doc(date_sent=SENT, date_created=CREATED)) == SENT


def test_document_date_falls_back_to_created():
    assert document_date_of(_doc(date_sent=None, date_created=CREATED)) == CREATED


def test_document_date_is_none_when_undated():
    assert document_date_of(_doc(date_sent=None, date_created=None)) is None


def test_summary_serializes_doc_date_and_defaults_to_null():
    base = dict(id=uuid.uuid4(), production_id=1, bates_begin="A 1", bates_end="A 1",
                page_count=1, has_native=False)
    assert DocumentSummary(**base, doc_date=SENT).model_dump(mode="json")["doc_date"].startswith("2024-03-05")
    assert DocumentSummary(**base).doc_date is None


def test_list_route_returns_doc_date_per_row(monkeypatch):
    async def fake_accessible(db, user):
        return [1]

    async def no_parents(db, ids):
        return {}

    monkeypatch.setattr(rd, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rd, "parent_refs_for_ids", no_parents)

    sent, undated = _doc(date_sent=SENT, date_created=CREATED), _doc(bates_begin="ACME 000002")
    sent.date_sent, undated.date_sent = SENT, None
    undated.date_created = None
    db = FakeSession(responders=[
        ("count(documents.id)", FakeResult(scalar=2)),
        ("FROM documents", FakeResult(items=[sent, undated])),
    ])
    out = asyncio.run(rd.list_documents(
        production_id=1, tag_id=None, has_annotations=None, file_type=None,
        source_party=None, source_type=None, sort="date_desc", cluster_id=None,
        ai_decision=None, folder_id=None, entity_id=None, page=1, per_page=50,
        db=db, user=FakeUser()))
    assert [d.doc_date for d in out.documents] == [SENT, None]
