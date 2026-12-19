"""Read-only, counts only (public repository): which date fields the
withheld/redacted members of a locked production set actually have, to decide
what the privilege log's Date column should fall back to.

Usage: python privlog_dates_diag.py <production_set_id>
"""

import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import Document, ProductionSet, ProductionSetItem  # noqa: E402


async def main(set_id: int) -> None:
    async with async_session() as db:
        ps = await db.get(ProductionSet, set_id)
        rows = (await db.execute(
            select(ProductionSetItem.disposition, Document)
            .join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id == set_id,
                   ProductionSetItem.disposition.in_(("withhold", "redact_in_part")))
        )).all()
        fams = {d.family_id for _, d in rows if d.family_id}
        fam_email_dates = {}
        if fams:
            for fam, sent, recv in (await db.execute(
                select(Document.family_id, Document.date_sent, Document.date_received)
                .where(Document.production_id == ps.production_id,
                       Document.family_id.in_(list(fams)), Document.file_type == "email")
            )).all():
                if sent or recv:
                    fam_email_dates[fam] = True
    print(f"log rows (withheld + redacted): {len(rows)}; by disposition: "
          f"{dict(Counter(disp for disp, _ in rows))}")
    print(f"by file_type: {dict(Counter(d.file_type for _, d in rows))}")
    shown = [d for _, d in rows if d.date_sent or d.date_received]
    print(f"date shown today (sent or received): {len(shown)}")
    missing = [d for _, d in rows if not (d.date_sent or d.date_received)]
    print(f"blank today: {len(missing)}; by file_type: {dict(Counter(d.file_type for d in missing))}")
    print(f"  of those with date_created: {sum(1 for d in missing if d.date_created)}")
    print(f"  with date_modified: {sum(1 for d in missing if d.date_modified)}")
    print(f"  in a family whose email has a date: "
          f"{sum(1 for d in missing if d.family_id in fam_email_dates)}")
    print(f"  with date_created or a dated family email: "
          f"{sum(1 for d in missing if d.date_created or d.family_id in fam_email_dates)}")
    print(f"  with any of created / modified / family email date: "
          f"{sum(1 for d in missing if d.date_created or d.date_modified or d.family_id in fam_email_dates)}")
    keys = Counter(k for d in missing for k, v in (d.metadata_ or {}).items()
                   if "date" in k.lower() and v)
    print(f"  metadata keys with 'date' in the name (non-empty), by count: {dict(keys.most_common(15))}")
    emails_blank = sum(1 for d in missing if d.file_type == "email")
    print(f"  emails among the blank: {emails_blank}")


if __name__ == "__main__":
    try:
        asyncio.run(main(int(sys.argv[1])))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
