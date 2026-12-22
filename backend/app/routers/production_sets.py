"""Production sets: deliverable volumes with draft->lock Bates assignment (P2-1)."""

import logging
import re
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import and_, delete as sa_delete, func, select, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from app.database import get_db
from app.dependencies import ROLE_RANK, get_accessible_production_ids, get_user_role_for_production
from app.models import (
    Document,
    DocumentDuplicate,
    DocumentTag,
    DuplicateGroup,
    ProductionSet,
    ProductionSetItem,
    Redaction,
    Tag,
    User,
)
from app.routers import imaging as imaging_router
from app.routers.auth import get_current_user
from app.schemas import (
    ProductionSetAddDocuments,
    ProductionSetCreate,
    ProductionSetLockOut,
    ProductionSetLockRequest,
    ProductionSetMemberOut,
    ProductionSetOut,
    ProductionSetInlineImages,
    ProductionSetRemoveDocuments,
    ProductionSetReprepareRequest,
)
from app.services.sql_arrays import ids_match, strings_match
from app.services import tasks
from app.services.audit import log_action
from app.services.designations import combine_designations
from app.services.email_page_check import (
    NOT_MEMBER, annotation_counts, check_email_pages, reprepare_refusals,
)
from app.services.oidc import verify_cloud_tasks_request
from app.services.privilege import effective_disposition
from app.services.production_export import compute_manifest, package_set
from app.services.production_render import finalize_if_complete, render_batch
from app.services.privilege_log import build_set_privilege_log_rows, privilege_log_csv
from app.services.production_validation import (
    INFORMATIONAL, NON_OVERRIDABLE, chosen_native, compute_conflicts,
)
from app.services.page_drift import page_drift, page_drift_message
from app.services.redaction_drift import drift_message, redaction_drift
from app.services.storage import delete_prefix, get_signed_url
from app.services.production_numbering import (
    SORT_KEYS,
    MemberInfo,
    assign_bates,
    order_members,
    pages_for,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["production-sets"])


async def _load_set(
    db: AsyncSession, user: User, set_id: int, require_manager: bool = False,
    for_update: bool = False,
) -> ProductionSet:
    # for_update: lock and unlock hold the set's row until they commit, so a
    # second click waits and then sees the status the first one left.
    ps = await (db.get(ProductionSet, set_id, with_for_update=True) if for_update
                else db.get(ProductionSet, set_id))
    if not ps:
        raise HTTPException(status_code=404, detail="Production set not found")
    accessible = await get_accessible_production_ids(db, user)
    if ps.production_id not in accessible:
        raise HTTPException(status_code=403, detail="Access denied")
    if require_manager:
        role = await get_user_role_for_production(db, user, ps.production_id)
        if ROLE_RANK.get(role, 0) < ROLE_RANK["manager"]:
            raise HTTPException(status_code=403, detail="Manager or higher role required")
    return ps


def _set_out(ps: ProductionSet) -> ProductionSetOut:
    """getattr: fake-session sets may predate the inline-attachment columns."""
    out = ProductionSetOut.model_validate(ps)
    out.omit_inline_attachments = bool(getattr(ps, "omit_inline_attachments", False))
    out.omitted_count = len(getattr(ps, "omitted_items", None) or [])
    out.omit_inline_images = list(getattr(ps, "omit_inline_images", None) or [])
    return out


@router.post("/productions/{production_id}/production-sets",
             response_model=ProductionSetOut, status_code=201)
async def create_production_set(
    production_id: int,
    body: ProductionSetCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    accessible = await get_accessible_production_ids(db, user)
    if production_id not in accessible:
        raise HTTPException(status_code=403, detail="Access denied")
    role = await get_user_role_for_production(db, user, production_id)
    if ROLE_RANK.get(role, 0) < ROLE_RANK["manager"]:
        raise HTTPException(status_code=403, detail="Manager or higher role required")
    if not body.prefix or any(c.isspace() for c in body.prefix):
        raise HTTPException(status_code=422, detail="prefix must be non-empty with no whitespace")
    if body.sort_key not in SORT_KEYS:
        raise HTTPException(status_code=422, detail="invalid sort_key")
    if not (1 <= body.padding <= 12) or body.start_number < 1:
        raise HTTPException(status_code=422, detail="invalid padding or start_number")
    if body.image_format not in ("pdf", "tiff"):
        raise HTTPException(status_code=422, detail="image_format must be 'pdf' or 'tiff'")
    if body.volume_max_mb is not None and body.volume_max_mb < 50:
        raise HTTPException(status_code=422, detail="volume_max_mb must be at least 50")

    dup = (await db.execute(
        select(ProductionSet.id).where(
            ProductionSet.production_id == production_id,
            ProductionSet.name == body.name,
        )
    )).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=409, detail="A production set with this name already exists")

    # Pass every column explicitly: Python-side Column defaults only apply at
    # flush, and the fake-session tests never flush against a real DB.
    ps = ProductionSet(
        production_id=production_id, name=body.name, status="draft",
        prefix=body.prefix, padding=body.padding, start_number=body.start_number,
        sort_key=body.sort_key, designation=body.designation, created_by=user.id,
        render_status="not_started", package_status="not_started",
        image_format=body.image_format,
        native_file_types=list(body.native_file_types or []),
        volume_max_mb=body.volume_max_mb,
        omit_inline_attachments=bool(body.omit_inline_attachments),
        omitted_items=None,
    )
    db.add(ps)
    await db.flush()
    await log_action(db, user, "production_set_created", "production_set", str(ps.id),
                     production_id=production_id,
                     details={"name": body.name, "prefix": body.prefix,
                              "omit_inline_attachments": ps.omit_inline_attachments})
    await db.commit()
    await db.refresh(ps)
    return _set_out(ps)


@router.get("/productions/{production_id}/production-sets",
            response_model=list[ProductionSetOut])
async def list_production_sets(
    production_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    accessible = await get_accessible_production_ids(db, user)
    if production_id not in accessible:
        raise HTTPException(status_code=403, detail="Access denied")
    sets = (await db.execute(
        select(ProductionSet)
        .where(ProductionSet.production_id == production_id)
        .order_by(ProductionSet.created_at, ProductionSet.id)
    )).scalars().all()
    counts: dict[int, int] = {}
    if sets:
        rows = (await db.execute(
            select(ProductionSetItem.production_set_id, func.count(ProductionSetItem.id))
            .where(ProductionSetItem.production_set_id.in_([s.id for s in sets]))
            .group_by(ProductionSetItem.production_set_id)
        )).all()
        counts = {r[0]: r[1] for r in rows}
    spans = await _locked_spans(db, [s.id for s in sets if s.status == "locked"])
    out = []
    for s in sets:
        o = _set_out(s)
        o.doc_count = counts.get(s.id, 0)
        if s.id in spans:
            o.bates_begin, o.bates_end, o.page_count = spans[s.id]
        out.append(o)
    return out


async def _locked_spans(db: AsyncSession, set_ids: list[int]) -> dict:
    """set id -> (first Bates, last Bates, pages) of each locked set, in one
    query: the ends are the first and last items by sort_order (Bates strings
    don't compare as numbers once a number outgrows its padding)."""
    if not set_ids:
        return {}
    span = (
        select(ProductionSetItem.production_set_id.label("set_id"),
               func.min(ProductionSetItem.sort_order).label("lo"),
               func.max(ProductionSetItem.sort_order).label("hi"),
               func.sum(ProductionSetItem.pages).label("pages"))
        .where(ProductionSetItem.production_set_id.in_(set_ids))
        .group_by(ProductionSetItem.production_set_id)
        .subquery()
    )
    first, last = aliased(ProductionSetItem), aliased(ProductionSetItem)
    rows = (await db.execute(
        select(span.c.set_id, first.bates_begin, last.bates_end, span.c.pages)
        .select_from(span)
        .join(first, and_(first.production_set_id == span.c.set_id, first.sort_order == span.c.lo))
        .join(last, and_(last.production_set_id == span.c.set_id, last.sort_order == span.c.hi))
    )).all()
    return {sid: (begin, end, int(pages) if pages is not None else None)
            for sid, begin, end, pages in rows}


@router.get("/production-sets/{set_id}", response_model=ProductionSetOut)
async def get_production_set(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id)
    items = (await db.execute(
        select(ProductionSetItem)
        .where(ProductionSetItem.production_set_id == set_id)
        .order_by(ProductionSetItem.sort_order)
    )).scalars().all()
    out = _set_out(ps)
    out.doc_count = len(items)
    out.rendered_count = sum(1 for i in items if i.output_path)
    if ps.status == "locked" and items:
        out.page_count = sum(i.pages or 0 for i in items)
        out.bates_begin = items[0].bates_begin
        out.bates_end = items[-1].bates_end
    return out


@router.get("/production-sets/{set_id}/documents",
            response_model=list[ProductionSetMemberOut])
async def list_production_set_documents(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The set's documents in production order: a locked set's by the Bates
    numbers lock gave them; a draft's in the order lock will number them
    (families together, by the set's sort key), so a reviewer can step
    through the proposed production as it will go out."""
    ps = await _load_set(db, user, set_id)
    rows = (await db.execute(
        select(ProductionSetItem, Document.bates_begin, Document.family_id,
               Document.custodian, Document.date_sent, Document.date_received)
        .join(Document, Document.id == ProductionSetItem.document_id)
        .where(ProductionSetItem.production_set_id == set_id)
        .order_by(ProductionSetItem.sort_order, Document.bates_begin)
    )).all()
    if ps.status == "draft" and ps.sort_key in SORT_KEYS:
        by_id = {item.document_id: (item, control, *rest) for item, control, *rest in rows}
        order = order_members([
            MemberInfo(document_id=item.document_id, control_number=control or "",
                       family_id=family_id, custodian=custodian,
                       doc_date=date_sent or date_received)
            for item, control, family_id, custodian, date_sent, date_received in rows
        ], ps.sort_key)
        rows = [by_id[m.document_id] for m in order]
    return [
        ProductionSetMemberOut(
            document_id=item.document_id, control_number=control,
            sort_order=item.sort_order, bates_begin=item.bates_begin,
            bates_end=item.bates_end, pages=item.pages,
            disposition=item.disposition, designation=item.designation,
        )
        for item, control, *_rest in rows
    ]


@router.delete("/production-sets/{set_id}")
async def delete_production_set(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True)
    if ps.status != "draft":
        raise HTTPException(status_code=409, detail="Locked production sets cannot be deleted")
    await log_action(db, user, "production_set_deleted", "production_set", str(set_id),
                     production_id=ps.production_id, details={"name": ps.name})
    await db.delete(ps)
    await db.commit()
    return {"ok": True}


@router.post("/production-sets/{set_id}/documents")
async def add_documents(
    set_id: int,
    body: ProductionSetAddDocuments,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True)
    if ps.status != "draft":
        raise HTTPException(status_code=409, detail="Production set is locked")
    if not body.document_ids and body.tag_id is None:
        raise HTTPException(status_code=422, detail="Provide document_ids and/or tag_id")

    explicit = set(body.document_ids or [])
    candidates = set(explicit)
    if body.tag_id is not None:
        tag_rows = (await db.execute(
            select(DocumentTag.document_id)
            .join(Document, Document.id == DocumentTag.document_id)
            .where(DocumentTag.tag_id == body.tag_id,
                   Document.production_id == ps.production_id)
        )).all()
        candidates.update(r[0] for r in tag_rows)

    info_rows = []
    if candidates:
        info_rows = (await db.execute(
            select(Document.id, Document.production_id, Document.family_id,
                   Document.source_type)
            .where(ids_match(Document.id, candidates))
        )).all()
    found = {r[0] for r in info_rows}
    if (explicit - found) or any(r[1] != ps.production_id for r in info_rows):
        raise HTTPException(status_code=422, detail="Documents not found in this matter")

    families_added = 0
    if body.include_families:
        fams = {r[2] for r in info_rows if r[2]}
        if fams:
            fam_rows = (await db.execute(
                select(Document.id)
                .where(Document.production_id == ps.production_id,
                       strings_match(Document.family_id, fams))
            )).all()
            fam_ids = {r[0] for r in fam_rows}
            families_added = len(fam_ids - candidates)
            candidates |= fam_ids

    skipped_received = 0
    if body.exclude_received:
        rec_rows = (await db.execute(
            select(Document.id)
            .where(ids_match(Document.id, candidates),
                   Document.source_type == "received")
        )).all()
        for (rdid,) in rec_rows:
            if rdid not in explicit:
                candidates.discard(rdid)
                skipped_received += 1

    skipped_duplicates = 0
    if body.exclude_duplicates:
        dup_rows = (await db.execute(
            select(DocumentDuplicate.group_id, DocumentDuplicate.document_id,
                   Document.bates_begin)
            .join(DuplicateGroup, DuplicateGroup.id == DocumentDuplicate.group_id)
            .join(Document, Document.id == DocumentDuplicate.document_id)
            .where(DuplicateGroup.production_id == ps.production_id,
                   DuplicateGroup.type == "hash")
        )).all()
        groups: dict[int, list[tuple[str, object]]] = {}
        for gid, did, control in dup_rows:
            groups.setdefault(gid, []).append((control, did))
        for members in groups.values():
            primary = min(members)[1]  # lowest control number wins
            for _, did in members:
                if did in candidates and did != primary and did not in explicit:
                    candidates.discard(did)
                    skipped_duplicates += 1

    existing_rows = (await db.execute(
        select(ProductionSetItem.document_id)
        .where(ProductionSetItem.production_set_id == set_id)
    )).all()
    existing = {r[0] for r in existing_rows}
    to_add = candidates - existing
    for did in sorted(to_add, key=str):
        db.add(ProductionSetItem(production_set_id=set_id, document_id=did))

    summary = {"added": len(to_add), "skipped_existing": len(candidates & existing),
               "skipped_duplicates": skipped_duplicates, "families_added": families_added,
               "skipped_received": skipped_received}
    await log_action(db, user, "production_set_documents_added", "production_set",
                     str(set_id), production_id=ps.production_id, details=summary)
    await db.commit()
    return summary


@router.delete("/production-sets/{set_id}/documents")
async def remove_documents(
    set_id: int,
    body: ProductionSetRemoveDocuments,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True)
    if ps.status != "draft":
        raise HTTPException(status_code=409, detail="Production set is locked")
    await db.execute(
        sa_delete(ProductionSetItem).where(
            ProductionSetItem.production_set_id == set_id,
            ids_match(ProductionSetItem.document_id, body.document_ids),
        )
    )
    await log_action(db, user, "production_set_documents_removed", "production_set",
                     str(set_id), production_id=ps.production_id,
                     details={"document_ids": [str(i) for i in body.document_ids]})
    await db.commit()
    # count of requested ids (fake sessions have no rowcount)
    return {"removed": len(body.document_ids)}


MAX_CHOSEN_IMAGES = 5000


@router.post("/production-sets/{set_id}/omit-inline-images")
async def set_omit_inline_images(
    set_id: int,
    body: ProductionSetInlineImages,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Choose images (by sha256) to leave out at lock whatever their size, or
    unchoose them: a group logo, a person's photo. An attachment with one of
    them is left out where its produced email draws it, under the same rules
    as the small ones (validation lists the candidates as inline_kept).
    Draft sets that leave inline images out only. Holds the set's row, as
    lock does: a pick made while lock runs waits, then finds it locked."""
    ps = await _load_set(db, user, set_id, require_manager=True, for_update=True)
    if ps.status != "draft":
        raise HTTPException(status_code=409, detail="Production set is locked")
    if not getattr(ps, "omit_inline_attachments", False):
        raise HTTPException(status_code=422,
                            detail="This set doesn't leave inline images out")
    before = set(getattr(ps, "omit_inline_images", None) or [])
    picks = set(body.sha256s)
    after = before | picks if body.chosen else before - picks
    if len(after) > MAX_CHOSEN_IMAGES:
        raise HTTPException(status_code=422,
                            detail=f"A set can leave out at most {MAX_CHOSEN_IMAGES} chosen images")
    if after != before:
        ps.omit_inline_images = sorted(after)
        await log_action(db, user, "production_set_inline_images_chosen", "production_set",
                         str(set_id), production_id=ps.production_id,
                         details={"added": sorted(after - before),
                                  "removed": sorted(before - after)})
        await db.commit()
    return {"omit_inline_images": sorted(after)}


@router.get("/production-sets/{set_id}/validation")
async def get_validation(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Relativity-style staging validation: conflicts that must be resolved
    or explicitly overridden before the set can be locked."""
    ps = await _load_set(db, user, set_id)
    items = (await db.execute(
        select(ProductionSetItem)
        .where(ProductionSetItem.production_set_id == set_id)
    )).scalars().all()
    return await compute_conflicts(db, ps, [i.document_id for i in items])


@router.post("/production-sets/{set_id}/lock", response_model=ProductionSetLockOut)
async def lock_production_set(
    set_id: int,
    body: ProductionSetLockRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True, for_update=True)
    if ps.status != "draft":
        raise HTTPException(status_code=409, detail="Production set is already locked")

    items = (await db.execute(
        select(ProductionSetItem).where(ProductionSetItem.production_set_id == set_id)
    )).scalars().all()
    if not items:
        raise HTTPException(status_code=422, detail="Cannot lock an empty production set")
    doc_ids = [i.document_id for i in items]

    conflicts = await compute_conflicts(db, ps, doc_ids)
    blocking = sum(len(conflicts.get(k) or []) for k in NON_OVERRIDABLE)
    if blocking:
        parts = []
        if conflicts.get("needs_pages"):
            n = len(conflicts["needs_pages"])
            parts.append(f"Prepare pages for {n} document{'' if n == 1 else 's'} before locking")
        if conflicts.get("no_images"):
            n = len(conflicts["no_images"])
            parts.append(f"{n} document{' has' if n == 1 else 's have'} no page images "
                         "and can't be produced natively")
        raise HTTPException(status_code=409, detail="; ".join(parts))
    # Attachments whose images are drawn inside their produced email, when
    # the set leaves those out: validation's own list (inline_omissions), so
    # the preview and the lock can't disagree.
    omit = bool(getattr(ps, "omit_inline_attachments", False))
    omitted = ([{k: c.get(k) for k in ("document_id", "control_number", "parent_control_number")}
                for c in conflicts.get("inline_omitted") or []] if omit else [])
    omitted_ids = {c["document_id"] for c in omitted}
    if all(str(i.document_id) in omitted_ids for i in items):
        raise HTTPException(status_code=422, detail="Nothing would be left to produce")
    if conflicts["total"]:
        counts = {k: len(v) for k, v in conflicts.items()
                  if k != "total" and k not in INFORMATIONAL}
        if not (body and body.override_conflicts):
            summary = ", ".join(f"{k}={v}" for k, v in counts.items())
            raise HTTPException(
                status_code=409,
                detail=f"Validation conflicts: {summary}. Resolve them or lock with override_conflicts.")
        ps.conflicts_overridden_by = user.id
        ps.conflicts_overridden_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await log_action(db, user, "production_set_conflicts_overridden",
                         "production_set", str(set_id),
                         production_id=ps.production_id,
                         details={**counts, "total": conflicts["total"]})

    doc_rows = (await db.execute(
        select(Document.id, Document.bates_begin, Document.family_id,
               Document.custodian, Document.date_sent, Document.date_received,
               Document.page_count, Document.privilege_disposition,
               Document.file_type, Document.native_path)
        .where(ids_match(Document.id, doc_ids))
    )).all()

    priv_rows = (await db.execute(
        select(DocumentTag.document_id)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Tag.is_privilege.is_(True), ids_match(DocumentTag.document_id, doc_ids))
    )).all()
    privileged = {r[0] for r in priv_rows}

    designation_rows = (await db.execute(
        select(DocumentTag.document_id, Tag.id, Tag.designation)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Tag.designation.is_not(None), ids_match(DocumentTag.document_id, doc_ids))
    )).all()
    tag_designations: dict = {}
    for did, tag_id, text in designation_rows:
        tag_designations.setdefault(did, []).append((tag_id, text))

    red_rows = (await db.execute(
        select(Redaction.document_id, func.count(Redaction.id))
        .where(ids_match(Redaction.document_id, doc_ids))
        .group_by(Redaction.document_id)
    )).all()
    red_counts = {r[0]: r[1] for r in red_rows}

    auto_native = {c["document_id"] for c in conflicts.get("auto_native") or []}
    members: list[MemberInfo] = []
    meta: dict = {}  # document_id -> (disposition, pages, produce_native)
    for (did, control, family_id, custodian, date_sent, date_received,
         page_count, override, file_type, native_path) in doc_rows:
        if str(did) in omitted_ids:
            continue
        disposition = effective_disposition(
            has_privilege_tag=did in privileged,
            has_redactions=red_counts.get(did, 0) > 0,
            override=override,
        ) or "produce"
        # Native production: produce-disposition docs of the set's chosen file
        # types ship as native files, and so does anything validation found
        # can't be imaged (never one with redactions); their image
        # counterpart is one slip-sheet.
        produce_native = bool(
            disposition == "produce" and native_path
            and (chosen_native(file_type, native_path, ps.native_file_types)
                 or str(did) in auto_native)
        )
        pages = 1 if produce_native else pages_for(disposition, page_count or 1)
        meta[did] = (disposition, pages, produce_native)
        members.append(MemberInfo(
            document_id=did, control_number=control, family_id=family_id,
            custodian=custodian, doc_date=date_sent or date_received,
        ))

    ordered = order_members(members, ps.sort_key)
    assignments = assign_bates(
        [(m.document_id, meta[m.document_id][1]) for m in ordered],
        ps.prefix, ps.padding, ps.start_number,
    )
    if not assignments:
        raise HTTPException(status_code=422, detail="Nothing would be left to produce")
    items_by_doc = {i.document_id: i for i in items}
    for did, sort_order, begin, end in assignments:
        item = items_by_doc[did]
        item.sort_order = sort_order
        item.bates_begin = begin
        item.bates_end = end
        item.disposition, item.pages, item.produce_native = meta[did]
        # Snapshot for render: redactions that change after lock are refused.
        item.redaction_count = red_counts.get(did, 0)
        # None falls back to the set's default designation when rendering.
        item.designation = combine_designations(tag_designations.get(did, []))

    # Left out: no longer members (as if removed), recorded for unlock.
    left_out = [i.document_id for i in items if str(i.document_id) in omitted_ids]
    if left_out:
        await db.execute(
            sa_delete(ProductionSetItem).where(
                ProductionSetItem.production_set_id == set_id,
                ids_match(ProductionSetItem.document_id, left_out),
            )
        )
    ps.omitted_items = omitted if omit else None

    ps.status = "locked"
    ps.locked_by = user.id
    ps.locked_at = datetime.now(timezone.utc).replace(tzinfo=None)

    summary = {
        "doc_count": len(assignments),
        "page_count": sum(meta[did][1] for did, *_ in assignments),
        "bates_begin": assignments[0][2],
        "bates_end": assignments[-1][3],
        "omitted_count": len(omitted),
    }
    await log_action(db, user, "production_set_locked", "production_set", str(set_id),
                     production_id=ps.production_id,
                     details={**summary,
                              "omitted_document_ids": [c["document_id"] for c in omitted]})
    await db.commit()
    return ProductionSetLockOut(**summary)


RENDER_BATCH_SIZE = 25


@router.post("/production-sets/{set_id}/render")
async def render_production_set(
    set_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True)
    if ps.status != "locked":
        raise HTTPException(status_code=409, detail="Production set must be locked before rendering")
    if ps.render_status == "rendering":
        raise HTTPException(status_code=409, detail="Render already in progress")

    items = (await db.execute(
        select(ProductionSetItem)
        .where(ProductionSetItem.production_set_id == set_id)
        .order_by(ProductionSetItem.sort_order)
    )).scalars().all()
    drifted = await redaction_drift(db, ps, items)
    if drifted:
        raise HTTPException(status_code=409, detail=drift_message(drifted))
    # Bates were numbered from the pages at lock; re-prepared pages would
    # come out mis-stamped (even in a packaged set, re-rendered).
    paged = await page_drift(db, items, locked_at=getattr(ps, "locked_at", None))
    if paged:
        raise HTTPException(status_code=409, detail=page_drift_message(paged))
    doc_ids = [i.document_id for i in items]
    if not doc_ids:
        raise HTTPException(status_code=422, detail="Production set has no members")

    # Re-render semantics: clear prior artifact markers, then rebuild all.
    await db.execute(
        sa_update(ProductionSetItem)
        .where(ProductionSetItem.production_set_id == set_id)
        .values(output_path=None)
    )
    ps.render_status = "rendering"
    ps.render_error = None
    ps.rendered_at = None
    batches = [doc_ids[i:i + RENDER_BATCH_SIZE]
               for i in range(0, len(doc_ids), RENDER_BATCH_SIZE)]
    await log_action(db, user, "production_set_render_started", "production_set",
                     str(set_id), production_id=ps.production_id,
                     details={"documents": len(doc_ids), "batches": len(batches)})
    await db.commit()

    if tasks.is_configured():
        for batch in batches:
            tasks.enqueue_render_batch(set_id, [str(d) for d in batch])
    else:
        background_tasks.add_task(_render_inline, set_id, batches)
    return {"documents": len(doc_ids), "batches": len(batches)}


async def _render_inline(set_id: int, batches):
    """Dev fallback: run all batches in-process on a fresh session."""
    from app.database import async_session

    async with async_session() as db:
        for batch in batches:
            await render_batch(db, set_id, batch)
        await finalize_if_complete(db, set_id)


@router.post("/production-sets/{set_id}/unlock", response_model=ProductionSetOut)
async def unlock_production_set(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Back to draft: releases the Bates numbers and discards rendered pages.
    Refused once packaged — a packaged volume may have been delivered."""
    ps = await _load_set(db, user, set_id, require_manager=True, for_update=True)
    if ps.status != "locked":
        raise HTTPException(status_code=409, detail="Production set is not locked")
    if ps.package_status not in (None, "not_started", "error"):
        raise HTTPException(status_code=409,
                            detail="This set has been packaged; build a new set instead")
    if ps.render_status == "rendering":
        raise HTTPException(status_code=409, detail="Render in progress; wait for it to finish")

    items = (await db.execute(
        select(ProductionSetItem).where(ProductionSetItem.production_set_id == set_id)
        .order_by(ProductionSetItem.sort_order)
    )).scalars().all()
    released = ({"begin": items[0].bates_begin, "end": items[-1].bates_end}
                if items and items[0].bates_begin else None)
    for item in items:
        for field in ("sort_order", "bates_begin", "bates_end", "pages", "disposition",
                      "designation", "redaction_count", "output_path"):
            setattr(item, field, None)
        item.produce_native = False
    # Members lock left out (inline attachments) are members again.
    restored = await _restore_omitted(db, ps, {i.document_id for i in items})
    ps.omitted_items = None
    ps.status = "draft"
    ps.locked_by = ps.locked_at = None
    ps.render_status, ps.render_error, ps.rendered_at = "not_started", None, None
    ps.package_status, ps.package_error = "not_started", None
    ps.conflicts_overridden_by = ps.conflicts_overridden_at = None
    await log_action(db, user, "production_set_unlocked", "production_set", str(set_id),
                     production_id=ps.production_id,
                     details={"released": released, "restored": len(restored)})
    await db.commit()
    try:
        delete_prefix(f"productions/{ps.production_id}/production_sets/{set_id}/")
    except Exception:
        # Orphaned under the set's prefix; re-render overwrites by Bates name.
        logger.exception("Could not delete rendered files for set %s", set_id)
    return await get_production_set(set_id, db=db, user=user)


async def _restore_omitted(db: AsyncSession, ps: ProductionSet, current: set) -> list:
    """Re-add, as draft members, the documents lock left out: those that
    still exist in the matter and aren't members already."""
    ids = []
    for entry in getattr(ps, "omitted_items", None) or []:
        try:
            ids.append(UUID(str(entry.get("document_id"))))
        except (AttributeError, ValueError):
            continue
    ids = [i for i in dict.fromkeys(ids) if i not in current]
    if not ids:
        return []
    found = {did for (did,) in (await db.execute(
        select(Document.id)
        .where(ids_match(Document.id, ids), Document.production_id == ps.production_id)
    )).all()}
    restored = [i for i in ids if i in found]
    for did in restored:
        db.add(ProductionSetItem(production_set_id=ps.id, document_id=did))
    return restored


@router.post("/production-sets/render-batch")
async def render_batch_handler(
    body: dict,
    db: AsyncSession = Depends(get_db),
    _verified: None = Depends(verify_cloud_tasks_request),
):
    """Cloud Tasks worker endpoint — renders one batch of set documents.

    Always returns 200; render failures land in render_status='error'
    (Cloud Tasks retries non-2xx, which would loop a deterministic failure).
    """
    set_id = body.get("set_id")
    document_ids = body.get("document_ids")
    if set_id is None or not document_ids:
        raise HTTPException(status_code=400, detail="Missing required fields")
    n = await render_batch(db, int(set_id), [UUID(d) for d in document_ids])
    await finalize_if_complete(db, int(set_id))
    return {"rendered": n}


@router.get("/production-sets/{set_id}/documents/{document_id}/pdf")
async def get_produced_pdf(
    set_id: int,
    document_id: UUID,
    link: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id)
    items = (await db.execute(
        select(ProductionSetItem).where(
            ProductionSetItem.production_set_id == set_id,
            ProductionSetItem.document_id == document_id,
        )
    )).scalars().all()
    if ps.image_format == "tiff":
        raise HTTPException(status_code=409, detail="TIFF production — spot-check via the package")
    if not items or not items[0].output_path:
        raise HTTPException(status_code=404, detail="Rendered output not found")
    item = items[0]
    url = get_signed_url(
        item.output_path,
        response_disposition=f'attachment; filename="{item.bates_begin}.pdf"',
    )
    if link:
        return {"url": url}
    return RedirectResponse(url, status_code=307)


@router.get("/production-sets/{set_id}/privilege-log")
async def get_set_privilege_log(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """The privilege log to serve with this production: its withheld and
    redacted members, keyed by their produced Bates numbers."""
    ps = await _load_set(db, user, set_id)
    return await build_set_privilege_log_rows(db, ps)


@router.get("/production-sets/{set_id}/privilege-log/csv")
async def export_set_privilege_log_csv(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id)
    rows = await build_set_privilege_log_rows(db, ps)
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", ps.prefix or "production").strip("_") or "production"
    return Response(
        content=privilege_log_csv(rows, produced=True),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="privilege_log_{name}.csv"'},
    )


@router.get("/production-sets/{set_id}/manifest")
async def get_manifest(
    set_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id)
    if ps.status != "locked":
        raise HTTPException(status_code=409, detail="Production set must be locked")
    items = (await db.execute(
        select(ProductionSetItem)
        .where(ProductionSetItem.production_set_id == set_id)
        .order_by(ProductionSetItem.sort_order)
    )).scalars().all()
    return compute_manifest(ps, items)


@router.post("/production-sets/{set_id}/package")
async def package_production_set(
    set_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ps = await _load_set(db, user, set_id, require_manager=True)
    if ps.status != "locked" or ps.render_status != "rendered":
        raise HTTPException(status_code=409, detail="Production set must be rendered before packaging")
    if ps.package_status == "packaging":
        raise HTTPException(status_code=409, detail="Packaging already in progress")
    # Text and load-file fields are rebuilt from the current redactions, so a
    # box changed after render would let its words out next to burned pages.
    set_items = (await db.execute(
        select(ProductionSetItem).where(ProductionSetItem.production_set_id == set_id)
    )).scalars().all()
    drifted = await redaction_drift(db, ps, set_items)
    if drifted:
        raise HTTPException(status_code=409, detail=drift_message(drifted))
    count = (await db.execute(
        select(func.count(ProductionSetItem.id))
        .where(ProductionSetItem.production_set_id == set_id)
    )).scalar() or 0
    ps.package_status = "packaging"
    ps.package_error = None
    ps.package_path = None
    ps.packaged_at = None
    await log_action(db, user, "production_set_package_started", "production_set",
                     str(set_id), production_id=ps.production_id,
                     details={"documents": count})
    await db.commit()
    if tasks.is_configured():
        tasks.enqueue_package(set_id)
    else:
        background_tasks.add_task(_package_inline, set_id)
    return {"documents": count}


async def _package_inline(set_id: int):
    """Dev fallback: package in-process on a fresh session."""
    from app.database import async_session

    async with async_session() as db:
        await package_set(db, set_id)


@router.post("/production-sets/package-worker")
async def package_worker_handler(
    body: dict,
    db: AsyncSession = Depends(get_db),
    _verified: None = Depends(verify_cloud_tasks_request),
):
    """Cloud Tasks worker — packages one set. Always 200; failures land in
    package_status='error' (non-2xx would loop a deterministic failure)."""
    set_id = body.get("set_id")
    if set_id is None:
        raise HTTPException(status_code=400, detail="set_id required")
    await package_set(db, int(set_id))
    return {"ok": True}


@router.get("/production-sets/{set_id}/package")
async def download_package(
    set_id: int,
    link: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """307 to a signed URL, or with ?link=1 the URL as JSON. The browser must
    navigate to it: a fetch() can't follow the redirect cross-origin to
    Storage, and a multi-GB package can't be held in page memory."""
    ps = await _load_set(db, user, set_id)
    if ps.package_status != "packaged" or not ps.package_path:
        raise HTTPException(status_code=404, detail="Package not available")
    url = get_signed_url(
        ps.package_path,
        response_disposition=f'attachment; filename="{ps.prefix}_production.zip"',
    )
    if link:
        return {"url": url}
    return RedirectResponse(url, status_code=307)


@router.post("/production-sets/{set_id}/check-email-pages")
async def check_set_email_pages(
    set_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=0, le=200),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Lay the set's prepared emails out again and list those whose page
    count would change. A chunk per call (time-boxed): ask again from
    next_offset until it is null. limit=0 reports only imaging progress."""
    ps = await _load_set(db, user, set_id, require_manager=True)
    return await check_email_pages(db, ps, offset, limit)


@router.post("/production-sets/{set_id}/reprepare-pages")
async def reprepare_set_email_pages(
    set_id: int,
    body: ProductionSetReprepareRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Replace members' email page images with a fresh layout. The set's own
    rendered pages and package are untouched; a new set produces the
    corrected pages."""
    ps = await _load_set(db, user, set_id, require_manager=True)
    ids = list(dict.fromkeys(body.document_ids))
    docs = (await db.execute(
        select(Document)
        .options(load_only(Document.id, Document.production_id, Document.bates_begin,
                           Document.file_type, Document.image_paths, Document.imaged_from,
                           Document.imaging_status, Document.imaging_requested_at))
        # Another matter's documents read as unknown: no control number back.
        .where(ids_match(Document.id, ids), Document.production_id == ps.production_id)
    )).scalars().all()
    refusals = await reprepare_refusals(db, ps, docs)
    found = {d.id for d in docs}
    refused = [{"document_id": str(i), "control_number": None, "reason": NOT_MEMBER}
               for i in ids if i not in found]
    refused += [{"document_id": str(d.id), "control_number": d.bates_begin, "reason": refusals[d.id]}
                for d in docs if d.id in refusals]
    allowed = [d for d in docs if d.id not in refusals]
    # Notes stay on their old page numbers: record how many each one strands.
    notes = await annotation_counts(db, [d.id for d in allowed])
    audited = []
    for doc in allowed:
        audited.append({"id": str(doc.id), "control": doc.bates_begin,
                        "pages_before": len(doc.image_paths or []),
                        "annotations": notes.get(doc.id, 0)})
        # page_count stays until imaging replaces it: render's page-drift
        # guard compares it with what each set locked.
        doc.image_paths, doc.ocr_paths = [], []
        doc.header_regions = doc.imaged_from = doc.inline_drawn = doc.inline_replaced = None
        imaging_router._queue(doc)
    await log_action(db, user, "production_set_pages_reprepared", "production_set", str(set_id),
                     production_id=ps.production_id,
                     details={"queued": len(allowed), "refused": len(refused), "documents": audited})
    # Commit before dispatch: the worker must see the queued rows.
    await db.commit()
    queued, failed_to_start = len(allowed), 0
    if allowed:
        try:
            await imaging_router._dispatch([str(d.id) for d in allowed], user.id)
        except Exception as e:
            # Don't leave them queued with no task; a retry re-queues them.
            logger.exception("Could not dispatch imaging for %d documents", len(allowed))
            for doc in allowed:
                doc.imaging_status = "failed"
                doc.imaging_error = f"could not start: {e}"[:500]
            await db.commit()
            queued, failed_to_start = 0, len(allowed)
    return {"queued": queued, "refused": refused, "failed_to_start": failed_to_start}
