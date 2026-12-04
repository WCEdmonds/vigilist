# Claude connector (remote MCP server)

Lets a user's Claude (claude.ai in the browser, or the Claude desktop app) search and read the
matters they can access in Vigilist and add/remove existing tags.

## Adding it

1. claude.ai → **Settings → Connectors → Add custom connector** (the desktop app has the same screen).
2. URL: `https://vigilist-api-lhxvmrbzoa-uc.a.run.app/mcp`
   Use the Cloud Run URL, **not** the Firebase Hosting domain: Hosting buffers responses and cuts them off at 60 s.
3. Either client option works: "Use Claude's published identity" (Client ID Metadata Document) or
   "Register automatically" (dynamic client registration).
4. Claude opens a browser window on Vigilist's consent page (`/connect/claude`). Sign in as usual,
   check the client name and the return domain (should be claude.ai / claude.com), click **Allow**.

## Tools

| Tool | What it does | Writes? |
|---|---|---|
| `list_matters` | Matters you can access: id, name, document count, your role | no |
| `list_tags(matter_id)` | Shared + matter tags, privilege flag, designation, counts | no |
| `search_documents(matter_id, query, mode, filters…)` | hybrid / keyword / semantic search; filters: dates, custodian, email address, file type, tag; ≤50 per page | no |
| `get_document(matter_id, document, max_chars, offset, as_produced)` | Metadata, tags, AI summary, paged text; Bates, loose Bates, page-in-range or id | no |
| `get_family(matter_id, document)` | Parent + attachments and the email thread | no |
| `apply_tags(matter_id, documents ≤500, tag, include_family)` | Add an existing tag | yes |
| `remove_tags(matter_id, documents ≤500, tag, include_family)` | Remove a tag | yes |

Every document in a result carries `privileged`, `disposition` (`withhold` / `redact_in_part` /
`produce` / null) and, when privileged, a `privilege_warning`. The server instructions tell Claude to
cite Bates numbers with verbatim quotes, say "not found in the production" instead of guessing, and
never cite privileged/withheld documents or redacted passages in anything for opposing counsel.

Write tools are refused server-side for `readonly` users and only accept tags that belong to the
matter (or shared tags). Every search, document read and tag change is written to the matter's audit
log with `details.via = "claude_mcp"` and the OAuth `client_id`.

## Security model

- OAuth 2.1 authorization code + PKCE (S256), RFC 8414/9728 discovery, RFC 8707 resource binding
  (tokens are only valid for `<base>/mcp`), DCR (RFC 7591) and Client ID Metadata Documents.
- Opaque tokens; only SHA-256 hashes are stored (`oauth_tokens`). Access 1 h, refresh 30 days,
  rotating; replaying an old refresh token or an auth code revokes the whole grant.
- Each MCP request re-checks the token, that the user still exists and the org's SSO enforcement;
  each tool call re-resolves matter access. Nothing about access is cached in the token.

## Revoking

- A user: open `https://<app>/connect/claude` (no query string) → **Disconnect Claude** revokes all
  of their Claude tokens. Removing the connector in Claude also stops it.
- An admin: `UPDATE oauth_tokens SET revoked_at = now() WHERE user_id = '<uid>';`
  (or delete the rows). Removing someone's matter access takes effect on Claude's next call.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `VIGILIST_MCP_PUBLIC_URL` | empty = derived from the request host | OAuth issuer / MCP base. Set to `https://vigilist-api-lhxvmrbzoa-uc.a.run.app` to pin it. |
| `VIGILIST_OAUTH_CONSENT_URL` | `<VIGILIST_APP_URL>/connect/claude` | Consent page the authorize endpoint redirects to. |
| `VIGILIST_APP_URL` | `https://ediscover.web.app` | Frontend origin. |
