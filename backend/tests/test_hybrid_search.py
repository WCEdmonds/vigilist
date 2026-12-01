"""Semantic ("Ask") search is hybrid: keyword hits and meaning-based hits are
fused by reciprocal rank, so exact matches are never drowned out."""

import asyncio
import uuid

import app.routers.search as rs
from app.services.search import build_tsquery, fuse_rrf
from tests.fakes import FakeSession, FakeUser


def _r(i, snippet="s"):
    return {"id": i, "production_id": 1, "bates_begin": f"ACME{i}", "bates_end": f"ACME{i}",
            "page_count": 1, "title": None, "snippet": snippet, "rank": 0.0}


def test_rrf_puts_documents_found_by_both_arms_first():
    keyword = [_r("a"), _r("b"), _r("c")]
    semantic = [_r("d"), _r("b"), _r("e")]
    fused = fuse_rrf(keyword, semantic)
    assert [r["id"] for r in fused][:1] == ["b"]
    assert {r["id"] for r in fused} == {"a", "b", "c", "d", "e"}
    assert fused[0]["rank"] > fused[1]["rank"]


def test_rrf_keeps_the_keyword_snippet_with_highlights():
    fused = fuse_rrf([_r("a", "<mark>recall</mark>")], [_r("a", "plain chunk")])
    assert fused[0]["snippet"] == "<mark>recall</mark>"


def test_keyword_arm_matches_any_word():
    assert build_tsquery("gasket recall vendor", default_op="|") == "gasket | recall | vendor"
    # Explicit operators still win.
    assert build_tsquery("gasket AND recall", default_op="|") == "gasket & recall"


def _call(mode, q="what did pat say about the gasket recall"):
    params = dict(
        q=q, production_id=1, page=1, per_page=2, sort="relevance", mode=mode,
        metadata=None, file_type=None, source_party=None, source_type=None,
        email_address=None, email_scope="from", date_from=None, date_to=None, tz=None,
        folder_id=None, entity_id=None,
    )
    return asyncio.run(rs.search(**params, db=FakeSession(), user=FakeUser()))


def _patch(monkeypatch, keyword, semantic):
    calls = []

    async def fake_accessible(db, user):
        return [1]

    async def fake_search(db, q, **kw):
        calls.append(("keyword", kw.get("match_any", False), kw.get("per_page")))
        return keyword, len(keyword)

    async def fake_semantic(db, q, **kw):
        calls.append(("semantic", None, kw.get("per_page")))
        return semantic, len(semantic)

    async def fake_log(*a, **k):
        pass

    async def no_parents(db, ids):
        return {}

    monkeypatch.setattr(rs, "get_accessible_production_ids", fake_accessible)
    monkeypatch.setattr(rs, "search_documents", fake_search)
    monkeypatch.setattr(rs, "semantic_search", fake_semantic)
    monkeypatch.setattr(rs, "log_action", fake_log)
    monkeypatch.setattr(rs, "parent_refs_for_ids", no_parents)
    return calls


def test_semantic_mode_runs_both_arms_and_fuses(monkeypatch):
    a, b, c = (uuid.uuid4() for _ in range(3))
    calls = _patch(monkeypatch, keyword=[_r(a), _r(b)], semantic=[_r(c), _r(b)])
    out = _call("semantic")
    assert ("keyword", True, rs.HYBRID_POOL) in calls
    assert ("semantic", None, rs.HYBRID_POOL) in calls
    assert [r.id for r in out.results] == [b, a]      # page 1 of 2; b found by both
    assert out.total == 3


def test_fulltext_mode_is_unchanged(monkeypatch):
    calls = _patch(monkeypatch, keyword=[], semantic=[])
    _call("fulltext", q="gasket")
    assert calls == [("keyword", False, 2)]
