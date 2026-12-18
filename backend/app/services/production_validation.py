"""Pre-lock validation for production sets (P2-3.5). DB-aware.

Adapted from Relativity's staging validation: conflicts are surfaced and
must be resolved or explicitly overridden — never silently produced.
Dispositions are derived live so validation works on draft sets.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Document,
    DocumentTag,
    ProductionSet,
    Redaction,
    RedactionQCDecision,
    Tag,
)
from app.services.sql_arrays import ids_match, strings_match
from app.services.families import is_attachment
from app.services.imaging import STALE_IMAGING, imaging_kind, native_first
from app.services.privilege import effective_disposition, qc_status
from app.services.redacted_metadata import blanked_fields

# Conflicts no override can wave through: lock must wait for them to clear.
# no_images: nothing to render and no native to ship (or the document has
# redactions, which must never go out as an unredacted native).
NON_OVERRIDABLE = frozenset({"needs_pages", "no_images"})
# Informational lines, not conflicts: they don't count toward total.
INFORMATIONAL = frozenset({"auto_native"})


def chosen_native(file_type: str | None, native_path: str | None,
                  native_file_types: list | None) -> bool:
    """The set's native types match the stored file_type (e.g. "xlsx") or its
    category (e.g. "spreadsheet")."""
    chosen = native_file_types or []
    if not chosen or not native_path:
        return False
    from app.schemas import get_file_type
    return file_type in chosen or get_file_type(native_path, 0) in chosen


def native_mode(*, disposition: str, file_type: str | None, native_path: str | None,
                has_images: bool, imaging_status: str | None, redaction_count: int,
                native_file_types: list | None) -> str | None:
    """How a member ships natively: "chosen" (the set's native types),
    "auto" (it can't be imaged, so it goes out natively instead of blocking
    the lock), or None (it's produced as images). Shared by validation and
    lock so what validation shows is what lock snapshots.

    Never "auto" for a document with redactions: an unredacted native must
    not stand in for redacted pages."""
    if disposition != "produce" or not native_path:
        return None
    if chosen_native(file_type, native_path, native_file_types):
        return "chosen"
    if has_images or redaction_count or file_type == "email":
        return None
    probe = type("D", (), dict(image_paths=[], file_type=file_type, native_path=native_path))
    if imaging_kind(probe) is None:
        return "auto"   # no way to image this type
    if imaging_status in ("queued", "running"):
        return None     # being prepared: wait for it
    if imaging_status == "failed" or native_first(probe):
        return "auto"   # conversion failed, or a spreadsheet nobody prepared
    return None


STALLED_ERROR = "preparing stopped without finishing"


def prep_state(imaging_status: str | None, requested_at, now) -> str:
    """Where a document stands in "prepare pages": in_progress, failed, or
    not_started. A job still marked queued/running past STALE_IMAGING died
    without recording a result; it is reported as failed so it can be retried
    (the prepare endpoint re-queues it on the same rule)."""
    if imaging_status in ("queued", "running"):
        if requested_at is None:
            return "in_progress"
        if requested_at.tzinfo is None:
            requested_at = requested_at.replace(tzinfo=timezone.utc)
        return "in_progress" if now - requested_at < STALE_IMAGING else "failed"
    if imaging_status == "failed":
        return "failed"
    return "not_started"


async def compute_conflicts(db: AsyncSession, ps: ProductionSet,
                            doc_ids: list) -> dict:
    out: dict = {"qc_pending": [], "privilege_produce": [], "no_images": [],
                 "received_document": [], "needs_pages": [], "redactions_overridden": [],
                 "attachment_names_redacted": [], "auto_native": [], "total": 0}
    if not doc_ids:
        return out

    doc_rows = (await db.execute(
        select(Document.id, Document.bates_begin,
               Document.privilege_disposition, Document.image_paths,
               Document.source_type, Document.source_party)
        .where(ids_match(Document.id, doc_ids))
    )).all()

    privileged = {r[0] for r in (await db.execute(
        select(DocumentTag.document_id)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Tag.is_privilege.is_(True), ids_match(DocumentTag.document_id, doc_ids))
    )).all()}

    red_rows = (await db.execute(
        select(Redaction.document_id, func.count(Redaction.id),
               func.max(func.coalesce(Redaction.updated_at, Redaction.created_at)))
        .where(ids_match(Redaction.document_id, doc_ids))
        .group_by(Redaction.document_id)
    )).all()
    reds = {r[0]: (r[1], r[2]) for r in red_rows}

    # Imaging state + family, kept out of doc_rows' fixed tuple.
    info = {r[0]: r[1:] for r in (await db.execute(
        select(Document.id, Document.file_type, Document.native_path,
               Document.imaging_status, Document.family_id, Document.header_regions)
        .where(ids_match(Document.id, doc_ids))
    )).all()}
    failed = [did for did, (_ft, _np, st, _fam, _hr) in info.items() if st == "failed"]
    imaging_errors = dict((await db.execute(
        select(Document.id, Document.imaging_error).where(ids_match(Document.id, failed))
    )).all()) if failed else {}
    pending = [did for did, (_ft, _np, st, _fam, _hr) in info.items() if st in ("queued", "running")]
    requested_at = dict((await db.execute(
        select(Document.id, Document.imaging_requested_at).where(ids_match(Document.id, pending))
    )).all()) if pending else {}
    now = datetime.now(timezone.utc)
    families = {fam for (_ft, _np, _st, fam, _hr) in info.values() if fam}
    parents: dict = {}
    if families:
        parents = {bates: (pid, regions) for pid, bates, regions in (await db.execute(
            select(Document.id, Document.bates_begin, Document.header_regions)
            .where(Document.production_id == ps.production_id,
                   strings_match(Document.bates_begin, families),
                   Document.header_regions.is_not(None))
        )).all()}
    names_redacted: set = set()
    if parents:
        parent_reds: dict = {}
        for red in (await db.execute(
            select(Redaction).where(ids_match(Redaction.document_id, [p for p, _ in parents.values()]))
        )).scalars().all():
            parent_reds.setdefault(red.document_id, []).append(red)
        names_redacted = {bates for bates, (pid, regions) in parents.items()
                          if "attachments" in blanked_fields(regions, parent_reds.get(pid, []))}

    latest: dict = {}
    for d in (await db.execute(
        select(RedactionQCDecision)
        .where(ids_match(RedactionQCDecision.document_id, doc_ids))
        .order_by(RedactionQCDecision.document_id,
                  RedactionQCDecision.decided_at.desc(),
                  RedactionQCDecision.id.desc())
    )).scalars().all():
        latest.setdefault(d.document_id, d)

    for did, control, override, image_paths, source_type, source_party in doc_rows:
        count, changed = reds.get(did, (0, None))
        disposition = effective_disposition(
            has_privilege_tag=did in privileged,
            has_redactions=count > 0,
            override=override,
        ) or "produce"
        if disposition == "redact_in_part":
            dec = latest.get(did)
            status = qc_status(
                count,
                (dec.decision, dec.decided_at, dec.redaction_count) if dec else None,
                changed,
            )
            if status != "approved":
                out["qc_pending"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": f"redaction QC is {status}"})
        if did in privileged and disposition == "produce":
            out["privilege_produce"].append({
                "document_id": str(did), "control_number": control,
                "detail": "privilege-tagged document would be produced unredacted"})
        file_type, native_path, imaging_status, family_id, _hr = info.get(
            did, (None, None, None, None, None))
        # Same predicate as lock: what ships natively needs no page images.
        mode = native_mode(
            disposition=disposition, file_type=file_type, native_path=native_path,
            has_images=bool(image_paths), imaging_status=imaging_status,
            redaction_count=count,
            native_file_types=getattr(ps, "native_file_types", None))
        if mode == "auto":
            out["auto_native"].append({
                "document_id": str(did), "control_number": control,
                "detail": _auto_native_detail(native_path, imaging_status,
                                              imaging_errors.get(did))})
        elif disposition != "withhold" and not image_paths and mode is None:
            probe = type("D", (), dict(image_paths=[], file_type=file_type, native_path=native_path))
            if count:
                out["no_images"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": "has redactions but no page images: it can't be produced "
                              "redacted, and won't be produced natively"})
            # (A failed non-email document with a native already went "auto";
            # a failed email stays here so the builder offers a retry.)
            elif imaging_kind(probe) is not None or imaging_status in ("queued", "running"):
                # The builder shows a spinner only for in_progress, and a
                # retry with the reason for failed — never a spinner that
                # outlives the jobs.
                state = prep_state(imaging_status, requested_at.get(did), now)
                entry = {"document_id": str(did), "control_number": control,
                         "detail": "pages must be prepared before lock", "imaging": state}
                if state == "failed":
                    entry["error"] = imaging_errors.get(did) or STALLED_ERROR
                    entry["detail"] = f"preparing pages failed: {entry['error']}"
                out["needs_pages"].append(entry)
            else:
                out["no_images"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": "no page images and no native file to produce"})
        if count and override == "produce":
            out["redactions_overridden"].append({
                "document_id": str(did), "control_number": control,
                "detail": "has redactions but is set to Produce (would ship unredacted)"})
        if (disposition != "withhold" and family_id and is_attachment(control, family_id)
                and family_id in names_redacted):
            out["attachment_names_redacted"].append({
                "document_id": str(did), "control_number": control,
                "detail": "attachment names are redacted on the parent email, "
                          "but this attachment ships its filename"})
        if source_type == "received":
            out["received_document"].append({
                "document_id": str(did), "control_number": control,
                "detail": f"received from {source_party or 'another party'} — "
                          "not part of our collection"})

    out["total"] = sum(len(v) for k, v in out.items()
                       if k != "total" and k not in INFORMATIONAL)
    return out


def _auto_native_detail(native_path: str | None, imaging_status: str | None,
                        imaging_error: str | None) -> str:
    probe = type("D", (), dict(image_paths=[], file_type=None, native_path=native_path))
    if imaging_status == "failed":
        return f"preparing pages failed: {imaging_error or 'unknown error'}"
    if imaging_kind(probe) is None:
        ext = os.path.splitext(native_path or "")[1].lower()
        return f"{ext} files can't be imaged" if ext else "this file type can't be imaged"
    return "spreadsheet; pages not prepared"
