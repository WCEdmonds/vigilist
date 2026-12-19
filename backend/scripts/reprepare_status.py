"""Read-only follow-up to reprepare_set_email_pages.py: wait until the
documents it queued (listed in its audit entry) have been imaged, then report
counts only (public repository): status, and whether each new page count is
the one the check expected.

Usage: python reprepare_status.py <production_set_id> <max_minutes>
"""

import asyncio
import sys
import time
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import AuditLog, Document  # noqa: E402


async def snapshot(set_id: int):
    async with async_session() as db:
        entry = (await db.execute(
            select(AuditLog).where(AuditLog.action == "production_set_pages_reprepared",
                                   AuditLog.resource_id == str(set_id),
                                   AuditLog.user_email == "maintenance-script")
            .order_by(AuditLog.id.desc()).limit(1)
        )).scalar_one()
        expected = {UUID(d["id"]): d["pages_expected"] for d in entry.details["documents"]}
        rows = (await db.execute(
            select(Document.id, Document.imaging_status, Document.page_count,
                   Document.image_paths, Document.ocr_paths, Document.imaged_from)
            .where(Document.id.in_(list(expected)))
        )).all()
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "other": 0}
    as_expected = pages = 0
    for did, status, page_count, image_paths, ocr_paths, imaged_from in rows:
        counts[status if status in counts else "other"] += 1
        if status == "done":
            n = len(image_paths or [])
            pages += n
            if (n == expected[did] == page_count and len(ocr_paths or []) == n
                    and imaged_from == "email"):
                as_expected += 1
    return len(expected), counts, as_expected, pages


async def main(set_id: int, max_minutes: int) -> int:
    deadline = time.monotonic() + max_minutes * 60
    while True:
        total, counts, ok, pages = await snapshot(set_id)
        print(f"documents: {total}; {counts}; imaged as expected: {ok}; pages now: {pages}",
              flush=True)
        if counts["queued"] + counts["running"] == 0 or time.monotonic() > deadline:
            return 0 if ok == total else 1
        await asyncio.sleep(30)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]))))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
