"""Claude connector end to end against real Postgres: OAuth (register,
authorize, consent decision, token exchange, refresh rotation, revocation)
and every MCP tool over Streamable HTTP, including access scoping,
privilege flags, read-only enforcement and audit rows.

Skipped unless SEARCH_TEST_DATABASE_URL points at a migrated database.
All data is Acme-style fakes and is removed before and after each run.
"""

import asyncio
import json
import os
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest

DB_URL = os.environ.get("SEARCH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="SEARCH_TEST_DATABASE_URL not set")

OWNER, READER, OUTSIDER = "acme-mcp-owner", "acme-mcp-reader", "acme-mcp-outsider"
USERS = (OWNER, READER, OUTSIDER)
CLIENT_NAME = "Acme MCP Test Client"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


async def _cleanup(db):
    from sqlalchemy import text
    ids = {"u": list(USERS)}
    await db.execute(text("DELETE FROM oauth_clients WHERE client_name = :n"), {"n": CLIENT_NAME})
    await db.execute(text("DELETE FROM audit_logs WHERE user_id = ANY(:u)"), ids)
    prods = "(SELECT id FROM productions WHERE name LIKE 'Acme MCP %')"
    await db.execute(text(f"DELETE FROM production_sets WHERE production_id IN {prods}"))
    await db.execute(text(f"DELETE FROM documents WHERE production_id IN {prods}"))
    await db.execute(text(f"DELETE FROM tags WHERE production_id IN {prods}"))
    await db.execute(text(f"DELETE FROM audit_logs WHERE production_id IN {prods}"))
    await db.execute(text("DELETE FROM productions WHERE name LIKE 'Acme MCP %'"))
    await db.execute(text("DELETE FROM users WHERE id = ANY(:u)"), ids)
    await db.commit()


async def _seed(db):
    from app.models import Document, DocumentTag, Production, ProductionAccess, Redaction, Tag, User
    for uid in USERS:
        db.add(User(id=uid, email=f"{uid}@acme.test"))
    await db.flush()
    prod = Production(name="Acme MCP Matter", owner_id=OWNER)
    other = Production(name="Acme MCP Other", owner_id=OUTSIDER)
    db.add_all([prod, other])
    await db.flush()
    db.add(ProductionAccess(production_id=prod.id, user_id=READER, granted_by=OWNER, role="readonly"))

    def doc(pid, bates, end=None, **kw):
        d = Document(production_id=pid, bates_begin=bates, bates_end=end or bates, page_count=1,
                     metadata_={}, image_paths=[], **kw)
        db.add(d)
        return d

    parent = doc(prod.id, "ACME000001", family_id="ACME000001", custodian="Wile E. Coyote",
                 email_from="wile@acme.test", email_subject="Rocket skates order",
                 text_content="We ordered the rocket skates on March 3. The widget invoice is attached.")
    attach = doc(prod.id, "ACME000002", family_id="ACME000001", custodian="Wile E. Coyote",
                 text_content="Invoice: rocket skates, qty 2.")
    priv = doc(prod.id, "ACME000003", custodian="Road Runner",
               text_content="Legal advice from counsel about the rocket skates dispute.")
    ranged = doc(prod.id, "ACME000004", end="ACME000009", custodian="Road Runner",
                 text_content="A" * 50 + " anvil delivery schedule " + "B" * 50)
    redacted = doc(prod.id, "ACME000010", custodian="Road Runner",
                   text_content="Anvil pricing memo with a privileged paragraph.")
    foreign = doc(other.id, "OTHER000001", text_content="rocket skates in another matter")
    hot = Tag(name="Acme Hot", category="custom", production_id=prod.id)
    resp = Tag(name="Acme Responsive", category="responsiveness", production_id=prod.id)
    notresp = Tag(name="Acme Not Responsive", category="responsiveness", production_id=prod.id)
    privtag = Tag(name="Acme Privileged", category="privilege", production_id=prod.id, is_privilege=True)
    foreign_tag = Tag(name="Other Only", category="custom", production_id=other.id)
    db.add_all([hot, resp, notresp, privtag, foreign_tag])
    await db.flush()
    db.add(DocumentTag(document_id=priv.id, tag_id=privtag.id, applied_by=OWNER))
    db.add(DocumentTag(document_id=attach.id, tag_id=notresp.id, applied_by=OWNER))
    db.add(Redaction(document_id=redacted.id, page_num=0, x_pct=0, y_pct=0, w_pct=10, h_pct=10,
                     reason_code="AC", created_by=OWNER))
    await db.commit()
    return {"prod": prod.id, "other": other.id, "parent": parent, "attach": attach, "priv": priv,
            "ranged": ranged, "redacted": redacted, "foreign": foreign,
            "hot": hot.id, "resp": resp.id, "notresp": notresp.id, "foreign_tag": foreign_tag.id}


class Harness:
    def __init__(self, monkeypatch):
        from fastapi import Depends, FastAPI, Request
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from starlette.routing import Route

        import app.mcp_server as ms
        import app.services.semantic_search as sem
        from app.database import get_db
        from app.models import User
        from app.routers import oauth as oauth_router
        from app.routers.auth import get_current_user

        self.engine = create_async_engine(DB_URL)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.current = [OWNER]
        monkeypatch.setattr(ms, "session_factory", lambda: self.Session())
        monkeypatch.setattr(sem, "embed_query", lambda q: [])  # no Voyage in tests

        async def db_dep():
            async with self.Session() as s:
                yield s

        async def user_dep(request: Request, db=Depends(get_db)):
            request.state.sign_in_provider = "password"
            return await db.get(User, self.current[0])

        app = FastAPI()
        app.include_router(oauth_router.router)
        asgi, self.manager = ms.build_mcp_asgi(ms.create_mcp_server())
        app.router.routes.append(Route("/mcp", endpoint=asgi, methods=["GET", "POST", "DELETE"]))
        app.dependency_overrides[get_db] = db_dep
        app.dependency_overrides[get_current_user] = user_dep
        self.app = app

    def client(self):
        import httpx
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                 base_url="https://api.acme.test")

    async def register(self, c):
        r = await c.post("/oauth/register", json={"client_name": CLIENT_NAME, "redirect_uris": [REDIRECT],
                                                   "token_endpoint_auth_method": "none"})
        assert r.status_code == 201, r.text
        return r.json()["client_id"]

    async def authorize(self, c, client_id, uid=OWNER, verifier=None, approve=True):
        from app.services.oauth import pkce_s256
        verifier = verifier or secrets.token_urlsafe(48)
        r = await c.get("/oauth/authorize", params={
            "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": pkce_s256(verifier), "code_challenge_method": "S256",
            "state": "acme-state", "resource": "https://api.acme.test/mcp"})
        assert r.status_code == 302, r.text
        loc = urlsplit(r.headers["location"])
        assert loc.path.endswith("/connect/claude")
        req_id = parse_qs(loc.query)["request"][0]
        self.current[0] = uid
        info = await c.get(f"/api/oauth/requests/{req_id}")
        assert info.status_code == 200 and info.json()["trusted_redirect"] is True
        r = await c.post(f"/api/oauth/requests/{req_id}/decision", json={"approve": approve})
        assert r.status_code == 200, r.text
        back = urlsplit(r.json()["redirect_url"])
        q = parse_qs(back.query)
        assert q["state"] == ["acme-state"]
        return q, verifier, req_id

    async def exchange(self, c, client_id, code, verifier, redirect=REDIRECT):
        return await c.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": code,
            "code_verifier": verifier, "redirect_uri": redirect})

    async def connect(self, c, uid=OWNER):
        client_id = await self.register(c)
        q, verifier, _ = await self.authorize(c, client_id, uid)
        r = await self.exchange(c, client_id, q["code"][0], verifier)
        assert r.status_code == 200, r.text
        return client_id, r.json()

    async def call(self, c, token, name, args=None):
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/json, text/event-stream"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": args or {}}})
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        text = result["content"][0]["text"] if result.get("content") else ""
        if result.get("isError"):
            return None, text
        return result.get("structuredContent") or json.loads(text), None


def run(monkeypatch, body):
    h = Harness(monkeypatch)

    async def main():
        try:
            async with h.Session() as db:
                await _cleanup(db)
                seed = await _seed(db)
            async with h.manager.run():
                async with h.client() as c:
                    await body(h, c, seed)
        finally:
            async with h.Session() as db:
                await _cleanup(db)
            await h.engine.dispose()

    asyncio.run(main())


# ── OAuth ──

def test_oauth_code_flow_pkce_and_single_use(monkeypatch):
    async def body(h, c, seed):
        from sqlalchemy import text
        client_id = await h.register(c)

        # wrong PKCE verifier
        q, verifier, _ = await h.authorize(c, client_id)
        r = await h.exchange(c, client_id, q["code"][0], secrets.token_urlsafe(48))
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

        # wrong redirect_uri
        q, verifier, _ = await h.authorize(c, client_id)
        r = await h.exchange(c, client_id, q["code"][0], verifier, redirect="https://claude.ai/other")
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

        # expired code
        q, verifier, req_id = await h.authorize(c, client_id)
        async with h.Session() as db:
            await db.execute(text("UPDATE oauth_authorizations SET code_expires_at = now() - interval '1 minute' "
                                  "WHERE id = :i"), {"i": req_id})
            await db.commit()
        r = await h.exchange(c, client_id, q["code"][0], verifier)
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

        # success, then replay is rejected and revokes what the code produced
        q, verifier, _ = await h.authorize(c, client_id)
        r = await h.exchange(c, client_id, q["code"][0], verifier)
        assert r.status_code == 200, r.text
        tok = r.json()
        assert tok["token_type"] == "Bearer" and tok["expires_in"] == 3600 and tok["refresh_token"]
        assert r.headers["cache-control"] == "no-store"
        data, err = await h.call(c, tok["access_token"], "list_matters")
        assert err is None
        r = await h.exchange(c, client_id, q["code"][0], verifier)
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401

        # only hashes are stored
        async with h.Session() as db:
            stored = (await db.execute(text(
                "SELECT access_token_hash, refresh_token_hash FROM oauth_tokens WHERE user_id = :u"),
                {"u": OWNER})).all()
            codes = (await db.execute(text(
                "SELECT code_hash FROM oauth_authorizations WHERE client_id = :c AND code_hash IS NOT NULL"),
                {"c": client_id})).scalars().all()
        flat = {v for row in stored for v in row} | set(codes)
        assert tok["access_token"] not in flat and tok["refresh_token"] not in flat
        assert q["code"][0] not in flat
        assert all(len(v) == 64 for v in flat if v)

        # another client can't redeem this client's code
        other_id = await h.register(c)
        q, verifier, _ = await h.authorize(c, client_id)
        r = await h.exchange(c, other_id, q["code"][0], verifier)
        assert r.status_code == 400

    run(monkeypatch, body)


def test_authorize_validation_and_deny(monkeypatch):
    async def body(h, c, seed):
        client_id = await h.register(c)
        r = await c.get("/oauth/authorize", params={"client_id": "nope", "redirect_uri": REDIRECT})
        assert r.status_code == 400  # never redirects for an unknown client
        r = await c.get("/oauth/authorize", params={
            "client_id": client_id, "redirect_uri": "https://evil.example/cb", "response_type": "code",
            "code_challenge": "x" * 43, "code_challenge_method": "S256"})
        assert r.status_code == 400 and "location" not in r.headers
        r = await c.get("/oauth/authorize", params={
            "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": "x" * 43, "code_challenge_method": "plain", "state": "s"})
        assert r.status_code == 302
        assert parse_qs(urlsplit(r.headers["location"]).query)["error"] == ["invalid_request"]

        q, _, req_id = await h.authorize(c, client_id, approve=False)
        assert q["error"] == ["access_denied"] and "code" not in q
        # a decided request can't be reused
        r = await c.post(f"/api/oauth/requests/{req_id}/decision", json={"approve": True})
        assert r.status_code == 404

    run(monkeypatch, body)


def test_refresh_rotation_and_revocation(monkeypatch):
    async def body(h, c, seed):
        from sqlalchemy import text
        client_id, tok = await h.connect(c)
        r = await c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                               "refresh_token": tok["refresh_token"]})
        assert r.status_code == 200, r.text
        new = r.json()
        assert new["access_token"] != tok["access_token"]
        # the old pair is dead
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"}, json={})
        assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
        r = await c.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                               "refresh_token": tok["refresh_token"]})
        assert r.status_code == 400
        # replaying the rotated-out refresh token revoked the whole grant
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {new['access_token']}"}, json={})
        assert r.status_code == 401

        # expired access token
        client_id, tok = await h.connect(c)
        _, err = await h.call(c, tok["access_token"], "list_matters")
        assert err is None
        async with h.Session() as db:
            await db.execute(text("UPDATE oauth_tokens SET access_expires_at = now() - interval '1 second' "
                                  "WHERE user_id = :u AND revoked_at IS NULL"), {"u": OWNER})
            await db.commit()
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"}, json={})
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]

        # RFC 7009 revoke
        client_id, tok = await h.connect(c)
        r = await c.post("/oauth/revoke", data={"client_id": client_id, "token": tok["access_token"]})
        assert r.status_code == 200
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"}, json={})
        assert r.status_code == 401

        # disconnect-all from the app
        client_id, tok = await h.connect(c)
        h.current[0] = OWNER
        r = await c.post("/api/oauth/revoke-all")
        assert r.status_code == 200 and r.json()["revoked"] >= 1
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"}, json={})
        assert r.status_code == 401

    run(monkeypatch, body)


def test_resource_binding_and_audience(monkeypatch):
    async def body(h, c, seed):
        from sqlalchemy import text
        from app.services.oauth import pkce_s256
        client_id = await h.register(c)
        verifier = secrets.token_urlsafe(48)
        r = await c.get("/oauth/authorize", params={
            "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": pkce_s256(verifier), "code_challenge_method": "S256", "state": "s",
            "resource": "https://elsewhere.example/mcp"})
        assert r.status_code == 302
        assert parse_qs(urlsplit(r.headers["location"]).query)["error"] == ["invalid_target"]

        # trailing slash tolerated on authorize; mismatch on token rejected
        q, verifier, _ = await h.authorize(c, client_id)
        r = await c.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": q["code"][0],
            "code_verifier": verifier, "redirect_uri": REDIRECT, "resource": "https://elsewhere.example/mcp"})
        assert r.status_code == 400 and r.json()["error"] == "invalid_target"

        q, verifier, _ = await h.authorize(c, client_id)
        r = await c.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "code": q["code"][0],
            "code_verifier": verifier, "redirect_uri": REDIRECT, "resource": "https://api.acme.test/mcp/"})
        assert r.status_code == 200, r.text
        tok = r.json()
        _, err = await h.call(c, tok["access_token"], "list_matters")
        assert err is None
        # a token bound to another resource is refused at /mcp
        async with h.Session() as db:
            await db.execute(text("UPDATE oauth_tokens SET resource = 'https://elsewhere.example/mcp' "
                                  "WHERE user_id = :u AND revoked_at IS NULL"), {"u": OWNER})
            await db.commit()
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {tok['access_token']}"}, json={})
        assert r.status_code == 401

    run(monkeypatch, body)


def test_client_id_metadata_document(monkeypatch):
    from app.services import oauth as o
    cimd_url = "https://claude.ai/oauth/acme-test-client-metadata.json"
    doc = {"client_id": cimd_url, "client_name": CLIENT_NAME, "redirect_uris": [REDIRECT],
           "token_endpoint_auth_method": "none"}
    fetched = []

    async def fake_fetch(cid):
        fetched.append(cid)
        o.validate_client_metadata(cid, doc)
        return doc

    monkeypatch.setattr(o, "fetch_client_metadata", fake_fetch)

    async def body(h, c, seed):
        from app.services.oauth import pkce_s256
        # redirect_uri not in the document -> refused, no redirect
        r = await c.get("/oauth/authorize", params={
            "client_id": cimd_url, "redirect_uri": "https://evil.example/cb", "response_type": "code",
            "code_challenge": "x" * 43, "code_challenge_method": "S256"})
        assert r.status_code == 400 and "location" not in r.headers

        q, verifier, _ = await h.authorize(c, cimd_url)
        r = await h.exchange(c, cimd_url, q["code"][0], verifier)
        assert r.status_code == 200, r.text
        _, err = await h.call(c, r.json()["access_token"], "list_matters")
        assert err is None and fetched

    run(monkeypatch, body)

    # a document whose client_id doesn't match its URL is rejected
    with pytest.raises(o.ClientMetadataError):
        o.validate_client_metadata(cimd_url, {**doc, "client_id": "https://other.example/x.json"})
    with pytest.raises(o.ClientMetadataError):
        o.validate_client_metadata(cimd_url, {**doc, "redirect_uris": ["http://evil.example/cb"]})


# ── MCP tools ──

def test_tools_list_and_read_tools(monkeypatch):
    async def body(h, c, seed):
        from sqlalchemy import text
        _, tok = await h.connect(c)
        token = tok["access_token"]
        r = await c.post("/mcp", headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/json, text/event-stream"},
                         json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 200
        names = {t["name"] for t in r.json()["result"]["tools"]}
        assert {"list_matters", "search_documents", "get_document", "apply_tags"} <= names

        data, _ = await h.call(c, token, "list_matters")
        matters = {m["matter_id"]: m for m in data["matters"]}
        assert seed["prod"] in matters and seed["other"] not in matters
        assert matters[seed["prod"]]["your_role"] == "admin"
        assert matters[seed["prod"]]["document_count"] == 5

        data, _ = await h.call(c, token, "list_tags", {"matter_id": seed["prod"]})
        names = {t["name"]: t for t in data["tags"]}
        assert "Acme Privileged" in names and names["Acme Privileged"]["is_privilege"]
        assert "Other Only" not in names

        data, err = await h.call(c, token, "search_documents",
                                 {"matter_id": seed["prod"], "query": "rocket skates"})
        assert err is None, err
        by_bates = {hit["bates_begin"]: hit for hit in data["results"]}
        assert "OTHER000001" not in by_bates
        assert by_bates["ACME000003"]["privileged"] is True
        assert by_bates["ACME000003"]["disposition"] == "withhold"
        assert "privilege_warning" in by_bates["ACME000003"]
        assert by_bates["ACME000001"]["privileged"] is False
        assert by_bates["ACME000001"]["disposition"] is None
        assert "**" in by_bates["ACME000001"]["snippet"]

        data, _ = await h.call(c, token, "search_documents",
                               {"matter_id": seed["prod"], "query": "skates", "custodian": "coyote"})
        assert {x["bates_begin"] for x in data["results"]} == {"ACME000001", "ACME000002"}
        data, _ = await h.call(c, token, "search_documents",
                               {"matter_id": seed["prod"], "tag": "Acme Privileged"})
        assert [x["bates_begin"] for x in data["results"]] == ["ACME000003"]

        # Bates lookups: exact, loose formatting, page within a range
        data, _ = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "ACME000001"})
        assert data["email_subject"] == "Rocket skates order" and data["custodian"] == "Wile E. Coyote"
        assert "rocket skates on March 3" in data["text"] and data["next_offset"] is None
        data, _ = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "acme 000001"})
        assert data["bates_begin"] == "ACME000001"
        data, _ = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "ACME000006"})
        assert data["bates_begin"] == "ACME000004"
        data, _ = await h.call(c, token, "get_document",
                               {"matter_id": seed["prod"], "document": "ACME000004", "max_chars": 1000,
                                "offset": 50})
        assert data["text"].startswith(" anvil delivery schedule")

        data, _ = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "ACME000010"})
        assert data["disposition"] == "redact_in_part" and data["privileged"] is True

        data, _ = await h.call(c, token, "get_family", {"matter_id": seed["prod"], "document": "ACME000002"})
        assert [m["bates_begin"] for m in data["family"]] == ["ACME000001", "ACME000002"]

        # the other matter's documents are unreachable, by Bates or by id
        _, err = await h.call(c, token, "get_document",
                              {"matter_id": seed["prod"], "document": str(seed["foreign"].id)})
        assert err and "No document" in err
        _, err = await h.call(c, token, "search_documents", {"matter_id": seed["other"], "query": "rocket"})
        assert err and "don't have access" in err
        _, err = await h.call(c, token, "get_document", {"matter_id": seed["other"], "document": "OTHER000001"})
        assert err and "don't have access" in err

        async with h.Session() as db:
            rows = (await db.execute(text(
                "SELECT action, details->>'via' FROM audit_logs WHERE user_id = :u "
                "AND action IN ('search_executed', 'document_viewed')"), {"u": OWNER})).all()
        assert rows and all(via == "claude_mcp" for _, via in rows)
        assert {a for a, _ in rows} == {"search_executed", "document_viewed"}

    run(monkeypatch, body)


def test_outsider_sees_nothing(monkeypatch):
    async def body(h, c, seed):
        _, tok = await h.connect(c, uid=READER)
        _, tok_out = await h.connect(c, uid=OUTSIDER)
        data, _ = await h.call(c, tok_out["access_token"], "list_matters")
        assert seed["prod"] not in {m["matter_id"] for m in data["matters"]}
        _, err = await h.call(c, tok_out["access_token"], "search_documents",
                              {"matter_id": seed["prod"], "query": "rocket"})
        assert err and "don't have access" in err
        # access is re-resolved per call: revoking the grant cuts the reader off
        data, err = await h.call(c, tok["access_token"], "list_tags", {"matter_id": seed["prod"]})
        assert err is None
        from sqlalchemy import text
        async with h.Session() as db:
            await db.execute(text("DELETE FROM production_access WHERE user_id = :u"), {"u": READER})
            await db.commit()
        _, err = await h.call(c, tok["access_token"], "list_tags", {"matter_id": seed["prod"]})
        assert err and "don't have access" in err

    run(monkeypatch, body)


def test_tagging(monkeypatch):
    async def body(h, c, seed):
        from sqlalchemy import text
        client_id, tok = await h.connect(c)
        token = tok["access_token"]
        pid = seed["prod"]

        data, err = await h.call(c, token, "apply_tags", {
            "matter_id": pid, "documents": ["ACME000001", "ACME000003", "NOPE999"], "tag": "acme hot"})
        assert err is None, err
        assert data["tagged"] == 2 and data["not_found"] == ["NOPE999"]
        data, _ = await h.call(c, token, "apply_tags",
                               {"matter_id": pid, "documents": ["ACME000001"], "tag": str(seed["hot"])})
        assert data["tagged"] == 0 and data["already_tagged"] == 1  # idempotent

        # exclusive category: the attachment carries Not Responsive -> skipped, reported
        data, _ = await h.call(c, token, "apply_tags", {
            "matter_id": pid, "documents": ["ACME000001"], "tag": "Acme Responsive", "include_family": True})
        assert data["documents_matched"] == 2 and data["tagged"] == 1
        assert data["skipped_conflicting"][0]["bates_begin"] == "ACME000002"

        # another matter's tag never fits
        _, err = await h.call(c, token, "apply_tags",
                              {"matter_id": pid, "documents": ["ACME000001"], "tag": "Other Only"})
        assert err and "No tag" in err
        _, err = await h.call(c, token, "apply_tags",
                              {"matter_id": pid, "documents": ["ACME000001"], "tag": str(seed["foreign_tag"])})
        assert err

        data, _ = await h.call(c, token, "remove_tags",
                               {"matter_id": pid, "documents": ["ACME000001", "ACME000002"], "tag": "Acme Hot"})
        assert data["removed"] == 1 and data["did_not_have_tag"] == 1

        async with h.Session() as db:
            rows = (await db.execute(text(
                "SELECT action, details->>'via', details->>'client_id' FROM audit_logs "
                "WHERE user_id = :u AND action IN ('tag_applied', 'tag_removed')"), {"u": OWNER})).all()
        actions = [a for a, _, _ in rows]
        assert actions.count("tag_applied") == 3 and actions.count("tag_removed") == 1
        assert all(via == "claude_mcp" and cid == client_id for _, via, cid in rows)

        # read-only users can't tag
        _, rtok = await h.connect(c, uid=READER)
        _, err = await h.call(c, rtok["access_token"], "apply_tags",
                              {"matter_id": pid, "documents": ["ACME000001"], "tag": "Acme Hot"})
        assert err and "read-only" in err
        _, err = await h.call(c, rtok["access_token"], "remove_tags",
                              {"matter_id": pid, "documents": ["ACME000003"], "tag": "Acme Hot"})
        assert err and "read-only" in err

    run(monkeypatch, body)


def test_produced_bates_numbers(monkeypatch):
    """Documents carry the Bates numbers a locked production set stamped
    (produced_as); get_document resolves a produced number, including a page
    inside a range; list_productions gives the set's first/last number."""
    async def body(h, c, seed):
        from app.models import ProductionSet, ProductionSetItem
        async with h.Session() as db:
            ps = ProductionSet(production_id=seed["prod"], name="Acme Vol 1", status="locked",
                               prefix="PROD", padding=6, start_number=1, created_by=OWNER)
            db.add(ps)
            await db.flush()
            db.add_all([
                ProductionSetItem(production_set_id=ps.id, document_id=seed["parent"].id, sort_order=1,
                                  bates_begin="PROD000001", bates_end="PROD000002", pages=2,
                                  disposition="produce"),
                ProductionSetItem(production_set_id=ps.id, document_id=seed["ranged"].id, sort_order=2,
                                  bates_begin="PROD000003", bates_end="PROD000008", pages=6,
                                  disposition="produce"),
            ])
            await db.commit()
        _, tok = await h.connect(c)
        token = tok["access_token"]

        data, err = await h.call(c, token, "list_productions", {"matter_id": seed["prod"]})
        assert err is None, err
        (p,) = data["productions"]
        assert (p["name"], p["bates_first"], p["bates_last"], p["document_count"], p["page_count"]) == \
            ("Acme Vol 1", "PROD000001", "PROD000008", 2, 8)

        data, err = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "prod 000005"})
        assert err is None, err
        assert data["bates_begin"] == "ACME000004"
        assert data["produced_as"][0]["bates_begin"] == "PROD000003"
        assert data["produced_as"][0]["bates_end"] == "PROD000008"

        _, err = await h.call(c, token, "get_document", {"matter_id": seed["prod"], "document": "PROD000009"})
        assert err and "No document" in err

        data, err = await h.call(c, token, "search_documents",
                                 {"matter_id": seed["prod"], "query": "rocket skates", "mode": "keyword"})
        by_bates = {hit["bates_begin"]: hit for hit in data["results"]}
        assert by_bates["ACME000001"]["produced_as"][0]["bates_begin"] == "PROD000001"
        assert by_bates["ACME000003"]["produced_as"] == []

    run(monkeypatch, body)
