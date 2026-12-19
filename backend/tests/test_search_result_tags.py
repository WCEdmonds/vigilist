"""Search result rows carry each document's tags, and search can be narrowed
to one tag — in the on-screen results, the CSV export and find-similar."""

import asyncio
import uuid
from datetime import date

import app.routers.ai as rai
import app.routers.export as rx
import app.routers.search as rs
import app.routers.tags as rt
import app.services.search as svc
from app.models import Tag
from app.schemas import DocumentTagsLookup
from tests.fakes import FakeResult, FakeSession, FakeUser


def _row(i):
    return {"id": i, "production_id": 1, "bates_begin": f"ACME{i}", "bates_end": f"ACME{i}",
            "page_count": 1, "title": None, "snippet": "s", "rank": 0.0}


def _tag(tag_id, name, category="responsiveness"):
    return Tag(id=tag_id, name=name, category=category, color="green", keyboard_shortcut=None,
               production_id=None, is_privilege=False, designation=None)


def _tag_out(tag_id, name):
    return {"id": tag_id, "name": name, "category": "responsiveness", "color": "green",
            "keyboard_shortcut": None, "is_privilege": False, "designation": None,
            "production_id": None}


def _search(**over):
    params = dict(
        q="gasket", production_id=1, page=1, per_page=50, sort="relevance", mode="fulltext",
        metadata=None, file_type=None, source_party=None, source_type=None,
        email_address=None, email_scope="from", date_from=None, date_to=None, tz=None,
        folder_id=None, entity_id=None,
    )
    params.update(over)
    return asyncio.run(rs.search(**params, db=FakeSession(), user=FakeUser()))


def _patch_search(monkeypatch, rows, tags):
    seen = {}

    async def fake_accessible(db, user):
        return [1]

    async def fake_search(db, q, **kw):
        seen["keyword"] = kw
        return rows, len(rows)

    async def fake_semantic(db, q, **kw):
        seen["semantic"] = True
        return [], 0

    async def fake_log(*a, **k):
        pass

    async def no_parents(db, ids):
        return {}

    async def fake_tags(db, ids):
        seen["tag_ids_for"] = list(ids)
        return tags

    monkeypatch.setattr(rs, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rs, "search_documents", fake_search)
    monkeypatch.setattr(rs, "semantic_search", fake_semantic)
    monkeypatch.setattr(rs, "log_action", fake_log)
    monkeypatch.setattr(rs, "parent_refs_for_ids", no_parents)
    monkeypatch.setattr(rs, "tags_by_document", fake_tags)
    return seen


def test_results_carry_their_tags(monkeypatch):
    a, b = uuid.uuid4(), uuid.uuid4()
    seen = _patch_search(monkeypatch, [_row(a), _row(b)], {a: [_tag_out(7, "Produce")]})
    out = _search()
    assert seen["tag_ids_for"] == [a, b]
    by_id = {r.id: r for r in out.results}
    assert [t.name for t in by_id[a].tags] == ["Produce"]
    assert by_id[b].tags == []


def test_tag_filter_narrows_the_search_and_skips_the_semantic_arm(monkeypatch):
    a = uuid.uuid4()
    seen = _patch_search(monkeypatch, [_row(a)], {})
    resp = _search(mode="semantic", q="what did pat say", tag_id=7,
                   date_from=None, date_to=None)
    assert "semantic" not in seen
    assert seen["keyword"]["tag_id"] == 7
    # Echoed, so the UI only acts on (selects all, exports) a set the server
    # really narrowed.
    assert resp.tag_id == 7


def test_no_tag_filter_by_default(monkeypatch):
    seen = _patch_search(monkeypatch, [], {})
    resp = _search()
    assert seen["keyword"]["tag_id"] is None
    assert resp.tag_id is None


def test_tags_by_document_groups_rows_per_document():
    a, b = uuid.uuid4(), uuid.uuid4()
    rows = [(a, _tag(1, "Not Responsive")), (a, _tag(2, "Privileged", "privilege")),
            (b, _tag(3, "Produce"))]
    db = FakeSession(responders=[("FROM document_tags", FakeResult(rows=rows))])
    out = asyncio.run(svc.tags_by_document(db, [a, b]))
    assert [t["name"] for t in out[a]] == ["Not Responsive", "Privileged"]
    assert [t["id"] for t in out[b]] == [3]
    assert set(out[a][0]) >= {"id", "name", "category", "color"}


def test_tags_by_document_skips_the_query_for_no_ids():
    db = FakeSession()
    assert asyncio.run(svc.tags_by_document(db, [])) == {}
    assert db.executed == []


def test_search_csv_passes_the_tag_filter(monkeypatch):
    seen = {}

    async def fake_accessible(db, user):
        return [1]

    async def fake_search(db, q, **kwargs):
        seen.update(kwargs)
        return [], 0

    monkeypatch.setattr(rx, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(svc, "search_documents", fake_search)
    asyncio.run(rx.export_search_csv(
        q="", production_id=1, sort="date_asc", metadata=None, file_type=None,
        source_party=None, source_type=None, email_address=None, email_scope="from",
        date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), tz="America/New_York",
        folder_id=None, entity_id=None, tag_id=7, db=FakeSession(), user=FakeUser(),
    ))
    assert seen["tag_id"] == 7
    assert seen["date_from"] == date(2024, 1, 1)


def test_tags_lookup_returns_only_documents_the_caller_can_open(monkeypatch):
    a, b, hidden = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def fake_accessible(db, user):
        return [1]

    async def fake_tags(db, ids):
        assert list(ids) == [a, b]
        return {a: [_tag_out(7, "Produce")]}

    monkeypatch.setattr(rt, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rt, "tags_by_document", fake_tags)
    # The access-scoped id query returns only the two documents in matter 1.
    db = FakeSession(responders=[("FROM documents", FakeResult(items=[a, b]))])
    out = asyncio.run(rt.tags_lookup(
        DocumentTagsLookup(document_ids=[a, b, hidden]), db=db, user=FakeUser()))
    assert set(out["tags"]) == {str(a), str(b)}
    assert [t["name"] for t in out["tags"][str(a)]] == ["Produce"]
    assert out["tags"][str(b)] == []
    assert "production_id IN" in db.executed[0]


def test_find_similar_results_carry_tags(monkeypatch):
    src, a = uuid.uuid4(), uuid.uuid4()

    class Doc:
        production_id = 1
        text_content = "gasket recall"

    async def fake_accessible(db, user):
        return [1]

    async def fake_terms(text):
        return "gasket"

    async def fake_search(db, q, **kw):
        return [_row(src), _row(a)], 2

    async def fake_tags(db, ids):
        assert list(ids) == [a]
        return {a: [_tag_out(7, "Produce")]}

    async def fake_log(*a, **k):
        pass

    monkeypatch.setattr(rai, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rai, "extract_similar_terms", fake_terms)
    monkeypatch.setattr(rai, "search_documents", fake_search)
    monkeypatch.setattr(rai, "tags_by_document", fake_tags)
    monkeypatch.setattr(rai, "log_action", fake_log)
    db = FakeSession(get_objects={("Document", src): Doc()})
    out = asyncio.run(rai.find_similar(src, db=db, user=FakeUser()))
    assert [r["id"] for r in out["results"]] == [a]
    assert [t["name"] for t in out["results"][0]["tags"]] == ["Produce"]
