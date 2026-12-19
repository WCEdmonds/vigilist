"""Image documents on demand so they can be redacted (and produced as images).

Emails and email attachments are ingested without page images. This turns an
email (laid out by email_pages), a PDF native, an image native, or a Word /
PowerPoint / Excel native (converted to PDF by LibreOffice) into page
JPEGs plus word sidecars, stored exactly like an ingested PDF's pages
(ingest_pdf.upload_page_assets), so redaction, burn-in and produced text work
the same way for them.

Pages are frozen once a document has a redaction: re-imaging could move the
content under existing boxes, so it is refused.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal, NamedTuple
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import undefer

from app.models import Document, Redaction
from app.services.email_images import Attachment, is_image_name
from app.services.email_pages import render_email_pages
from app.services.ingest_pdf import iter_pdf_pages, upload_page_assets
from app.services.office_convert import OFFICE_EXTS, SPREADSHEET_EXTS, check_page_count, convert_to_pdf
from app.services.sql_arrays import strings_match
from app.services.storage import get_download_bytes

logger = logging.getLogger(__name__)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}
# A queued/running job older than this is dead and may be claimed again
# (Cloud Tasks' dispatch deadline is 30 minutes). Running jobs are timed
# from when a worker claimed them, not from when they were queued.
STALE_IMAGING = timedelta(minutes=35)
Kind = Literal["email", "pdf", "image", "office"]


class ImagingRefused(Exception):
    """The document can't be (re-)imaged, e.g. it already has redactions."""


def imaging_kind(doc) -> Kind | None:
    """How this document would be imaged, or None if it can't (or needn't) be."""
    if doc.image_paths:
        return None
    if doc.file_type == "email":
        return "email"
    ext = os.path.splitext(doc.native_path or "")[1].lower()
    if not doc.native_path:
        return None
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in OFFICE_EXTS:
        return "office"
    return None


def on_white(frame):
    """RGB, with any transparency laid on white. A plain RGB conversion keeps
    whatever colour sits under the transparent pixels, often black, so a
    transparent logo with dark lettering came out as a black block.

    Falls back to the plain conversion where the transparency cannot be
    trusted: an alpha channel that is nowhere opaque (BMPs that declare one
    and leave it at zero) or a palette Pillow cannot apply."""
    from PIL import Image

    if frame.mode in ("RGBA", "LA", "PA") or (
            frame.mode in ("P", "L", "RGB") and "transparency" in frame.info):
        try:
            rgba = frame.convert("RGBA")
            alpha = rgba.getchannel("A")
            if alpha.getextrema()[1] > 0:
                page = Image.new("RGB", rgba.size, "white")
                page.paste(rgba, mask=alpha)
                return page
        except Exception:
            pass
    return frame.convert("RGB")


def native_first(doc) -> bool:
    """Spreadsheets can be imaged on request (to redact them) but are
    produced natively unless someone has prepared their pages."""
    ext = os.path.splitext(doc.native_path or "")[1].lower()
    return ext in SPREADSHEET_EXTS


class BuiltPages(NamedTuple):
    image_paths: list[str]
    ocr_paths: list[str]
    page_count: int
    header_regions: dict | None
    # Emails: ids of the attachments whose images the pages draw inline, and
    # of those the drawing stands in for (EmailPages.drawn / .replaced).
    drawn: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()


def build_pages(doc, kind: Kind, attachment_names, *, ocr_fn,
                load_image: Callable[[str], bytes | None] | None = None) -> BuiltPages:
    """Render and upload the document's pages. For an email,
    attachment_names are its family's other members (names, or Attachment
    whose image the body may draw inline, read through load_image)."""
    image_paths: list[str] = []
    ocr_paths: list[str] = []
    errors: list[str] = []
    regions = None
    drawn: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()

    if kind == "image":
        from PIL import Image, ImageSequence

        img = Image.open(io.BytesIO(get_download_bytes(doc.native_path)))
        for n, frame in enumerate(ImageSequence.Iterator(img), start=1):
            buf = io.BytesIO()
            on_white(frame).save(buf, format="JPEG", quality=90)
            jpeg = buf.getvalue()
            upload_page_assets(doc.production_id, doc.bates_begin, n, jpeg, ocr_fn(jpeg),
                               image_paths, ocr_paths, errors)
    else:
        if kind == "email":
            pages = render_email_pages(doc, attachment_names, load_image)
            pdf, regions = pages.pdf, pages.header_regions
            drawn, replaced = pages.drawn, pages.replaced
        elif kind == "office":
            ext = os.path.splitext(doc.native_path or "")[1].lower()
            pdf = convert_to_pdf(get_download_bytes(doc.native_path), ext,
                                 name=getattr(doc, "file_name", None) or doc.native_path)
            check_page_count(pdf)
        else:
            pdf = get_download_bytes(doc.native_path)
        for n, jpeg, page_ocr in iter_pdf_pages(pdf, ocr_fn):
            upload_page_assets(doc.production_id, doc.bates_begin, n, jpeg, page_ocr,
                               image_paths, ocr_paths, errors)

    if errors or not image_paths or not all(image_paths):
        raise RuntimeError("; ".join(errors) or "no pages produced")
    return BuiltPages(image_paths, ocr_paths, len(image_paths), regions, drawn, replaced)


class FamilyMember(NamedTuple):
    attachment: Attachment
    native_path: str | None


async def email_family_by_doc(db, docs) -> dict[UUID, list[FamilyMember]]:
    """The rest of each email's family, in control-number order (its
    Attachments: header line), with what drawing an inline image needs: the
    member's id, hash and stored bytes. Only an email's own attachments may
    be drawn in it (an email from a zip shares the zip's family; its own
    attachments name it as their Parent). One query."""
    emails = [d for d in docs if d.file_type == "email" and d.family_id]
    if not emails:
        return {}
    by_family: dict[tuple, list] = {}
    for pid, family, doc_id, name, file_type, sha256, native_path, parent in (await db.execute(
        select(Document.production_id, Document.family_id, Document.id, Document.file_name,
               Document.file_type, Document.file_hash_sha256, Document.native_path,
               Document.metadata_["Parent"].astext)
        .where(Document.production_id.in_(list({d.production_id for d in emails})),
               strings_match(Document.family_id, {d.family_id for d in emails}),
               Document.file_name.is_not(None))
        .order_by(Document.bates_begin)
    )).all():
        if name:
            by_family.setdefault((pid, family), []).append(
                (doc_id, name, file_type, sha256, native_path, parent))
    out = {}
    for d in emails:
        members = []
        for doc_id, name, file_type, sha256, native_path, parent in \
                by_family.get((d.production_id, d.family_id), []):
            if doc_id == d.id:
                continue
            own = parent is None or parent == d.bates_begin
            # A data: image carries its own bytes, so it shows an attachment
            # with no stored file too (every attachment of an email from a
            # zip): it must still be recorded as drawn, or a privileged one
            # would show unflagged. A cid: image is read from storage.
            members.append(FamilyMember(Attachment(
                key=str(doc_id), name=name, sha256=sha256,
                is_image=own and is_image_name(name, file_type), own=own), native_path))
        out[d.id] = members
    return out


async def attachment_names_by_doc(db, docs) -> dict[UUID, list[str]]:
    """The file names of the rest of each email's family, in control-number
    order (all of them, drawn inline or not). One query."""
    return {k: [m.attachment.name for m in v]
            for k, v in (await email_family_by_doc(db, docs)).items()}


def stored_image_loader(members: list[FamilyMember]) -> Callable[[str], bytes | None]:
    """Reads an inline image's bytes from storage by its document id (from
    the rendering thread: get_download_bytes is synchronous)."""
    paths = {m.attachment.key: m.native_path for m in members if m.native_path}

    def load(key: str) -> bytes | None:
        path = paths.get(key)
        return get_download_bytes(path) if path else None

    return load


async def image_document(db, doc_id: UUID) -> None:
    """Worker entry point. Records failure on the row; raises ImagingRefused
    only for documents that must not be imaged."""
    from app.services.ingest_pdf import _ocr_jpeg

    # build_pages runs in a thread, where a lazy load can't reach the async
    # session: load the deferred email body (rendered into email pages) now.
    doc = await db.get(Document, doc_id, options=[undefer(Document.email_body_html)])
    if doc is None:
        return
    if doc.image_paths:
        # Duplicate or retried task for a document that already has pages.
        if doc.imaging_status in ("queued", "running"):
            doc.imaging_status = "done"
            await db.commit()
        return
    kind = imaging_kind(doc)
    redactions = (await db.execute(
        select(func.count(Redaction.id)).where(Redaction.document_id == doc_id)
    )).scalar() or 0
    if redactions or kind is None:
        doc.imaging_status = "failed"
        doc.imaging_error = ("has redactions; pages are frozen" if redactions
                             else "this file type can't be imaged")
        await db.commit()
        raise ImagingRefused(doc.imaging_error)

    family = (await email_family_by_doc(db, [doc])).get(doc.id, []) if kind == "email" else []
    names = [m.attachment for m in family]

    # Claim the job: only one worker may move it to running.
    now = datetime.now(timezone.utc)
    claimed = (await db.execute(
        update(Document)
        .where(Document.id == doc_id, or_(
            Document.imaging_status.is_(None),
            Document.imaging_status.in_(("queued", "failed")),
            and_(Document.imaging_status == "running",
                 Document.imaging_requested_at < now - STALE_IMAGING),
        ))
        .values(imaging_status="running", imaging_error=None, imaging_requested_at=now)
        .execution_options(synchronize_session=False)
    )).rowcount
    if not claimed:
        return
    doc.imaging_status, doc.imaging_error, doc.imaging_requested_at = "running", None, now
    # Release the connection before minutes of rendering/OCR: Neon kills
    # connections idling inside a transaction (PR #87/#88).
    await db.commit()
    try:
        built = await asyncio.to_thread(
            build_pages, doc, kind, names, ocr_fn=_ocr_jpeg,
            load_image=stored_image_loader(family))
    except Exception as e:
        logger.exception("Imaging failed for %s", doc.bates_begin)
        doc.imaging_status = "failed"
        doc.imaging_error = str(e)[:500] or e.__class__.__name__
        await db.commit()
        return
    # A box saved while pages were being prepared was drawn on the old page
    # numbering; never put new pages under it.
    late = (await db.execute(
        select(func.count(Redaction.id)).where(Redaction.document_id == doc_id)
    )).scalar() or 0
    if late:
        doc.imaging_status = "failed"
        doc.imaging_error = "redactions were added while pages were being prepared"
        await db.commit()
        return
    doc.image_paths = built.image_paths
    doc.ocr_paths = built.ocr_paths
    doc.page_count = built.page_count
    doc.imaged_from = kind
    doc.header_regions = built.header_regions
    doc.inline_drawn = list(built.drawn) if kind == "email" else None
    doc.inline_replaced = list(built.replaced) if kind == "email" else None
    doc.imaging_status = "done"
    doc.imaging_error = None
    await db.commit()
