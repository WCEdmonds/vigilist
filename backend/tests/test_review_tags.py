"""Category->tag resolution for accepted/overridden AI decisions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.services.review_tags import (
    CATEGORY_TAG_MAP,
    decision_to_category,
    resolve_tag_for_category,
)


def test_decision_to_category():
    assert decision_to_category("agree") is None
    assert decision_to_category("override_key_document") == "key_document"
    assert decision_to_category("override_custom_cat") == "custom_cat"
    assert decision_to_category("something_else") is None


def test_map_covers_default_categories():
    assert CATEGORY_TAG_MAP["relevant"] == ("Responsive", "responsiveness")
    assert CATEGORY_TAG_MAP["key_document"] == ("Key Document", "issues")


def _db_returning(tag):
    result = MagicMock()
    result.scalars.return_value.first.return_value = tag
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


def _sql(db):
    stmt = db.execute.call_args[0][0]
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


def test_resolve_finds_seeded_tag():
    seeded = MagicMock()
    db = _db_returning(seeded)
    out = asyncio.run(resolve_tag_for_category(db, "relevant", [], 7))
    assert out is seeded
    db.add.assert_not_called()


def test_resolve_looks_only_at_global_and_own_matter_tags():
    db = _db_returning(MagicMock())
    asyncio.run(resolve_tag_for_category(db, "hot_topic", [], 7))
    sql = _sql(db)
    assert "tags.production_id IS NULL" in sql
    assert "tags.production_id IN (7)" in sql
    # The matter's own tag wins over a global one of the same name.
    assert "ORDER BY tags.production_id IS NULL, tags.id" in sql


def test_resolve_creates_custom_tag_in_project_matter_when_missing():
    db = _db_returning(None)
    db.add = MagicMock()
    db.flush = AsyncMock()
    out = asyncio.run(
        resolve_tag_for_category(db, "hot_topic", [{"name": "hot_topic", "color": "red"}], 7)
    )
    db.add.assert_called_once()
    created = db.add.call_args[0][0]
    assert created.name == "Hot Topic"
    assert created.category == "custom"
    assert created.color == "red"
    assert created.production_id == 7
    assert out is created


def test_apply_decision_tag_resolves_in_project_matter(monkeypatch):
    import app.services.review_tags as rtags

    seen = {}

    async def fake_resolve(db, category, categories, production_id):
        seen["production_id"] = production_id
        return SimpleNamespace(id=42)

    async def fake_log(*a, **kw):
        pass

    monkeypatch.setattr(rtags, "resolve_tag_for_category", fake_resolve)
    monkeypatch.setattr(rtags, "log_action", fake_log)
    project = SimpleNamespace(id=1, production_id=7, categories=[])
    result = SimpleNamespace(id=3, document_id="d1", ai_decision="hot_topic")
    out = asyncio.run(rtags.apply_decision_tag(
        MagicMock(), SimpleNamespace(id="u1"), result, "agree", project,
        tag_cache={}, existing_pairs=set()))
    assert out == 42
    assert seen["production_id"] == 7
