"""Read-only, counts only (public repository): how far the missing email
dates reach into one production set, which mail folders they come from, and
whether the source PSTs are still in Storage (sizes only, never names).

Usage: python date_gap_diag.py <production_set_id>
"""

import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select  # noqa: E402

from app.config import settings  # noqa: E402
from app.database import async_session  # noqa: E402
from app.models import Document, IngestJob, ProductionSet, ProductionSetItem  # noqa: E402


def fmt(c):
    return ", ".join(f"{k}={v}" for k, v in c.most_common(20)) or "(none)"


def folder_kind(path):
    p = (path or "").lower()
    for k in ("sent", "inbox", "deleted", "draft", "archive", "calendar", "outbox"):
        if k in p:
            return k
    return "other"


async def main(set_id: int) -> None:
    async with async_session() as db:
        ps = await db.get(ProductionSet, set_id)
        pid = ps.production_id
        rows = (await db.execute(
            select(ProductionSetItem.disposition, ProductionSetItem.produce_native,
                   Document.date_sent.is_not(None), func.jsonb_array_length(Document.image_paths),
                   Document.imaged_from)
            .join(Document, Document.id == ProductionSetItem.document_id)
            .where(ProductionSetItem.production_set_id == set_id, Document.file_type == "email")
        )).all()
        matter = (await db.execute(
            select(Document.date_sent.is_not(None), Document.metadata_["PST Folder"].astext)
            .where(Document.production_id == pid, Document.file_type == "email")
        )).all()
        jobs = (await db.execute(
            select(IngestJob.source_format, IngestJob.status, IngestJob.survey)
            .where(IngestJob.production_id == pid)
        )).all()

    print("== set emails by disposition / has date_sent / imaged")
    c = Counter((disp, "dated" if dated else "NO DATE", "imaged" if (pages or 0) > 0 else "no pages")
                for disp, native, dated, pages, src in rows)
    for k, v in sorted(c.items()):
        print(f"  {k}: {v}")
    print("== matter emails: dated / undated by folder kind")
    dated = Counter(folder_kind(f) for d, f in matter if d)
    undated = Counter(folder_kind(f) for d, f in matter if not d)
    print(f"  dated: {fmt(dated)}")
    print(f"  undated: {fmt(undated)}")
    print(f"== ingest jobs: {len(jobs)}; {fmt(Counter((s, st) for s, st, _ in jobs))}")
    containers = []
    for _, _, survey in jobs:
        for key in (survey or {}):
            if isinstance(key, str) and "/" in key:
                containers.append(key)
    print(f"  survey container keys: {len(containers)}")
    try:
        from google.cloud import storage as gcs
        bucket = gcs.Client().bucket(settings.firebase_storage_bucket)
        for i, key in enumerate(containers, 1):
            blob = bucket.get_blob(key)
            ext = key.rsplit(".", 1)[-1].lower() if "." in key[-6:] else "?"
            print(f"  container {i} (.{ext}): " + (f"in storage, {blob.size / 1024**3:.2f} GiB"
                                                    if blob else "NOT in storage"))
    except Exception as e:
        print(f"  storage check failed: {type(e).__name__}")


if __name__ == "__main__":
    try:
        asyncio.run(main(int(sys.argv[1])))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
