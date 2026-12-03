"""Which tags a matter can see and use.

A tag with production_id NULL is global: the curated defaults (Responsive,
Privileged, ...) shared by every matter. A tag with a production_id is a
custom tag of that matter only: it is listed only there and can be applied
only to that matter's documents.
"""

from fastapi import HTTPException
from sqlalchemy import or_

from app.models import Tag

CROSS_MATTER_DETAIL = "Tag belongs to a different production"


def tags_visible_in(production_ids):
    """WHERE clause: global tags plus the custom tags of these matters."""
    ids = sorted(set(production_ids))
    if not ids:
        return Tag.production_id.is_(None)
    return or_(Tag.production_id.is_(None), Tag.production_id.in_(ids))


def tag_fits(tag, production_ids) -> bool:
    """True when the tag may be applied to documents of all these matters."""
    return tag.production_id is None or not (set(production_ids) - {tag.production_id})


async def require_tags_fit(db, tag_ids, production_ids) -> list:
    """Load the tags, 404 on an unknown id, 422 when a matter's custom tag
    would land on another matter's document."""
    tags = []
    for tag_id in dict.fromkeys(tag_ids):
        tag = await db.get(Tag, tag_id)
        if tag is None:
            raise HTTPException(status_code=404, detail="Tag not found")
        if not tag_fits(tag, production_ids):
            raise HTTPException(status_code=422, detail=CROSS_MATTER_DETAIL)
        tags.append(tag)
    return tags
