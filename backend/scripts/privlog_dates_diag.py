"""Read-only, counts only (public repository): where the dates of a locked
production set's withheld members could come from, compared with the rest of
the set. Prints field NAMES and counts, never values.

Usage: python privlog_dates_diag.py <production_set_id>
"""

import asyncio
import os
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import Document, ProductionSet, ProductionSetItem  # noqa: E402

HEADER_DATE = re.compile(r"^\s*(date|sent)\s*:\s*\S", re.I | re.M)


def fmt(c):
    items = c.most_common(25) if isinstance(c, Counter) else c.items()
    return ", ".join(f"{k}={v}" for k, v in items) or "(none)"


def ext(p):
    return os.path.splitext(p or "")[1].lower() or "(none)"


def summary(label, docs):
    print(f"== {label}: {len(docs)}")
    print(f"  file_type: {fmt(Counter(d.file_type for d in docs))}")
    print(f"  native ext: {fmt(Counter(ext(d.native_path) for d in docs))}")
    print(f"  source ext: {fmt(Counter(ext(d.source_path or d.file_name) for d in docs))}")
    print(f"  source_type: {fmt(Counter(d.source_type for d in docs))}")
    print(f"  any of sent/received/created/modified: "
          f"{sum(1 for d in docs if d.date_sent or d.date_received or d.date_created or d.date_modified)}")
    emails = [d for d in docs if d.file_type == 'email']
    if emails:
        print(f"  emails: {len(emails)}; with from: {sum(1 for d in emails if d.email_from)}; "
              f"with subject: {sum(1 for d in emails if d.email_subject)}; "
              f"with html body: {sum(1 for d in emails if d.email_body_html)}; "
              f"text has a Date:/Sent: line: {sum(1 for d in emails if HEADER_DATE.search(d.text_content or ''))}")
    print(f"  text has a Date:/Sent: line (all types): "
          f"{sum(1 for d in docs if HEADER_DATE.search(d.text_content or ''))}")
    keys = Counter(k for d in docs for k, v in (d.metadata_ or {}).items() if v not in (None, "", [], {}))
    print(f"  metadata keys (non-empty) by count: {fmt(keys)}")


async def main(set_id: int) -> None:
    from sqlalchemy.orm import undefer
    async with async_session() as db:
        rows = (await db.execute(
            select(ProductionSetItem.disposition, Document)
            .join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id == set_id)
            .options(undefer(Document.email_body_html))
        )).all()
        ps = await db.get(ProductionSet, set_id)
        matter_emails = (await db.execute(
            select(Document.date_sent.is_not(None)).where(
                Document.production_id == ps.production_id, Document.file_type == "email")
        )).scalars().all()
    withheld = [d for disp, d in rows if disp == "withhold"]
    produced = [d for disp, d in rows if disp != "withhold"]
    print(f"matter emails: {len(matter_emails)}; with date_sent: {sum(matter_emails)}")
    summary("withheld", withheld)
    summary("produced", produced)


if __name__ == "__main__":
    try:
        asyncio.run(main(int(sys.argv[1])))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
