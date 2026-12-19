"""Pydantic schemas for AI Review Workflow."""

from datetime import datetime
from uuid import UUID
from pydantic import BaseModel, Field, model_validator


class ReviewScopeIn(BaseModel):
    """The documents a review project covers instead of the whole matter: a
    saved search of the caller's, or a search query (keyword search, as in the
    search box). Resolved once, when the project is made."""
    saved_search_id: int | None = None
    query: str | None = Field(None, max_length=1000)
    # Also review the family members (parent email, attachments) of matches.
    include_family: bool = False

    @model_validator(mode="after")
    def _one_source(self):
        if (self.saved_search_id is None) == (not (self.query or "").strip()):
            raise ValueError("give either saved_search_id or query")
        return self


class ReviewProjectCreate(BaseModel):
    name: str
    prompt_text: str
    sample_size: int = 50
    agreement_threshold: float = 0.80
    # [{name, color, description, tag_ids?}] in order of precedence; tag_ids
    # are the tags applied when a decision in that category is accepted.
    categories: list[dict] | None = None
    is_primary: bool = False
    scope: ReviewScopeIn | None = None


class ReviewProjectUpdate(BaseModel):
    name: str | None = None
    prompt_text: str | None = None
    sample_size: int | None = None
    agreement_threshold: float | None = None
    is_primary: bool | None = None


class ReviewProjectOut(BaseModel):
    id: int
    production_id: int
    name: str
    prompt_text: str
    prompt_versions: list[dict]
    categories: list[dict]
    sample_size: int
    agreement_threshold: float
    status: str
    is_primary: bool
    total_documents: int
    processed_documents: int
    total_cost_tokens: int
    created_by: str
    created_at: datetime
    updated_at: datetime
    sample_agreement_rate: float | None = None
    decision_breakdown: dict | None = None
    # {kind, saved_search_id, name, query, include_family, document_count};
    # None for a whole-matter project.
    scope: dict | None = None
    pending_batches: int = 0  # AI batches submitted whose results are not yet applied
    model: str | None = None

    model_config = {"from_attributes": True}


class AIReviewResultOut(BaseModel):
    id: int
    project_id: int
    document_id: UUID
    bates_begin: str | None = None
    title: str | None = None
    is_sample: int
    ai_decision: str
    confidence_score: int
    reasoning: str
    key_excerpts: list[dict]
    considerations: str | None = None
    attorney_decision: str | None = None
    attorney_note: str | None = None
    prompt_version: int
    api_model: str
    api_cost_tokens: int
    created_at: datetime

    model_config = {"from_attributes": True}


class AttorneyDecision(BaseModel):
    decision: str
    note: str | None = None


class BulkAcceptRequest(BaseModel):
    min_confidence: int
    decision: str | None = None  # only results the AI put in this category


class PaginatedResults(BaseModel):
    results: list[AIReviewResultOut]
    total: int
    page: int
    per_page: int
    agreement_rate: float | None = None
