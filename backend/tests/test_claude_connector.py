"""Claude connector: pure OAuth helpers, discovery documents, DCR validation
and the MCP bearer gate. No database (see test_claude_connector_pg.py for
the full flow against real Postgres)."""

import asyncio

import httpx
from fastapi import FastAPI
from starlette.routing import Route

from app.routers import oauth as oauth_router
from app.services import oauth as o


def test_pkce_s256_rfc7636_vector():
    # RFC 7636 appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert o.pkce_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert o.verify_pkce(verifier, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
    assert not o.verify_pkce(verifier[:-1] + "Y", "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
    assert not o.verify_pkce(None, "x")
    assert not o.verify_pkce("short", o.pkce_s256("short"))


def test_redirect_uri_policy():
    assert o.redirect_uri_allowed("https://claude.ai/api/mcp/auth_callback")
    assert o.redirect_uri_allowed("https://claude.com/api/mcp/auth_callback")
    assert o.redirect_uri_allowed("http://localhost:33418/callback")
    assert o.redirect_uri_allowed("http://127.0.0.1/cb")
    assert not o.redirect_uri_allowed("http://evil.example/cb")
    assert not o.redirect_uri_allowed("javascript:alert(1)")
    assert not o.redirect_uri_allowed("https://claude.ai/cb#frag")
    assert not o.redirect_uri_allowed("not a url")
    assert o.is_trusted_redirect("https://claude.ai/api/mcp/auth_callback")
    assert not o.is_trusted_redirect("https://acme.example/cb")


def test_secrets_are_random_and_hashed():
    a, b = o.new_secret(), o.new_secret()
    assert a != b and len(a) >= 43
    assert len(o.hash_secret(a)) == 64 and o.hash_secret(a) != a


def _app():
    from app.mcp_server import build_mcp_asgi, create_mcp_server
    app = FastAPI()
    app.include_router(oauth_router.router)
    asgi, _manager = build_mcp_asgi(create_mcp_server())
    app.router.routes.append(Route("/mcp", endpoint=asgi, methods=["GET", "POST", "DELETE"]))
    return app


def _get(app, method, url, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://api.acme.test") as c:
            return await c.request(method, url, **kw)
    return asyncio.run(go())


def test_discovery_documents():
    app = _app()
    prm = _get(app, "GET", "/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == "https://api.acme.test/mcp"
    assert prm["authorization_servers"] == ["https://api.acme.test"]
    assert _get(app, "GET", "/.well-known/oauth-protected-resource/mcp").json() == prm

    asm = _get(app, "GET", "/.well-known/oauth-authorization-server").json()
    assert asm["issuer"] == "https://api.acme.test"
    assert asm["authorization_endpoint"] == "https://api.acme.test/oauth/authorize"
    assert asm["token_endpoint"] == "https://api.acme.test/oauth/token"
    assert asm["registration_endpoint"] == "https://api.acme.test/oauth/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert set(asm["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    assert "none" in asm["token_endpoint_auth_methods_supported"]
    assert asm["client_id_metadata_document_supported"] is True
    assert _get(app, "GET", "/.well-known/openid-configuration").json() == asm


def test_cimd_fetch_refuses_non_public_and_non_https():
    async def go(url):
        try:
            await o.fetch_client_metadata(url)
        except o.ClientMetadataError:
            return "refused"
        return "fetched"
    assert asyncio.run(go("http://claude.ai/x.json")) == "refused"
    assert asyncio.run(go("https://localhost/x.json")) == "refused"
    assert asyncio.run(go("https://127.0.0.1/x.json")) == "refused"
    assert asyncio.run(go("https://169.254.169.254/computeMetadata.json")) == "refused"


def test_configured_public_url_wins(monkeypatch):
    monkeypatch.setattr(o.settings, "mcp_public_url", "https://vigilist-api.acme.run.app/")
    prm = _get(_app(), "GET", "/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == "https://vigilist-api.acme.run.app/mcp"


def test_register_rejects_non_https_redirect():
    r = _get(_app(), "POST", "/oauth/register",
             json={"client_name": "x", "redirect_uris": ["http://evil.example/cb"]})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"
    r = _get(_app(), "POST", "/oauth/register", json={"client_name": "x", "redirect_uris": []})
    assert r.status_code == 400


def test_mcp_without_token_is_401_with_resource_metadata():
    r = _get(_app(), "POST", "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'resource_metadata="https://api.acme.test/.well-known/oauth-protected-resource/mcp"' in challenge


def test_tool_annotations():
    from app.mcp_server import create_mcp_server
    tools = {t.name: t for t in asyncio.run(create_mcp_server().list_tools())}
    assert set(tools) == {"list_matters", "list_tags", "list_productions", "search_documents",
                          "get_document", "get_family", "apply_tags", "remove_tags"}
    for name in ("list_matters", "list_tags", "list_productions", "search_documents", "get_document",
                 "get_family"):
        assert tools[name].annotations.readOnlyHint is True
    assert tools["apply_tags"].annotations.readOnlyHint is False
    assert tools["remove_tags"].annotations.readOnlyHint is False
    assert tools["remove_tags"].annotations.destructiveHint is True
    # every tool but list_matters needs an explicit matter
    for name, t in tools.items():
        if name != "list_matters":
            assert "matter_id" in t.inputSchema["required"], name


def test_snippet_marks_become_bold():
    from app.mcp_server import _plain_snippet
    assert _plain_snippet("the <mark>widget</mark> shipped") == "the **widget** shipped"
