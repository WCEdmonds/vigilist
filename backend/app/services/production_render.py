"""Render locked production sets into endorsed output (P2-2/P2-5). DB + storage.

Reads ONLY image_paths renditions (never native/text); redact_in_part pages
are burned via burn_page BEFORE stamping, so redacted pixels cannot reach a
produced artifact. Pure drawing lives in endorse.py.

Output formats (ps.image_format):
- 'pdf'  — one endorsed PDF per document (P2-2 default)
- 'tiff' — one 1-bit Group 4 TIFF per PAGE (classic Relativity-compatible);
  item.output_path holds the first page's path as the progress marker
"""

from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document, ProductionSet, ProductionSetItem, Redaction
from app.services import storage
from app.services.endorse import page_bates_numbers, place_on_page, slip_sheet, stamp_page
from app.services.page_drift import item_pages_drifted, page_drift_message
from app.services.redaction_drift import drift_message, redaction_drift
from app.services.redaction_render import burn_page

logger = logging.getLogger(__name__)

NATIVE_SLIP_TITLE = "PRODUCED IN NATIVE FORMAT"


def artifact_path(production_id: int, set_id: int, bates_begin: str) -> str:
    return f"productions/{production_id}/production_sets/{set_id}/{bates_begin}.pdf"


def tiff_page_path(ps: ProductionSet, page_bates: str) -> str:
    return f"productions/{ps.production_id}/production_sets/{ps.id}/tiff/{page_bates}.tif"


def _load_page(raw_path: str) -> Image.Image | None:
    """Same selection rule as documents.py: productions/ prefix -> GCS."""
    try:
        if raw_path.startswith("productions/"):
            data = storage.get_download_bytes(raw_path)
            return Image.open(io.BytesIO(data)).convert("RGB")
        p = Path(raw_path.replace("\\", "/")).resolve()
        return Image.open(p).convert("RGB")
    except Exception:
        logger.warning("Unreadable page image: %s", raw_path)
        return None


async def render_item(db: AsyncSession, ps: ProductionSet,
                      item: ProductionSetItem) -> str:
    doc = await db.get(Document, item.document_id)
    # Belt and braces for batches already queued when redactions or pages changed.
    drifted = (await redaction_drift(db, ps, [item])
               if getattr(item, "redaction_count", None) is not None else [])
    if drifted:
        raise RuntimeError(drift_message(drifted))
    if item_pages_drifted(item, doc, getattr(ps, "locked_at", None)):
        raise RuntimeError(page_drift_message([item.bates_begin]))
    designation = item.designation or ps.designation

    if item.disposition == "withhold":
        pages = iter([(item.bates_begin, slip_sheet(item.bates_begin, designation))])
    elif getattr(item, "produce_native", False):
        pages = iter([(item.bates_begin,
                       slip_sheet(item.bates_begin, designation, title=NATIVE_SLIP_TITLE))])
    else:
        reds_by_page: dict[int, list] = {}
        if item.disposition == "redact_in_part":
            reds = (await db.execute(
                select(Redaction).where(Redaction.document_id == item.document_id)
            )).scalars().all()
            for r in reds:
                reds_by_page.setdefault(r.page_num, []).append(r)
        bates = page_bates_numbers(item.bates_begin, ps.prefix, ps.padding,
                                   item.pages or 1)
        pages = _endorsed_pages(doc.image_paths or [], reds_by_page, bates, designation)

    # One page at a time: a document's decoded pages are never all in memory
    # at once (a 300-page email held as RGB images ran the worker out of
    # memory). Each page is stamped, compressed and released.
    if getattr(ps, "image_format", "pdf") == "tiff":
        first_path: str | None = None
        for page_bates, img in pages:
            buf = io.BytesIO()
            img.convert("1").save(buf, format="TIFF", compression="group4")
            path = tiff_page_path(ps, page_bates)
            storage.upload_bytes(buf.getvalue(), path, "image/tiff")
            if first_path is None:
                first_path = path
        if first_path is None:
            raise RuntimeError(f"No readable page images for {doc.bates_begin}")
        item.output_path = first_path
        return first_path

    pdf = _pdf_from_pages(pages)
    if pdf is None:
        raise RuntimeError(f"No readable page images for {doc.bates_begin}")
    path = artifact_path(ps.production_id, ps.id, item.bates_begin)
    storage.upload_bytes(pdf, path, "application/pdf")
    item.output_path = path
    return path


# Page size in the PDF: pixels at this resolution (as PIL's PDF writer used).
PDF_RESOLUTION = 150.0
PDF_JPEG_QUALITY = 85


def _endorsed_pages(image_paths, reds_by_page, bates, designation):
    """Yield (page Bates, burned + stamped page image), loading one at a time.
    Redactions are burned first (their boxes are percentages of the image as
    reviewed); a small image is then set on a full page before stamping."""
    for idx, raw_path in enumerate(image_paths, start=1):
        img = _load_page(raw_path)
        if img is None:
            continue
        if reds_by_page.get(idx):
            img = burn_page(img, reds_by_page[idx])
        # guard drift between lock snapshot and current image count
        bates_text = bates[min(idx, len(bates)) - 1]
        yield bates_text, stamp_page(place_on_page(img), bates_text, designation)


def _pdf_from_pages(pages) -> bytes | None:
    """A PDF with one JPEG page per image, built incrementally; None if empty."""
    import fitz

    out = fitz.open()
    try:
        for _bates, img in pages:
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=PDF_JPEG_QUALITY)
            w, h = img.size
            page = out.new_page(width=w / PDF_RESOLUTION * 72, height=h / PDF_RESOLUTION * 72)
            page.insert_image(page.rect, stream=buf.getvalue())
            del img, buf
        if out.page_count == 0:
            return None
        return out.tobytes(garbage=3, deflate=True)
    finally:
        out.close()


async def render_batch(db: AsyncSession, set_id: int, document_ids: list) -> int:
    """Worker unit. Commits after each item; marks the set errored on failure
    and returns instead of raising (Cloud Tasks would retry non-2xx forever)."""
    ps = await db.get(ProductionSet, set_id)
    if not ps or ps.status != "locked":
        return 0
    items = (await db.execute(
        select(ProductionSetItem).where(
            ProductionSetItem.production_set_id == set_id,
            ProductionSetItem.document_id.in_(document_ids),
        )
    )).scalars().all()
    rendered = 0
    for item in items:
        if item.output_path:
            continue  # idempotent retry / resume
        try:
            await render_item(db, ps, item)
            await db.commit()
            rendered += 1
        except Exception as exc:
            logger.exception("Render failed for set %s doc %s", set_id, item.document_id)
            ps.render_status = "error"
            ps.render_error = str(exc)
            await db.commit()
            return rendered
    return rendered


async def finalize_if_complete(db: AsyncSession, set_id: int) -> bool:
    ps = await db.get(ProductionSet, set_id)
    if not ps or ps.render_status != "rendering":
        return False
    remaining = (await db.execute(
        select(func.count(ProductionSetItem.id)).where(
            ProductionSetItem.production_set_id == set_id,
            ProductionSetItem.output_path.is_(None),
        )
    )).scalar() or 0
    if remaining:
        return False
    ps.render_status = "rendered"
    ps.render_error = None
    ps.rendered_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.commit()
    return True
