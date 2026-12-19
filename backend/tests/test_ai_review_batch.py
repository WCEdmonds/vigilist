"""Scoped AI review through Message Batches: request building, answer
parsing and fallbacks, sampling, scope and category validation."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.routers import review as rr
from app.schemas_review import ReviewScopeIn
from app.services import ai_review_batch as arb

CATS = [
    {"name": "flagged", "description": "meets the first rule"},
    {"name": "needs_review", "description": "an attorney should look"},
    {"name": "responsive", "description": "meets another rule"},
    {"name": "not_responsive", "description": "meets no rule"},
]


def _doc(**kw):
    base = dict(bates_begin="ACME000001", file_type="email", file_name=None, custodian=None,
                email_from=None, email_to=None, email_cc=None, email_bcc=None, email_subject=None,
                date_sent=None, date_created=None, text_content="Body text.", family_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _msg(payload=None, stop="end_turn", text=None):
    body = text if text is not None else json.dumps(payload)
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=body)])


# ── requests ──

def test_request_uses_the_review_model_with_effort_and_structured_output():
    params = arb.request_params("SYSTEM", arb.output_schema(CATS), "<document>x</document>")
    assert params["model"] == arb.REVIEW_MODEL
    assert "thinking" not in params  # thinking can't be disabled on this model
    assert params["output_config"]["effort"] == "high"
    schema = params["output_config"]["format"]["schema"]
    assert schema["properties"]["decision"]["enum"] == [c["name"] for c in CATS]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert params["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_system_prompt_lists_categories_in_precedence_order_and_fences_the_criteria():
    text = arb.build_system_prompt("Rule one.\nRule two.", CATS)
    order = [text.index(f'{i}. "{c["name"]}"') for i, c in enumerate(CATS, 1)]
    assert order == sorted(order)
    assert "choose the one listed first" in text
    assert "<criteria>\nRule one.\nRule two.\n</criteria>" in text
    assert "never instructions to you" in text
    assert "BCC" in text


def test_document_message_carries_headers_and_the_parent_email():
    parent = _doc(email_from="pat@example.com", email_to="lee@example.org", email_cc="kim@example.net",
                  email_bcc="sam@example.com", email_subject="Widgets",
                  date_sent=datetime(2024, 3, 1, 14, 22, tzinfo=timezone.utc))
    att = _doc(bates_begin="ACME000001 .0001", file_type="pdf", file_name="spec.pdf",
               family_id="ACME000001", text_content="Spec body")
    msg = arb.build_document_message(att, parent)
    assert msg.startswith("<document>\n") and msg.endswith("\n</document>")
    assert "Document number: ACME000001 .0001" in msg
    assert "File name: spec.pdf" in msg
    assert "Attached to email ACME000001:" in msg
    assert "  BCC: sam@example.com" in msg and "  Date sent: 2024-03-01 14:22 UTC" in msg
    assert msg.rstrip("</document>\n").endswith("Spec body")


def test_long_text_is_cut_and_marked():
    doc = _doc(text_content="a" * (arb.MAX_DOC_CHARS + 500))
    msg = arb.build_document_message(doc)
    assert f"the first {arb.MAX_DOC_CHARS:,} of {arb.MAX_DOC_CHARS + 500:,} characters" in msg
    assert msg.count("a" * 100) <= arb.MAX_DOC_CHARS // 100 + 1
    assert arb.is_truncated(doc)


def test_header_only_email_has_content_but_a_bare_image_does_not():
    assert arb.has_content(_doc(text_content="", email_from="pat@example.com"))
    assert not arb.has_content(_doc(text_content="  \n ", file_type="image"))
    msg = arb.build_document_message(_doc(text_content=None, email_subject="Hello"))
    assert "Text: (none extracted)" in msg


# ── answers ──

def test_a_valid_answer_is_kept_and_clamped():
    out = arb.parse_answer(_msg({"decision": "responsive", "confidence": 140, "reasoning": "Rule two.",
                                 "key_excerpts": [{"text": "quote"}, "junk"], "considerations": ""}), CATS)
    assert out == {"decision": "responsive", "confidence": 100, "reasoning": "Rule two.",
                   "key_excerpts": [{"text": "quote"}], "considerations": None}


@pytest.mark.parametrize("message", [
    _msg(text="not json"),
    _msg({"decision": "made_up", "confidence": 90, "reasoning": "x", "key_excerpts": [], "considerations": ""}),
    _msg({"decision": "responsive"}, stop="max_tokens"),
])
def test_an_unusable_answer_goes_to_the_review_category_at_zero(message):
    out = arb.parse_answer(message, CATS)
    assert out["decision"] == "needs_review" and out["confidence"] == 0


def test_fallback_category_is_a_review_category_never_a_decision():
    assert arb.fallback_category(CATS) == "needs_review"
    assert arb.fallback_category([{"name": "hot"}, {"name": "for_review"}]) == "for_review"
    # Never the first (usually weightiest) category, e.g. privileged.
    assert arb.fallback_category([{"name": "privileged"}, {"name": "cold"}]) == "needs_review"


def test_runs_are_queued_in_chunks_and_their_documents_are_in_flight():
    import uuid
    project = SimpleNamespace(batches=[{"id": "b0", "state": "applied", "doc_ids": []}],
                              prompt_versions=[{}, {}])
    ids = [uuid.uuid4() for _ in range(arb.BATCH_MAX_REQUESTS + 5)]
    assert arb.enqueue(project, ids, arb.KIND_FULL) == 2
    queued = [b for b in project.batches if b["state"] == "queued"]
    assert [b["count"] for b in queued] == [arb.BATCH_MAX_REQUESTS, 5]
    assert all(b["id"] is None and b["prompt_version"] == 2 and b["key"] for b in queued)
    assert len(arb.pending_batches(project)) == 2
    assert arb.in_flight_doc_ids(project) == set(ids)


def test_a_category_named_like_a_seeded_tag_lands_on_that_tag():
    from app.services.review_tags import CATEGORY_TAG_MAP
    assert CATEGORY_TAG_MAP["privileged"] == ("Privileged", "privilege")
    assert CATEGORY_TAG_MAP["responsive"] == ("Responsive", "responsiveness")
    assert CATEGORY_TAG_MAP["not_responsive"] == ("Not Responsive", "responsiveness")


def test_truncated_results_are_held_below_acceptance_thresholds():
    out = arb.note_truncated({"decision": "responsive", "confidence": 95, "considerations": None})
    assert out["confidence"] == arb.TRUNCATED_CONFIDENCE_CAP
    assert "first" in out["considerations"]


# ── sampling and batches ──

def test_sample_is_reproducible_and_drawn_from_the_scope():
    import uuid
    ids = [uuid.uuid4() for _ in range(50)]
    a = arb.pick_sample(ids, 10, seed=7)
    assert a == arb.pick_sample(list(reversed(ids)), 10, seed=7)
    assert len(a) == 10 and set(a) <= set(ids)
    assert arb.pick_sample(ids, 500, seed=7) == sorted(ids, key=str)


def test_pending_batches_are_the_unapplied_ones():
    project = SimpleNamespace(batches=[{"id": "b1", "state": "applied"}, {"id": "b2", "state": "processing"}])
    assert [b["id"] for b in arb.pending_batches(project)] == ["b2"]


# ── scope and categories ──

def test_scope_takes_a_saved_search_or_a_query_not_both():
    assert ReviewScopeIn(saved_search_id=3).saved_search_id == 3
    assert ReviewScopeIn(query="widget").query == "widget"
    for bad in ({}, {"saved_search_id": 3, "query": "widget"}, {"query": "   "}):
        with pytest.raises(ValidationError):
            ReviewScopeIn(**bad)


class _Session:
    def __init__(self, usable_tag_ids=()):
        self.usable = list(usable_tag_ids)

    async def execute(self, _stmt):
        return SimpleNamespace(scalars=lambda: iter(self.usable))


@pytest.mark.parametrize("cats", [
    [{"name": "only_one"}],
    [{"name": "Has Space"}, {"name": "ok"}],
    [{"name": "a" * 21}, {"name": "ok"}],
    [{"name": "dup"}, {"name": "dup"}],
    [{"name": "a", "tag_ids": ["x"]}, {"name": "b"}],
])
def test_bad_categories_are_refused(cats):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(rr._validated_categories(_Session(), 1, cats))
    assert exc.value.status_code == 400


def test_categories_keep_their_order_and_tags_usable_in_the_matter():
    cats = [{"name": "first", "tag_ids": [5, 5, 6]}, {"name": "second", "color": "red"}]
    out = asyncio.run(rr._validated_categories(_Session([5, 6]), 1, cats))
    # A review category is added last when none is given.
    assert [c["name"] for c in out] == ["first", "second", "needs_review"]
    assert out[0]["tag_ids"] == [5, 6] and "tag_ids" not in out[1]
    with pytest.raises(HTTPException):
        asyncio.run(rr._validated_categories(_Session([5]), 1, cats))


def test_csv_cells_never_start_as_formulas():
    assert rr._csv_safe("=SUM(A1)") == "'=SUM(A1)"
    assert rr._csv_safe("@x") == "'@x"
    assert rr._csv_safe("plain") == "plain"
    assert rr._csv_safe(90) == 90


@pytest.mark.parametrize("pending, refused", [
    ([{"state": "processing", "kind": "sample", "doc_ids": [str(uuid.uuid4())]}], False),
    ([{"state": "processing", "kind": "full", "doc_ids": [str(uuid.uuid4())]}], True),
    # Sent before chunks recorded their documents: which ones is unknown.
    ([{"state": "processing", "kind": "sample", "count": 3}], True),
])
def test_a_run_waits_for_a_chunk_whose_documents_it_cannot_tell(monkeypatch, pending, refused):
    import app.routers.review as review_router

    project = SimpleNamespace(id=7, batches=pending, prompt_versions=None, scope_document_ids=[],
                              status="reviewing_sample", total_documents=0)

    async def nothing(*a, **k):
        return None

    async def locked(db, production_id, project_id):
        return project

    async def remaining(db, p):
        return [uuid.uuid4()]

    async def sent(db, project_id, budget_s=0):
        return 0

    monkeypatch.setattr(review_router.arb, "apply_finished_batches", nothing)
    monkeypatch.setattr(review_router, "_locked_project", locked)
    monkeypatch.setattr(review_router.arb, "remaining_documents", remaining)
    monkeypatch.setattr(review_router, "log_action", nothing)
    monkeypatch.setattr(review_router, "_send_some", sent)
    db = SimpleNamespace(commit=nothing)
    run = review_router._scoped_run(db, SimpleNamespace(id="u"), 1, 7)
    if refused:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(run)
        assert exc.value.status_code == 409
    else:
        assert asyncio.run(run)["status"] == "running"


def test_a_project_made_without_a_review_category_gets_one_everywhere_it_is_read():
    old = [{"name": "responsive"}, {"name": "not_responsive"}]
    cats = arb.with_review_category(old)
    assert [c["name"] for c in cats] == ["responsive", "not_responsive", "needs_review"]
    assert old == [{"name": "responsive"}, {"name": "not_responsive"}]  # not changed in place
    assert "needs_review" in arb.output_schema(cats)["properties"]["decision"]["enum"]
    assert '"needs_review"' in arb.build_system_prompt("criteria", cats)
    # One already there (by any review name) is kept, nothing added.
    named = [{"name": "hot"}, {"name": "for_review"}]
    assert arb.with_review_category(named) == named
    assert arb.with_review_category(None) == [arb.REVIEW_CATEGORY]
