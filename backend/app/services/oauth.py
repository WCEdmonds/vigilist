"""OAuth 2.1 helpers for the Claude connector.

Pure helpers (hashing, PKCE, redirect-URI policy) plus the two DB operations
shared by the token endpoint and the MCP auth gate: issuing a token pair and
resolving a bearer access token to its grant. Nothing here commits.

Every secret handed out (authorization code, access token, refresh token,
client secret) is a `secrets.token_urlsafe(32)` value (256 bits) and is
stored only as its SHA-256 hex digest, so a database read never yields a
usable credential.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select, update

from app.config import settings
from app.models import OAuthToken

ACCESS_TOKEN_TTL = timedelta(hours=1)
REFRESH_TOKEN_TTL = timedelta(days=30)
AUTH_REQUEST_TTL = timedelta(minutes=10)   # consent page must be completed in this window
AUTH_CODE_TTL = timedelta(minutes=5)
# Writing last_used_at on every MCP call would be a DB write per tool call;
# once per window is enough to see which grants are in use.
LAST_USED_RESOLUTION = timedelta(minutes=5)

MCP_PATH = "/mcp"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}
# Claude's own OAuth callbacks. Any other https redirect is allowed (DCR is
# open by design), but the consent page warns about it.
TRUSTED_REDIRECT_HOSTS = {"claude.ai", "claude.com"}


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def secrets_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_pkce(verifier: str | None, challenge: str) -> bool:
    """RFC 7636 S256. The verifier must be 43-128 unreserved characters."""
    if not verifier or not (43 <= len(verifier) <= 128):
        return False
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
    if any(c not in allowed for c in verifier):
        return False
    return secrets_equal(pkce_s256(verifier), challenge)


def redirect_uri_allowed(uri: str) -> bool:
    """https anywhere, or plain http only to a loopback host (native apps).
    No fragments (RFC 6749 §3.1.2)."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or not parts.netloc:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme == "https":
        return bool(host)
    if parts.scheme == "http":
        return host in LOOPBACK_HOSTS
    return False


def redirect_host(uri: str) -> str:
    return (urlsplit(uri).hostname or "").lower()


def is_trusted_redirect(uri: str) -> bool:
    parts = urlsplit(uri)
    host = (parts.hostname or "").lower()
    if parts.scheme == "http":
        return host in LOOPBACK_HOSTS
    return host in TRUSTED_REDIRECT_HOSTS


def public_base_url(request) -> str:
    """This API's public origin as the caller reached it (or the configured
    override). Cloud Run terminates TLS, so trust X-Forwarded-Proto."""
    if settings.mcp_public_url:
        return settings.mcp_public_url.rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def mcp_resource_url(request) -> str:
    """The canonical MCP resource identifier (RFC 8707 / RFC 9728)."""
    return f"{public_base_url(request)}{MCP_PATH}"


def resource_matches(value: str | None, canonical: str) -> bool:
    """RFC 8707 resource equality, tolerating a trailing slash."""
    return value is not None and value.rstrip("/") == canonical.rstrip("/")


def consent_url() -> str:
    return settings.oauth_consent_url or f"{settings.app_url.rstrip('/')}/connect/claude"


@dataclass
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int

    def response(self) -> dict:
        return {
            "access_token": self.access_token,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
        }


def issue_tokens(db, *, client_id: str, user_id: str, sign_in_provider: str | None,
                 authorization_id: str | None, resource: str | None) -> IssuedTokens:
    """Add a new token row (hashes only) to the session; caller commits."""
    access, refresh = new_secret(), new_secret()
    t = now()
    db.add(OAuthToken(
        authorization_id=authorization_id,
        client_id=client_id,
        user_id=user_id,
        sign_in_provider=sign_in_provider,
        resource=resource,
        access_token_hash=hash_secret(access),
        refresh_token_hash=hash_secret(refresh),
        access_expires_at=t + ACCESS_TOKEN_TTL,
        refresh_expires_at=t + REFRESH_TOKEN_TTL,
    ))
    return IssuedTokens(access, refresh, int(ACCESS_TOKEN_TTL.total_seconds()))


async def revoke_authorization(db, authorization_id: str) -> None:
    """Revoke every token descended from one authorization (code replay)."""
    await db.execute(
        update(OAuthToken)
        .where(OAuthToken.authorization_id == authorization_id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now())
    )


async def lookup_access_token(db, token: str) -> OAuthToken | None:
    """The live (unrevoked, unexpired) grant for a bearer access token."""
    if not token:
        return None
    row = (await db.execute(
        select(OAuthToken).where(OAuthToken.access_token_hash == hash_secret(token))
    )).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    if _aware(row.access_expires_at) <= now():
        return None
    return row


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_expired(dt: datetime | None) -> bool:
    return dt is None or _aware(dt) <= now()


# -- Client ID Metadata Documents --
# A client may identify itself by an https URL that serves its metadata
# (client_name, redirect_uris, ...) instead of registering. Claude's
# "published identity" connector option works this way.

CIMD_TIMEOUT = 5.0
CIMD_MAX_BYTES = 64 * 1024
CIMD_CACHE_TTL = 300.0
MAX_CLIENT_ID_LEN = 512
_cimd_cache: dict[str, tuple[float, dict]] = {}


class ClientMetadataError(ValueError):
    pass


def is_metadata_client_id(client_id: str) -> bool:
    return client_id.startswith("https://")


async def _assert_public_host(host: str) -> None:
    """Refuse to fetch from loopback/private/link-local addresses (SSRF:
    Cloud Run's metadata server, the local network)."""
    if host.lower() in ("localhost", "metadata.google.internal"):
        raise ClientMetadataError("client_id host is not public")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ClientMetadataError("client_id host does not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ClientMetadataError("client_id host is not public")


async def fetch_client_metadata(client_id: str) -> dict:
    """Fetch and validate a Client ID Metadata Document (cached briefly).
    https only, no redirects, 5 s timeout, 64 KB cap; the document's
    client_id must equal the URL it was fetched from."""
    cached = _cimd_cache.get(client_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    if len(client_id) > MAX_CLIENT_ID_LEN:
        raise ClientMetadataError("client_id URL too long")
    parts = urlsplit(client_id)
    if parts.scheme != "https" or not parts.hostname or parts.fragment or parts.path in ("", "/") \
            or parts.username or parts.password:
        raise ClientMetadataError("client_id must be an https URL with a path")
    await _assert_public_host(parts.hostname)
    try:
        async with httpx.AsyncClient(timeout=CIMD_TIMEOUT, follow_redirects=False) as client:
            async with client.stream("GET", client_id, headers={"Accept": "application/json"}) as resp:
                if resp.status_code != 200:
                    raise ClientMetadataError(f"client metadata fetch returned {resp.status_code}")
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > CIMD_MAX_BYTES:
                        raise ClientMetadataError("client metadata document too large")
    except httpx.HTTPError:
        raise ClientMetadataError("could not fetch client metadata document")
    try:
        doc = json.loads(body)
    except ValueError:
        raise ClientMetadataError("client metadata document is not JSON")
    validate_client_metadata(client_id, doc)
    _cimd_cache[client_id] = (time.monotonic() + CIMD_CACHE_TTL, doc)
    return doc


def validate_client_metadata(client_id: str, doc) -> None:
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise ClientMetadataError("client metadata client_id does not match its URL")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris \
            or not all(isinstance(u, str) and redirect_uri_allowed(u) for u in uris):
        raise ClientMetadataError("client metadata redirect_uris invalid")
    if doc.get("token_endpoint_auth_method", "none") != "none":
        raise ClientMetadataError("only public (token_endpoint_auth_method=none) metadata clients are supported")
