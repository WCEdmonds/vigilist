"""Remote MCP server: lets Claude (claude.ai custom connector, Claude desktop)
search and read a user's matters and add/remove existing tags.

Transport: MCP Streamable HTTP, stateless, JSON responses, served at /mcp on
the Cloud Run URL (never through Firebase Hosting, which buffers and cuts
responses at 60 s). `McpAuthGate` validates the OAuth bearer token issued by
app/routers/oauth.py on every request; each tool call then opens its own DB
session and re-resolves the caller's access (get_accessible_production_ids /
get_user_role_for_production), so nothing about access is cached in a token.

Every tool except list_matters takes an explicit matter_id and only ever
touches that matter's documents.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import HTTPException
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import load_only
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.dependencies import get_accessible_production_ids, get_user_role_for_production
from app.models import (Document, DocumentTag, Production, ProductionSet, ProductionSetItem,
                        Redaction, Tag, User)
from app.services import bulk_tagging as bt
from app.services import oauth as o
from app.services.audit import log_action
from app.services.families import is_attachment
from app.services.privilege import effective_disposition
from app.services.search import search_documents as keyword_search
from app.services.semantic_search import semantic_search
from app.services.sql_arrays import ids_match
from app.services.sso import enforce_org_sso
from app.services.tag_scope import require_tags_fit, tags_visible_in

logger = logging.getLogger(__name__)

IDENTITY_KEY = "vigilist.mcp_identity"
VIA = "claude_mcp"
MAX_SEARCH_LIMIT = 50
MAX_TAG_DOCS = 500
DEFAULT_TEXT_CHARS = 20_000
MAX_TEXT_CHARS = 100_000


def _default_session_factory():
    from app.database import async_session
    return async_session()


# Swappable in tests.
session_factory = _default_session_factory


@dataclass(frozen=True)
class McpIdentity:
    user_id: str
    client_id: str
    token_id: int


# ── Auth gate (ASGI) ──

class McpAuthGate:
    """Bearer-token check in front of the MCP transport. A missing/invalid/
    expired/revoked token gets 401 with the RFC 9728 resource_metadata
    pointer, which is what makes Claude start the OAuth flow."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        base = o.public_base_url(request)
        header = request.headers.get("authorization") or ""
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        if not token:
            return await self._challenge(base, None, "Missing bearer token")(scope, receive, send)

        async with session_factory() as db:
            grant = await o.lookup_access_token(db, token)
            user = await db.get(User, grant.user_id) if grant else None
            if grant is not None and not o.resource_matches(grant.resource, o.mcp_resource_url(request)):
                grant = None  # audience check: token was issued for another resource
            if grant is None or user is None:
                return await self._challenge(base, "invalid_token",
                                             "Invalid, expired or revoked token")(scope, receive, send)
            try:
                await enforce_org_sso(db, user.email, grant.sign_in_provider)
            except HTTPException as e:
                return await JSONResponse({"error": "access_denied", "error_description": e.detail},
                                          status_code=403)(scope, receive, send)
            if grant.last_used_at is None or o.now() - o._aware(grant.last_used_at) > o.LAST_USED_RESOLUTION:
                grant.last_used_at = o.now()
                await db.commit()
            identity = McpIdentity(user_id=user.id, client_id=grant.client_id, token_id=grant.id)

        scope = dict(scope)
        scope[IDENTITY_KEY] = identity
        await self.app(scope, receive, send)

    @staticmethod
    def _challenge(base: str, error: str | None, description: str):
        params = [f'resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"']
        if error:
            params.append(f'error="{error}"')
            params.append(f'error_description="{description}"')
        return JSONResponse(
            {"error": error or "unauthorized", "error_description": description},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer " + ", ".join(params)},
        )


# ── Server ──

INSTRUCTIONS = """\
You are connected to Vigilist, an eDiscovery platform. You are working over the \
documents of legal matters (litigation document productions) that this user can \
access. Start with list_matters, then pass the chosen matter_id to every other tool.

Rules for answers built from these documents (e.g. interrogatory responses):
- Cite every factual statement with the document's Bates/control number \
(bates_begin, or the bates_begin-bates_end range) and quote the exact text you \
rely on, verbatim, from get_document. Do not paraphrase a quote.
- If the documents do not establish a fact, say it was "not found in the \
production" (and say what you searched). Never guess or fill gaps from general knowledge.
- Search results show snippets only; read the document with get_document before \
relying on it. Long documents are paged: use next_offset to keep reading.
- Every document carries privilege flags. A document with privileged=true or \
disposition "withhold" is privileged/withheld: you may read it for context, but \
never cite, quote or describe it in anything intended for opposing counsel or \
the court - flag it to the user instead. A document with disposition \
"redact_in_part" was produced with redactions: quote only the produced text \
(get_document with as_produced=true), never the redacted passages.
- Bates numbers: bates_begin/bates_end are Vigilist's internal control numbers. \
When a document was produced, produced_as lists the production set(s) and the \
Bates range stamped on the produced pages (e.g. ACME000123-ACME000130). In \
anything served on the other side, cite the produced numbers from produced_as, \
not the internal ones; list_productions gives each production's full range. \
get_document also accepts a produced Bates number (or any page inside a range).
- apply_tags / remove_tags change the matter's review coding, which the whole \
team sees. Only tag when the user asked you to, and tell them exactly what you tagged.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                            openWorldHint=False)


def create_mcp_server() -> FastMCP:
    mcp = FastMCP(
        name="Vigilist",
        instructions=INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        # Remote server behind Bearer auth: the localhost-only DNS-rebinding
        # guard FastMCP enables by default would reject the Cloud Run host.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(annotations=READ_ONLY)
    async def list_matters(ctx: Context) -> dict[str, Any]:
        """List the matters (document productions) you can access, with their
        id, name, document count and your role. Call this first; every other
        tool needs a matter_id from here."""
        ident = _identity(ctx)
        async with session_factory() as db:
            user = await _user(db, ident)
            ids = await get_accessible_production_ids(db, user)
            if not ids:
                return {"matters": []}
            rows = (await db.execute(
                select(Production.id, Production.name, func.count(Document.id))
                .outerjoin(Document, Document.production_id == Production.id)
                .where(Production.id.in_(ids))
                .group_by(Production.id, Production.name)
                .order_by(Production.name)
            )).all()
            matters = []
            for pid, name, count in rows:
                role = await get_user_role_for_production(db, user, pid)
                matters.append({"matter_id": pid, "name": name, "document_count": count,
                                "your_role": role, "can_tag": role != "readonly"})
            return {"matters": matters}

    @mcp.tool(annotations=READ_ONLY)
    async def list_tags(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
    ) -> dict[str, Any]:
        """List the tags usable in a matter (shared tags plus the matter's own),
        with how many of the matter's documents carry each. is_privilege tags
        mark documents as privileged; designation is the confidentiality legend
        a tag stamps on produced documents."""
        ident = _identity(ctx)
        async with session_factory() as db:
            await _open_matter(db, ident, matter_id)
            tags = (await db.execute(
                select(Tag).where(tags_visible_in([matter_id])).order_by(Tag.category, Tag.name)
            )).scalars().all()
            counts = dict((await db.execute(
                select(DocumentTag.tag_id, func.count(DocumentTag.id))
                .join(Document, Document.id == DocumentTag.document_id)
                .where(Document.production_id == matter_id)
                .group_by(DocumentTag.tag_id)
            )).all())
            return {"tags": [{
                "tag_id": t.id, "name": t.name, "category": t.category,
                "is_privilege": bool(t.is_privilege), "designation": t.designation,
                "scope": "matter" if t.production_id else "shared",
                "document_count": counts.get(t.id, 0),
            } for t in tags]}

    @mcp.tool(annotations=READ_ONLY)
    async def list_productions(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
    ) -> dict[str, Any]:
        """The matter's outgoing production sets: name, status, Bates prefix and
        the first and last Bates number stamped, with document and page counts.
        Only locked sets have Bates numbers. Cite these produced numbers in
        anything served on the other side."""
        ident = _identity(ctx)
        async with session_factory() as db:
            await _open_matter(db, ident, matter_id)
            rows = (await db.execute(
                select(ProductionSet.id, ProductionSet.name, ProductionSet.status, ProductionSet.prefix,
                       ProductionSet.render_status, ProductionSet.package_status,
                       func.count(ProductionSetItem.id), func.min(ProductionSetItem.bates_begin),
                       func.max(ProductionSetItem.bates_end), func.sum(ProductionSetItem.pages))
                .outerjoin(ProductionSetItem, ProductionSetItem.production_set_id == ProductionSet.id)
                .where(ProductionSet.production_id == matter_id)
                .group_by(ProductionSet.id)
                .order_by(ProductionSet.id)
            )).all()
            await db.commit()
        return {"productions": [{
            "production_set_id": sid, "name": name, "status": status, "prefix": prefix,
            "render_status": render, "package_status": package,
            "document_count": n, "bates_first": first, "bates_last": last,
            "page_count": int(pages or 0) if first else None,
        } for sid, name, status, prefix, render, package, n, first, last, pages in rows]}

    @mcp.tool(annotations=READ_ONLY)
    async def search_documents(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
        query: Annotated[str, Field(description=(
            "Search text. Keyword mode supports \"quoted phrases\", AND/OR/NOT and "
            "wildcard*. May be empty when at least one filter is given."))] = "",
        mode: Annotated[Literal["hybrid", "keyword", "semantic"], Field(description=(
            "hybrid (default): keyword + meaning-based results fused - best for finding "
            "documents about a topic. keyword: exact terms, all must match. semantic: "
            "meaning only. Any filter forces keyword mode."))] = "hybrid",
        date_from: Annotated[date | None, Field(description="Inclusive start date, YYYY-MM-DD.")] = None,
        date_to: Annotated[date | None, Field(description="Inclusive end date, YYYY-MM-DD.")] = None,
        custodian: Annotated[str | None, Field(description="Custodian name (substring match).")] = None,
        email_address: Annotated[str | None, Field(description=(
            "Email address or @domain; matches the sender, or any participant "
            "with email_scope='any'."))] = None,
        email_scope: Annotated[Literal["from", "any"], Field(description="See email_address.")] = "from",
        file_type: Annotated[Literal["email", "pdf", "office", "image", "audio", "video"] | None,
                             Field(description="Restrict to one kind of file.")] = None,
        tag: Annotated[str | None, Field(description="Only documents carrying this tag (name or tag_id).")] = None,
        page: Annotated[int, Field(ge=1, description="1-based results page.")] = 1,
        limit: Annotated[int, Field(ge=1, le=MAX_SEARCH_LIMIT, description="Results per page (max 50).")] = 20,
    ) -> dict[str, Any]:
        """Search one matter's documents. Returns, per hit: document_id,
        Bates/control number, title, date, custodian, file type, a snippet
        (matched terms in **bold**) and privilege flags. Snippets are not
        quotable evidence - read the document with get_document first."""
        ident = _identity(ctx)
        q = (query or "").strip()
        if date_from and date_to and date_from > date_to:
            raise ToolError("date_from is after date_to")
        async with session_factory() as db:
            user, _role = await _open_matter(db, ident, matter_id)
            tag_obj = await _resolve_tag(db, matter_id, tag) if tag else None
            filters = {
                "date_from": date_from, "date_to": date_to, "custodian": custodian,
                "email_address": email_address, "file_type": file_type,
                "tag_id": tag_obj.id if tag_obj else None,
            }
            has_filters = any(v not in (None, "") for v in filters.values())
            if not q and not has_filters:
                raise ToolError("Give a query or at least one filter.")

            scope = [matter_id]
            results: list[dict] = []
            total = 0
            used = "keyword"
            if q and not has_filters and mode in ("hybrid", "semantic"):
                if mode == "hybrid":
                    from app.routers.search import hybrid_search
                    results, total = await hybrid_search(
                        db, q, production_id=matter_id, page=page, per_page=limit,
                        accessible_production_ids=scope)
                else:
                    results, total = await semantic_search(
                        db, q, production_id=matter_id, page=page, per_page=limit,
                        accessible_production_ids=scope)
                used = mode
            if not results:
                used = "keyword"
                results, total = await keyword_search(
                    db, q, production_id=matter_id, page=page, per_page=limit,
                    accessible_production_ids=scope,
                    email_scope=email_scope, **filters)

            ids = [r["id"] for r in results]
            docs = await _load_docs(db, ids)
            priv = await privilege_info(db, ids)
            produced = await produced_numbers(db, ids)
            hits = []
            for r in results:
                d = docs.get(r["id"])
                if d is None:
                    continue
                hits.append({
                    **_doc_brief(d),
                    "produced_as": produced.get(d.id, []),
                    "snippet": _plain_snippet(r.get("snippet")),
                    **priv[d.id],
                })
            await log_action(db, user, "search_executed", "search", None, production_id=matter_id,
                             details={"query": q, "mode": used, "filters": filters,
                                      "result_count": total, "via": VIA, "client_id": ident.client_id})
            await db.commit()
            return {
                "matter_id": matter_id, "mode_used": used, "total": total, "page": page,
                "has_more": page * limit < total, "results": hits,
            }

    @mcp.tool(annotations=READ_ONLY)
    async def get_document(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
        document: Annotated[str, Field(description=(
            "The document's Bates/control number, its produced Bates number "
            "(e.g. ACME000123; a page inside a Bates range also works) or its document_id."))],
        max_chars: Annotated[int, Field(ge=1000, le=MAX_TEXT_CHARS,
                                        description="Most text characters to return.")] = DEFAULT_TEXT_CHARS,
        offset: Annotated[int, Field(ge=0, description=(
            "Character offset to start from; pass next_offset to continue a long document."))] = 0,
        as_produced: Annotated[bool, Field(description=(
            "Return the text as produced to the other side (redacted passages removed). "
            "Use this before quoting a redact_in_part document."))] = False,
    ) -> dict[str, Any]:
        """Read one document: metadata (Bates range, title, dates, custodian,
        email from/to/cc/subject, file name/type, family and thread ids),
        privilege flags, tags, AI summary, and the extracted text (paged)."""
        ident = _identity(ctx)
        async with session_factory() as db:
            user, _role = await _open_matter(db, ident, matter_id)
            doc = await resolve_document(db, matter_id, document)
            if doc is None:
                raise ToolError(f"No document '{document}' in matter {matter_id}.")
            priv = (await privilege_info(db, [doc.id]))[doc.id]
            produced_as = (await produced_numbers(db, [doc.id])).get(doc.id, [])
            tag_names = (await db.execute(
                select(Tag.name).join(DocumentTag, DocumentTag.tag_id == Tag.id)
                .where(DocumentTag.document_id == doc.id).order_by(Tag.name)
            )).scalars().all()
            text = doc.text_content or ""
            text_note = None
            if as_produced:
                produced = await _produced_text(db, doc)
                if produced is None:
                    text, text_note = "", ("The produced (redacted) text is not available for this "
                                           "document; do not quote it.")
                else:
                    text = produced
            await log_action(db, user, "document_viewed", "document", str(doc.id),
                             production_id=matter_id,
                             details={"via": VIA, "client_id": ident.client_id,
                                      "as_produced": as_produced})
            await db.commit()

        chunk = text[offset:offset + max_chars]
        end = offset + len(chunk)
        out = {
            **_doc_brief(doc),
            "produced_as": produced_as,
            "email_to": doc.email_to, "email_cc": doc.email_cc, "email_bcc": doc.email_bcc,
            "date_sent": _iso(doc.date_sent), "date_received": _iso(doc.date_received),
            "date_created": _iso(doc.date_created), "date_modified": _iso(doc.date_modified),
            "family_id": doc.family_id, "thread_id": doc.thread_id,
            "source_party": doc.source_party, "source_type": doc.source_type,
            **priv,
            "tags": list(tag_names),
            "ai_summary": doc.summary,
            "text_kind": "as_produced" if as_produced else "extracted",
            "text_total_chars": len(text),
            "text_offset": offset,
            "text": chunk,
            "truncated": end < len(text),
            "next_offset": end if end < len(text) else None,
        }
        if text_note:
            out["text_note"] = text_note
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def get_family(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
        document: Annotated[str, Field(description="Bates/control number or document_id.")],
    ) -> dict[str, Any]:
        """A document's family (the parent email/document and its attachments)
        and its email thread, each with Bates numbers, titles and privilege flags."""
        ident = _identity(ctx)
        async with session_factory() as db:
            await _open_matter(db, ident, matter_id)
            doc = await resolve_document(db, matter_id, document)
            if doc is None:
                raise ToolError(f"No document '{document}' in matter {matter_id}.")

            async def members(col, value):
                if not value:
                    return []
                rows = (await db.execute(
                    select(Document).options(load_only(*_BRIEF_COLUMNS))
                    .where(col == value, Document.production_id == matter_id)
                    .order_by(Document.bates_begin)
                )).scalars().all()
                priv = await privilege_info(db, [r.id for r in rows])
                produced = await produced_numbers(db, [r.id for r in rows])
                return [{**_doc_brief(r), "produced_as": produced.get(r.id, []), **priv[r.id],
                         "is_this_document": r.id == doc.id}
                        for r in rows]

            family = await members(Document.family_id, doc.family_id)
            thread = await members(Document.thread_id, doc.thread_id)
            await db.commit()
        return {"document": _doc_brief(doc), "family": family, "thread": thread}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                          idempotentHint=True, openWorldHint=False))
    async def apply_tags(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
        documents: Annotated[list[str], Field(min_length=1, max_length=MAX_TAG_DOCS, description=(
            "Bates/control numbers or document_ids (up to 500)."))],
        tag: Annotated[str, Field(description="An existing tag's name or tag_id (see list_tags).")],
        include_family: Annotated[bool, Field(description=(
            "Also tag every family member (parent and attachments) of each document."))] = False,
    ) -> dict[str, Any]:
        """Apply one existing tag to documents in a matter. Only do this when
        the user asked. Documents that already carry the tag are left alone;
        documents carrying a conflicting tag of the same exclusive category
        (e.g. Responsive vs Not Responsive) are skipped and reported - remove
        the other tag first if the user wants to switch."""
        ident = _identity(ctx)
        async with session_factory() as db:
            user, tag_obj, targets, not_found = await _tagging_setup(
                db, ident, matter_id, documents, tag, include_family)
            ids = list(targets)
            already = await bt.already_tagged_ids(db, tag_obj.id, ids)
            conflicts, conflict_names = await bt.conflicting_tags(db, tag_obj, ids)
            plan = bt.plan_tagging(ids, already, conflicts, "leave")
            await bt.apply_plan(db, plan, tag_obj.id, user.id, {})
            for doc_id in sorted(plan.to_tag, key=str):
                await log_action(db, user, "tag_applied", "document", str(doc_id),
                                 production_id=matter_id,
                                 details={"tag_id": tag_obj.id, "tag_name": tag_obj.name, "via": VIA,
                                          "client_id": ident.client_id,
                                          "family": include_family})
            await db.commit()
            bates = await _bates_for(db, list(plan.left))
        return {
            "tag": {"tag_id": tag_obj.id, "name": tag_obj.name},
            "documents_matched": len(targets),
            "tagged": len(plan.to_tag),
            "already_tagged": len(plan.already_tagged),
            "skipped_conflicting": [
                {"bates_begin": bates.get(d), "conflicting_tags": sorted(conflict_names.get(t, str(t))
                                                                         for t in plan.conflicts[d])}
                for d in sorted(plan.left, key=lambda x: bates.get(x) or "")
            ],
            "not_found": not_found,
        }

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                          idempotentHint=True, openWorldHint=False))
    async def remove_tags(
        ctx: Context,
        matter_id: Annotated[int, Field(description="Matter id from list_matters.")],
        documents: Annotated[list[str], Field(min_length=1, max_length=MAX_TAG_DOCS, description=(
            "Bates/control numbers or document_ids (up to 500)."))],
        tag: Annotated[str, Field(description="The tag's name or tag_id (see list_tags).")],
        include_family: Annotated[bool, Field(description=(
            "Also remove it from every family member of each document."))] = False,
    ) -> dict[str, Any]:
        """Remove one tag from documents in a matter. Only do this when the
        user asked. Documents without the tag are left alone."""
        ident = _identity(ctx)
        async with session_factory() as db:
            user, tag_obj, targets, not_found = await _tagging_setup(
                db, ident, matter_id, documents, tag, include_family)
            ids = list(targets)
            tagged = list(await bt.already_tagged_ids(db, tag_obj.id, ids)) if ids else []
            if tagged:
                await db.execute(
                    delete(DocumentTag)
                    .where(DocumentTag.tag_id == tag_obj.id, ids_match(DocumentTag.document_id, tagged))
                    .execution_options(synchronize_session=False)
                )
            for doc_id in sorted(tagged, key=str):
                await log_action(db, user, "tag_removed", "document", str(doc_id),
                                 production_id=matter_id,
                                 details={"tag_id": tag_obj.id, "tag_name": tag_obj.name, "via": VIA,
                                          "client_id": ident.client_id,
                                          "family": include_family})
            await db.commit()
        return {
            "tag": {"tag_id": tag_obj.id, "name": tag_obj.name},
            "documents_matched": len(targets),
            "removed": len(tagged),
            "did_not_have_tag": len(targets) - len(tagged),
            "not_found": not_found,
        }

    return mcp


# ── Helpers ──

def _identity(ctx: Context) -> McpIdentity:
    request = getattr(ctx.request_context, "request", None)
    ident = request.scope.get(IDENTITY_KEY) if request is not None else None
    if not isinstance(ident, McpIdentity):
        raise ToolError("Not authenticated.")
    return ident


async def _user(db, ident: McpIdentity) -> User:
    user = await db.get(User, ident.user_id)
    if user is None:
        raise ToolError("Not authenticated.")
    return user


async def _open_matter(db, ident: McpIdentity, matter_id: int) -> tuple[User, str]:
    """The caller and their role in the matter; a ToolError (never data)
    when they can't access it. Re-resolved on every call."""
    user = await _user(db, ident)
    accessible = await get_accessible_production_ids(db, user)
    if matter_id not in accessible:
        raise ToolError(f"Matter {matter_id} not found or you don't have access to it. "
                        "Call list_matters for the matters you can use.")
    try:
        role = await get_user_role_for_production(db, user, matter_id)
    except HTTPException:
        raise ToolError(f"Matter {matter_id} not found or you don't have access to it.")
    return user, role


async def _resolve_tag(db, matter_id: int, ref: str) -> Tag:
    ref = (ref or "").strip()
    visible = tags_visible_in([matter_id])
    if ref.isdigit():
        tag = (await db.execute(select(Tag).where(Tag.id == int(ref), visible))).scalar_one_or_none()
        if tag is not None:
            return tag
    matches = (await db.execute(
        select(Tag).where(func.lower(Tag.name) == ref.lower(), visible)
    )).scalars().all()
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ToolError(f"Several tags are named '{ref}': "
                        + ", ".join(f"tag_id {t.id} ({t.category})" for t in matches)
                        + ". Pass the tag_id.")
    raise ToolError(f"No tag '{ref}' in matter {matter_id}. Call list_tags; this tool cannot create tags.")


async def _tagging_setup(db, ident, matter_id, documents, tag, include_family):
    user, role = await _open_matter(db, ident, matter_id)
    if role == "readonly":
        raise ToolError("You have read-only access to this matter and cannot change tags.")
    if len(documents) > MAX_TAG_DOCS:
        raise ToolError(f"At most {MAX_TAG_DOCS} documents per call.")
    tag_obj = await _resolve_tag(db, matter_id, tag)
    try:
        await require_tags_fit(db, [tag_obj.id], {matter_id})
    except HTTPException as e:
        raise ToolError(str(e.detail))
    found, not_found = await resolve_documents(db, matter_id, documents)
    targets = {d: matter_id for d in found}
    if include_family and targets:
        targets = await bt.expand_attachments(db, targets)
    # expand_attachments stays inside the production; assert it anyway.
    targets = {d: p for d, p in targets.items() if p == matter_id}
    return user, tag_obj, targets, not_found


_BRIEF_COLUMNS = (
    Document.id, Document.production_id, Document.bates_begin, Document.bates_end,
    Document.page_count, Document.title, Document.custodian, Document.file_type,
    Document.file_name, Document.date_sent, Document.date_created, Document.email_from,
    Document.email_subject, Document.family_id,
)


async def _load_docs(db, ids) -> dict:
    if not ids:
        return {}
    rows = (await db.execute(
        select(Document).options(load_only(*_BRIEF_COLUMNS)).where(ids_match(Document.id, ids))
    )).scalars().all()
    return {d.id: d for d in rows}


def _iso(value):
    return value.isoformat() if value is not None else None


def _doc_brief(d) -> dict:
    return {
        "document_id": str(d.id),
        "bates_begin": d.bates_begin,
        "bates_end": d.bates_end,
        "title": d.title,
        "date": _iso(d.date_sent or d.date_created),
        "custodian": d.custodian,
        "file_type": d.file_type,
        "file_name": d.file_name,
        "email_from": d.email_from,
        "email_subject": d.email_subject,
        "page_count": d.page_count,
        "is_attachment": is_attachment(d.bates_begin, d.family_id),
    }


_MARK = re.compile(r"</?mark>")


def _plain_snippet(snippet: str | None) -> str | None:
    if snippet is None:
        return None
    return _MARK.sub("**", snippet)


_WARNINGS = {
    "withhold": ("PRIVILEGED - WITHHELD from production. Read for context only; do not cite, "
                 "quote or describe it in anything for opposing counsel or the court. Flag it to the user."),
    "redact_in_part": ("PRODUCED WITH REDACTIONS. The extracted text includes privileged passages; "
                       "quote only the produced text (get_document as_produced=true)."),
}


async def privilege_info(db, doc_ids) -> dict:
    """{doc_id: {privileged, disposition, privilege_tags[, privilege_warning]}}.
    disposition is withhold | redact_in_part | produce, or null when nothing
    has been decided (no privilege tag, redaction or override)."""
    doc_ids = list(doc_ids)
    if not doc_ids:
        return {}
    tag_rows = (await db.execute(
        select(DocumentTag.document_id, Tag.name)
        .join(Tag, Tag.id == DocumentTag.tag_id)
        .where(Tag.is_privilege.is_(True), ids_match(DocumentTag.document_id, doc_ids))
    )).all()
    priv_tags: dict = {}
    for did, name in tag_rows:
        priv_tags.setdefault(did, []).append(name)
    redacted = {r[0] for r in (await db.execute(
        select(Redaction.document_id).where(ids_match(Redaction.document_id, doc_ids)).distinct()
    )).all()}
    overrides = dict((await db.execute(
        select(Document.id, Document.privilege_disposition).where(ids_match(Document.id, doc_ids))
    )).all())
    out = {}
    for did in doc_ids:
        disposition = effective_disposition(
            has_privilege_tag=did in priv_tags,
            has_redactions=did in redacted,
            override=overrides.get(did),
        )
        privileged = did in priv_tags or disposition in ("withhold", "redact_in_part")
        info = {"privileged": privileged, "disposition": disposition,
                "privilege_tags": sorted(priv_tags.get(did, []))}
        if privileged:
            info["privilege_warning"] = _WARNINGS.get(
                disposition,
                "Tagged privileged but marked for production; confirm with the user before citing.")
        out[did] = info
    return out


async def produced_numbers(db, doc_ids) -> dict:
    """{doc_id: [{production, status, bates_begin, bates_end, disposition,
    produced_natively}]} for every production set that assigned the document
    Bates numbers (sets get numbers when they are locked)."""
    doc_ids = list(doc_ids)
    if not doc_ids:
        return {}
    rows = (await db.execute(
        select(ProductionSetItem.document_id, ProductionSet.name, ProductionSet.status,
               ProductionSetItem.bates_begin, ProductionSetItem.bates_end,
               ProductionSetItem.disposition, ProductionSetItem.produce_native)
        .join(ProductionSet, ProductionSet.id == ProductionSetItem.production_set_id)
        .where(ids_match(ProductionSetItem.document_id, doc_ids),
               ProductionSetItem.bates_begin.isnot(None))
        .order_by(ProductionSet.id)
    )).all()
    out: dict = {}
    for did, name, status, begin, end, disposition, native in rows:
        out.setdefault(did, []).append({
            "production": name, "status": status, "bates_begin": begin, "bates_end": end,
            "disposition": disposition, "produced_natively": bool(native)})
    return out


_PRODUCED_REF = re.compile(r"([A-Za-z_ -]*?)[\s_-]*(\d+)")


async def _resolve_produced(db, matter_id: int, ref: str):
    """A document of this matter by a Bates number stamped in one of its
    production sets: exact (ignoring spacing/case) or a page inside a range."""
    in_sets = (ProductionSet.production_id == matter_id, Document.production_id == matter_id)
    compact = _compact(ref)
    doc = (await db.execute(
        select(Document)
        .join(ProductionSetItem, ProductionSetItem.document_id == Document.id)
        .join(ProductionSet, ProductionSet.id == ProductionSetItem.production_set_id)
        .where(*in_sets, func.upper(func.regexp_replace(
            ProductionSetItem.bates_begin, r"[\s_.-]+", "", "g")) == compact)
        .limit(1)
    )).scalars().first()
    if doc is not None:
        return doc
    m = _PRODUCED_REF.fullmatch(ref.strip())
    if not m:
        return None
    prefix, digits = m.group(1).strip().upper(), m.group(2)
    probe = f"{prefix}{digits}"
    rows = (await db.execute(
        select(Document, ProductionSetItem.bates_begin)
        .join(ProductionSetItem, ProductionSetItem.document_id == Document.id)
        .join(ProductionSet, ProductionSet.id == ProductionSetItem.production_set_id)
        .where(*in_sets, ProductionSetItem.bates_begin <= probe, ProductionSetItem.bates_end >= probe)
        .limit(5)
    )).all()
    for doc, begin in rows:
        b = re.fullmatch(r"(.*?)(\d+)", begin or "")
        if b and b.group(1) == prefix and len(b.group(2)) == len(digits):
            return doc
    return None


def _compact(ref: str) -> str:
    return re.sub(r"[\s_.-]+", "", ref).upper()


async def resolve_document(db, matter_id: int, ref: str):
    """A document of this matter by id, exact Bates, Bates ignoring
    spacing/punctuation/case, or a page number inside its Bates range."""
    ref = (ref or "").strip()
    if not ref:
        return None
    try:
        doc_id = UUID(ref)
    except ValueError:
        doc_id = None
    if doc_id is not None:
        doc = await db.get(Document, doc_id)
        return doc if doc is not None and doc.production_id == matter_id else None

    in_matter = Document.production_id == matter_id
    doc = (await db.execute(
        select(Document).where(in_matter, Document.bates_begin == ref).limit(1)
    )).scalars().first()
    if doc is not None:
        return doc
    compact = _compact(ref)
    doc = (await db.execute(
        select(Document).where(
            in_matter,
            func.upper(func.regexp_replace(Document.bates_begin, r"[\s_.-]+", "", "g")) == compact,
        ).limit(1)
    )).scalars().first()
    if doc is not None:
        return doc
    produced = await _resolve_produced(db, matter_id, ref)
    if produced is not None:
        return produced
    # A page inside a document's range: same prefix, zero-padded number.
    m = re.fullmatch(r"(.*?)(\d+)", ref)
    if not m:
        return None
    candidate = (await db.execute(
        select(Document).where(in_matter, Document.bates_begin <= ref, Document.bates_end >= ref)
        .order_by(Document.bates_begin.desc()).limit(1)
    )).scalars().first()
    if candidate is None:
        return None
    b = re.fullmatch(r"(.*?)(\d+)", candidate.bates_begin)
    if b and b.group(1) == m.group(1) and len(b.group(2)) == len(m.group(2)):
        return candidate
    return None


async def resolve_documents(db, matter_id: int, refs: list[str]) -> tuple[list, list[str]]:
    """Resolve many refs (ids or Bates) within one matter. Returns
    (document ids, refs not found). Batched: one query for ids, one for exact
    Bates, then the slower fallbacks only for what's left."""
    found: dict = {}
    pending: list[str] = []
    uuids: dict = {}
    for ref in dict.fromkeys(r.strip() for r in refs if r and r.strip()):
        try:
            uuids[UUID(ref)] = ref
        except ValueError:
            pending.append(ref)
    if uuids:
        rows = (await db.execute(
            select(Document.id).where(Document.production_id == matter_id, ids_match(Document.id, uuids))
        )).scalars().all()
        for did in rows:
            found[did] = True
        missing = [ref for u, ref in uuids.items() if u not in found]
    else:
        missing = []
    if pending:
        rows = dict((await db.execute(
            select(Document.bates_begin, Document.id)
            .where(Document.production_id == matter_id, Document.bates_begin.in_(pending))
        )).all())
        for ref in pending:
            if ref in rows:
                found[rows[ref]] = True
            else:
                doc = await resolve_document(db, matter_id, ref)
                if doc is not None:
                    found[doc.id] = True
                else:
                    missing.append(ref)
    return list(found), missing


async def _bates_for(db, ids) -> dict:
    if not ids:
        return {}
    return dict((await db.execute(
        select(Document.id, Document.bates_begin).where(ids_match(Document.id, ids))
    )).all())


async def _produced_text(db, doc) -> str | None:
    """Text as produced: the extracted text when there are no redactions,
    else the page words minus those under redactions (None if unavailable)."""
    reds = (await db.execute(select(Redaction).where(Redaction.document_id == doc.id))).scalars().all()
    if not reds:
        return doc.text_content or ""
    from app.services.redacted_text import load_sidecars, produced_text
    by_page: dict = {}
    for red in reds:
        by_page.setdefault(red.page_num, []).append(red)
    try:
        sidecars = await asyncio.to_thread(load_sidecars, doc)
    except Exception:
        logger.warning("could not load OCR sidecars for %s", doc.id, exc_info=True)
        return None
    return produced_text(sidecars, by_page)


# ── App wiring ──

mcp = create_mcp_server()


def build_mcp_asgi(server: FastMCP | None = None):
    """(asgi_app, session_manager) for mounting at /mcp. The session manager's
    run() must be entered in the host app's lifespan."""
    server = server or mcp
    server.streamable_http_app()  # creates the session manager
    manager: StreamableHTTPSessionManager = server.session_manager

    async def handle(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    return McpAuthGate(handle), manager

