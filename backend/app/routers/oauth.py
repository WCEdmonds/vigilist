"""OAuth 2.1 authorization server for the Claude connector (remote MCP).

Flow (what claude.ai / the Claude desktop app do when a user adds Vigilist
as a custom connector):

1. POST /mcp without a token -> 401 + WWW-Authenticate pointing at
   /.well-known/oauth-protected-resource (RFC 9728), which names this API as
   the authorization server; /.well-known/oauth-authorization-server
   (RFC 8414) lists the endpoints below.
2. POST /oauth/register - dynamic client registration (RFC 7591).
3. GET /oauth/authorize - validated, stored as a pending request, and the
   browser is sent to the frontend consent page (/connect/claude?request=..).
4. The consent page signs the user in with Firebase and calls
   POST /api/oauth/requests/{id}/decision, which mints a single-use code
   (PKCE S256 bound) and returns the redirect back to Claude.
5. POST /oauth/token - authorization_code (+PKCE) and refresh_token
   (rotating) grants. Opaque tokens; only SHA-256 hashes are stored.
6. POST /oauth/revoke (RFC 7009).

The decision endpoints live under /api so the consent page reaches them
through Firebase Hosting like every other app call; everything Claude calls
lives at the root of the Cloud Run URL.
"""

from __future__ import annotations

import base64
import binascii
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import OAuthAuthorization, OAuthClient, OAuthToken, User
from app.routers.auth import get_current_user
from app.services import oauth as o
from app.services.audit import log_action

router = APIRouter(tags=["oauth"])

GRANT_TYPES = ["authorization_code", "refresh_token"]
AUTH_METHODS = ["none", "client_secret_post", "client_secret_basic"]
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _oauth_error(error: str, description: str, status: int = 400, headers: dict | None = None):
    return JSONResponse({"error": error, "error_description": description},
                        status_code=status, headers={**NO_STORE, **(headers or {})})


# ── Discovery ──

def protected_resource_metadata(base: str) -> dict:
    return {
        "resource": f"{base}{o.MCP_PATH}",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "resource_name": "Vigilist",
    }


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource(request: Request):
    return protected_resource_metadata(o.public_base_url(request))


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/openid-configuration")
async def oauth_authorization_server(request: Request):
    base = o.public_base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": GRANT_TYPES,
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": AUTH_METHODS,
        "revocation_endpoint_auth_methods_supported": AUTH_METHODS,
        "client_id_metadata_document_supported": True,
    }


# ── Dynamic client registration (RFC 7591) ──

@router.post("/oauth/register")
async def register_client(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        body = await request.json()
    except Exception:
        return _oauth_error("invalid_client_metadata", "Body must be JSON")
    if not isinstance(body, dict):
        return _oauth_error("invalid_client_metadata", "Body must be a JSON object")

    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10 \
            or not all(isinstance(u, str) and len(u) <= 2000 for u in uris):
        return _oauth_error("invalid_redirect_uri", "redirect_uris must be a non-empty list of URLs")
    bad = [u for u in uris if not o.redirect_uri_allowed(u)]
    if bad:
        return _oauth_error("invalid_redirect_uri",
                            "redirect_uris must use https (or http to a loopback address)")

    grant_types = body.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or set(grant_types) - set(GRANT_TYPES):
        return _oauth_error("invalid_client_metadata", "Unsupported grant_types")
    response_types = body.get("response_types") or ["code"]
    if not isinstance(response_types, list) or set(response_types) - {"code"}:
        return _oauth_error("invalid_client_metadata", "Unsupported response_types")
    method = body.get("token_endpoint_auth_method") or "none"
    if method not in AUTH_METHODS:
        return _oauth_error("invalid_client_metadata", "Unsupported token_endpoint_auth_method")

    name = body.get("client_name")
    name = str(name)[:200] if name else None

    client_id = o.new_secret()
    secret = o.new_secret() if method != "none" else None
    db.add(OAuthClient(
        client_id=client_id,
        client_name=name,
        redirect_uris=list(uris),
        token_endpoint_auth_method=method,
        client_secret_hash=o.hash_secret(secret) if secret else None,
    ))
    await db.commit()

    out = {
        "client_id": client_id,
        "client_id_issued_at": int(o.now().timestamp()),
        "client_name": name,
        "redirect_uris": list(uris),
        "grant_types": GRANT_TYPES,
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
    }
    if secret:
        out["client_secret"] = secret
        out["client_secret_expires_at"] = 0
    return JSONResponse(out, status_code=201, headers=NO_STORE)


# ── Authorization ──

def _with_params(uri: str, params: dict) -> str:
    """Append query params to a redirect URI, keeping any it already has."""
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


@router.get("/oauth/authorize")
async def authorize(
    request: Request,
    client_id: str = "",
    redirect_uri: str | None = None,
    response_type: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "",
    state: str | None = None,
    scope: str | None = None,
    resource: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    if o.is_metadata_client_id(client_id):
        try:
            client = await _metadata_client(db, client_id)
        except o.ClientMetadataError as e:
            return _oauth_error("invalid_client", str(e))
    else:
        client = await db.get(OAuthClient, client_id) if client_id else None
    if client is None:
        # Never redirect to an unverified URI.
        return _oauth_error("invalid_client", "Unknown client_id")
    registered = list(client.redirect_uris or [])
    if redirect_uri is None and len(registered) == 1:
        redirect_uri = registered[0]
    if not redirect_uri or redirect_uri not in registered:
        return _oauth_error("invalid_request", "redirect_uri does not match a registered URI")

    def fail(error: str, description: str):
        return RedirectResponse(
            _with_params(redirect_uri, {"error": error, "error_description": description, "state": state}),
            status_code=302)

    if response_type != "code":
        return fail("unsupported_response_type", "Only response_type=code is supported")
    if code_challenge_method != "S256" or not (43 <= len(code_challenge) <= 128):
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
    if state is not None and len(state) > 2000:
        return fail("invalid_request", "state too long")
    canonical = o.mcp_resource_url(request)
    if resource is not None and not o.resource_matches(resource, canonical):
        return fail("invalid_target", f"resource must be {canonical}")

    req_id = o.new_secret()
    db.add(OAuthAuthorization(
        id=req_id,
        client_id=client.client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=code_challenge,
        resource=canonical,  # every grant is bound to this server's MCP resource
        scope=(scope or None) and scope[:2000],
        expires_at=o.now() + o.AUTH_REQUEST_TTL,
    ))
    await db.commit()
    return RedirectResponse(_with_params(o.consent_url(), {"request": req_id}), status_code=302)


async def _metadata_client(db, client_id: str) -> OAuthClient:
    """Client ID Metadata Document client: fetch/validate its document and
    upsert a row (the FKs and the token endpoint look clients up by id)."""
    doc = await o.fetch_client_metadata(client_id)
    client = await db.get(OAuthClient, client_id)
    name = str(doc.get("client_name") or "")[:200] or None
    if client is None:
        client = OAuthClient(client_id=client_id, token_endpoint_auth_method="none")
        db.add(client)
    client.client_name = name
    client.redirect_uris = list(doc["redirect_uris"])
    await db.flush()
    return client


async def _pending(db, request_id: str, *, lock: bool = False) -> OAuthAuthorization:
    q = select(OAuthAuthorization).where(OAuthAuthorization.id == request_id)
    if lock:
        q = q.with_for_update()
    row = (await db.execute(q)).scalar_one_or_none()
    if row is None or row.code_hash is not None or row.denied_at is not None \
            or o.is_expired(row.expires_at):
        raise HTTPException(status_code=404,
                            detail="This connection request has expired or was already used. "
                                   "Start again from Claude.")
    return row


@router.get("/api/oauth/requests/{request_id}")
async def get_authorization_request(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """What the consent page shows: which client is asking, and where the
    browser will be sent afterwards."""
    row = await _pending(db, request_id)
    client = await db.get(OAuthClient, row.client_id)
    await db.commit()  # get_current_user may have upserted the user
    return {
        "client_name": (client.client_name if client else None) or "Claude",
        "redirect_host": o.redirect_host(row.redirect_uri),
        "trusted_redirect": o.is_trusted_redirect(row.redirect_uri),
        "user_email": user.email,
    }


class DecisionBody(BaseModel):
    approve: bool


@router.post("/api/oauth/requests/{request_id}/decision")
async def decide_authorization_request(
    request_id: str,
    body: DecisionBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    row = await _pending(db, request_id, lock=True)
    client = await db.get(OAuthClient, row.client_id)
    if not body.approve:
        row.denied_at = o.now()
        await db.commit()
        return {"redirect_url": _with_params(row.redirect_uri, {
            "error": "access_denied",
            "error_description": "The user denied access",
            "state": row.state,
        })}

    code = o.new_secret()
    row.user_id = user.id
    row.sign_in_provider = getattr(request.state, "sign_in_provider", None)
    row.code_hash = o.hash_secret(code)
    row.code_expires_at = o.now() + o.AUTH_CODE_TTL
    await log_action(db, user, "claude_connector_authorized", "oauth_client", row.client_id,
                     details={"client_name": client.client_name if client else None,
                              "redirect_host": o.redirect_host(row.redirect_uri)})
    await db.commit()
    return {"redirect_url": _with_params(row.redirect_uri, {"code": code, "state": row.state})}


# ── Token endpoint ──

def _client_credentials(request: Request, form) -> tuple[str | None, str | None]:
    """client_id / client_secret from HTTP Basic or the form body."""
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            cid, _, secret = decoded.partition(":")
            return unquote(cid), unquote(secret)
        except (binascii.Error, UnicodeDecodeError):
            return None, None
    return form.get("client_id"), form.get("client_secret")


async def _authenticate_client(db, request: Request, form) -> OAuthClient | None:
    client_id, secret = _client_credentials(request, form)
    if not client_id:
        return None
    client = await db.get(OAuthClient, client_id)
    if client is None:
        return None
    if client.token_endpoint_auth_method != "none":
        if not secret or not client.client_secret_hash \
                or not o.secrets_equal(o.hash_secret(secret), client.client_secret_hash):
            return None
    return client


@router.post("/oauth/token")
async def token(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    client = await _authenticate_client(db, request, form)
    if client is None:
        return _oauth_error("invalid_client", "Client authentication failed", status=401)
    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        return await _grant_authorization_code(db, client, form)
    if grant_type == "refresh_token":
        return await _grant_refresh_token(db, client, form)
    return _oauth_error("unsupported_grant_type", "Unsupported grant_type")


async def _grant_authorization_code(db, client: OAuthClient, form):
    code = form.get("code") or ""
    code_hash = o.hash_secret(code)
    # Burn the code atomically so two concurrent exchanges can't both win.
    burned = (await db.execute(
        update(OAuthAuthorization)
        .where(OAuthAuthorization.code_hash == code_hash, OAuthAuthorization.code_used_at.is_(None))
        .values(code_used_at=o.now())
        .returning(OAuthAuthorization.id)
    )).scalar_one_or_none()
    if burned is None:
        replayed = (await db.execute(
            select(OAuthAuthorization.id).where(OAuthAuthorization.code_hash == code_hash)
        )).scalar_one_or_none()
        if replayed is not None:
            # A code used twice may have leaked: revoke what it produced.
            await o.revoke_authorization(db, replayed)
            await db.commit()
        return _oauth_error("invalid_grant", "Invalid or already used authorization code")

    row = await db.get(OAuthAuthorization, burned)
    await db.commit()  # the code stays burned whatever happens next

    if row.client_id != client.client_id:
        return _oauth_error("invalid_grant", "Code was issued to another client")
    redirect_uri = form.get("redirect_uri")
    if redirect_uri is not None and redirect_uri != row.redirect_uri:
        return _oauth_error("invalid_grant", "redirect_uri does not match the authorization request")
    if o.is_expired(row.code_expires_at):
        return _oauth_error("invalid_grant", "Authorization code expired")
    if not o.verify_pkce(form.get("code_verifier"), row.code_challenge):
        return _oauth_error("invalid_grant", "PKCE verification failed")
    if form.get("resource") is not None and not o.resource_matches(form.get("resource"), row.resource or ""):
        return _oauth_error("invalid_target", "resource does not match the authorization request")
    if row.user_id is None or await db.get(User, row.user_id) is None:
        return _oauth_error("invalid_grant", "User no longer exists")

    issued = o.issue_tokens(db, client_id=client.client_id, user_id=row.user_id,
                            sign_in_provider=row.sign_in_provider, authorization_id=row.id,
                            resource=row.resource)
    await db.commit()
    return JSONResponse(issued.response(), headers=NO_STORE)


async def _grant_refresh_token(db, client: OAuthClient, form):
    refresh = form.get("refresh_token") or ""
    refresh_hash = o.hash_secret(refresh)
    # Rotate: the presented refresh token dies whether or not the rest passes.
    old_id = (await db.execute(
        update(OAuthToken)
        .where(OAuthToken.refresh_token_hash == refresh_hash, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=o.now())
        .returning(OAuthToken.id)
    )).scalar_one_or_none()
    if old_id is None:
        stale = (await db.execute(
            select(OAuthToken.authorization_id).where(OAuthToken.refresh_token_hash == refresh_hash)
        )).first()
        if stale is not None and stale[0]:
            # A rotated-out refresh token came back: assume it was stolen.
            await o.revoke_authorization(db, stale[0])
            await db.commit()
        return _oauth_error("invalid_grant", "Invalid refresh token")
    old = await db.get(OAuthToken, old_id)
    await db.commit()

    if old.client_id != client.client_id:
        return _oauth_error("invalid_grant", "Refresh token was issued to another client")
    if o.is_expired(old.refresh_expires_at):
        return _oauth_error("invalid_grant", "Refresh token expired")
    if await db.get(User, old.user_id) is None:
        return _oauth_error("invalid_grant", "User no longer exists")
    if form.get("resource") is not None and not o.resource_matches(form.get("resource"), old.resource or ""):
        return _oauth_error("invalid_target", "resource does not match the grant")

    issued = o.issue_tokens(db, client_id=client.client_id, user_id=old.user_id,
                            sign_in_provider=old.sign_in_provider,
                            authorization_id=old.authorization_id, resource=old.resource)
    await db.commit()
    return JSONResponse(issued.response(), headers=NO_STORE)


@router.post("/api/oauth/revoke-all")
async def revoke_all_connections(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Disconnect every Claude connection the signed-in user has authorized."""
    result = await db.execute(
        update(OAuthToken)
        .where(OAuthToken.user_id == user.id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=o.now())
    )
    await log_action(db, user, "claude_connector_revoked", "oauth_client", None,
                     details={"tokens_revoked": result.rowcount})
    await db.commit()
    return {"revoked": result.rowcount}


@router.post("/oauth/revoke")
async def revoke(request: Request, db: AsyncSession = Depends(get_db)):
    """RFC 7009: always 200, whether or not the token existed."""
    form = await request.form()
    client = await _authenticate_client(db, request, form)
    if client is None:
        return _oauth_error("invalid_client", "Client authentication failed", status=401)
    token_hash = o.hash_secret(form.get("token") or "")
    row = (await db.execute(
        select(OAuthToken).where(
            (OAuthToken.access_token_hash == token_hash) | (OAuthToken.refresh_token_hash == token_hash))
    )).scalar_one_or_none()
    if row is not None and row.client_id == client.client_id and row.revoked_at is None:
        row.revoked_at = o.now()
        await db.commit()
    return JSONResponse({}, headers=NO_STORE)
