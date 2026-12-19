"""One-off maintenance: restore the sent dates that PST ingest dropped.

A PST item with no transport headers (nearly every Sent Items message, and
calendar items) takes its date from the item's submit/delivery time, which
reached ingest as ``datetime.isoformat()`` -- with fractional seconds, a form
``normalize_date`` did not accept -- so the email was stored with no
``date_sent``. The raw value is still in the source PST.

This re-reads the production's source PSTs with the same reader ingest used and
finds each undated email by the fingerprint ingest stored
(``file_hash_sha256`` = sha256 of ``ingest_native._serialize_message(parsed)``,
which includes the raw date), falling back to an exact match on sender,
recipients, subject and body when exactly one source date fits. Dated emails
found the same way are checked against their stored date to prove the method.

Only NULL ``date_sent`` values are filled; nothing is overwritten. With
``--apply`` (and only if every gate passes) the dates are written in one
transaction with an audit-log entry listing each document, so the change can
be undone. Without it nothing is written.

Run by .github/workflows/reprepare-email-pages.yml with the API service's
configuration. The repository is public: this prints counts only.

Usage: python restore_pst_email_dates.py <production_set_id> [--apply]
"""

import asyncio
import hashlib
import logging
import os
import shutil
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import DateTime, bindparam, select, text  # noqa: E402
from sqlalchemy.dialects.postgresql import ARRAY, UUID  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import AuditLog, Document, IngestJob, ProductionSet, ProductionSetItem  # noqa: E402
from app.services import pst_reader, storage  # noqa: E402
from app.services.ingest_native import _serialize_message  # noqa: E402
from app.services.metadata_normalize import normalize_date  # noqa: E402

logging.disable(logging.CRITICAL)  # library logs can carry names and paths


def fmt(c):
    return ", ".join(f"{k}={v}" for k, v in sorted(c.items())) or "(none)"


def parse_raw_date(raw):
    """The raw PST date as ingest should have read it (UTC)."""
    if not raw or not isinstance(raw, str):
        return None
    dt = normalize_date(raw)
    if dt is not None:
        return dt
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def field_key(from_, to, cc, subject, body):
    """Exact-content key, stored the way ingest stores the fields (blank -> None).
    None when there is too little to identify an email (no sender, or neither
    subject nor body): such a key would match unrelated blank items."""
    parts = [v or None for v in (from_, to, cc, subject, body)]
    if not parts[0] or not (parts[3] or parts[4]):
        return None
    return hashlib.sha256(repr(parts).encode("utf-8", "surrogatepass")).hexdigest()


PR_MESSAGE_FLAGS = 0x0E07
MSGFLAG_UNSENT = 0x0008
EARLIEST = datetime(1990, 1, 1, tzinfo=timezone.utc)


def _source_of(item, parsed) -> str:
    """Where to_parsed took the date from, for an item with no header date:
    'unsent' (a draft: its delivery time is only when it was last saved),
    'submit' (client_submit_time: when it was sent) or 'delivery'."""
    flags = pst_reader._prop_int(item, PR_MESSAGE_FLAGS) or 0
    if flags & MSGFLAG_UNSENT:
        return "unsent"
    try:
        return "submit" if getattr(item, "client_submit_time", None) is not None else "delivery"
    except Exception:
        return "delivery"


def scan(handle, undated_hash, undated_key, dated_hash, found, stats):
    """Walk every item of an opened PST in the explode Job's order.

    ``found['hash'][h]`` collects (raw date, source) for undated fingerprints,
    ``found['key'][k]`` raw dates for undated content keys (reported, never
    written); ``found['check']`` pairs (stored, re-read) for dated emails."""
    for _path, folder in pst_reader.folders(handle):
        for pos in range(folder.get_number_of_sub_messages()):
            stats["items"] += 1
            try:
                item = folder.get_sub_message(pos)
                kind = pst_reader.item_kind(item)
                parsed = pst_reader.to_parsed(item, kind)
            except Exception:
                stats["unreadable"] += 1
                continue
            h = hashlib.sha256(_serialize_message(parsed)).hexdigest()
            if h in undated_hash:
                found["hash"][h].add((parsed.date_sent or "", _source_of(item, parsed)))
                continue
            if h in dated_hash:
                found["check"].append((dated_hash[h], parse_raw_date(parsed.date_sent)))
                continue
            k = field_key(parsed.from_, parsed.to, parsed.cc, parsed.subject, parsed.body_text)
            if k is not None and k in undated_key:
                found["key"][k].add(parsed.date_sent or "")


def resolve(undated, found):
    """doc id -> (date, source) for each undated email whose own source item
    (by fingerprint) has exactly one readable date and was sent. Content-only
    matches are counted, never written: the item may not be the document's."""
    out, why = {}, {}
    for doc_id, h, k in undated:
        hits = found["hash"].get(h)
        if not hits:
            if k is not None and found["key"].get(k):
                why[doc_id] = "content match only (not written)"
            else:
                why[doc_id] = "not found in source"
            continue
        dates = {parse_raw_date(r) for r, _ in hits}
        sources = {src for _, src in hits}
        if "unsent" in sources:
            why[doc_id] = "unsent draft (no sent date)"
            continue
        if len(dates) != 1:
            why[doc_id] = "several different source dates"
            continue
        dt = dates.pop()
        if dt is None:
            why[doc_id] = "source has no date" if {r for r, _ in hits} == {""} else "date not readable"
            continue
        out[doc_id] = (dt, "fingerprint/" + "+".join(sorted(sources)))
    return out, why


def work_dir():
    best = max(("/mnt", os.environ.get("RUNNER_TEMP") or "/tmp", "/tmp"),
               key=lambda p: shutil.disk_usage(p).free if os.path.isdir(p) and os.access(p, os.W_OK) else -1)
    return best


async def main(set_id: int, apply: bool) -> int:
    async with async_session() as db:
        ps = await db.get(ProductionSet, set_id)
        if ps is None:
            print("STOPPED: no such set")
            return 1
        pid = ps.production_id
        actor = ps.locked_by or ps.created_by
        emails = (Document.production_id == pid, Document.file_type == "email")
        dated_rows = (await db.execute(
            select(Document.file_hash_sha256, Document.date_sent)
            .where(*emails, Document.date_sent.is_not(None))
        )).all()
        rows = (await db.execute(
            select(Document.id, Document.file_hash_sha256, Document.email_from, Document.email_to,
                   Document.email_cc, Document.email_subject, Document.text_content)
            .where(*emails, Document.date_sent.is_(None), ~Document.metadata_.has_key("Parent"))
        )).all()
        kinds = dict((await db.execute(
            select(Document.id, Document.metadata_["PST Item Type"].astext)
            .where(*emails, Document.date_sent.is_(None))
        )).all())
        set_disp = dict((await db.execute(
            select(ProductionSetItem.document_id, ProductionSetItem.disposition)
            .where(ProductionSetItem.production_set_id == set_id)
        )).all())
        jobs = (await db.execute(select(IngestJob.survey).where(IngestJob.production_id == pid))).all()

    dated_hash = {h: sent for h, sent in dated_rows if h}
    undated, undated_hash, undated_key = [], set(), set()
    for doc_id, h, f, t, c, subj, body in rows:
        k = field_key(f, t, c, subj, body)
        undated.append((doc_id, h, k))
        if k is not None:
            undated_key.add(k)
        if h:
            undated_hash.add(h)
    del rows
    print(f"== emails in the production: {len(dated_rows) + len(undated)}; undated: {len(undated)}")
    print(f"   undated in this set by disposition: "
          f"{fmt(Counter(set_disp[d] for d, _, _ in undated if d in set_disp))}")

    keys = sorted({k for (survey,) in jobs for k in (survey or {})
                   if isinstance(k, str) and k.lower().endswith(".pst")})
    bucket = storage.get_bucket()
    containers, seen = [], set()
    for key in keys:
        blob = bucket.get_blob(key)
        if blob is None:
            continue
        ident = (blob.size, blob.crc32c)
        if ident in seen:
            continue
        seen.add(ident)
        containers.append((key, blob.size))
    print(f"== source PSTs: {len(keys)} recorded, {len(containers)} distinct in storage")
    if not containers:
        print("STOPPED: no source PST to read")
        return 1

    found = {"hash": defaultdict(set), "key": defaultdict(set), "check": []}
    stats = Counter()
    base = work_dir()
    for i, (key, size) in enumerate(containers, 1):
        if shutil.disk_usage(base).free < size + 2 * 1024**3:
            print(f"STOPPED: not enough disk for PST {i}")
            return 1
        local = os.path.join(base, f"restore-{i}.pst")
        t0 = time.monotonic()
        try:
            storage.download_sliced(key, local)
            t1 = time.monotonic()
            before = stats["items"]
            with pst_reader.open_pst(local, key) as handle:
                scan(handle, undated_hash, undated_key, dated_hash, found, stats)
            print(f"   PST {i}: {stats['items'] - before} items; download {t1 - t0:.0f} s, "
                  f"read {time.monotonic() - t1:.0f} s")
        finally:
            try:
                os.remove(local)
            except FileNotFoundError:
                pass
    print(f"== items read: {stats['items']}; unreadable: {stats['unreadable']}")

    agree = sum(1 for stored, got in found["check"] if got is not None and stored == got)
    differ = sum(1 for stored, got in found["check"] if got is not None and stored != got)
    nodate = sum(1 for _, got in found["check"] if got is None)
    print(f"== fingerprint check on already-dated emails found again: {len(found['check'])} "
          f"(same date {agree}, different {differ}, source undated {nodate})")

    restored, why = resolve(undated, found)
    print(f"== undated emails with a date recovered: {len(restored)} of {len(undated)}; "
          f"by {fmt(Counter(how for _, how in restored.values()))}")
    print(f"   not recovered: {fmt(Counter(why.values()))}")
    in_set = Counter("/".join((set_disp[d], r, kinds.get(d) or "email"))
                     for d, r in why.items() if d in set_disp)
    print(f"   not recovered in this set (disposition/reason/item type): {fmt(in_set)}")
    print(f"   recovered in this set by disposition: "
          f"{fmt(Counter(set_disp[d] for d in restored if d in set_disp))}")

    now = datetime.now(timezone.utc)
    implausible = sum(1 for dt, _ in restored.values() if not EARLIEST <= dt <= now)
    print(f"   restored dates outside 1990..now: {implausible}")
    gates = {
        "fingerprints reproduce (dated emails found again)": len(found["check"]) > 0,
        "every dated email re-reads to its stored date": differ == 0,
        "every restored date is plausible": implausible == 0,
        "something to restore": len(restored) > 0,
    }
    for name, ok in gates.items():
        print(f"   gate {'PASS' if ok else 'FAIL'}: {name}")
    if not apply:
        print("== read-only run: nothing written")
        return 0
    if not all(gates.values()):
        print("STOPPED: a gate failed; nothing written")
        return 1

    ids = sorted(restored, key=str)
    stmt = text(
        f"UPDATE {Document.__tablename__} AS d SET date_sent = v.dt "
        "FROM unnest(CAST(:ids AS uuid[]), CAST(:dts AS timestamptz[])) AS v(id, dt) "
        "WHERE d.id = v.id AND d.date_sent IS NULL RETURNING d.id"
    ).bindparams(bindparam("ids", type_=ARRAY(UUID(as_uuid=True))),
                 bindparam("dts", type_=ARRAY(DateTime(timezone=True))))
    restored_at = datetime.now(timezone.utc)  # pages made before this lack the date
    async with async_session() as db:
        async with db.begin():
            written = {r[0] for r in (await db.execute(
                stmt, {"ids": ids, "dts": [restored[d][0] for d in ids]})).all()}
            db.add(AuditLog(
                user_id=actor, user_email="maintenance-script",
                action="documents_email_dates_restored", resource_type="production",
                resource_id=str(pid), production_id=pid,
                details={
                    "run_by": "one-off maintenance job, not an in-app action (user_id is the "
                              "production set's owner, for attribution only)",
                    "reason": "PST ingest dropped dates with fractional seconds; restored from "
                              "the source PST (date_sent was empty; nothing overwritten)",
                    "production_set_id": set_id,
                    "restored_at": restored_at.isoformat(),
                    "documents": [{"id": str(d), "date_sent": restored[d][0].isoformat(),
                                   "matched_by": restored[d][1]} for d in ids if d in written],
                },
            ))
    print(f"== written: {len(written)} documents now have date_sent (audit entry added)")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    try:
        sys.exit(asyncio.run(main(int(args[0]), "--apply" in sys.argv)))
    except Exception as e:  # never print values: the repository is public
        print(f"FAILED: {type(e).__name__}")
        sys.exit(2)
