"""Pre-lock validation for production sets (P2-3.5). DB-aware.

Adapted from Relativity's staging validation: conflicts are surfaced and
must be resolved or explicitly overridden — never silently produced.
Dispositions are derived live so validation works on draft sets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Annotation,
    Document,
    DocumentTag,
    ProductionSet,
    Redaction,
    RedactionQCDecision,
    Tag,
)
from app.services.designations import combine_designations
from app.services.email_images import data_image_hashes, is_image_name
from app.services.sql_arrays import ids_match, strings_match
from app.services.families import is_attachment
from app.services.imaging import STALE_IMAGING, imaging_kind, native_first
from app.services.privilege import effective_disposition, qc_status
from app.services.redacted_metadata import blanked_fields

# Conflicts no override can wave through: lock must wait for them to clear.
# no_images: nothing to render and no native to ship (or the document has
# redactions, which must never go out as an unredacted native).
NON_OVERRIDABLE = frozenset({"needs_pages", "no_images"})
# Informational lines, not conflicts: they don't count toward total.
# inline_omitted: attachments lock will leave out (their images are drawn
# inside their produced email's pages).
INFORMATIONAL = frozenset({"auto_native", "inline_omitted", "inline_kept"})


def chosen_native(file_type: str | None, native_path: str | None,
                  native_file_types: list | None) -> bool:
    """The set's native types match the stored file_type (e.g. "xlsx") or its
    category (e.g. "spreadsheet")."""
    chosen = native_file_types or []
    if not chosen or not native_path:
        return False
    from app.schemas import get_file_type
    return file_type in chosen or get_file_type(native_path, 0) in chosen


def native_mode(*, disposition: str, file_type: str | None, native_path: str | None,
                has_images: bool, imaging_status: str | None, redaction_count: int,
                native_file_types: list | None) -> str | None:
    """How a member ships natively: "chosen" (the set's native types),
    "auto" (it can't be imaged, so it goes out natively instead of blocking
    the lock), or None (it's produced as images). Shared by validation and
    lock so what validation shows is what lock snapshots.

    Never "auto" for a document with redactions: an unredacted native must
    not stand in for redacted pages."""
    if disposition != "produce" or not native_path:
        return None
    if chosen_native(file_type, native_path, native_file_types):
        return "chosen"
    if has_images or redaction_count or file_type == "email":
        return None
    probe = type("D", (), dict(image_paths=[], file_type=file_type, native_path=native_path))
    if imaging_kind(probe) is None:
        return "auto"   # no way to image this type
    if imaging_status in ("queued", "running"):
        return None     # being prepared: wait for it
    if imaging_status == "failed" or native_first(probe):
        return "auto"   # conversion failed, or a spreadsheet nobody prepared
    return None


STALLED_ERROR = "preparing stopped without finishing"


def prep_state(imaging_status: str | None, requested_at, now) -> str:
    """Where a document stands in "prepare pages": in_progress, failed, or
    not_started. A job still marked queued/running past STALE_IMAGING died
    without recording a result; it is reported as failed so it can be retried
    (the prepare endpoint re-queues it on the same rule)."""
    if imaging_status in ("queued", "running"):
        if requested_at is None:
            return "in_progress"
        if requested_at.tzinfo is None:
            requested_at = requested_at.replace(tzinfo=timezone.utc)
        return "in_progress" if now - requested_at < STALE_IMAGING else "failed"
    if imaging_status == "failed":
        return "failed"
    return "not_started"


# ── Inline images drawn inside email pages ───────────────────────────────────
# Laying an email out on pages draws its inline images inside the email and
# records, in the email's inline_drawn, which family attachment documents
# those images are, and in inline_replaced which of them the drawing stands
# in for (small single-frame logos and icons drawn at about their size; see
# email_images). Each is still a document of its own: a set may leave a
# replaced one out (omit_inline_attachments), and an image that must not be
# produced, or that carries a stricter legend, shows anyway inside the
# email's pages.

@dataclass(frozen=True)
class InlineMember:
    """What the inline-image rules need to know about one set member."""
    id: Any
    control_number: str | None
    disposition: str            # effective: produce | redact_in_part | withhold
    native: str | None          # native_mode(): "chosen", "auto", or None (images)
    has_images: bool
    imaged_from: str | None
    inline_drawn: tuple         # str ids of the attachments its pages draw
    sensitive: str | None       # why its image must not show (None: it may)
    inline_replaced: tuple = ()  # of inline_drawn, those the drawing stands in for
    designation: str | None = None  # the legend its pages get (own, else the set's)
    pages: int | None = None    # its own page count, when known
    has_text: bool = False      # extracted or OCR'd text of its own
    # Its own designation tags only. What a drawn image must not lose: the
    # set's default is no legend of the image's own, and an email whose own
    # legend replaces the default isn't lowering it.
    own_designation: str | None = None
    sha256: str | None = None   # its file's, lowercase (drawn attachments only)
    file_name: str | None = None
    # Its pages record what they draw (inline_drawn set by a layout that
    # checks each image lands on the page), not a legacy layout's guess.
    recorded: bool = False


@dataclass(frozen=True)
class InlineOther:
    """A drawn attachment that isn't a member of the set."""
    control_number: str | None
    sensitive: str | None
    designation: str | None     # its own designation tags only


def inline_sensitivity(privileged: bool, redactions: int, override: str | None) -> str | None:
    """Why a document's image must not be shown as is: privilege-tagged,
    redacted, or set to withhold / redact in part. None: plain produce."""
    if privileged:
        return "privilege-tagged"
    if redactions:
        return "has redactions"
    if override == "withhold":
        return "set to withhold"
    if override == "redact_in_part":
        return "set to redact in part"
    return None


def _legend_parts(designation: str | None) -> frozenset:
    """combine_designations joins a document's legends with " – "."""
    return frozenset(p.strip() for p in (designation or "").split(" – ") if p.strip())


def legend_covers(parent: str | None, attachment: str | None) -> bool:
    """The parent's legend carries every legend the attachment's would."""
    return _legend_parts(attachment) <= _legend_parts(parent)


def _canonical(value) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        return str(value)


def _drawn(inline_drawn) -> tuple:
    """inline_drawn as canonical str ids (NULL / JSON null: nothing recorded)."""
    return tuple(_canonical(x) for x in inline_drawn) if isinstance(inline_drawn, list) else ()


def _produced_as_images(p: InlineMember) -> bool:
    return p.native is None and p.disposition in ("produce", "redact_in_part")


def _draws_in_produced_pages(p: InlineMember) -> bool:
    """P's current pages are an email layout that will be produced as images."""
    return bool(p.inline_drawn) and p.has_images and p.imaged_from == "email" \
        and _produced_as_images(p)


def _could_be_left_out(a: InlineMember | None, p: InlineMember, chosen: bool = False) -> bool:
    """inline_omissions' rules for the attachment itself (whether a drawing
    replaces it is known only once its email is laid out again). chosen: its
    image is one a reviewer picked, which waives OCR text."""
    return (a is not None and not a.inline_drawn and a.disposition == "produce"
            and not a.sensitive and a.native != "chosen"
            and (a.pages or 0) <= 1 and (chosen or not a.has_text)
            and legend_covers(p.designation, a.own_designation))


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# The cid: references of a body, read in the database: bodies can carry
# megabytes of data: images, and validation is polled while pages prepare.
_CID_REFS = literal_column(
    "ARRAY(SELECT lower(m[1]) FROM regexp_matches(documents.email_body_html, "
    "'cid:([^\"''\\s>)]+)', 'gi') AS m)")
_OUTDATED_BATCH = 500


async def _outdated(db, pending: dict, members: dict, out: dict) -> None:
    """inline_outdated: of the emails in pending (email id -> candidate
    attachments), those whose body may draw one: a cid: naming it, or a
    data: image (its bytes aren't read here; re-preparing finds out)."""
    ids = list(pending)
    flagged: dict = {}
    for i in range(0, len(ids), _OUTDATED_BATCH):
        for did, has_data, refs in (await db.execute(
            select(Document.id, Document.email_body_html.ilike("%data:%"), _CID_REFS)
            .where(ids_match(Document.id, ids[i:i + _OUTDATED_BATCH]))
        )).all():
            names = set()
            for ref in refs or []:
                ref = ref.strip().strip("<>").strip()
                names |= {ref, ref.split("@", 1)[0]}
            shown = [aid for aid, name, by_cid, by_data in pending.get(did, [])
                     if (by_cid and name in names) or (by_data and has_data)]
            if shown:
                flagged[did] = len(shown)
    notes = dict((await db.execute(
        select(Annotation.document_id, func.count(Annotation.id))
        .where(ids_match(Annotation.document_id, list(flagged)))
        .group_by(Annotation.document_id)
    )).all()) if flagged else {}
    for did, n in flagged.items():
        out["inline_outdated"].append({
            "document_id": str(did), "control_number": members[str(did)].control_number,
            "annotations": notes.get(did, 0),
            "detail": "laid out before inline images were drawn: re-prepare it so lock can "
                      "leave out the small or chosen images it shows (up to "
                      f"{_count(n, 'attachment')} of its own); until then they go out as "
                      "pages of their own"})


def _left_out_if_chosen(a: InlineMember | None, p: InlineMember, drawing: set) -> bool:
    """inline_omissions' rules for an attachment a reviewer chose (by its
    image) drawn in P: all but size and OCR text, which the choice waives.
    Its own pages must be prepared: until then its page count is ingest's
    placeholder of 1, and a multi-page TIFF or an animation, drawn in the
    email as its first frame only, would lose the rest."""
    return (a is not None and a.sha256 is not None and str(a.id) not in drawing
            and a.disposition == "produce" and not a.sensitive and a.native != "chosen"
            and a.has_images and (a.pages or 0) <= 1
            and p.recorded and _draws_in_produced_pages(p) and p.disposition == "produce"
            and legend_covers(p.designation, a.own_designation))


def inline_omissions(members: dict, omit: bool, chosen=frozenset()) -> list[dict]:
    """The members lock leaves out of a set that omits inline attachments.
    Shared by validation (its inline_omitted preview) and lock (which takes
    that list), so the two can't disagree.

    members: str(document id) -> InlineMember. An attachment A is left out
    only when all of these hold:
    - A is a member, plain produce (no privilege tag, no redactions, no
      withhold/redact override), not one of the set's native types, and
      draws no other document itself;
    - A is a small image (a logo, an icon, or a screenshot that small): at
      most one page and no text of its own (ingest OCRs every image bigger
      than that), so nothing of it is lost;
    - some member email P produced as images draws A inside the pages it has
      now and that drawing stands in for A (P's inline_replaced);
    - P is produced unredacted (a redaction could cover the image, leaving A
      shown nowhere), and P's legend carries A's own designation tags (A's
      content must not go out under a lesser legend, or none; the set's
      default legend is no tag of A's own).
    chosen: sha256 of images a reviewer picked to leave out too (the set's
    omit_inline_images): an attachment with one of them, drawn by P's
    recorded layout, is left out whatever its size or OCR text, under every
    other rule above.
    Returns {document_id, control_number, parent_control_number, chosen}
    by control number (chosen: left out only because its image was picked).
    """
    if not omit:
        return []
    chosen = frozenset(chosen or ())
    drawing = {str(p.id) for p in members.values() if p.inline_drawn}
    parents: dict[str, list[InlineMember]] = {}
    picked: set = set()
    for p in members.values():
        if _draws_in_produced_pages(p) and p.disposition == "produce":
            for aid in p.inline_drawn:
                a = members.get(aid)
                if chosen and a is not None and a.sha256 in chosen \
                        and _left_out_if_chosen(a, p, drawing):
                    picked.add(aid)
                    parents.setdefault(aid, []).append(p)
                elif aid in p.inline_replaced:
                    parents.setdefault(aid, []).append(p)
    out = []
    for aid, drawn_in in parents.items():
        a = members.get(aid)
        if (a is None or aid in drawing or a.disposition != "produce"
                or a.sensitive or a.native == "chosen"
                or (a.pages or 0) > 1 or (a.has_text and aid not in picked)):
            continue
        covering = [p for p in drawn_in if legend_covers(p.designation, a.own_designation)]
        if not covering:
            continue
        parent = min(covering, key=lambda p: p.control_number or "")
        out.append({"document_id": aid, "control_number": a.control_number,
                    "parent_control_number": parent.control_number,
                    # Left out only because its image was picked (a small
                    # one its drawing stands in for goes anyway).
                    "chosen": aid in picked and (a.has_text or not any(
                        aid in q.inline_replaced for q in covering))})
    out.sort(key=lambda e: e["control_number"] or "")
    return out


def inline_kept(members: dict, omit: bool, chosen, left_out: set) -> list[dict]:
    """The images a reviewer may choose to leave out too, one entry per image
    (sha256): attachments their produced email draws that lock keeps as
    pages of their own (bigger than a logo, drawn smaller than their pixels,
    or with OCR text), and that choosing the image would leave out. Chosen
    images stay listed, so they can be unchosen. Most copies first: a logo
    or a person's photo recurs across emails."""
    if not omit:
        return []
    chosen = frozenset(chosen or ())
    drawing = {str(p.id) for p in members.values() if p.inline_drawn}
    groups: dict[str, dict] = {}
    for p in members.values():
        for aid in p.inline_drawn:
            a = members.get(aid)
            if a is None or (aid in left_out and a.sha256 not in chosen):
                continue
            if not _left_out_if_chosen(a, p, drawing):
                continue
            g = groups.setdefault(a.sha256, {"ids": set(), "names": [], "example": (a, p)})
            if aid not in g["ids"]:
                g["ids"].add(aid)
                g["names"].append(a.file_name or "")
            if ((a.control_number or ""), (p.control_number or "")) < (
                    (g["example"][0].control_number or ""), (g["example"][1].control_number or "")):
                g["example"] = (a, p)
    out = []
    for sha, g in groups.items():
        names = [n for n in g["names"] if n]
        ex, email = g["example"]
        out.append({
            "sha256": sha,
            "file_name": max(sorted(set(names)), key=names.count) if names else None,
            "copies": len(g["ids"]),
            "document_id": str(ex.id),
            "control_number": ex.control_number,
            # An email that draws it: how it looks there (shrunk, or cut at
            # the page's edge) is the reviewer's to judge.
            "email_id": str(email.id),
            "email_control_number": email.control_number,
            "chosen": sha in chosen,
        })
    out.sort(key=lambda e: (-e["copies"], e["control_number"] or ""))
    return out


def _lookup(aid: str, members: dict, others: dict) -> InlineOther:
    a = members.get(aid)
    if a is not None:
        return InlineOther(a.control_number, a.sensitive, a.own_designation)
    o = others.get(aid)
    if isinstance(o, InlineOther):
        return o
    if isinstance(o, tuple):  # (control number, sensitivity)
        return InlineOther(o[0], o[1] if len(o) > 1 else None, o[2] if len(o) > 2 else None)
    return InlineOther(None, None, None)


def inline_exposures(members: dict, others: dict, left_out: set) -> list[dict]:
    """inline_withheld conflicts: a member email produced as images whose
    pages draw an attachment that is privilege-tagged, redacted, or set to
    withhold / redact in part — the image would show there.

    members: str(id) -> InlineMember; others: str(id) -> InlineOther for
    drawn attachments that aren't members. One entry per (email,
    attachment), naming the email (where the image shows) and the
    attachment."""
    out = []
    for p in members.values():
        if not p.inline_drawn or str(p.id) in left_out or not _produced_as_images(p):
            continue
        for aid in p.inline_drawn:
            if aid == str(p.id):
                continue
            a = _lookup(aid, members, others)
            if not a.sensitive:
                continue
            name = a.control_number or "an attachment"
            if p.disposition == "redact_in_part":
                detail = (f"its pages draw the image of {name} ({a.sensitive}). This email "
                          "is redacted in part: if a redaction covers that image, override; "
                          "otherwise it shows there")
            else:
                detail = (f"its pages draw the image of {name} ({a.sensitive}), "
                          "which would show there unredacted")
            out.append({
                "document_id": str(p.id), "control_number": p.control_number,
                "attachment_document_id": aid, "attachment_control_number": a.control_number,
                "detail": detail})
    out.sort(key=lambda e: (e["control_number"] or "", e["attachment_control_number"] or ""))
    return out


def inline_legends(members: dict, others: dict, left_out: set) -> list[dict]:
    """inline_designation conflicts: a member email produced as images whose
    pages draw an attachment tagged with a legend the email's pages don't
    carry (Attorneys' Eyes Only drawn inside a Confidential email): that
    image goes out under the lesser legend there. An untagged attachment
    has no legend of its own to lose."""
    out = []
    for p in members.values():
        if not p.inline_drawn or str(p.id) in left_out or not _produced_as_images(p):
            continue
        for aid in p.inline_drawn:
            if aid == str(p.id):
                continue
            a = _lookup(aid, members, others)
            if a.sensitive or legend_covers(p.designation, a.designation):
                continue   # a sensitive one is inline_withheld already
            out.append({
                "document_id": str(p.id), "control_number": p.control_number,
                "attachment_document_id": aid, "attachment_control_number": a.control_number,
                "detail": f"its pages draw the image of {a.control_number or 'an attachment'}, "
                          f"tagged {a.designation}, under "
                          + (f"this email's legend {p.designation}" if p.designation
                             else "no legend")})
    out.sort(key=lambda e: (e["control_number"] or "", e["attachment_control_number"] or ""))
    return out


_BODY_BATCH = 50


def _needs_body_check(p: InlineMember, images: list, members: dict, others: dict) -> bool:
    """An email laid out before inline images were recorded, produced as
    images, with an image of its own that must not show or carries a legend
    its pages don't: whether its body draws one is worth reading it for."""
    if not (p.has_images and _produced_as_images(p)):
        return False
    for aid, _sha in images:
        a = _lookup(aid, members, others)
        if a.sensitive or not legend_covers(p.designation, a.designation):
            return True
    return False


async def compute_conflicts(db: AsyncSession, ps: ProductionSet,
                            doc_ids: list) -> dict:
    out: dict = {"qc_pending": [], "privilege_produce": [], "no_images": [],
                 "received_document": [], "needs_pages": [], "redactions_overridden": [],
                 "attachment_names_redacted": [], "auto_native": [],
                 "inline_withheld": [], "inline_designation": [], "inline_omitted": [],
                 "inline_outdated": [], "inline_kept": [],
                 "total": 0}
    if not doc_ids:
        return out

    doc_rows = (await db.execute(
        select(Document.id, Document.bates_begin,
               Document.privilege_disposition, Document.image_paths,
               Document.source_type, Document.source_party)
        .where(ids_match(Document.id, doc_ids))
    )).all()

    # Emails whose pages draw family attachments inline (JSON null reads as None).
    inline = {did: (imaged_from, _drawn(drawn), _drawn(replaced))
              for did, imaged_from, drawn, replaced in (await db.execute(
                  select(Document.id, Document.imaged_from, Document.inline_drawn,
                         Document.inline_replaced)
                  .where(ids_match(Document.id, doc_ids), Document.inline_drawn.is_not(None))
              )).all()}
    member_keys = {str(d) for d in doc_ids}

    # Emails laid out before inline images were recorded (inline_drawn never
    # set): that layout drew every data: image in the body, whatever its
    # attachment is called. Their own attachments, by hash, may be drawn
    # there (checked below, reading the body only of an email where one
    # would matter).
    legacy_images: dict = {}   # email id -> [(str attachment id, sha256)]
    # In a set that leaves small inline images out: each such email's own
    # attachments in the set that a layout could draw. Its pages record no
    # replacement, so lock leaves none out until it is re-prepared
    # (inline_outdated). email id -> [(str id, lower-cased name, by_cid, by_data)]:
    # a cid: draws an image file named by it (ImagePlan._by_cid); a data:
    # image draws any own attachment with its bytes (_by_hash), which ingest
    # may have called "attachment" with no type.
    omit = bool(getattr(ps, "omit_inline_attachments", False))
    legacy_own_images: dict = {}
    legacy = {did: (family, control) for did, family, control in (await db.execute(
        select(Document.id, Document.family_id, Document.bates_begin)
        .where(ids_match(Document.id, doc_ids), Document.imaged_from == "email",
               Document.family_id.is_not(None))
    )).all() if did not in inline}
    if legacy:
        # By (family, Parent): an email's own are those naming it, or none.
        # Never the family's root, or an email naming none: the emails a zip
        # holds share its family with no Parent, and are never an image. (One
        # naming its email may be: ingest calls any part named *.eml an email.)
        by_owner: dict = {}
        for aid, family, sha, parent, file_type, control, name in (await db.execute(
            select(Document.id, Document.family_id, Document.file_hash_sha256,
                   Document.metadata_["Parent"].astext, Document.file_type,
                   Document.bates_begin, Document.file_name)
            .where(Document.production_id == ps.production_id,
                   strings_match(Document.family_id, {f for f, _c in legacy.values()}),
                   Document.file_hash_sha256.is_not(None))
        )).all():
            if control == family or (parent is None and file_type == "email"):
                continue
            by_owner.setdefault((family, parent), []).append((aid, sha, name, file_type))
        for did, (family, control) in legacy.items():
            own = [(str(aid), sha, name, file_type)
                   for aid, sha, name, file_type in by_owner.get((family, control), [])
                   + by_owner.get((family, None), [])
                   if aid != did]
            if own:
                legacy_images[did] = [(aid, sha) for aid, sha, _n, _t in own]
            # Layout reads only named attachments (email_family_by_doc).
            drawable = []
            for aid, _sha, name, file_type in own:
                if not name or aid not in member_keys:
                    continue
                by_cid = is_image_name(name, file_type)
                by_data = by_cid or not os.path.splitext(name)[1] or file_type in (None, "unknown")
                if by_data:
                    drawable.append((aid, name.strip().lower(), by_cid, by_data))
            if omit and drawable:
                legacy_own_images[did] = drawable

    outside: list = []   # drawn attachments that aren't members
    for key in sorted(({aid for _f, drawn, _r in inline.values() for aid in drawn}
                       | {aid for own in legacy_images.values() for aid, _s in own})
                      - member_keys):
        try:
            outside.append(UUID(key))
        except ValueError:
            continue
    # Tags and redactions of those too: their images show inside members.
    looked_up = list(doc_ids) + outside

    privileged = {r[0] for r in (await db.execute(
        select(DocumentTag.document_id)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Tag.is_privilege.is_(True), ids_match(DocumentTag.document_id, looked_up))
    )).all()}

    red_rows = (await db.execute(
        select(Redaction.document_id, func.count(Redaction.id),
               func.max(func.coalesce(Redaction.updated_at, Redaction.created_at)))
        .where(ids_match(Redaction.document_id, looked_up))
        .group_by(Redaction.document_id)
    )).all()
    reds = {r[0]: (r[1], r[2]) for r in red_rows}

    # Legends, as lock stamps them: the document's own designation tags,
    # else the set's default.
    tag_designations: dict = {}
    if inline or legacy_images:
        for did, tag_id, text in (await db.execute(
            select(DocumentTag.document_id, Tag.id, Tag.designation)
            .join(Tag, Tag.id == DocumentTag.tag_id)
            .where(Tag.designation.is_not(None), ids_match(DocumentTag.document_id, looked_up))
        )).all():
            tag_designations.setdefault(did, []).append((tag_id, text))
    set_legend = getattr(ps, "designation", None) or None

    def own_legend(did) -> str | None:
        return combine_designations(tag_designations.get(did, [])) or None

    def legend(did) -> str | None:
        return own_legend(did) or set_legend

    # Attachments a drawing replaces: whether they have more than one page or
    # text of their own (then they are never left out). In a set that leaves
    # inline images out, every attachment a recorded layout draws: a
    # reviewer may choose its image to leave out too (inline_kept).
    drawn_keys = ({aid for _f, drawn, _r in inline.values() for aid in drawn} & member_keys
                  if omit else set())
    replaced_ids: list = []
    for key in sorted(({aid for _f, _d, replaced in inline.values() for aid in replaced}
                       | {aid for own in legacy_own_images.values() for aid, *_r in own}
                       | drawn_keys)
                      & member_keys):
        try:
            replaced_ids.append(UUID(key))
        except ValueError:
            continue
    images: dict = {}   # drawn attachment id -> (sha256 lowercase, file name)
    if drawn_keys:
        images = {did: ((sha or "").lower() or None, name) for did, sha, name in (await db.execute(
            select(Document.id, Document.file_hash_sha256, Document.file_name)
            .where(ids_match(Document.id, sorted(UUID(k) for k in drawn_keys)))
        )).all()}
    substance: dict = {}
    if replaced_ids:
        substance = {did: (pages, bool(text_len)) for did, pages, text_len in (await db.execute(
            select(Document.id, Document.page_count, func.length(Document.text_content))
            .where(ids_match(Document.id, replaced_ids))
        )).all()}

    others: dict = {}
    if outside:
        for oid, control, override in (await db.execute(
            select(Document.id, Document.bates_begin, Document.privilege_disposition)
            .where(ids_match(Document.id, outside))
        )).all():
            others[str(oid)] = InlineOther(control, inline_sensitivity(
                oid in privileged, reds.get(oid, (0, None))[0], override), own_legend(oid))

    # Imaging state + family, kept out of doc_rows' fixed tuple.
    info = {r[0]: r[1:] for r in (await db.execute(
        select(Document.id, Document.file_type, Document.native_path,
               Document.imaging_status, Document.family_id, Document.header_regions)
        .where(ids_match(Document.id, doc_ids))
    )).all()}
    failed = [did for did, (_ft, _np, st, _fam, _hr) in info.items() if st == "failed"]
    imaging_errors = dict((await db.execute(
        select(Document.id, Document.imaging_error).where(ids_match(Document.id, failed))
    )).all()) if failed else {}
    pending = [did for did, (_ft, _np, st, _fam, _hr) in info.items() if st in ("queued", "running")]
    requested_at = dict((await db.execute(
        select(Document.id, Document.imaging_requested_at).where(ids_match(Document.id, pending))
    )).all()) if pending else {}
    now = datetime.now(timezone.utc)
    families = {fam for (_ft, _np, _st, fam, _hr) in info.values() if fam}
    parents: dict = {}
    if families:
        parents = {bates: (pid, regions) for pid, bates, regions in (await db.execute(
            select(Document.id, Document.bates_begin, Document.header_regions)
            .where(Document.production_id == ps.production_id,
                   strings_match(Document.bates_begin, families),
                   Document.header_regions.is_not(None))
        )).all()}
    names_redacted: set = set()
    if parents:
        parent_reds: dict = {}
        for red in (await db.execute(
            select(Redaction).where(ids_match(Redaction.document_id, [p for p, _ in parents.values()]))
        )).scalars().all():
            parent_reds.setdefault(red.document_id, []).append(red)
        names_redacted = {bates for bates, (pid, regions) in parents.items()
                          if "attachments" in blanked_fields(regions, parent_reds.get(pid, []))}

    latest: dict = {}
    for d in (await db.execute(
        select(RedactionQCDecision)
        .where(ids_match(RedactionQCDecision.document_id, doc_ids))
        .order_by(RedactionQCDecision.document_id,
                  RedactionQCDecision.decided_at.desc(),
                  RedactionQCDecision.id.desc())
    )).scalars().all():
        latest.setdefault(d.document_id, d)

    members: dict = {}   # str(id) -> InlineMember
    for did, control, override, image_paths, source_type, source_party in doc_rows:
        count, changed = reds.get(did, (0, None))
        disposition = effective_disposition(
            has_privilege_tag=did in privileged,
            has_redactions=count > 0,
            override=override,
        ) or "produce"
        if disposition == "redact_in_part":
            dec = latest.get(did)
            status = qc_status(
                count,
                (dec.decision, dec.decided_at, dec.redaction_count) if dec else None,
                changed,
            )
            if status != "approved":
                out["qc_pending"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": f"redaction QC is {status}"})
        if did in privileged and disposition == "produce":
            out["privilege_produce"].append({
                "document_id": str(did), "control_number": control,
                "detail": "privilege-tagged document would be produced unredacted"})
        file_type, native_path, imaging_status, family_id, _hr = info.get(
            did, (None, None, None, None, None))
        # Same predicate as lock: what ships natively needs no page images.
        mode = native_mode(
            disposition=disposition, file_type=file_type, native_path=native_path,
            has_images=bool(image_paths), imaging_status=imaging_status,
            redaction_count=count,
            native_file_types=getattr(ps, "native_file_types", None))
        imaged_from, drawn, replaced = inline.get(did, (None, (), ()))
        pages, has_text = substance.get(did, (None, False))
        members[str(did)] = InlineMember(
            id=did, control_number=control, disposition=disposition, native=mode,
            has_images=bool(image_paths), imaged_from=imaged_from, inline_drawn=drawn,
            sensitive=inline_sensitivity(did in privileged, count, override),
            inline_replaced=replaced, designation=legend(did), pages=pages,
            has_text=has_text, own_designation=own_legend(did),
            sha256=images.get(did, (None, None))[0], file_name=images.get(did, (None, None))[1],
            recorded=did in inline)
        if mode == "auto":
            out["auto_native"].append({
                "document_id": str(did), "control_number": control,
                "detail": _auto_native_detail(native_path, imaging_status,
                                              imaging_errors.get(did))})
        elif disposition != "withhold" and not image_paths and mode is None:
            probe = type("D", (), dict(image_paths=[], file_type=file_type, native_path=native_path))
            if count:
                out["no_images"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": "has redactions but no page images: it can't be produced "
                              "redacted, and won't be produced natively"})
            # (A failed non-email document with a native already went "auto";
            # a failed email stays here so the builder offers a retry.)
            elif imaging_kind(probe) is not None or imaging_status in ("queued", "running"):
                # The builder shows a spinner only for in_progress, and a
                # retry with the reason for failed — never a spinner that
                # outlives the jobs.
                state = prep_state(imaging_status, requested_at.get(did), now)
                entry = {"document_id": str(did), "control_number": control,
                         "detail": "pages must be prepared before lock", "imaging": state}
                if state == "failed":
                    entry["error"] = imaging_errors.get(did) or STALLED_ERROR
                    entry["detail"] = f"preparing pages failed: {entry['error']}"
                out["needs_pages"].append(entry)
            else:
                out["no_images"].append({
                    "document_id": str(did), "control_number": control,
                    "detail": "no page images and no native file to produce"})
        if count and override == "produce":
            out["redactions_overridden"].append({
                "document_id": str(did), "control_number": control,
                "detail": "has redactions but is set to Produce (would ship unredacted)"})
        if (disposition != "withhold" and family_id and is_attachment(control, family_id)
                and family_id in names_redacted):
            out["attachment_names_redacted"].append({
                "document_id": str(did), "control_number": control,
                "detail": "attachment names are redacted on the parent email, "
                          "but this attachment ships its filename"})
        if source_type == "received":
            out["received_document"].append({
                "document_id": str(did), "control_number": control,
                "detail": f"received from {source_party or 'another party'} — "
                          "not part of our collection"})

    # Legacy layouts: which images that matter their bodies draw. Nothing is
    # left out on their account (they record no replacement).
    check = [did for did, own in legacy_images.items()
             if str(did) in members
             and _needs_body_check(members[str(did)], own, members, others)]
    # A batch of bodies at a time: each can carry megabytes of images.
    for i in range(0, len(check), _BODY_BATCH):
        for did, html in (await db.execute(
            select(Document.id, Document.email_body_html)
            .where(ids_match(Document.id, check[i:i + _BODY_BATCH]))
        )).all():
            hashes = data_image_hashes(html)
            drawn = tuple(aid for aid, sha in legacy_images[did] if (sha or "").lower() in hashes)
            if drawn:
                members[str(did)] = replace(members[str(did)], imaged_from="email",
                                            inline_drawn=drawn, inline_replaced=())

    # Emails laid out before inline images were recorded, in a set that
    # leaves them out: until re-prepared, every small image of theirs goes
    # out as pages of its own. Only where re-preparing could change that: the
    # email produced plain as images (lock's rule for leaving anything out)
    # and able to be laid out again (no redactions: its pages are frozen),
    # with an attachment lock could then leave out that its body may draw.
    chosen = frozenset(str(s).lower() for s in (getattr(ps, "omit_inline_images", None) or []))
    legacy_sha = {aid: (sha or "").lower() for own in legacy_images.values() for aid, sha in own}
    pending: dict = {}
    for did, own in legacy_own_images.items():
        p = members.get(str(did))
        if p is None or not (p.has_images and _produced_as_images(p)) \
                or p.disposition != "produce" or reds.get(did, (0, None))[0]:
            continue
        could = [c for c in own
                 if _could_be_left_out(members.get(c[0]), p, legacy_sha.get(c[0]) in chosen)]
        if could:
            pending[did] = could
    if pending:
        await _outdated(db, pending, members, out)

    out["inline_outdated"].sort(key=lambda e: e["control_number"] or "")

    # What lock will leave out is listed once, as itself: never as needing
    # pages or as any other conflict, so a logo can't block or clutter lock.
    left_out = inline_omissions(members, omit, chosen)
    gone = {e["document_id"] for e in left_out}
    if gone:
        for key, entries in out.items():
            if isinstance(entries, list):
                out[key] = [e for e in entries if e["document_id"] not in gone]
    out["inline_omitted"] = [
        {**e, "detail": (f"chosen image, drawn inside {e['parent_control_number']}; "
                         if e["chosen"] else
                         f"its image is drawn inside {e['parent_control_number']}; ")
                        + "left out of the production at lock"}
        for e in left_out]
    out["inline_kept"] = inline_kept(members, omit, chosen, gone)
    out["inline_withheld"] = inline_exposures(members, others, gone)
    out["inline_designation"] = inline_legends(members, others, gone)

    out["total"] = sum(len(v) for k, v in out.items()
                       if k != "total" and k not in INFORMATIONAL)
    return out


def _auto_native_detail(native_path: str | None, imaging_status: str | None,
                        imaging_error: str | None) -> str:
    probe = type("D", (), dict(image_paths=[], file_type=None, native_path=native_path))
    if imaging_status == "failed":
        return f"preparing pages failed: {imaging_error or 'unknown error'}"
    if imaging_kind(probe) is None:
        ext = os.path.splitext(native_path or "")[1].lower()
        return f"{ext} files can't be imaged" if ext else "this file type can't be imaged"
    return "spreadsheet; pages not prepared"
