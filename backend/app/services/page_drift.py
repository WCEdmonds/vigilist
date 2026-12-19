"""Have a locked set's members' pages changed since lock?

Lock gives each item its pages (and so its Bates range) from the document's
page_count; render stamps that range on the document's CURRENT page images.
A document re-prepared after lock (Check email pages) would come out with
wrong or missing Bates, so a set whose pages moved must not render — even a
packaged one, whose deliverables were built from the old pages. The fix is
unlock and re-lock, or a new set once this one has been packaged.
"""

from __future__ import annotations

from datetime import timezone

from sqlalchemy import func, select

from app.models import Document
from app.services.production_numbering import pages_for
from app.services.sql_arrays import ids_match

_IN_PROGRESS = ("queued", "running")
_LISTED = 10


def page_drift_message(bates: list[str]) -> str:
    shown = ", ".join(bates[:_LISTED])
    if len(bates) > _LISTED:
        shown += f" and {len(bates) - _LISTED} more"
    return (f"Pages changed after lock for: {shown} — unlock and lock again, "
            "or build a new set if this one has been packaged")


def _slip_sheet(item) -> bool:
    """Withheld and native items render one slip sheet, never the pages."""
    return item.disposition == "withhold" or bool(getattr(item, "produce_native", False))


def _utc_naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _prepared_since(requested_at, locked_at) -> bool:
    """Pages prepared after lock. Lock refuses members without pages, so
    only a re-prepare moves this: caught even if the new layout happens to
    have as many pages as the old."""
    return (requested_at is not None and locked_at is not None
            and _utc_naive(requested_at) > _utc_naive(locked_at))


def _drifted(item, image_count: int, page_count, imaging_status, requested_at,
             locked_at) -> bool:
    # pages_for is lock's own rule, so an untouched set can't drift.
    return (not image_count or imaging_status in _IN_PROGRESS
            or pages_for(item.disposition, page_count or 1) != item.pages
            or _prepared_since(requested_at, locked_at))


def item_pages_drifted(item, doc, locked_at=None) -> bool:
    """One item against its already-loaded document (render_item)."""
    return not _slip_sheet(item) and _drifted(
        item, len(doc.image_paths or []), doc.page_count, doc.imaging_status,
        getattr(doc, "imaging_requested_at", None), locked_at)


async def page_drift(db, items, locked_at=None) -> list[str]:
    """Bates begins of items whose document's pages no longer match the
    lock (at locked_at, the set's)."""
    imaged = [i for i in items if not _slip_sheet(i)]
    if not imaged:
        return []
    # The array's length, not the array: a set can hold thousands of documents.
    current = {did: rest for did, *rest in (await db.execute(
        select(Document.id, func.jsonb_array_length(Document.image_paths),
               Document.page_count, Document.imaging_status, Document.imaging_requested_at)
        .where(ids_match(Document.id, [i.document_id for i in imaged]))
    )).all()}
    return [i.bates_begin for i in imaged
            if _drifted(i, *current.get(i.document_id, (0, None, None, None)), locked_at)]
