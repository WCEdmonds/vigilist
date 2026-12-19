"""Assemble privilege-log rows. DB-aware; pure logic lives in privilege.py."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document, DocumentTag, ProductionSetItem, Redaction, RedactionQCDecision, Tag
from app.services.privilege import effective_disposition, log_description, qc_status
from app.services.sql_arrays import ids_match, strings_match
from app.services.redaction_render import REASON_LABELS


async def _family_email_dates(db: AsyncSession, production_id: int, docs) -> dict:
    """family_id -> sent (else received) date of the family's root email, for
    the undated family members among ``docs``, in one query. Attachments carry
    no sent/received date of their own.

    Only the root counts (bates_begin == family_id, as in families.parent_refs):
    a zip container is the root of its entries, emails included, so a sibling
    email's date would be another message's date, not the parent's."""
    fams = {d.family_id for d in docs
            if d.family_id and not (d.date_sent or d.date_received)}
    if not fams:
        return {}
    rows = (await db.execute(
        select(Document.bates_begin, Document.date_sent, Document.date_received)
        .where(Document.production_id == production_id,
               Document.file_type == "email",
               strings_match(Document.bates_begin, fams))
    )).all()
    return {bates: sent or received for bates, sent, received in rows}


def _log_date(doc, family_dates: dict):
    # Own date, then the parent email's, then date_created (the app-wide
    # fallback, as in search.document_date_of).
    return (doc.date_sent or doc.date_received
            or (family_dates.get(doc.family_id) if doc.family_id else None)
            or doc.date_created)


async def build_privilege_log_rows(
    db: AsyncSession, production_id: int, *,
    doc_ids: set | None = None, dispositions: dict | None = None,
) -> list[dict]:
    """Log rows for the matter: every withheld or redacted document.

    ``doc_ids`` limits the log to those documents. ``dispositions`` (document
    id -> disposition) replaces the derived disposition — a locked production
    set's snapshot of what was actually produced, which must stay on the log
    even if a tag changed after lock.
    """
    dispositions = dispositions or {}
    tagged = (await db.execute(
        select(Document.id, Tag.name)
        .join(DocumentTag, DocumentTag.document_id == Document.id)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Document.production_id == production_id, Tag.is_privilege.is_(True))
    )).all()
    tag_names: dict = {}
    for did, name in tagged:
        tag_names.setdefault(did, set()).add(name)

    red_rows = (await db.execute(
        select(Redaction)
        .join(Document, Document.id == Redaction.document_id)
        .where(Document.production_id == production_id)
    )).scalars().all()
    reds: dict = {}
    for r in red_rows:
        reds.setdefault(r.document_id, []).append(r)

    override_docs = (await db.execute(
        select(Document).where(
            Document.production_id == production_id,
            Document.privilege_disposition.is_not(None),
        )
    )).scalars().all()

    candidate_ids = (set(tag_names) | set(reds) | {d.id for d in override_docs}
                     | {d for d, v in dispositions.items() if v not in (None, "produce")})
    if doc_ids is not None:
        candidate_ids &= set(doc_ids)
    if not candidate_ids:
        return []

    docs = (await db.execute(
        select(Document).where(
            Document.production_id == production_id,
            ids_match(Document.id, candidate_ids),
        )
    )).scalars().all()

    decisions = (await db.execute(
        select(RedactionQCDecision)
        .where(ids_match(RedactionQCDecision.document_id, candidate_ids))
        .order_by(RedactionQCDecision.document_id,
                  RedactionQCDecision.decided_at.desc(),
                  RedactionQCDecision.id.desc())
    )).scalars().all()
    latest: dict = {}
    for d in decisions:
        latest.setdefault(d.document_id, d)

    family_dates = await _family_email_dates(db, production_id, docs)

    rows = []
    for doc in sorted(docs, key=lambda d: d.bates_begin):
        doc_reds = reds.get(doc.id, [])
        disposition = dispositions.get(doc.id) or effective_disposition(
            has_privilege_tag=doc.id in tag_names,
            has_redactions=bool(doc_reds),
            override=doc.privilege_disposition,
        )
        if disposition in (None, "produce"):
            continue

        basis = set(tag_names.get(doc.id, set()))
        if doc_reds:
            basis.update(REASON_LABELS.get(r.reason_code, "REDACTED") for r in doc_reds)
        basis_list = sorted(basis)

        changed = None
        if doc_reds:
            changed = max((r.updated_at or r.created_at) for r in doc_reds)
        dec = latest.get(doc.id)
        status = qc_status(
            len(doc_reds),
            (dec.decision, dec.decided_at, dec.redaction_count) if dec else None,
            changed,
        )

        doc_date = _log_date(doc, family_dates)
        rows.append({
            "document_id": str(doc.id),
            "bates_begin": doc.bates_begin,
            "bates_end": doc.bates_end,
            "doc_date": doc_date.date().isoformat() if doc_date else None,
            "custodian": doc.custodian,
            "author": doc.email_from,
            "recipients": doc.email_to,
            "file_type": doc.file_type,
            "disposition": disposition,
            "basis": basis_list,
            "description": log_description(
                doc.email_from, doc.email_to, doc_date, doc.file_type,
                basis_list, disposition, doc.privilege_description,
            ),
            "generated_description": log_description(
                doc.email_from, doc.email_to, doc_date, doc.file_type,
                basis_list, disposition, None,
            ),
            # The reviewer's own values, for the log editor (None = derived).
            "disposition_override": doc.privilege_disposition,
            "description_override": doc.privilege_description,
            "qc_status": status,
        })
    return rows


async def build_set_privilege_log_rows(db: AsyncSession, ps) -> list[dict]:
    """The log to serve with one production set: only its withheld and
    redacted members, keyed by the Bates numbers they were produced under.

    Once the set is locked, each member's disposition is the lock-time
    snapshot (what actually went out), not one re-derived from today's tags.
    Before lock, dispositions are derived as usual and there are no produced
    Bates numbers yet (``produced_bates_begin`` is None).
    """
    items = (await db.execute(
        select(ProductionSetItem).where(ProductionSetItem.production_set_id == ps.id)
    )).scalars().all()
    if not items:
        return []
    by_doc = {i.document_id: i for i in items}
    snapshot = {i.document_id: i.disposition for i in items if i.disposition}
    rows = await build_privilege_log_rows(
        db, ps.production_id, doc_ids=set(by_doc), dispositions=snapshot)
    for row in rows:
        item = by_doc[UUID(row["document_id"])]
        row["produced_bates_begin"] = item.bates_begin
        row["produced_bates_end"] = item.bates_end
    # Produced order once numbered; control-number order before that.
    rows.sort(key=lambda r: (by_doc[UUID(r["document_id"])].sort_order is None,
                             by_doc[UUID(r["document_id"])].sort_order or 0,
                             r["bates_begin"]))
    return rows


CSV_HEADER = ["Bates Begin", "Bates End", "Date", "Custodian", "Author", "Recipients",
              "Doc Type", "Disposition", "Privilege Basis", "Description", "Redaction QC"]


def privilege_log_csv(rows: list[dict], produced: bool = False) -> str:
    """CSV text of a privilege log. ``produced``: Bates columns carry the
    production's numbers, with the internal control number alongside."""
    import csv
    import io

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_HEADER + (["Control Number"] if produced else []))
    for r in rows:
        begin, end = ((r.get("produced_bates_begin") or "", r.get("produced_bates_end") or "")
                      if produced else (r["bates_begin"], r["bates_end"]))
        writer.writerow([
            begin, end, r["doc_date"] or "",
            r["custodian"] or "", r["author"] or "", r["recipients"] or "",
            r["file_type"] or "", r["disposition"], "; ".join(r["basis"]),
            r["description"], r["qc_status"],
        ] + ([r["bates_begin"]] if produced else []))
    return out.getvalue()
