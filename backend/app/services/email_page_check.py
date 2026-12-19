"""Check email pages: would a set's prepared emails lay out the same today?

A renderer bug laid some plain-text emails out with hundreds of blank lines,
so emails prepared before the fix have far more pages than the current
layout gives; and emails prepared before inline images were drawn show
their logos only as separate attachments. This lays each one out again
(nothing is stored) and lists those whose page count or drawn inline images
differ, with whether each may be re-prepared (reprepare_refusals).

A set's rendered pages and package are stored apart from its documents'
page images, so re-preparing never changes what was delivered; but a set
that can still be unlocked or re-rendered numbered its Bates from the old
pages, so its members are refused.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import undefer

from app.models import Annotation, Document, ProductionSet, ProductionSetItem, Redaction
from app.services.email_pages import render_email_pages
from app.services.imaging import STALE_IMAGING, email_family_by_doc, stored_image_loader
from app.services.production_validation import STALLED_ERROR, prep_state
from app.services.sql_arrays import ids_match

logger = logging.getLogger(__name__)

# Firebase Hosting's proxy kills a request at 60 s; the builder asks again
# from next_offset until the whole set is checked.
CHECK_TIME_BUDGET_S = 20
FAILED_LISTED = 200

NOT_MEMBER = "Not in this production set"
_IN_PROGRESS = ("queued", "running")
# The unlock endpoint's rule: such a set can still be unlocked or re-rendered.
_UNLOCKABLE = (None, "not_started", "error")
# Everything render_email_pages reads.
_LAYOUT_FIELDS = ("email_from", "email_to", "email_cc", "email_bcc", "email_subject",
                  "date_sent", "date_received", "email_body_html", "text_content")
# Everything reprepare_refusals reads.
_STATE_FIELDS = ("id", "bates_begin", "file_type", "imaged_from", "imaging_status",
                 "imaging_requested_at", "inline_drawn", "inline_replaced")


def _candidates(stmt, set_id: int):
    """Members laid out from the email itself (not ingested pages)."""
    return (stmt.join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id == set_id,
                   Document.file_type == "email", Document.imaged_from == "email",
                   func.jsonb_array_length(Document.image_paths) > 0))


async def check_email_pages(db, ps, offset: int, limit: int) -> dict:
    """Lay out candidates[offset:offset + limit] again, within the time
    budget; next_offset is None once the set is done."""
    total = (await db.execute(
        _candidates(select(func.count()).select_from(ProductionSetItem), ps.id)
    )).scalar() or 0
    checked, mismatched = 0, []
    if limit > 0 and offset < total:
        rows = (await db.execute(
            _candidates(select(ProductionSetItem, Document), ps.id)
            .options(undefer(Document.email_body_html))
            .order_by(ProductionSetItem.sort_order.asc().nulls_last(),
                      Document.bates_begin, Document.id)
            .offset(offset).limit(limit)
        )).all()
        families = await email_family_by_doc(db, [doc for _item, doc in rows])
        chunk = [_snapshot(item, doc, families.get(doc.id, [])) for item, doc in rows]
        # Seconds of layout ahead: don't hold a transaction open through them
        # (Neon kills connections idling in one). Only snapshots from here.
        await db.commit()
        results = await _lay_out(chunk)
        checked = len(results)
        mismatched = [r for r in results if r.error or r.expected != len(r.state.image_paths)
                      or r.drawn != set(r.state.inline_drawn or [])
                      or r.replaced != set(r.state.inline_replaced or [])]
        refusals = await reprepare_refusals(db, ps, [r.state for r in mismatched])
        notes = await annotation_counts(db, [r.state.id for r in mismatched])
        mismatched = [_row(r, refusals.get(r.state.id), notes.get(r.state.id, 0))
                      for r in mismatched]
    if limit > 0:
        next_offset = offset + checked if offset + checked < total else None
    else:  # a poll for imaging progress: nothing checked
        next_offset = offset if offset < total else None
    return {"total": total, "offset": offset, "checked": checked, "next_offset": next_offset,
            "mismatched": mismatched, "imaging": await imaging_summary(db, ps)}


def _snapshot(item, doc, family: list) -> SimpleNamespace:
    """Plain copies of what layout and the refusal rules read: the ORM rows
    must never be touched from a worker thread."""
    state = SimpleNamespace(**{f: getattr(doc, f, None) for f in _STATE_FIELDS},
                            image_paths=list(doc.image_paths or []))
    return SimpleNamespace(
        layout=SimpleNamespace(**{f: getattr(doc, f) for f in _LAYOUT_FIELDS}),
        names=[m.attachment for m in family], load=stored_image_loader(family), state=state,
        produced_begin=item.bates_begin, produced_end=item.bates_end,
        disposition=item.disposition)


async def _lay_out(chunk: list[SimpleNamespace]) -> list[SimpleNamespace]:
    """Lay out each email until the time budget runs out (always at least one,
    so every call makes progress)."""
    start = time.monotonic()
    done = []
    for entry in chunk:
        if done and time.monotonic() - start > CHECK_TIME_BUDGET_S:
            break
        entry.expected, entry.error, entry.drawn, entry.replaced = None, None, None, None
        try:
            pages = await asyncio.to_thread(render_email_pages, entry.layout, entry.names,
                                            entry.load)
            entry.expected, entry.drawn = pages.page_count, set(pages.drawn)
            entry.replaced = set(pages.replaced)
        except Exception as e:
            logger.warning("Email page check could not lay out %s: %s", entry.state.bates_begin, e)
            entry.error = (str(e) or e.__class__.__name__)[:300]
        done.append(entry)
    return done


def _row(entry: SimpleNamespace, reason: str | None, annotations: int) -> dict:
    return {"document_id": str(entry.state.id), "control_number": entry.state.bates_begin,
            "produced_begin": entry.produced_begin, "produced_end": entry.produced_end,
            "disposition": entry.disposition, "pages_now": len(entry.state.image_paths),
            "pages_expected": entry.expected, "error": entry.error,
            # Inline images drawn now (None: laid out before they were
            # recorded) and by today's layout (None: it failed).
            "inline_now": None if entry.state.inline_drawn is None else len(entry.state.inline_drawn),
            "inline_expected": None if entry.drawn is None else len(entry.drawn),
            "can_reprepare": reason is None, "reason": reason, "annotations": annotations}


async def annotation_counts(db, ids) -> dict[UUID, int]:
    """doc id -> reviewer notes on its pages. A note is pinned to a page
    number and a spot on it, so a new layout strands it: the builder warns
    before re-preparing and the audit records how many."""
    if not ids:
        return {}
    return dict((await db.execute(
        select(Annotation.document_id, func.count(Annotation.id))
        .where(ids_match(Annotation.document_id, ids))
        .group_by(Annotation.document_id)
    )).all())


async def imaging_summary(db, ps) -> dict:
    """Progress of preparing this set's emails: live jobs, and emails left
    without pages because preparing failed (or its job died)."""
    in_set = (ProductionSetItem.production_set_id == ps.id, Document.file_type == "email")
    live = or_(Document.imaging_requested_at.is_(None),
               Document.imaging_requested_at >= datetime.now(timezone.utc) - STALE_IMAGING)
    counts = dict((await db.execute(
        select(Document.imaging_status, func.count(Document.id))
        .join(ProductionSetItem, ProductionSetItem.document_id == Document.id)
        .where(*in_set, Document.imaging_status.in_(_IN_PROGRESS), live)
        .group_by(Document.imaging_status)
    )).all())
    # A job still queued/running past STALE_IMAGING died without a result:
    # report it as failed (it can be retried) rather than poll it forever.
    failed = (await db.execute(
        select(Document.id, Document.bates_begin, Document.imaging_status, Document.imaging_error)
        .join(ProductionSetItem, ProductionSetItem.document_id == Document.id)
        .where(*in_set, func.jsonb_array_length(Document.image_paths) == 0,
               or_(Document.imaging_status == "failed",
                   and_(Document.imaging_status.in_(_IN_PROGRESS), ~live)))
        .order_by(Document.bates_begin)
        .limit(FAILED_LISTED)
    )).all()
    return {"queued": counts.get("queued", 0), "running": counts.get("running", 0),
            "failed": [{"document_id": str(did), "control_number": control,
                        "error": error if status == "failed" else STALLED_ERROR}
                       for did, control, status, error in failed]}


async def reprepare_refusals(db, ps, docs) -> dict[UUID, str]:
    """doc id -> why it may not be re-prepared; absent means it may."""
    ids = [d.id for d in docs]
    if not ids:
        return {}
    members = {did for (did,) in (await db.execute(
        select(ProductionSetItem.document_id)
        .where(ProductionSetItem.production_set_id == ps.id,
               ids_match(ProductionSetItem.document_id, ids))
    )).all()}
    redacted = {did for (did,) in (await db.execute(
        select(Redaction.document_id).where(ids_match(Redaction.document_id, ids)).distinct()
    )).all()}
    locked: dict = {}
    for did, name, render_status, package_status, disposition in (await db.execute(
        select(ProductionSetItem.document_id, ProductionSet.name,
               ProductionSet.render_status, ProductionSet.package_status,
               ProductionSetItem.disposition)
        .join(ProductionSet, ProductionSet.id == ProductionSetItem.production_set_id)
        .where(ProductionSet.status == "locked", ids_match(ProductionSetItem.document_id, ids))
        .order_by(ProductionSet.id)
    )).all():
        locked.setdefault(did, []).append((name, render_status, package_status, disposition))
    now = datetime.now(timezone.utc)
    out = {}
    for doc in docs:
        reason = _refusal(doc, doc.id in members, doc.id in redacted, locked.get(doc.id, []), now)
        if reason:
            out[doc.id] = reason
    return out


def _refusal(doc, member: bool, redacted: bool, locked_sets: list, now) -> str | None:
    if not member:
        return NOT_MEMBER
    if doc.file_type != "email":
        return "Not an email"
    if doc.image_paths and doc.imaged_from != "email":
        return "Its pages came from the source files, not from an email layout"
    if redacted:
        return "Has redactions; its pages are frozen"
    if prep_state(doc.imaging_status, doc.imaging_requested_at, now) == "in_progress":
        return "Pages are already being prepared"
    # Draft sets number nothing yet; packaged sets keep their own rendered
    # pages. A rendering set reads the pages now.
    for name, render_status, _package, _disposition in locked_sets:
        if render_status == "rendering":
            return f"Set '{name}' is rendering; wait for it to finish"
    for name, _render, package_status, _disposition in locked_sets:
        if package_status in _UNLOCKABLE:
            return (f"In locked set '{name}', which isn't packaged: unlock it first "
                    "(its Bates numbers were assigned from these pages)")
    # Packaging (re-packaging too) builds a redacted-in-part item's TEXT from
    # the document's current page words, not from the rendered pages.
    for name, _render, _package, disposition in locked_sets:
        if disposition == "redact_in_part":
            return f"Redacted in part in set '{name}': its produced text is read from these pages"
    return None
