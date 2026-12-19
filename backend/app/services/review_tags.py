"""Bridge AI review decisions into the shared tag namespace.

Accepting (or overriding) an AI classification writes a real DocumentTag —
the same tags humans apply — so exports, filters, and queues don't care who
decided. Seeded categories map to the seeded responsiveness/issues tags;
custom review categories get-or-create a 'custom' tag in the review project's
matter, so it is never seen or used in another matter. Nothing here commits.
"""

from sqlalchemy import delete, func, select

from app.models import DocumentTag, Tag, User
from app.models_review import AIReviewResult, ReviewProject
from app.services.audit import log_action
from app.services.bulk_tagging import EXCLUSIVE_CATEGORIES
from app.services.tag_scope import tags_visible_in

CATEGORY_TAG_MAP: dict[str, tuple[str, str]] = {
    "relevant": ("Responsive", "responsiveness"),
    "not_relevant": ("Not Responsive", "responsiveness"),
    "needs_review": ("Needs Review", "responsiveness"),
    "key_document": ("Key Document", "issues"),
    # Category names that say what the seeded tags say, so a category without
    # chosen tags still lands on the real tag, never a look-alike custom one.
    "responsive": ("Responsive", "responsiveness"),
    "not_responsive": ("Not Responsive", "responsiveness"),
    "privileged": ("Privileged", "privilege"),
}


def decision_to_category(decision: str) -> str | None:
    if decision.startswith("override_"):
        return decision[len("override_"):] or None
    return None


async def resolve_tag_for_category(
    db, category_name: str, categories: list[dict], production_id: int
) -> Tag:
    """Resolve the Tag for a review category, creating a custom one if needed.

    Seeded categories (CATEGORY_TAG_MAP) look up their mapped (name, category)
    pair. Anything else is a custom review category: look up an existing
    'custom' tag by case-insensitive name, or create one using the color from
    the project's `categories` list (default 'blue').

    Only global tags and tags of `production_id` (the review project's matter)
    are considered, the matter's own first; a new tag belongs to that matter.
    """
    if category_name in CATEGORY_TAG_MAP:
        display_name, tag_category = CATEGORY_TAG_MAP[category_name]
    else:
        display_name = category_name.replace("_", " ").title()
        tag_category = "custom"

    result = await db.execute(
        select(Tag)
        .where(
            func.lower(Tag.name) == display_name.lower(),
            Tag.category == tag_category,
            tags_visible_in([production_id]),
        )
        # Matter-specific first (is_(None) is false for it), then oldest.
        .order_by(Tag.production_id.is_(None), Tag.id)
    )
    existing = result.scalars().first()
    if existing:
        return existing

    color = "blue"
    for cat in categories:
        if cat.get("name") == category_name:
            color = cat.get("color", "blue")
            break

    tag = Tag(name=display_name, category=tag_category, color=color,
              production_id=production_id)
    db.add(tag)
    await db.flush()
    return tag


async def mapped_tags(db, category_name: str, project: ReviewProject,
                      tag_cache: dict | None = None) -> list[Tag]:
    """The tags a project maps a category to (its category's `tag_ids`), in
    the order given, limited to tags usable in the project's matter. Empty when
    the category maps none (the single seeded/custom tag applies instead)."""
    key = ("mapped", category_name)
    if tag_cache is not None and key in tag_cache:
        return tag_cache[key]
    cat = next((c for c in (project.categories or []) if c.get("name") == category_name), None)
    ids = [int(t) for t in ((cat or {}).get("tag_ids") or [])]
    tags: list[Tag] = []
    if ids:
        found = {t.id: t for t in (await db.execute(
            select(Tag).where(Tag.id.in_(ids), tags_visible_in([project.production_id]))
        )).scalars()}
        tags = [found[i] for i in ids if i in found]
    if tag_cache is not None:
        tag_cache[key] = tags
    return tags


async def _switch_out(db, doc_id, keep: list[Tag], existing_pairs: set | None,
                      tag_cache: dict | None) -> list[int]:
    """Remove the document's other tags in each exclusive category (e.g.
    responsiveness) that a kept tag belongs to, as tagging with "switch"
    does. Returns the removed tag ids."""
    cats = {t.category for t in keep if t.category in EXCLUSIVE_CATEGORIES}
    if not cats:
        return []
    keep_ids = {t.id for t in keep}
    if existing_pairs is not None and tag_cache is not None:
        if "_tag_categories" not in tag_cache:
            tag_cache["_tag_categories"] = dict((await db.execute(
                select(Tag.id, Tag.category).where(Tag.category.in_(EXCLUSIVE_CATEGORIES))
            )).all())
        cat_of = tag_cache["_tag_categories"]
        drop = [tid for tid, cat in cat_of.items()
                if cat in cats and tid not in keep_ids and (doc_id, tid) in existing_pairs]
    else:
        drop = list((await db.execute(
            select(DocumentTag.tag_id).join(Tag, Tag.id == DocumentTag.tag_id).where(
                DocumentTag.document_id == doc_id, Tag.category.in_(cats),
                Tag.id.notin_(keep_ids))
        )).scalars())
    if drop:
        await db.execute(delete(DocumentTag).where(
            DocumentTag.document_id == doc_id, DocumentTag.tag_id.in_(drop)))
        if existing_pairs is not None:
            for tid in drop:
                existing_pairs.discard((doc_id, tid))
    return drop


async def _apply_mapped(db, user, result, decision, project, final_category, tags,
                        tag_cache, existing_pairs) -> int:
    for tag in tags:
        pair = (result.document_id, tag.id)
        if existing_pairs is not None:
            present = pair in existing_pairs
        else:
            present = (await db.execute(select(DocumentTag.tag_id).where(
                DocumentTag.document_id == result.document_id, DocumentTag.tag_id == tag.id
            ))).first() is not None
        if not present:
            db.add(DocumentTag(document_id=result.document_id, tag_id=tag.id, applied_by=user.id))
            if existing_pairs is not None:
                existing_pairs.add(pair)
    removed = await _switch_out(db, result.document_id, tags, existing_pairs, tag_cache)
    action = "ai_suggestion_accepted" if decision == "agree" else "ai_suggestion_overridden"
    await log_action(
        db, user, action, "document", resource_id=str(result.document_id),
        production_id=project.production_id,
        details={"project_id": project.id, "result_id": result.id, "tag_id": tags[0].id,
                 "tag_ids": [t.id for t in tags], "removed_tag_ids": removed,
                 "category": final_category},
    )
    return tags[0].id


async def apply_decision_tag(
    db, user: User, result: AIReviewResult, decision: str, project: ReviewProject,
    *, tag_cache: dict | None = None, existing_pairs: set | None = None
) -> int | None:
    """Write a DocumentTag for an accepted/overridden AI decision and log the audit trail.

    Does NOT commit — the caller's transaction handles that.

    When tag_cache and existing_pairs are provided (bulk operation), use them to avoid
    redundant database queries. When None (single-decide path), behavior unchanged.
    """
    final_category = decision_to_category(decision) or result.ai_decision
    if not final_category:
        return None

    # A category mapped to tags (scoped review projects) applies all of them,
    # switching out the document's other tags in an exclusive category.
    mapped = await mapped_tags(db, final_category, project, tag_cache)
    if mapped:
        return await _apply_mapped(db, user, result, decision, project, final_category,
                                   mapped, tag_cache, existing_pairs)

    # Use cached tag if available, otherwise resolve normally
    if tag_cache is not None and final_category in tag_cache:
        tag = tag_cache[final_category]
    else:
        tag = await resolve_tag_for_category(
            db, final_category, project.categories or [], project.production_id)
        if tag_cache is not None:
            tag_cache[final_category] = tag

    # Check existing pairs using the set if available, otherwise query
    if existing_pairs is not None:
        pair = (result.document_id, tag.id)
        if pair not in existing_pairs:
            db.add(DocumentTag(document_id=result.document_id, tag_id=tag.id, applied_by=user.id))
            existing_pairs.add(pair)
    else:
        existing = await db.execute(
            select(DocumentTag).where(
                DocumentTag.document_id == result.document_id,
                DocumentTag.tag_id == tag.id,
            )
        )
        if not existing.scalar_one_or_none():
            db.add(DocumentTag(document_id=result.document_id, tag_id=tag.id, applied_by=user.id))

    action = "ai_suggestion_accepted" if decision == "agree" else "ai_suggestion_overridden"
    await log_action(
        db,
        user,
        action,
        "document",
        resource_id=str(result.document_id),
        production_id=project.production_id,
        details={
            "project_id": project.id,
            "result_id": result.id,
            "tag_id": tag.id,
            "category": final_category,
        },
    )

    return tag.id
