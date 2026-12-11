# Platform mode

Platform mode serves Zammad to MCP clients that sign in with OAuth (AWS Cognito, optionally behind an
mPass-style auth proxy). Each signed-in user works in Zammad with a token minted for them, bounded by their own
Zammad role. Nobody shares a token, and there is no fallback to one.

It needs a Zammad behind a trusted-header SSO middleware (the Pressingly fork's `MpassProxyAuth`) reachable on an
internal URL that the public SSO proxy does not front. Install the `[platform]` extra (the Docker image includes
it) and set `COGNITO_USER_POOL_ID`; `zammad-mcp http` then runs platform mode. `stdio` is unaffected.

## Routes

| Route | Auth | Credential |
|---|---|---|
| `/mcp` | FastMCP's Cognito provider (OAuth 2.0 with dynamic client registration and RFC 8414/9728 discovery) | The caller's minted token |
| `/authorize`, `/auth/callback`, `/token`, `/register`, `/.well-known/*` | Public OAuth endpoints | n/a |
| `/http/api-key/mcp` | None at the MCP layer; **only mounted with `ZAMMAD_HTTP_API_KEY_ROUTE=true`** | The caller's own `X-Zammad-Token`; `X-Auth-Request-*` headers are stripped |
| `/healthz` | None | n/a |

Register `<MCP_BASE_URL>/auth/callback` as a callback URL on the Cognito app client. The router in front of the
server must not add an SSO ForwardAuth to these paths: the Cognito provider is the only auth layer on `/mcp`.

### The personal-token route is off by default

`/http/api-key/mcp` sends whatever `X-Zammad-Token` the caller supplies to `ZAMMAD_INTERNAL_BASE_URL`. That URL is
deliberately not behind the SSO proxy, so the request skips mPass/oauth2-proxy and the corporate-ID gate: a
personal token that belongs to a leaver, or one that leaked, keeps working from anywhere that reaches this server.
In platform mode the route is therefore not mounted at all, and startup logs one line saying so. Requests to it,
including encoded spellings such as `/http%2Fapi-key/mcp`, fall through to the OAuth app and get a 404.

Set `ZAMMAD_HTTP_API_KEY_ROUTE=true` only for a deployment that accepts that bypass; startup then logs a WARNING.
A router rule that excludes the path is defence in depth, not the control: a `PathPrefix` exclusion is bypassed by
`/http%2Fapi-key/mcp`, because the router matches the encoded path while the server decodes it before routing.

## How a token is minted

On a user's first call, or when their cached token needs replacing, the server opens a fresh httpx client of its
own against `ZAMMAD_INTERNAL_BASE_URL` and:

1. Sends `GET /api/v1/user_access_token` with `X-Auth-Request-Email: <identity>` and, when the session has one,
   `X-Auth-Request-Access-Token: <upstream Cognito access token>` for the corporate-ID gate, plus
   `X-Mpass-Edge-Secret: <ZAMMAD_EDGE_SECRET>`. Zammad trusts the identity headers only with its `MPASS_EDGE_SECRET`
   and drops them otherwise. The middleware opens a session for that user; Zammad answers with a `CSRF-TOKEN`
   header, the session cookie and the user's permissions. An unset, placeholder (`CHANGE_ME_*`), non-printable-ASCII
   or short (under 32 characters) secret is left out of the request, so a Zammad without the edge check keeps
   working. A `403 Authentication required` (or 401) on this request means Zammad dropped the headers: without a
   usable secret the error names the missing `ZAMMAD_EDGE_SECRET`, with one it says the secrets differ. Neither
   drops the cached token.
   The forwarded access token is the one FastMCP validated, and refreshed if it had expired, for the same request,
   so it is current whenever a mint or re-check runs.
2. Builds the ceiling: `{ticket.agent, ticket.customer, knowledge_base.reader, knowledge_base.editor}` intersected
   with the leaf permissions the role holds. `admin.*`, `report` and `user_preferences.*` never enter a token. A
   `narrow_ceiling(claims, ceiling)` hook can only remove permissions. An empty ceiling fails closed.
3. Sends `POST /api/v1/user_access_token` with that explicit list, `expires_at = today + 9 days` and the name
   `zammad-mcp (auto) <date>`. The session cookie is `Secure` and the internal URL is plain http, so it is copied
   by hand into a `Cookie` header together with `X-CSRF-Token`.
4. Deletes, best effort, this user's own expired `zammad-mcp*` tokens. A live token is never revoked, since another
   replica may be using it.
5. Always, even when an earlier step failed: `DELETE /api/v1/signout` with the same cookie. The middleware opened a
   persistent web session carrying the user's full role; signing out deletes that session row at once instead of
   leaving it for Zammad's four-week session reaper. It ends only this session, never the user's browser sessions.

Every bootstrap request sends the same `X-Browser-Fingerprint` and `User-Agent` as the steady-state client, so
Zammad records one device per user and sends at most one new-device email.

The identity is the id_token's `email` (lowercased), or `cognito:username` when there is no email. An unverified
platform user carries exactly `<cognito:username>@<DEFAULT_EMAIL_DOMAIN>` (mpass-auth-proxy's email overlay), and
Zammad's middleware turns a value without `@` into `<value>@DEFAULT_EMAIL_DOMAIN`. The server refuses both shapes
before sending anything to Zammad, because the first request of any kind would create that user, and tells the user
to verify their email in the portal first. It matches the launchpad verify-gate (ADR-0004): the domain alone is not
enough, since it can also be a real mail domain (`jane@askii.ai` is minted). Any other address in that domain is
accepted only from a token mpass-auth-proxy's email overlay stamped (`preferred_username == cognito:username`): the
overlay only emits the caller's own synthetic address or a launchpad-verified real one, so an unstamped token
carrying someone else's `<sid>@<domain>` is refused, as is an address there without a `cognito:username`. With
email capture off, mpass does not stamp tokens, so real addresses in `DEFAULT_EMAIL_DOMAIN` are refused too.

## Cache, lifetime and role changes

- The token is cached under `zammad-mcp:token:v1:<namespace>:<sha256(identity)>`, Fernet-encrypted with a key
  derived from `OIDC_CLIENT_SECRET` (or `MCP_JWT_SIGNING_KEY`). The namespace is a short hash of `OIDC_CLIENT_ID`
  and `ZAMMAD_INTERNAL_BASE_URL`, so two deployments sharing one Valkey database never read each other's tokens.
  The value holds the token, its name, permissions, tier, the ceiling fingerprint, `expires_at` and `checked_at`.
- Zammad stores a date-only `expires_at` as the start of that day in its `timezone_default` (00:00 UTC on a default
  install), so a token asked for `today + 9 days` lives about 8 days. The cache keeps it for 6 days and treats it as
  stale from one day before 00:00 UTC of the expiry date, which stays ahead of the real expiry in any time zone.
- Downgrades apply at once, because Zammad intersects the role and the token on every check.
- Upgrades are found by a re-check every 4 hours, and after a role-gated 403. The 403 only sets a "due" flag,
  behind a `SET NX EX` limiter (at most once per 5 minutes per identity), and never rewrites the cached token, so it
  cannot race a concurrent re-mint. The next re-check or mint clears the flag; no timestamps are compared, so
  replicas with skewed clocks agree. A changed ceiling mints a
  new token.
- A 401 (expired or revoked token) drops the cache entry, mints once and retries the request once.
- A denial while re-checking (corporate gate, customer token access withdrawn) drops the cache entry and fails the
  request. Token auth itself does not pass the corporate gate, so a user removed from the corporate ID keeps access
  until the next re-check, at most 4 hours.
- Any cache or mint error fails the request with an `Error: ...` message. Nothing falls back to another token. The
  one exception is an entry that no longer decrypts (a rotated secret): it is treated as absent and re-minted.
- Every decision writes one JSON line on the `zammad_mcp.audit` logger: `token.minted` (with the reason),
  `token.recheck_unchanged`, `token.recheck_requested`, `token.renew_reused`, `token.denied` (reason is the error
  class, `empty_ceiling`, `edge_secret_missing` or `edge_secret_rejected`) and `token.refused`.
  Each carries the identity hash and, where there is a token, its tier, sorted permissions and name. Never the token
  or the email.

## Tool visibility

`tools/list` is filtered per user by tier: agents see every tool, customers see the customer tools, and an account
whose ceiling holds no `ticket.*` permission (an Admin without the Agent role) sees only the tier-free tools. The
tier comes from the minted token and is memoised in process for 60 seconds per identity.

Unlike community mode, platform mode fails closed: if the identity is missing, the mint fails or anything raises,
the caller is treated as having no tier and only `get_me` stays visible, so calling it shows why. Zammad still
enforces every permission; the filter only keeps the model from offering tools that would fail.

A promoted user sees the new tools after the re-check and a reconnect of the MCP client.

## Customers

Stock Zammad does not let Customers create API tokens. An admin grants `user_preferences.access_token` to the
Customer role once (Admin, Roles, Customer, or `Role.find_by(name: 'Customer')&.permission_grant(...)`). Until
then Customers get "Customer token access is not enabled on this Zammad server".

## Storage

With `MCP_OAUTH_STORAGE_URL` set (`redis://`, `rediss://`, `valkey://` or `valkeys://`, query string kept), one
Valkey database holds:

| Keys | Content |
|---|---|
| FastMCP collections | OAuth state (clients, transactions, codes, upstream tokens, JTI mappings), Fernet-encrypted |
| `zammad-mcp:token:v1:<namespace>:*` | Minted tokens, Fernet-encrypted |
| `zammad-mcp:recheck-limit:v1:<namespace>:*` | 403 re-check limiter, 5-minute TTL |
| `zammad-mcp:recheck-due:v1:<namespace>:*` | 403 re-check flags, cleared by the next re-check or mint |
| `zammad-mcp:confirm:v1:*` | Two-step confirmations, Fernet-encrypted (they can hold a whole email) |
| `zammad-mcp:confirm-bytes:v1:<namespace>:*` | Confirmation sizes, expiries and running total, for the byte cap |

Confirmations in Valkey share a 128 MiB cap (plaintext bytes; Fernet adds about a third in Valkey memory), with the
last 8 MiB kept for small records, like the in-process store. A full store refuses the next large record with a
clear message. Each store and take is one Lua script, so the cap holds across replicas without retries. The per-user limits (20
waiting actions and a quarter of the store each) are counted in each process, and records are bound to the identity
hash, never the email. Without `MCP_OAUTH_STORAGE_URL` everything lives in process: it is lost on restart and not shared
between replicas.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `COGNITO_USER_POOL_ID` | required, or `OIDC_ISSUER_URL` | Turns platform mode on |
| `COGNITO_AWS_REGION` | required with `COGNITO_USER_POOL_ID` | Cognito region |
| `OIDC_ISSUER_URL` | | FOSS-891: an https OIDC issuer (Moneta's central sign-in broker) **instead of** a Cognito pool; also turns platform mode on. Discovery and JWKS come from the issuer; upstream access tokens need `aud == OIDC_CLIENT_ID` and `token_use == access`. The server is a public PKCE client of it: `OIDC_CLIENT_SECRET` is refused and `MCP_JWT_SIGNING_KEY` is required |
| `OIDC_CLIENT_ID` | required | Cognito app client id |
| `OIDC_CLIENT_SECRET` | | Cognito app client secret (confidential client); also the encryption key material |
| `MCP_JWT_SIGNING_KEY` | | Signing key for public (PKCE) clients; needed when there is no client secret |
| `MCP_BASE_URL` | required | Public URL of this server, e.g. `https://support-mcp.example.com` |
| `ZAMMAD_INTERNAL_BASE_URL` | required | Zammad on the internal network, e.g. `http://zammad-nginx:8080`; every Zammad call goes here |
| `DEFAULT_EMAIL_DOMAIN` | required, or `ZAMMAD_REAL_EMAILS_ONLY=true` | Synthetic domain of unverified users (a bare domain: no `@`, scheme or trailing dot); `<cognito:username>@` it is refused |
| `ZAMMAD_REAL_EMAILS_ONLY` | `false` | FOSS-891: `true` where the SSO has no synthetic domain (Moneta customer clusters): only an identity with a real address passes, and a bare `cognito:username` is refused. Refused beside `DEFAULT_EMAIL_DOMAIN` |
| `ZAMMAD_PUBLIC_URL` | `ZAMMAD_URL` | Base URL for the `url` links in results |
| `MCP_OAUTH_STORAGE_URL` | unset | Valkey URL for OAuth state, the token cache and confirmations |
| `MCP_ALLOWED_CLIENT_REDIRECT_URIS` | required | Comma-separated redirect URI patterns (fnmatch) for dynamic client registration, e.g. `https://claude.ai/api/mcp/auth_callback,http://localhost:*/*`. An empty value refuses to start |
| `MCP_ALLOW_ANY_REDIRECT_URI` | `false` | `true` (with no allow-list) accepts any redirect URI, with a startup warning |
| `COGNITO_UPSTREAM_AUTH_URL` | discovered | Send users to an auth proxy's `/authorize` instead of Cognito's hosted UI |
| `COGNITO_UPSTREAM_TOKEN_URL` | discovered | Exchange codes through an auth proxy's `/token` |
| `MCP_OIDC_SCOPES` | `openid` | Upstream scopes, space- or comma-separated |
| `MCP_ACCESS_TOKEN_TTL_SECONDS` | `86400` | Lifetime of the token FastMCP issues to the MCP client (the upstream token refreshes hourly underneath) |
| `MCP_ALLOWED_ORIGINS` | `*` | CORS origins |
| `MCP_LOG_LEVEL` | `INFO` | Log level; logs are JSON lines on stderr and audit lines are always kept. FastMCP's operation logger stays at INFO or above even at `DEBUG`, and a call that fails validation logs its error types and locations, so tool arguments stay out of the logs |
| `MCP_ENV` | | `production` adds a note to the warning when storage is in process |
| `ZAMMAD_SSO_EMAIL_HEADER` | `X-Auth-Request-Email` | Identity header the SSO middleware trusts, for other deployments |
| `ZAMMAD_SSO_ACCESS_TOKEN_HEADER` | `X-Auth-Request-Access-Token` | Access-token header for a corporate-ID gate |
| `ZAMMAD_EDGE_SECRET` | unset | Zammad's `MPASS_EDGE_SECRET` (printable ASCII, at least 32 characters), sent as `X-Mpass-Edge-Secret` on the bootstrap `GET` only. Unset or unusable logs an ERROR at startup and the header is left out: a Zammad that checks it refuses every mint, while cached tokens keep working until their next re-check |
| `ZAMMAD_HTTP_API_KEY_ROUTE` | `false` | `true` mounts `/http/api-key/mcp` for personal tokens, which bypasses the SSO proxy and the corporate-ID gate; logs a WARNING at startup |

The refresh lifetime falls back to 30 days, since Cognito sends no `refresh_expires_in`. The community settings
(`ZAMMAD_ENABLE_*`, `ZAMMAD_READ_ONLY`, timeouts, `MCP_HTTP_PORT`) apply as usual. `ZAMMAD_HTTP_TOKEN` and
`ZAMMAD_HTTP_SHARED_TOKEN_ROUTE` are refused in platform mode.

## Security notes

- The steady-state client sends only `Authorization: Token token=...`, never a cookie and never an
  `X-Auth-Request-*` or `X-Mpass-Edge-Secret` header (a hard guard in the client). The identity headers and the
  edge secret appear only on the bootstrap `GET`.
- Rollout: set `ZAMMAD_EDGE_SECRET` here to the same value as Zammad's `MPASS_EDGE_SECRET`, and deploy this server,
  before deploying the Zammad that checks it. This server works against a Zammad with or without the check.
- Zammad ignores `X-Auth-Request-Email` unless the request carries its `MPASS_EDGE_SECRET`, so a container on the
  internal network cannot sign in as anyone without that secret. Treat `ZAMMAD_EDGE_SECRET` like a password: it lets
  this server open a session for any user.
- Logs never contain tokens, cookies, CSRF tokens, the edge secret or bodies; cache keys are hashes of the identity.
- `/http/api-key/mcp` is not served unless `ZAMMAD_HTTP_API_KEY_ROUTE=true`; see
  [the personal-token route](#the-personal-token-route-is-off-by-default).
