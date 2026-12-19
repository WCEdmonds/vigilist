"""Read-only: which members of a production's sets had their date restored by
restore_pst_email_dates.py (or belong to the family of one that did), so the
team can re-check them against the production's date limits.

Writes a CSV to the path given (the workflow encrypts it before it leaves the
runner) and prints counts only: the repository is public.

Usage: python restored_dates_report.py <production_set_id> <out.csv>
"""

import asyncio
import csv
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import AuditLog, Document, ProductionSet, ProductionSetItem  # noqa: E402


async def main(set_id: int, out: str) -> int:
    async with async_session() as db:
        base = await db.get(ProductionSet, set_id)
        pid = base.production_id
        entry = (await db.execute(
            select(AuditLog).where(AuditLog.production_id == pid,
                                   AuditLog.action == "documents_email_dates_restored")
            .order_by(AuditLog.id.desc()).limit(1)
        )).scalar_one()
        restored = {d["id"]: d["date_sent"] for d in entry.details.get("documents") or []}
        sets = (await db.execute(
            select(ProductionSet).where(ProductionSet.production_id == pid,
                                        ProductionSet.id >= set_id)
            .order_by(ProductionSet.id)
        )).scalars().all()
        rows = (await db.execute(
            select(ProductionSetItem, Document)
            .join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id.in_([s.id for s in sets]))
        )).all()
    fam_date = {}
    for item, doc in rows:
        if str(doc.id) in restored and doc.family_id:
            fam_date[doc.family_id] = restored[str(doc.id)]
    out_rows = []
    for item, doc in rows:
        own = restored.get(str(doc.id))
        fam = fam_date.get(doc.family_id) if doc.family_id else None
        if not own and not fam:
            continue
        s = next(x for x in sets if x.id == item.production_set_id)
        out_rows.append({
            "set_id": s.id, "set_name": s.name, "set_status": s.status,
            "set_package_status": s.package_status,
            "produced_bates_begin": item.bates_begin or "", "produced_bates_end": item.bates_end or "",
            "disposition": item.disposition or "", "produce_native": item.produce_native,
            "control_number": doc.bates_begin, "family_id": doc.family_id or "",
            "role": "email (date restored)" if own else "family member of a restored email",
            "restored_date_utc": own or fam,
            "file_type": doc.file_type or "", "file_name": doc.file_name or "",
            "from": (doc.email_from or "")[:200], "subject": (doc.email_subject or doc.title or "")[:200],
        })
    out_rows.sort(key=lambda r: (r["set_id"], r["produced_bates_begin"] or r["control_number"]))
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()) if out_rows else ["none"])
        w.writeheader()
        w.writerows(out_rows)
    print(f"sets: {len(sets)}; rows: {len(out_rows)}")
    for s in sets:
        c = Counter((r["role"].split(" ")[0], r["disposition"]) for r in out_rows if r["set_id"] == s.id)
        print(f"  set {s.id} ({s.status}/{s.package_status}): "
              + (", ".join(f"{a}/{b}={n}" for (a, b), n in sorted(c.items())) or "none"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(int(sys.argv[1]), sys.argv[2])))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
