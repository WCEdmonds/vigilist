"""Resolve a review project's scope (a saved search or a query) into the
snapshot of document ids it covers."""

from fastapi import HTTPException
from sqlalchemy import select

from app.models import Document, SavedSearch
from app.services.search import build_search_conditions
from app.services.sql_arrays import batches as id_batches


async def resolve_scope(db, user, production_id: int, scope) -> tuple[dict, list[str]]:
    """(scope description, document ids as strings in document-number order).

    A saved search must be the caller's own. Its text runs as the search box
    runs a keyword search (all words, the matter only); its stored filters,
    when it has any, are not applied and are reported back as ignored."""
    name, saved_id, ignored = None, None, []
    if scope.saved_search_id is not None:
        saved = await db.get(SavedSearch, scope.saved_search_id)
        if saved is None or saved.created_by != user.id:
            raise HTTPException(status_code=404, detail="Saved search not found")
        query, name, saved_id = saved.query or "", saved.name, saved.id
        ignored = sorted((saved.filters or {}).keys())
        kind = "saved_search"
    else:
        query, kind = scope.query.strip(), "query"

    conditions, _tsquery, has_criteria = build_search_conditions(query, production_id=production_id)
    if not has_criteria:
        raise HTTPException(status_code=400, detail="The search has no terms to match")
    rows = (await db.execute(
        select(Document.id, Document.bates_begin, Document.family_id).where(*conditions)
    )).all()
    found = {doc_id: bates for doc_id, bates, _fam in rows}
    if scope.include_family:
        families = sorted({fam for _id, _b, fam in rows if fam})
        for chunk in id_batches(families):
            for doc_id, bates in (await db.execute(
                select(Document.id, Document.bates_begin).where(
                    Document.production_id == production_id, Document.family_id.in_(chunk))
            )).all():
                found.setdefault(doc_id, bates)
    if not found:
        raise HTTPException(status_code=400, detail="The search matches no documents in this matter")
    ids = [str(doc_id) for doc_id, _b in sorted(found.items(), key=lambda kv: (kv[1], str(kv[0])))]
    description = {
        "kind": kind, "saved_search_id": saved_id, "name": name, "query": query,
        "include_family": bool(scope.include_family), "document_count": len(ids),
    }
    if ignored:
        description["ignored_filters"] = ignored
    return description, ids
