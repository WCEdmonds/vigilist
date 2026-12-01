"""Bates numbers taken from uploaded file names.

Native and generic-PDF loads number documents '<MATTER> 000123' in upload
order. When the files were already produced, their names start with the
real Bates number ('ACME001044.eml', 'ACME000001 answer.pdf'); those numbers
replace the generated ones. Generated numbers remain the fallback for files
without one, for numbers that repeat within a load, and for numbers already
taken in the production.
"""

from __future__ import annotations

import re

# A letter prefix, an optional '_'/'-', then 6+ digits, at the very start of
# the name and followed by the end of the stem or a separator. Six digits
# keeps names like 'FY2021 budget' out.
_FILENAME_BATES_RE = re.compile(r"^([A-Za-z]{2,12}[_-]?\d{6,10})(?=$|[\s_.\-(])")

# Use file-name numbers only when at least this share of a load has one; a
# few look-alikes in an ordinary collection don't renumber it.
MIN_NUMBERED_SHARE = 0.5


def bates_from_filename(filename: str) -> str | None:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    m = _FILENAME_BATES_RE.match(stem)
    return m.group(1) if m else None


def filename_bates_map(items: list[dict]) -> dict[str, str]:
    """{storage_path: bates} for a load's full, sorted source list.

    Deterministic over the full list, so every batch of a job agrees.
    """
    found = {it["storage_path"]: bates_from_filename(it.get("filename") or "") for it in items}
    numbered = {path: b for path, b in found.items() if b}
    if not items or len(numbered) < MIN_NUMBERED_SHARE * len(items):
        return {}
    counts: dict[str, int] = {}
    for b in numbered.values():
        key = b.upper()
        counts[key] = counts.get(key, 0) + 1
    return {path: b for path, b in numbered.items() if counts[b.upper()] == 1}


def _rebased(value, old: str, new: str):
    if not isinstance(value, str):
        return value
    if value == old:
        return new
    # Family members extend the number: 'X 000001 .0001', 'X 000001 -0002'.
    if value.startswith(old + " "):
        return new + value[len(old):]
    return value


def rebase_family(doc, old: str, new: str) -> None:
    """Renumber one document of the family whose base number is ``old``."""
    doc.bates_begin = _rebased(doc.bates_begin, old, new)
    doc.bates_end = _rebased(doc.bates_end, old, new)
    doc.family_id = _rebased(doc.family_id, old, new)
    meta = doc.metadata_
    if isinstance(meta, dict) and isinstance(meta.get("Parent"), str):
        rebased = _rebased(meta["Parent"], old, new)
        if rebased != meta["Parent"]:
            doc.metadata_ = {**meta, "Parent": rebased}


async def taken_bates(db, production_id: int, candidates: list[str]) -> set[str]:
    """The candidates already used as a bates_begin in the production. A
    collision would hit uq_prod_bates and the file would be lost as
    "already ingested", so those files keep their generated number."""
    if not candidates:
        return set()
    from sqlalchemy import select

    from app.models import Document

    rows = await db.execute(
        select(Document.bates_begin).where(
            Document.production_id == production_id,
            Document.bates_begin.in_(candidates),
        )
    )
    return {r[0] for r in rows.all()}


def apply_filename_bates(docs, generated: str, number: str | None, taken: set[str]) -> None:
    """Give a freshly built family its file-name number, when it has a free one."""
    if not number or number in taken or number == generated:
        return
    for d in docs:
        rebase_family(d, generated, number)
