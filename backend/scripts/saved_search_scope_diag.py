"""Read-only, counts only: which saved search covers a matter's review batch,
and what its documents look like to an AI reviewer.

For every saved search: its id, its owner (as an index, never a name), when it
was made, whether the search box would run it as keyword or "Ask" search, the
names (not values) of its stored filters, and how many of the matter's
documents its text matches. For the searches near the target size, the shape
of the matched set: emails vs attachments, text present and how long, family
members outside the match, current responsiveness tags and set membership.
Prints counts only - never names, search text, numbers or dates beyond the day
a search was saved: the repository is public.

Usage: python saved_search_scope_diag.py <production_set_id> [target]
"""

import asyncio
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select  # noqa: E402

from app.database import async_session  # noqa: E402
from app.models import (  # noqa: E402
    Document, DocumentTag, ProductionSet, ProductionSetItem, SavedSearch, Tag,
)
from app.services.search import build_search_conditions  # noqa: E402

SEEDED = ("Responsive", "Not Responsive", "Needs Review", "Privileged", "Key Document")
ASK = re.compile(r"\b(what|where|who|when|why|how|which|find|show|any|all)\b", re.I)


def would_ask(q: str) -> bool:
    """The search box's own rule (frontend detectSearchMode)."""
    return len(q) > 40 or bool(ASK.search(q)) or "?" in q


def bucket(n: int) -> str:
    for hi, name in ((0, "0"), (2_000, "1-2k"), (12_000, "2k-12k"), (50_000, "12k-50k"),
                     (200_000, "50k-200k"), (1_000_000, "200k-1M")):
        if n <= hi:
            return name
    return ">1M"


def fmt(counter) -> str:
    items = sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0])))
    return ", ".join(f"{k}={v}" for k, v in items) or "none"


async def shape(db, pid: int, ids: set, sets) -> None:
    rows = (await db.execute(
        select(Document.id, Document.bates_begin, Document.family_id, Document.email_from,
               Document.email_to, Document.email_cc, Document.file_type,
               func.coalesce(func.char_length(Document.text_content), -1))
        .where(Document.id.in_(ids))
    )).all()
    roots, attach, header_rows = 0, 0, 0
    text = Counter()
    types = Counter()
    families = set()
    for _id, bates, fam, frm, to, cc, ftype, tlen in rows:
        is_attach = bool(fam) and fam != bates
        attach += is_attach
        roots += not is_attach
        header_rows += bool(frm or to or cc)
        text["none" if tlen < 0 else bucket(tlen)] += 1
        types[(ftype or "?").lower()[:12]] += 1
        if fam:
            families.add(fam)
    print(f"    rows={len(rows)} top-level={roots} attachments={attach} with-email-headers={header_rows}")
    print(f"    text length: {fmt(text)}")
    print(f"    file types (top 8): {fmt(Counter(dict(types.most_common(8))))}")

    if families:
        fam_rows = (await db.execute(
            select(Document.id, Document.bates_begin, Document.family_id)
            .where(Document.production_id == pid, Document.family_id.in_(families))
        )).all()
        outside_attach = sum(1 for d, b, f in fam_rows if d not in ids and f != b)
        outside_parent = sum(1 for d, b, f in fam_rows if d not in ids and f == b)
        print(f"    families={len(families)} family members not in the match: "
              f"attachments={outside_attach} parents={outside_parent}")

    tagged = (await db.execute(
        select(Tag.name, func.count(func.distinct(DocumentTag.document_id)))
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(DocumentTag.document_id.in_(ids), Tag.name.in_(SEEDED))
        .group_by(Tag.name)
    )).all()
    print(f"    current tags: {fmt(Counter(dict(tagged)))}")

    for s in sets:
        members = (await db.execute(
            select(ProductionSetItem.disposition, func.count())
            .where(ProductionSetItem.production_set_id == s.id,
                   ProductionSetItem.document_id.in_(ids))
            .group_by(ProductionSetItem.disposition)
        )).all()
        if members:
            print(f"    in set {s.id}: {fmt(Counter({d or '?': n for d, n in members}))}")


async def main(set_id: int, target: int) -> int:
    async with async_session() as db:
        pid = (await db.get(ProductionSet, set_id)).production_id
        sets = (await db.execute(
            select(ProductionSet).where(ProductionSet.production_id == pid).order_by(ProductionSet.id)
        )).scalars().all()
        newest_builder = sets[-1].created_by if sets else None
        total = (await db.execute(
            select(func.count()).select_from(Document).where(Document.production_id == pid)
        )).scalar_one()
        print(f"matter documents={total}")

        searches = (await db.execute(select(SavedSearch).order_by(SavedSearch.id))).scalars().all()
        owners: dict[str, int] = {}
        near = []
        print(f"saved searches={len(searches)}")
        for s in searches:
            who = owners.setdefault(s.created_by, len(owners) + 1)
            flag = " (built newest set)" if s.created_by == newest_builder else ""
            q = s.query or ""
            keys = sorted((s.filters or {}).keys())
            try:
                conds, _ts, has = build_search_conditions(q, production_id=pid)
                n = (await db.execute(
                    select(func.count()).select_from(Document).where(*conds)
                )).scalar_one() if has else 0
            except Exception as e:  # an unparseable query or timezone: say so, never the text
                n = f"error:{type(e).__name__}"
            mode = "ask" if would_ask(q) else "keyword"
            print(f"  search #{s.id} owner #{who}{flag} saved {s.created_at:%Y-%m-%d} "
                  f"mode={mode} filters={keys or '-'} keyword-matches={n}")
            if isinstance(n, int) and n and abs(n - target) <= target * 0.5:
                near.append((abs(n - target), s, conds))

        for _d, s, conds in sorted(near, key=lambda t: t[0])[:3]:
            ids = set((await db.execute(select(Document.id).where(*conds))).scalars().all())
            print(f"\nsearch #{s.id}: {len(ids)} documents")
            await shape(db, pid, ids, sets)
    return 0


if __name__ == "__main__":
    target = int(sys.argv[2]) if len(sys.argv) > 2 else 4000
    sys.exit(asyncio.run(main(int(sys.argv[1]), target)))
