"""Read-only, counts only: where a matter's Not Responsive tags came from.

Every tagging path writes its DocumentTag rows and its audit entry in one
transaction, and both take their timestamp from the database's now() (the
transaction start), so a tag row is attributed to the audit entry with the same
user and the same timestamp. Prints counts and flags only - never names,
numbers, search text or search dates: the repository is public.

Usage: python nr_tag_diag.py <production_set_id>
"""

import asyncio
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import or_, select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import (  # noqa: E402
    AuditLog, Document, DocumentTag, ProductionSet, ProductionSetItem, Tag,
)
from app.models_review import AIReviewResult, ReviewProject  # noqa: E402
from app.services.search import build_search_conditions, document_date  # noqa: E402
from app.services.sql_arrays import ids_match  # noqa: E402

NR_NAME = re.compile(r"\bno[nt][\s_-]*responsive\b", re.I)
RESP_NAME = re.compile(r"^\s*responsive\s*$", re.I)
SEEDED = {"Responsive", "Not Responsive", "Needs Review"}
TAG_ACTIONS = (
    "tag_applied", "bulk_tag_applied", "bulk_tag_by_query", "ai_suggestion_accepted",
    "ai_suggestion_overridden", "ai_suggestions_bulk_accepted", "qc_decision", "tag_removed",
)


def label(tag) -> str:
    return tag.name if tag.name in SEEDED else f"custom tag #{tag.id}"


def fmt(counter) -> str:
    items = sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))
    return ", ".join(f"{k}={v}" for k, v in items) or "none"


def size_bucket(n: int) -> str:
    for hi, name in ((1, "1"), (5, "2-5"), (20, "6-20"), (100, "21-100"), (1000, "101-1000")):
        if n <= hi:
            return name
    return ">1000"


def as_date(v):
    return date.fromisoformat(v[:10]) if isinstance(v, str) and v else None


async def main(set_id: int) -> int:
    async with async_session() as db:
        base = await db.get(ProductionSet, set_id)
        pid = base.production_id

        # ── sets ──
        sets = (await db.execute(
            select(ProductionSet).where(ProductionSet.production_id == pid).order_by(ProductionSet.id)
        )).scalars().all()
        items = (await db.execute(
            select(ProductionSetItem.production_set_id, ProductionSetItem.document_id,
                   ProductionSetItem.disposition)
            .where(ProductionSetItem.production_set_id.in_([s.id for s in sets]))
        )).all()
        set_docs = defaultdict(dict)
        for sid, doc_id, disp in items:
            set_docs[sid][doc_id] = disp or "?"
        newest = sets[-1] if sets else None

        # ── tags ──
        tags = (await db.execute(
            select(Tag).where(or_(Tag.production_id.is_(None), Tag.production_id == pid))
        )).scalars().all()
        nr_ids = {t.id for t in tags if NR_NAME.search(t.name)}
        resp_ids = {t.id for t in tags if t.category == "responsiveness" and RESP_NAME.match(t.name)}
        by_id = {t.id: t for t in tags}

        # ── documents ──
        docs = {}
        for row in (await db.execute(
            select(Document.id, Document.bates_begin, Document.family_id, Document.file_type,
                   Document.date_sent, Document.date_created)
            .where(Document.production_id == pid)
        )).all():
            docs[row.id] = row
        fam_size = Counter(d.family_id for d in docs.values() if d.family_id)
        root_type = {d.family_id: (d.file_type or "?") for d in docs.values()
                     if d.family_id and d.bates_begin == d.family_id}

        def fam_kind(doc_id):
            d = docs.get(doc_id)
            if d is None or not d.family_id or fam_size[d.family_id] <= 1:
                return "no family"
            rt = root_type.get(d.family_id, "?")
            kind = "zip" if rt == "zip" else ("email" if rt in ("email", "msg", "eml") else rt)
            return f"{kind} family"

        dtags = (await db.execute(
            select(DocumentTag.document_id, DocumentTag.tag_id, DocumentTag.applied_by,
                   DocumentTag.applied_at)
            .join(Document, Document.id == DocumentTag.document_id)
            .where(Document.production_id == pid,
                   DocumentTag.tag_id.in_(list(nr_ids | resp_ids) or [-1]))
        )).all()
        has_nr = {r.document_id for r in dtags if r.tag_id in nr_ids}
        has_resp = {r.document_id for r in dtags if r.tag_id in resp_ids}
        nr_rows = [r for r in dtags if r.tag_id in nr_ids]

        restore = (await db.execute(
            select(AuditLog).where(AuditLog.production_id == pid,
                                   AuditLog.action == "documents_email_dates_restored")
            .order_by(AuditLog.id.desc()).limit(1)
        )).scalar_one_or_none()
        restored = {d["id"] for d in (restore.details.get("documents") or [])} if restore else set()
        restored_at = restore.created_at if restore else None

        audits = (await db.execute(
            select(AuditLog).where(
                AuditLog.action.in_(TAG_ACTIONS),
                or_(AuditLog.production_id == pid,
                    (AuditLog.production_id.is_(None)) & (AuditLog.action == "bulk_tag_applied")),
            )
        )).scalars().all()

        projects = (await db.execute(
            select(ReviewProject.id).where(ReviewProject.production_id == pid)
        )).scalars().all()
        ai = (await db.execute(
            select(AIReviewResult.ai_decision, AIReviewResult.attorney_decision)
            .where(AIReviewResult.project_id.in_(projects or [-1]))
        )).all()

    users = Counter(r.applied_by for r in nr_rows)
    alias = {u: f"U{i + 1}" for i, (u, _) in enumerate(users.most_common())}

    def who(u):
        tag = alias.get(u, "other")
        if newest is not None and u == newest.created_by:
            tag += "(built newest set)"
        return tag

    print(f"matter documents: {len(docs)}; families with 2+ members: "
          f"{sum(1 for n in fam_size.values() if n > 1)}; largest family: {max(fam_size.values(), default=0)}")
    print("family roots by type (2+ members): " + fmt(Counter(
        root_type.get(f, '?') for f, n in fam_size.items() if n > 1)))
    print("responsiveness tags: " + "; ".join(
        f"{label(t)} (cat={t.category}, scope={'matter' if t.production_id else 'global'})"
        for t in tags if t.category == "responsiveness" or t.id in nr_ids))
    print(f"documents: Not Responsive={len(has_nr)}, Responsive={len(has_resp)}, "
          f"both={len(has_nr & has_resp)}, neither={len(set(docs) - has_nr - has_resp)}")
    print("Not Responsive docs by family kind: " + fmt(Counter(fam_kind(d) for d in has_nr)))
    print("Not Responsive docs by own date: " + fmt(Counter(
        "undated" if not (docs[d].date_sent or docs[d].date_created) else
        ("restored tonight" if str(d) in restored else "dated") for d in has_nr if d in docs)))

    for s in sets:
        members = set_docs.get(s.id, {})
        nr_in = Counter(disp for d, disp in members.items() if d in has_nr)
        print(f"set #{s.id} ({s.status}): members={len(members)} "
              f"by disposition: {fmt(Counter(members.values()))}; now Not Responsive: {fmt(nr_in)}")

    # ── timeline ──
    print("Not Responsive applied, by day: " + fmt(Counter(str(r.applied_at.date()) for r in nr_rows)))
    by_day_user = Counter((str(r.applied_at.date()), who(r.applied_by)) for r in nr_rows)
    print("by day and user: " + fmt(Counter({f"{d} {u}": n for (d, u), n in by_day_user.items()})))
    if restored_at:
        after = sum(1 for r in nr_rows if r.applied_at >= restored_at)
        print(f"applied after tonight's date restore: {after}")

    # ── attribution ──
    idx = defaultdict(list)
    for a in audits:
        idx[(a.user_id, a.created_at)].append(a)

    def source_of(r):
        doc = str(r.document_id)
        for a in idx.get((r.applied_by, r.applied_at), []):
            d = a.details or {}
            if a.action == "tag_applied" and d.get("tag_id") == r.tag_id and \
                    doc in (a.resource_id, d.get("document_id")):
                if d.get("propagated"):
                    return f"propagated ({d.get('relationship_type')})", a
                if d.get("via"):
                    return "Claude connector", a
                if d.get("family"):
                    if d.get("source_document_id") in (None, doc):
                        return "whole-family tag: the doc clicked", a
                    return "whole-family tag: spread from a family member", a
                return "single document", a
            if a.action == "bulk_tag_by_query" and d.get("tag_id") == r.tag_id:
                return "bulk tag by search", a
            if a.action == "bulk_tag_applied" and r.tag_id in (d.get("tag_ids") or []) and \
                    doc in (d.get("doc_ids") or []):
                return "bulk tag (selected docs)", a
            if a.action in ("ai_suggestion_accepted", "ai_suggestion_overridden") and \
                    a.resource_id == doc and d.get("tag_id") == r.tag_id:
                bulk = any(b.action == "ai_suggestions_bulk_accepted"
                           for b in idx[(r.applied_by, r.applied_at)])
                return ("AI review bulk accept" if bulk else f"AI review {a.action[3:]}"), a
            if a.action == "qc_decision":
                return "QC overturn", a
        return "unattributed", None

    sources = Counter()
    per_event = defaultdict(list)
    family_events = defaultdict(list)
    for r in nr_rows:
        src, a = source_of(r)
        sources[src] += 1
        if src == "bulk tag by search":
            per_event[a.id].append(r.document_id)
        if src.startswith("whole-family"):
            family_events[(a.created_at, (a.details or {}).get("source_document_id"))].append(r.document_id)
    print("Not Responsive tags by source: " + fmt(sources))

    # ── whole-family clicks ──
    if family_events:
        sizes = Counter(size_bucket(len(v)) for v in family_events.values())
        print(f"whole-family NR clicks: {len(family_events)}; docs per click: {fmt(sizes)}; "
              f"largest: {max(len(v) for v in family_events.values())}")
        print("  docs from those clicks by family kind: " + fmt(Counter(
            fam_kind(d) for v in family_events.values() for d in v)))
    switched_resp = sum(
        1 for a in audits if a.action == "tag_applied" and (a.details or {}).get("tag_id") in nr_ids
        and resp_ids & set((a.details or {}).get("replaced_tag_ids") or []))
    print(f"whole-family NR tags that replaced Responsive: {switched_resp}")
    removed = Counter(
        ("family" if (a.details or {}).get("family") else "single")
        for a in audits if a.action == "tag_removed" and (a.details or {}).get("tag_id") in resp_ids)
    print("Responsive removed by hand: " + fmt(removed))

    # ── bulk tag by search ──
    bq = sorted((a for a in audits if a.action == "bulk_tag_by_query"), key=lambda a: a.id)
    print(f"bulk-tag-by-search events in matter: {len(bq)} "
          f"(Not Responsive: {sum(1 for a in bq if (a.details or {}).get('tag_id') in nr_ids)})")
    n = 0
    totals = Counter()
    for a in bq:
        d = a.details or {}
        t = by_id.get(d.get("tag_id"))
        tname = label(t) if t else "?"
        c = d.get("criteria") or {}
        flags = []
        if "doc_ids" in c:
            flags.append(f"explicit docs={len(c['doc_ids'])}")
        else:
            for k in ("q", "metadata", "file_type", "source_party", "source_type",
                      "email_address", "folder_id", "entity_id", "tag_id", "custodian"):
                if c.get(k):
                    flags.append(k)
            if c.get("date_from"):
                flags.append("date_from")
            if c.get("date_to"):
                flags.append("date_to")
            if c.get("whole_production"):
                flags.append("whole_production")
        n += 1
        line = (f"  #{n} {a.created_at:%Y-%m-%d %H:%M} {who(a.user_id)} tag={tname} "
                f"tagged={d.get('tagged')} switched={d.get('switched')} left={d.get('left')} "
                f"conflict={d.get('conflict_action')} attachments={d.get('include_attachments')} "
                f"criteria=[{', '.join(flags) or 'none'}]")
        print(line)
        ids = per_event.get(a.id) or []
        if not ids:
            continue
        print(f"     still Not Responsive from this event: {len(ids)}; by family kind: "
              + fmt(Counter(fam_kind(x) for x in ids)))
        if "doc_ids" in c:
            direct = {x for x in ids if str(x) in set(c["doc_ids"])}
        else:
            try:
                async with async_session() as db:
                    conds, _, _ = build_search_conditions(
                        c.get("q") or "", production_id=c.get("production_id"),
                        accessible_production_ids=[pid], metadata_filters=c.get("metadata") or None,
                        file_type=c.get("file_type"), source_party=c.get("source_party"),
                        source_type=c.get("source_type"), email_address=c.get("email_address"),
                        email_scope=c.get("email_scope") or "from",
                        date_from=as_date(c.get("date_from")), date_to=as_date(c.get("date_to")),
                        tz=c.get("tz"), folder_id=c.get("folder_id"), entity_id=c.get("entity_id"),
                        tag_id=c.get("tag_id"))
                    now_match = set((await db.execute(
                        select(Document.id).where(*conds, ids_match(Document.id, ids))
                    )).scalars().all())
            except Exception as e:  # report, never abort the rest of the report
                print(f"     could not replay the search: {type(e).__name__}")
                continue
            dated_search = bool(c.get("date_from") or c.get("date_to"))
            direct = {x for x in now_match if not (dated_search and str(x) in restored)}
        via = [x for x in ids if x not in direct]
        print(f"     matched the search itself: {len(direct)}; pulled in as family members: {len(via)}")
        if via:
            fams = Counter(docs[x].family_id for x in via if x in docs)
            print(f"     pulled-in docs by family kind: {fmt(Counter(fam_kind(x) for x in via))}; "
                  f"families: {len(fams)}; largest: {max(fams.values(), default=0)}")
            roles = Counter("parent (family root)" if x in docs and docs[x].bates_begin == docs[x].family_id
                            else "attachment" for x in via)
            direct_roles = Counter("parent (family root)" if x in docs and docs[x].bates_begin == docs[x].family_id
                                   else "attachment" for x in direct if x in docs and docs[x].family_id
                                   and fam_size[docs[x].family_id] > 1)
            totals["via_parent"] += roles["parent (family root)"]
            totals["via_attachment"] += roles["attachment"]
            if not (c.get("date_from") or c.get("date_to")):
                totals["kw_via_parent"] += roles["parent (family root)"]
            print(f"     pulled-in by role: {fmt(roles)}; family members that matched directly: {fmt(direct_roles)}")
            if c.get("date_from") or c.get("date_to"):
                # Would the pulled-in doc have matched the date bounds on its own?
                async with async_session() as db:
                    conds, _, _ = build_search_conditions(
                        "", production_id=pid, date_from=as_date(c.get("date_from")),
                        date_to=as_date(c.get("date_to")), tz=c.get("tz"))
                    own = set((await db.execute(
                        select(Document.id).where(*conds, ids_match(Document.id, via))
                    )).scalars().all())
                    undated = set((await db.execute(
                        select(Document.id).where(ids_match(Document.id, via), document_date().is_(None))
                    )).scalars().all())
                print(f"     pulled-in docs by own date vs the search's date bounds: "
                      f"inside={len(own)}, outside={len(via) - len(own) - len(undated)}, "
                      f"undated={len(undated)}")

    print("pulled-in totals: " + fmt(totals))
    # parent emails now Not Responsive whose own text did not match any NR search
    # but whose attachment did are the ones worth a second look.

    # ── AI review ──
    print(f"AI review projects: {len(projects)}; results by AI call: "
          + fmt(Counter(r.ai_decision for r in ai)))
    print("  attorney decisions: " + fmt(Counter(
        ("undecided" if r.attorney_decision is None else
         "agree" if r.attorney_decision == "agree" else "override") for r in ai)))
    for a in sorted((a for a in audits if a.action == "ai_suggestions_bulk_accepted"), key=lambda a: a.id):
        print(f"  bulk accept {a.created_at:%Y-%m-%d %H:%M} {who(a.user_id)}: "
              f"accepted={(a.details or {}).get('count')} min_confidence={(a.details or {}).get('min_confidence')}")

    print(f"restored-date emails: {len(restored)}; now Not Responsive: "
          f"{sum(1 for d in has_nr if str(d) in restored)}; now Responsive: "
          f"{sum(1 for d in has_resp if str(d) in restored)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(int(sys.argv[1]))))
