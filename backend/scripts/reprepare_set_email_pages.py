"""One-off maintenance: re-prepare the bloated email pages of one locked,
packaged production set.

Emails laid out before #151 could draw runs of whitespace-only lines as whole
pages. This lays every prepared email of the set out again with the current
renderer. Only if exactly <expected> emails now need FEWER pages, none needs
more, none fails to lay out, and every one of them was produced in full, has
no redactions, isn't being imaged and sits in no other locked set that could
still be re-rendered, are their pages cleared and the documents queued for
imaging on the worker, as "Prepare pages" does. Anything else: no writes.

The set's own deliverables (its rendered pages and package) are stored under
its own prefix and are not touched. If creating a task fails, the documents not
yet queued get their pages back (no task exists for them).

Run by .github/workflows/reprepare-email-pages.yml with the API service's
configuration. The repository is public: this prints counts only.

Usage: python reprepare_set_email_pages.py <production_set_id> <expected>
       python reprepare_set_email_pages.py <production_set_id> --dated
"""

import asyncio
from collections import Counter
import multiprocessing
import logging
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, or_, select  # noqa: E402
from sqlalchemy.orm import undefer  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import Annotation, AuditLog, Document, ProductionSet, ProductionSetItem, Redaction  # noqa: E402
from app.services import tasks  # noqa: E402
from app.services.email_pages import render_email_pages  # noqa: E402

STALE_IMAGING = timedelta(minutes=35)  # app.services.imaging.STALE_IMAGING
RENDER_FIELDS = ("email_from", "email_to", "email_cc", "email_bcc", "email_subject",
                 "date_sent", "date_received", "email_body_html", "text_content")
CHUNK = 100


class Abort(Exception):
    """A safety check failed: nothing was written."""


def gate(ok: bool, why: str) -> None:
    if not ok:
        raise Abort(why)


def _quiet() -> None:
    logging.disable(logging.CRITICAL)
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)  # MuPDF echoes fragments of the email
    fitz.TOOLS.mupdf_display_warnings(False)


def _page_count(job):
    snapshot, names = job
    try:
        return render_email_pages(SimpleNamespace(**snapshot), names).page_count
    except Exception:
        return None


def fmt_counts(c) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(c.items())) or "none"


def _now():
    return datetime.now(timezone.utc)


def _in_progress(doc) -> bool:
    if doc.imaging_status not in ("queued", "running"):
        return False
    at = doc.imaging_requested_at
    if at is None:
        return True
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return _now() - at < STALE_IMAGING


async def _candidates(set_id: int):
    async with async_session() as db:
        ps = await db.get(ProductionSet, set_id)
        gate(ps is not None, "no such production set")
        gate(ps.status == "locked" and ps.render_status == "rendered"
             and ps.package_status == "packaged", "set is not locked, rendered and packaged")
        rows = (await db.execute(
            select(ProductionSetItem.document_id, ProductionSetItem.disposition,
                   ProductionSetItem.produce_native,
                   func.jsonb_array_length(Document.image_paths))
            .join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id == set_id,
                   Document.file_type == "email", Document.imaged_from == "email",
                   func.jsonb_array_length(Document.image_paths) > 0)
            .order_by(Document.bates_begin)
        )).all()
        info = {"production_id": ps.production_id, "actor": ps.locked_by or ps.created_by}
        return info, rows


async def _load_chunk(production_id: int, ids: list):
    """Snapshots of what the renderer reads, plus each email's attachment
    names (the same query image_document uses), read in one short session."""
    async with async_session() as db:
        docs = (await db.execute(
            select(Document).where(Document.id.in_(ids))
            .options(undefer(Document.email_body_html))
        )).scalars().all()
        fams = sorted({d.family_id for d in docs if d.family_id})
        members: dict = {}
        if fams:
            for fam, did, name in (await db.execute(
                select(Document.family_id, Document.id, Document.file_name)
                .where(Document.production_id == production_id,
                       Document.family_id.in_(fams))
                .order_by(Document.bates_begin)
            )).all():
                members.setdefault(fam, []).append((did, name))
        jobs = {}
        for d in docs:
            names = [n for did, n in members.get(d.family_id, []) if did != d.id and n] \
                if d.family_id else []
            jobs[d.id] = ({f: getattr(d, f) for f in RENDER_FIELDS}, names)
        return jobs


async def main(set_id: int, expected: int) -> None:
    gate(tasks.is_configured(), "Cloud Tasks is not configured")
    info, rows = await _candidates(set_id)
    print(f"prepared emails in the set: {len(rows)}")

    meta = {did: (disp, native, pages) for did, disp, native, pages in rows}
    ids = list(meta)
    fewer, more, errors = [], 0, 0
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2, initializer=_quiet,
                             mp_context=multiprocessing.get_context("spawn")) as pool:
        for k in range(0, len(ids), CHUNK):
            chunk = ids[k:k + CHUNK]
            jobs = await _load_chunk(info["production_id"], chunk)
            gate(len(jobs) == len(chunk), "documents changed while checking")
            counts = list(pool.map(_page_count, [jobs[i] for i in chunk]))
            for did, new in zip(chunk, counts):
                old = meta[did][2]
                if new is None:
                    errors += 1
                elif new < old:
                    fewer.append((did, old, new))
                elif new > old:
                    more += 1
            print(f"checked {min(k + CHUNK, len(ids))}/{len(ids)}", flush=True)
    print(f"same: {len(ids) - len(fewer) - more - errors}; fewer pages now: {len(fewer)}; "
          f"more: {more}; could not lay out: {errors}")

    gate(errors == 0, "some emails could not be laid out")
    gate(more == 0, "some emails would need more pages")
    gate(len(fewer) == expected, f"expected {expected} emails to shrink, found {len(fewer)}")
    gate(all(meta[d][0] == "produce" and not meta[d][1] for d, _, _ in fewer),
         "some of them were not produced in full as images")
    await reprepare(set_id, info, fewer, "pages laid out before #151 included whitespace-only pages")


async def main_dated(set_id: int) -> None:
    """--dated: re-prepare the set's produced emails whose date_sent the
    restore job (restore_pst_email_dates.py) filled after they were imaged,
    so their header shows the Date line. Page counts may grow by a line's
    worth; the set's own package is stored separately and is not touched."""
    gate(tasks.is_configured(), "Cloud Tasks is not configured")
    info, rows = await _candidates(set_id)
    async with async_session() as db:
        entry = (await db.execute(
            select(AuditLog).where(AuditLog.production_id == info["production_id"],
                                   AuditLog.action == "documents_email_dates_restored")
            .order_by(AuditLog.id.desc()).limit(1)
        )).scalar_one_or_none()
        gate(entry is not None, "no date restore has run for this production")
        restored = {d["id"] for d in entry.details.get("documents") or []}
        gate(bool(entry.details.get("restored_at")), "the restore entry has no time")
        restored_at = datetime.fromisoformat(entry.details["restored_at"])
        requested = dict((await db.execute(
            select(Document.id, Document.imaging_requested_at)
            .where(Document.id.in_([did for did, *_ in rows]))
        )).all()) if rows else {}

    def before_restore(did) -> bool:
        # Pages made before the dates were written. A document re-prepared
        # since has a later request time; one whose old pages an undo put back
        # gets its old request time back, so a rerun picks it up again.
        at = requested.get(did)
        if at is None:
            return True
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return at < restored_at

    dated = [(did, disp, native, pages) for did, disp, native, pages in rows
             if str(did) in restored and before_restore(did)]
    picked = [r for r in dated if r[1] == "produce" and not r[2]]
    print(f"prepared emails in the set: {len(rows)}; dated by the restore since imaging: "
          f"{len(dated)}; produced in full as images: {len(picked)}; skipped "
          f"{fmt_counts(Counter(r[1] + ('/native' if r[2] else '') for r in dated if r not in picked))}")
    gate(len(picked) > 0, "nothing to re-prepare")
    meta = {did: pages for did, _, _, pages in picked}
    ids = list(meta)
    out, errors = [], 0
    with ProcessPoolExecutor(max_workers=os.cpu_count() or 2, initializer=_quiet,
                             mp_context=multiprocessing.get_context("spawn")) as pool:
        for k in range(0, len(ids), CHUNK):
            chunk = ids[k:k + CHUNK]
            jobs = await _load_chunk(info["production_id"], chunk)
            gate(len(jobs) == len(chunk), "documents changed while checking")
            gate(all(jobs[i][0]["date_sent"] is not None for i in chunk), "a date is missing")
            for did, new in zip(chunk, pool.map(_page_count, [jobs[i] for i in chunk])):
                if new is None:
                    errors += 1
                else:
                    out.append((did, meta[did], new))
    grew = sum(1 for _, old, new in out if new > old)
    print(f"laid out: {len(out)}; pages grow on {grew}; could not lay out: {errors}")
    async with async_session() as db:
        notes = (await db.execute(
            select(func.count(Annotation.id), func.count(func.distinct(Annotation.document_id)))
            .where(Annotation.document_id.in_(ids))
        )).one()
    # Reviewer notes are pinned to a page and a spot on it; a re-layout can move
    # the text under them. Reported, not blocked (notes are internal work product).
    print(f"reviewer notes on these emails' pages: {notes[0]} (on {notes[1]} emails)")
    gate(errors == 0, "some emails could not be laid out")
    await reprepare(set_id, info, out, "date_sent restored after the pages were made; "
                                       "re-prepared so the header shows the date")


async def reprepare(set_id: int, info: dict, fewer: list, reason: str) -> None:
    ids = [d for d, _, _ in fewer]
    before = {d: (old, new) for d, old, new in fewer}
    async with async_session() as db:
        docs = (await db.execute(
            select(Document).where(Document.id.in_(ids)).with_for_update()
        )).scalars().all()
        gate(len(docs) == len(ids), "documents changed")
        redacted = (await db.execute(
            select(func.count(Redaction.id)).where(Redaction.document_id.in_(ids))
        )).scalar() or 0
        gate(redacted == 0, "some have redactions")
        blocking = (await db.execute(
            select(func.count(ProductionSetItem.id))
            .join(ProductionSet, ProductionSet.id == ProductionSetItem.production_set_id)
            .where(ProductionSetItem.document_id.in_(ids),
                   ProductionSet.status == "locked",
                   or_(ProductionSet.render_status == "rendering",
                       ProductionSet.package_status.is_(None),
                       ProductionSet.package_status.in_(("not_started", "error"))))
        )).scalar() or 0
        gate(blocking == 0, "some are in a locked set that isn't packaged, or one that is rendering")
        for doc in docs:
            gate(doc.file_type == "email" and doc.imaged_from == "email"
                 and len(doc.image_paths or []) == before[doc.id][0],
                 "pages changed while checking")
            gate(not _in_progress(doc), "some are already being prepared")

        saved = {}
        now = _now()
        for doc in docs:
            saved[doc.id] = (doc.image_paths, doc.ocr_paths, doc.header_regions, doc.imaged_from,
                             doc.imaging_status, doc.imaging_error, doc.imaging_requested_at)
            doc.image_paths, doc.ocr_paths = [], []
            doc.header_regions, doc.imaged_from = None, None
            doc.imaging_status, doc.imaging_error, doc.imaging_requested_at = "queued", None, now
        db.add(AuditLog(
            user_id=info["actor"], user_email="maintenance-script",
            action="production_set_pages_reprepared", resource_type="production_set",
            resource_id=str(set_id), production_id=info["production_id"],
            details={
                "queued": len(docs),
                "run_by": "one-off maintenance job, not an in-app action (user_id is the "
                          "set's locker only because the column requires a user)",
                "reason": reason,
                "documents": [{"id": str(d.id), "control": d.bates_begin,
                               "pages_before": before[d.id][0], "pages_expected": before[d.id][1]}
                              for d in sorted(docs, key=lambda x: x.bates_begin)],
            },
        ))
        await db.commit()
        print(f"cleared and queued: {len(docs)}", flush=True)

        # One task per document, so a failure leaves a clean split: everything
        # already queued will be imaged; nothing else has a task, so it can
        # safely get its old pages back.
        queued = 0
        failure = None
        for doc in docs:
            try:
                await asyncio.to_thread(tasks.enqueue_imaging, [str(doc.id)], None)
                queued += 1
            except Exception as e:
                failure = type(e).__name__
                break
        print(f"tasks created: {queued}/{len(docs)}", flush=True)
        if failure is None:
            return
        # The one whose enqueue raised may still have got a task (e.g. a
        # timeout after the server accepted it): it stays page-less and
        # failed, like a failed "Prepare pages", and is retried from the app.
        failed = docs[queued]
        failed.imaging_status = "failed"
        failed.imaging_error = f"could not start: {failure}"
        for doc in docs[queued + 1:]:
            (doc.image_paths, doc.ocr_paths, doc.header_regions, doc.imaged_from,
             doc.imaging_status, doc.imaging_error, doc.imaging_requested_at) = saved[doc.id]
        restored = len(docs) - queued - 1
        db.add(AuditLog(
            user_id=info["actor"], user_email="maintenance-script",
            action="production_set_pages_reprepare_undone", resource_type="production_set",
            resource_id=str(set_id), production_id=info["production_id"],
            details={"restored": restored, "queued": queued, "failed": str(failed.id),
                     "error": failure},
        ))
        await db.commit()
        raise Abort(f"could not create imaging tasks ({failure}); "
                    f"{queued} queued, 1 failed, {restored} restored")


if __name__ == "__main__":
    _quiet()
    try:
        if sys.argv[2] == "--dated":
            asyncio.run(main_dated(int(sys.argv[1])))
        else:
            asyncio.run(main(int(sys.argv[1]), int(sys.argv[2])))
    except Abort as e:
        print(f"STOPPED: {e}")
        sys.exit(1)
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(1)
    print("done")
