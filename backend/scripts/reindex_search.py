"""Rebuild every document's weighted search vector (ops CLI).

Migration h6q7r8s9t0u1 indexes Bates numbers, titles, email subjects,
senders/recipients and file names alongside the body text, via the
documents_search_vector trigger. New and edited documents get it
automatically; this re-indexes the rows that existed before the migration.

Works in small batches with a commit after each, so it holds no long locks,
can run while the app is live, and can be stopped and re-run (it restarts
from the beginning; re-indexing a row twice is harmless).

Usage (from backend/):

    venv/Scripts/python.exe -m scripts.reindex_search [--production-id 18] [--batch 500] \\
        [--env-from-cloud-run vigilist-api --gcloud-account you@example.com] [--apply]

Without --apply it only counts the rows it would re-index.
"""

import argparse
import asyncio
import time

# Writing a value no row can already hold makes the trigger see a change and
# rebuild the vector itself (once), from the row's current fields.
_REINDEX_BATCH_SQL = """
WITH batch AS (
    SELECT id FROM documents
    WHERE (CAST(:pid AS integer) IS NULL OR production_id = :pid)
      AND (CAST(:after AS uuid) IS NULL OR id > :after)
    ORDER BY id
    LIMIT :n
)
UPDATE documents d SET text_search_vector = 'zzreindexsentinel'::tsvector
FROM batch WHERE d.id = batch.id
RETURNING d.id
"""


async def main() -> int:
    p = argparse.ArgumentParser(description="Rebuild weighted search vectors")
    p.add_argument("--production-id", type=int, default=None, help="one production (default: all)")
    p.add_argument("--batch", type=int, default=500)
    p.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    p.add_argument("--env-from-cloud-run", metavar="SERVICE")
    p.add_argument("--region", default="us-central1")
    p.add_argument("--project", default="ediscover")
    p.add_argument("--gcloud-account", default=None)
    args = p.parse_args()

    if args.env_from_cloud_run:
        from scripts.upload_ingest import _load_cloud_run_env

        _load_cloud_run_env(args.env_from_cloud_run, args.region, args.project, args.gcloud_account)

    from sqlalchemy import text

    from app.database import async_session

    async with async_session() as db:
        has_fn = (await db.execute(text(
            "SELECT 1 FROM pg_proc WHERE proname = 'documents_search_vector_trg'"))).first()
        if not has_fn:
            print("Migration h6q7r8s9t0u1 is not applied; nothing to do.")
            return 1
        total = (await db.execute(
            text("SELECT count(*) FROM documents WHERE CAST(:pid AS integer) IS NULL OR production_id = :pid"),
            {"pid": args.production_id},
        )).scalar()
        print(f"{total} documents to re-index")
        if not args.apply:
            print("Dry run: pass --apply to re-index.")
            return 0

        done, after, started = 0, None, time.monotonic()
        while True:
            ids = (await db.execute(text(_REINDEX_BATCH_SQL),
                                    {"pid": args.production_id, "after": after, "n": args.batch})).scalars().all()
            await db.commit()
            if not ids:
                break
            done += len(ids)
            after = max(ids)
            rate = done / max(time.monotonic() - started, 1e-6)
            print(f"  {done}/{total}  ({rate:.0f} docs/s)", flush=True)
        print(f"Re-indexed {done} documents in {time.monotonic() - started:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
