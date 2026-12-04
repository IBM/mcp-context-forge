# OAuth 2.0 Integration Design for ContextForge

**Version**: 1.2
**Status**: Design + implementation notes
**Date**: February 2026
**Related**: [OAuth 2.0 Authorization Code Flow UI Implementation Design](./oauth-authorization-code-ui-design.md)

## Executive Summary

This document describes the design for the Admin UI initiated OAuth 2.0 Authorization Code flow for MCP gateways and how the backend stores and uses user-delegated tokens.

!!! note "Scope of This Document"
    This document covers **gateway OAuth token delegation** - how ContextForge obtains and uses OAuth tokens to authenticate with upstream MCP servers on behalf of users.

    For information about **user authentication to ContextForge** (SSO, JWT tokens, RBAC), see:

    - [RBAC Configuration](../manage/rbac.md) - Token scoping, permissions, and access control
    - [Multi-Tenancy Architecture](./multitenancy.md) - User authentication flows and team management
    - [RFC 9728 Compliance](./rfc9728-compliance.md) - OAuth Protected Resource Metadata for MCP client discovery

## Current Implementation Snapshot

### Implemented Capabilities

- Admin UI exposes OAuth configuration fields for gateways and an "Authorize" action.
- Authorization Code flow uses PKCE (S256) and an HMAC-signed state value with a 300-second TTL.
- OAuth state is stored in Redis when configured, in the database when configured, and in memory otherwise.
- Tokens are stored per gateway and app user (email) in the database, encrypted with a dedicated encryption secret.
- Refresh tokens are used when access tokens are near expiry; invalid refresh tokens are cleared.
- Dynamic Client Registration (DCR) auto-registration can run during authorization when an issuer is set but a client ID is missing.

### Known Gaps and Constraints

- Some UI options (like storing tokens and auto-refresh toggles) are not yet persisted or enforced by the backend.
- PKCE method is currently fixed to S256.
- No admin UI exists to list or revoke stored OAuth tokens per user.
- Token cleanup is currently a helper method only; there is no automated scheduler invoking it.

## Architecture Overview

The system involves interactions between the Admin UI, the Backend services (OAuth Router, OAuth Manager, Token Storage Service), a State Store (Redis/Database/Memory), the Database, and External entities (User Browser, OAuth Provider).

The "Authorize" action in the UI redirects the user through the gateway's authorization endpoint. The OAuth Manager handles the PKCE generation and state management.

## Data Model

### Gateway OAuth Configuration

Stored as JSON within the gateway record and assembled from Admin UI fields or API payloads. It includes:

- **Grant Type**: Authorization code, client credentials, or password.
- **Issuer**: OAuth Authorization Server issuer URL (required for DCR).
- **Endpoints**: Authorization URL and Token URL.
- **Redirect URI**: Must match the OAuth client registration.
- **Client Credentials**: Client ID and encrypted Client Secret.
- **User Credentials**: Username and password (for password grant only).
- **Token Endpoint Auth**: `token_endpoint_auth_method` (`client_secret_basic`, `client_secret_post`, `none`, or `private_key_jwt`), optional inline `private_key` PEM plus `token_endpoint_auth_signing_alg` and `private_key_jwt_kid` for private-key JWT authentication (RFC 7523). Default: client credentials posted in the request body.
- **Scopes**: Array of requested scopes.
- **Resource**: Optional resource parameter; derived from the gateway URL if omitted.

### Private-Key JWT Client Authentication (RFC 7523)

Gateways may authenticate to the token endpoint with a signed JWT instead of a shared client secret, as defined in [RFC 7523](https://datatracker.ietf.org/doc/html/rfc7523). This is the standard confidential-client method for providers such as Microsoft Entra ID and Keycloak that issue JWKS to verify client assertions.

Configured on the `oauth_config` object:

| Key | Required | Meaning |
|-----|----------|---------|
| `token_endpoint_auth_method` | no | `client_secret_basic`, `client_secret_post`, `none`, or `private_key_jwt`. Default: `client_secret_post` (client id and secret in the body). |
| `private_key` | private_key_jwt only | Inline private key PEM used to sign the assertion. Rejected at validation when missing. |
| `token_endpoint_auth_signing_alg` | no | JWS signing algorithm: `RS256`, `RS384`, `RS512`, `ES256`, `ES384`, `ES512`, or `PS256`. Default: `RS256`. |
| `private_key_jwt_kid` | no | Key ID to emit as the JWT header `kid`, for provider JWKS matching. Omitted unless non-empty. |

At token time the gateway builds a client assertion JWT with claims `iss`, `sub`, `aud` (the configured `token_url`), `iat`/`exp` (validity window capped at 300 seconds), and a random `jti`, then sends it with `client_assertion_type` set to `urn:ietf:params:oauth:client-assertion-type:jwt-bearer`. Signing runs without blocking the event loop.

Fail-closed behavior: an unsupported `token_endpoint_auth_method`, an algorithm outside the allowlist, or a missing `private_key` for `private_key_jwt` raises `OAuthError` before any token request is sent. An unknown method and `private_key_jwt` never fall back to another auth method; `client_secret_basic` with a missing secret falls back to POST-body mode for public PKCE clients.

### OAuth Tokens

One token record is stored per gateway and app user (email). It contains:

- **Identifiers**: Gateway ID and App User Email (unique pair), plus the User ID from the OAuth provider.
- **Tokens**: Encrypted Access Token and Refresh Token.
- **Metadata**: Token type, expiration time, granted scopes, and creation/update timestamps.

### OAuth States

Used for state storage when a database backend is configured. It tracks:

- **Identifiers**: Gateway ID and State (unique pair).
- **PKCE**: Code verifier.
- **Lifecycle**: Expiration time, used status, and creation timestamp. TTL is enforced in logic (300 seconds).

### Registered OAuth Clients

Stored when Dynamic Client Registration succeeds. It includes:

- **Configuration**: Issuer, Client ID, encrypted Client Secret.
- **Metadata**: Redirect URIs, Grant Types, Response Types, Scopes, Token Endpoint Auth Method, and Registration Client URI.
- **Lifecycle**: Creation time, expiration time, and active status.

## UI and Flow

### Admin UI Touchpoints

The gateway configuration form maps user inputs to the OAuth configuration structure. The gateway list provides an **Authorize** button for OAuth gateways, which initiates the flow.

### Authorization Code Flow

1.  **Configuration**: Admin configures gateway OAuth settings via the UI, which are saved to the database.
2.  **Initiation**: Admin clicks "Authorize". The UI requests authorization from the gateway.
3.  **Setup**: The Gateway initiates the auth code flow via the OAuth Manager, storing state and PKCE verifier in the State Store.
4.  **Redirection**: The Gateway redirects the Admin to the OAuth Provider.
5.  **Consent**: Admin logs in and grants consent at the Provider.
6.  **Callback**: Provider redirects back to the Gateway with a code and state.
7.  **Exchange**: Gateway validates state via OAuth Manager and exchanges the code for tokens.
8.  **Storage**: OAuth Manager stores access and refresh tokens via Token Store into the Database.
9.  **Completion**: Gateway shows a success page to the Admin.

### Audience handling and RFC 8707

The gateway implements [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) (Resource Indicators for OAuth 2.0) to ensure that access tokens are correctly scoped for the target MCP server.

#### The `resource` parameter

RFC 8707 introduces the `resource` parameter, which allows the client to specify the target resource (the MCP server) during the authorization request. This ensures the Identity Provider (IdP) mints a token with the correct `aud` (audience) claim.

#### Non-compliant IdPs

Some IdPs (ServiceNow, Authentik, Salesforce, Azure AD in multi-tenant configurations) do not strictly honor RFC 8707. They may map the requested `resource` to a different `aud` claim (typically the `client_id` or another abstract identifier). RFC 8707 §2 explicitly permits this mapping.

#### Three-stage audience handling (per-user)

The gateway resolves the expected audience via a three-level precedence, with per-user isolation on stage 2 to prevent cross-tenant DoS and RBAC bypass:

1.  **Explicit admin configuration** — the admin sets `oauth_config.resource` explicitly via the Admin UI or API. Authoritative and blocking. Global to the gateway.
2.  **Per-user auto-learning** — on each user's OAuth callback, the gateway decodes the access token's `aud` and `iss` claims (best-effort, unverified) and persists them on **the user's own `OAuthToken` row** (columns `learned_aud`, `learned_iss`). Subsequent validation for THAT USER checks their token against their own learned value. Authoritative and blocking for that user only. Not shared across users.
3.  **Auto-derived origin fallback** — if no resource is configured *and* no learned value exists for this user (e.g. first authentication), the gateway derives the origin (`scheme://netloc`, not the full path) from the gateway's URL. Real-world providers (Salesforce, Azure AD, Okta) typically issue origin-level audiences.

#### Why per-user (and not per-gateway)?

The earlier design persisted learned audience on shared `gateway.oauth_config.resource`, which created two problems:

-   **Cross-tenant DoS**: a single gateway serving multiple IdP tenants (each returning different `aud` values) would have its `resource` pinned by whichever user authenticated first; other tenants' tokens then failed validation until an admin manually cleared the field.
-   **RBAC bypass**: the OAuth callback path only enforces gateway *access* (visibility/team membership), not `gateways.update`. Allowing every authenticated callback to mutate shared config let users without the update permission alter global state on behalf of all users.

Per-user storage eliminates both: each user's callback only writes to their own row (permission-scoped by construction), and each user's validation only reads their own learned value (no cross-tenant interference).

#### Authoritative vs. advisory validation

The gateway performs local validation of the token's audience before forwarding it to the upstream MCP server:

-   **Authoritative (blocking)** — mismatch raises `GatewayConnectionError` and the token is not forwarded. This is the case when either (a) `oauth_config.resource` is admin-configured, or (b) the user has a `learned_aud` from a prior successful callback.
-   **Advisory (non-blocking, default)** — mismatch is logged as a warning and the token is still forwarded so the upstream MCP server can act as the authority. Only applies when the user has neither of the above and the validator falls back to the gateway URL origin. Set `OAUTH_REQUIRE_CONFIGURED_RESOURCE=true` to make this case authoritative too.

#### Implementation references

-   Origin extraction (outbound `resource` parameter fallback): `_derive_resource_origin` in `mcpgateway/routers/oauth_router.py`.
-   Single-decode claim extraction (aud + iss): `_extract_aud_and_iss` in `mcpgateway/services/oauth_manager.py`.
-   Per-user learned-audience storage: `OAuthToken.learned_aud` / `learned_iss` in `mcpgateway/db.py`; write via `TokenStorageService.store_tokens` (called from `OAuthManager.complete_authorization_code_flow`); read via `TokenStorageService.get_user_learned_audience`.
-   Precedence + advisory / authoritative split: `_validate_audience` in `mcpgateway/services/token_validation_service.py`.
-   Trust model for the unverified JWT decode used at learning time: `_decode_token_claims_unverified` in `mcpgateway/services/oauth_manager.py`.
-   Team membership check for `_enforce_gateway_access`: `TeamManagementService.get_user_role_in_team()` in `mcpgateway/services/team_management_service.py` — uses `auth_cache.get_user_role` with DB fallback, avoiding the detached-object problem of `EmailAuthService.get_user_by_email()`.

!!! warning "Security: unverified JWT decode trust boundary"
    Audience extraction during auto-learning uses `_decode_token_claims_unverified`, which decodes the JWT **without cryptographic verification**. The extracted audience is used only for routing and learning — it is **not a security gate**. The immediate trust boundary is the TLS connection to the admin-configured token endpoint in response to a callback the gateway itself initiated. Authorization-relevant validation remains the upstream MCP server's responsibility (or, when configured, the gateway's own authoritative audience check).

### Tool Invocation using Stored Tokens

1.  **Invocation**: A Client (authenticated user) invokes a tool on the Gateway.
2.  **Retrieval**: Gateway requests a token from the Token Store for the gateway and user.
3.  **Validation**: Token Store checks expiration.
    *   **Valid**: Decrypted access token is returned.
    *   **Expired**: Token Store requests a refresh from the Provider. New tokens are stored and returned.
4.  **Execution**: Gateway forwards the tool request with the Bearer token to the MCP Server.
5.  **Response**: MCP Server responds, and the Gateway returns the result to the Client.

## Security and Operational Notes

-   **Encryption**: Tokens are encrypted at rest using a configured encryption secret.
-   **State Security**: State is an opaque random token (`secrets.token_urlsafe`), stored server-side with associated metadata, single-use, and has a short expiration (300 seconds).
-   **Scoping**: Tokens are scoped per gateway and app user (email) to prevent cross-user reuse.
-   **Resource Indicator**: The gateway derives a resource value from the gateway URL if not explicitly configured.
-   **Transport**: HTTPS is recommended in production.

## Token Exchange (RFC 8693 / On-Behalf-Of)

In addition to the Authorization Code, Client Credentials, and Password grants described above, a gateway's `oauth_config` can use `grant_type: "token-exchange"` to implement [RFC 8693 OAuth 2.0 Token Exchange](https://datatracker.ietf.org/doc/html/rfc8693) — also known as an On-Behalf-Of (OBO) flow.

### When to Use It

Use token exchange when a downstream MCP server needs to act **as the calling user**, not as a shared service identity. Unlike Client Credentials (which authenticates the gateway itself) or a stored per-user OAuth token (which requires the user to complete an interactive authorization flow against the upstream provider), token exchange lets the gateway present the user's **already-authenticated ContextForge identity** to an Authorization Server and receive back a token scoped for the downstream audience — without any extra user interaction.

Typical use case: the user authenticates to ContextForge once (JWT/SSO), and every downstream MCP server they reach through federated tools receives a token that identifies *them*, enabling per-user authorization and audit trails at the upstream service.

### Configuration Keys

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `grant_type` | yes | — | Must be `"token-exchange"` to enable this flow. |
| `token_url` | yes | — | The Authorization Server's token endpoint. Validated at config time (SSRF guard — see below). |
| `target_audience` | yes | — | The `audience` parameter sent to the AS, identifying the downstream resource the exchanged token is for. |
| `subject_token_source` | no | `inbound_user_jwt` | Where the `subject_token` for the exchange comes from. See below. |
| `subject_token_type` | no | `urn:ietf:params:oauth:token-type:jwt` | The `subject_token_type` parameter sent to the AS, describing the type of `subject_token` (RFC 8693 §3). |
| `requested_token_type` | no | `urn:ietf:params:oauth:token-type:access_token` | The `requested_token_type` parameter sent to the AS. |
| `client_id` / `client_secret` | yes | — | Client credentials used to authenticate the exchange request itself. `client_secret` is stored encrypted. |
| `scopes` | no | — | Optional scopes requested for the exchanged token. |
| `discovery` | no | — | Optional discovery credential for catalog discovery and health checks. See [Tool discovery for token-exchange gateways](#tool-discovery-for-token-exchange-gateways). |
| `actor_token_source` | no | `none` | `none`, `client_credentials`, or `client_assertion`. Any value other than `none` turns on RFC 8693 delegation. See [Delegation (actor token)](#delegation-actor-token). |
| `actor_token_type` | no | by source | The `actor_token_type` sent to the AS. Defaults to `urn:ietf:params:oauth:token-type:access_token` for `client_credentials` and `urn:ietf:params:oauth:token-type:jwt` for `client_assertion`. |
| `actor` | no | — | Optional actor client for a `client_credentials` actor token: `client_id` (required in the object), `client_secret`, `token_url`, and `token_endpoint_auth_method`. Each present key overrides the parent value for the actor token request only. Accepted only with `actor_token_source` `client_credentials`. See [Actor client override](#actor-client-override). |

### Subject Token Sources

- **`inbound_user_jwt`** (default): The ContextForge JWT presented by the calling user on the current request is used as the `subject_token` in the exchange. This requires the inbound request to carry a verifiable JWT (not an opaque API key).
- **`user_oauth_token`**: The user's previously stored per-gateway OAuth access token (obtained via the Authorization Code flow described above) is used as the `subject_token` instead. This is supported on the tool-invocation path; gateway connection/health-check paths fail closed for `token-exchange` because they have no per-request user context.

### Microsoft Entra On-Behalf-Of profile

Microsoft Entra ID does not implement RFC 8693. Its equivalent is the [On-Behalf-Of flow](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-on-behalf-of-flow), which uses the RFC 7523 `jwt-bearer` grant. Set `token_exchange_profile: "entra_obo"` on a `token-exchange` gateway to use it. Without the key, the gateway uses RFC 8693.

Use this profile when a virtual server authenticates users with Entra ID and the upstream MCP server is an Entra-protected API. The gateway exchanges the user's inbound Entra access token for a token with the upstream audience and the same user identity.

For each exchange, the gateway sends this form to `token_url`:

| Field | Value |
|-------|-------|
| `grant_type` | `urn:ietf:params:oauth:grant-type:jwt-bearer` | <!-- pragma: allowlist secret -->
| `assertion` | The user's inbound Entra access token |
| `requested_token_use` | `on_behalf_of` |
| `scope` | The configured `scopes`, joined by spaces |
| Client authentication | `client_id` with `client_secret` (`client_secret_post` or `client_secret_basic`), or a signed `client_assertion` (`private_key_jwt`) |

The gateway never sends `subject_token`, `subject_token_type`, `requested_token_type`, `audience`, or `actor_token` to Entra.

```json
{
  "grant_type": "token-exchange",
  "token_exchange_profile": "entra_obo",
  "token_url": "https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token",
  "client_id": "<gateway-app-client-id>",
  "scopes": ["api://<upstream-app>/<scope>"]
}
```

| Key | Required | Description |
|-----|----------|-------------|
| `token_url` | yes | The tenant's v2.0 token endpoint. The gateway derives the trusted token issuer from it. |
| `client_id` | yes | The gateway app registration. |
| `client_secret` or `private_key_jwt` keys | yes | The gateway app credential. `token_endpoint_auth_method: "none"` is rejected. |
| `scopes` | yes | The upstream API scopes. The gateway app needs delegated permission for them, with admin consent. |
| `subject_token_audience` | no | Extra accepted `aud` values for the inbound token (string or list). The gateway always accepts the `client_id` and `api://<client_id>`. |

The profile rejects `target_audience`, `audience`, `subject_token_type`, `requested_token_type`, `actor_token_source`, `actor_token_type`, and `actor`. The `discovery` credential stays available for catalog discovery and health checks.

#### Fail-closed rules

- Before the gateway sends the assertion, it verifies that the inbound token `iss` matches the issuer of `token_url` and that `aud` names the gateway app. The public cloud also accepts the `https://sts.windows.net/<tenant>/` v1 issuer.
- A ContextForge-issued JWT, an Admin UI cookie, an API token, and an opaque bearer fail with `Entra OBO requires an Entra-issued user token`. The gateway sends no request to Entra. `OAuthManager.entra_obo_exchange()` repeats the check as the last defense.
- The gateway reads the subject only from the `Authorization: Bearer` header. It does not read the `jwt_token` cookie.
- An Entra `invalid_grant` response with `AADSTS65001` returns a fixed message that tells the administrator to grant consent for the upstream scope. Provider error text never reaches the caller. The assertion and the OBO token never appear in logs. The security log entry carries a `failure_code` and the `correlation_id`.
- The `assertion` field is redacted in all logs.

#### Caching

The exchanged token uses the same `token_exchange_cache` as RFC 8693. The cache key holds the gateway, the user, the space-joined scopes, and a hash of the subject token. A second call from the same user and inbound token makes no request to Entra. A `401` from the upstream evicts the entry, and the next call performs a new exchange.

### Tool discovery for token-exchange gateways

A token-exchange gateway needs a credential to run `initialize`, `tools/list`,
`resources/list`, and `prompts/list` upstream. Registration, update,
reactivation, health checks, and scheduled auto-refresh run without an end
user, so they have no subject token for an exchange. The optional `discovery`
object supplies a service credential for these paths.

#### With a discovery credential

```json
{
  "grant_type": "token-exchange",
  "token_url": "https://as.example.com/oauth2/token",
  "client_id": "contextforge",
  "client_secret": "...",
  "target_audience": "https://mcp.example.com",
  "discovery": {
    "grant_type": "client_credentials",
    "scopes": ["mcp.discover"]
  }
}
```

`discovery.grant_type` accepts `client_credentials` only. The optional keys
`token_url`, `client_id`, `client_secret`, `token_endpoint_auth_method`, and
`scopes` override the parent values. Each unset key inherits from the parent
`oauth_config`, and `private_key_jwt` settings are always inherited.
`discovery.token_url` passes the same SSRF validation as the parent
`token_url`. `discovery.client_secret` is encrypted at rest and masked in every
read response. Only a platform admin can add, change, or remove `discovery`.

With a discovery credential, ContextForge requests a client-credentials token
and uses it for:

- registration (`POST /gateways`), which then saves the discovered tools;
- update re-initialization and reactivation, which reconcile the catalog against the upstream lists;
- health checks, which probe the gateway and run scheduled auto-refresh;
- `POST /gateways/{gateway_id}/tools/refresh` and the Admin UI `🔧 Fetch Tools`
  button, which no longer exchange the caller's JWT.

A failed discovery token request fails registration with a connection error,
leaves the catalog unchanged on update, and marks the gateway unhealthy on a
health check.

#### Without a discovery credential

Registration skips the discovery probe and saves the gateway with an empty
tool list. Health checks skip the gateway and do not mark it unhealthy.
Updates and reactivation keep the existing tools, resources, and prompts
instead of pruning the catalog against the empty result. Two authenticated
triggers populate the catalog:

- **`POST /gateways/{gateway_id}/tools/refresh`** — the manual-refresh API.
  The caller's own inbound ContextForge JWT is used as the RFC 8693
  `subject_token` for a single discovery-time exchange; the exchanged token
  (never the raw JWT) authenticates the MCP connection.
- **`POST /oauth/fetch-tools/{gateway_id}`** — the Admin UI `🔧 Fetch Tools`
  button. It delegates to the same manual-refresh pipeline.

The subject token is resolved from the `Authorization: Bearer` header if one
is present; the HttpOnly `jwt_token` session cookie is only consulted when no
bearer credential was presented at all (Admin UI sessions cannot attach a
bearer header). A bearer credential that isn't a structurally valid JWT never
falls back to the cookie — that cookie could belong to a different principal
than the one the bearer already authenticated the request as, so the request
fails closed instead of silently swapping identities. Both routes are
CSRF-protected for cookie-credentialed callers, and both fail closed: a caller
without a structurally valid JWT gets an error — the raw credential is never
forwarded upstream.

`🔧 Fetch Tools` sends the `jwt_token` session cookie as the subject token.
That cookie always holds a ContextForge-issued JWT, also after an SSO login.
Without a discovery credential, the button therefore works only when the
Authorization Server at `token_url` trusts the ContextForge JWT issuer. An
external Authorization Server that trusts only its own tokens (for example IBM
Security Verify) rejects the exchange. Configure a discovery credential, or
call `POST /gateways/{gateway_id}/tools/refresh` with a bearer token that the
Authorization Server accepts.

There is no `🔐 Authorize` step for token-exchange gateways — no user
consent flow exists, and the Admin UI hides that action for them.

#### Invocation isolation

The discovery token authorizes only `initialize`, the list methods, and health
probes. Tool calls and resource reads always use a token exchanged from the
calling user's subject token. A request without a usable user JWT is rejected,
and ContextForge never falls back to the discovery token. The invocation
services (`ToolService`, `ResourceService`, `PromptService`) have no reference
to the discovery credential.

!!! note "Limitation: prompt gets"
    `prompts/get` for a gateway-backed prompt does not perform the per-user
    exchange. `PromptService._fetch_gateway_prompt_result()` builds its headers
    with `build_gateway_auth_headers()`, which handles only the gateway's static
    `bearer` and `basic` credentials. For a token-exchange gateway, the request
    reaches the upstream without an exchanged user token and without the
    discovery token.

The catalog lists every tool the discovery identity can see, which can include
tools that a given user cannot call. Visibility in ContextForge stays governed
by the gateway's team and visibility settings. The upstream server enforces
per-user authorization when the call arrives with the user's exchanged token.

#### Caching

Discovery tokens are cached per gateway in a store separate from the per-user
exchanged-token cache, so a lookup in one store never returns a token from the
other. The cache key includes a fingerprint of the effective discovery config,
including the stored ciphertext of the secret. A config change on any worker
therefore misses the old entry. Updating the gateway's `oauth_config` or
deleting the gateway also discards the cached entries. A cached token is served
until shortly before its `expires_in`, so health checks send at most one token
request per token lifetime per worker. Registration does not cache, because the
gateway row does not exist yet.

#### Audit

Every token request emits the structured `token-exchange` audit event with a
`correlation_id`. The `purpose` field tells the two kinds apart:

| `purpose` | Emitted for | `user_email` |
|-----------|-------------|--------------|
| `invocation` | A per-user exchange on a tool call, resource read, or manual refresh without a discovery credential | The calling user |
| `discovery` | A discovery credential token request | `null` |

A cache hit emits no event. No event contains an access token or a client
secret.

The `mode` field records the exchange semantics: `impersonation` for a gateway
without delegation, and `delegation` when `actor_token_source` is
`client_credentials` or `client_assertion`. Use it to confirm which exchanges
carried an actor token, or to find delegation failures. No event contains a
subject token, actor token, or exchanged token.

### Delegation (actor token)

By default, a token-exchange gateway requests an **impersonation** token: the
exchange request carries only `subject_token`, and the issued token identifies
the user alone. Set `actor_token_source` to request a **delegation** token
instead (RFC 8693 §1.1). Each exchange request then also carries
`actor_token` and `actor_token_type`. The actor token names ContextForge's own
OAuth client as the acting party. An Authorization Server that supports
delegation records it in the issued token's `act` claim (RFC 8693 §4.1), so the
upstream MCP server can verify that ContextForge acted for the user.

```json
{
  "grant_type": "token-exchange",
  "token_url": "https://as.example.com/oauth2/token",
  "client_id": "contextforge",
  "client_secret": "...",
  "target_audience": "https://mcp.example.com",
  "actor_token_source": "client_credentials"
}
```

| `actor_token_source` | Actor token | Default `actor_token_type` | Caching |
|----------------------|-------------|----------------------------|---------|
| `none` (default) | None. The request matches earlier releases byte for byte. | — | — |
| `client_credentials` | An access token from a `client_credentials` grant, made with the gateway's own `token_url`, `client_id`, and client authentication. No scopes are requested. | `urn:ietf:params:oauth:token-type:access_token` | Per gateway, for the token lifetime, in the service-token cache (`purpose="actor"`). One request serves every user. |
| `client_assertion` | An RFC 7523 JWT signed with the gateway's `private_key`, with `iss` and `sub` equal to `client_id` and `aud` equal to `token_url`. | `urn:ietf:params:oauth:token-type:jwt` | Never cached. Each exchange signs a new JWT with a new `jti`, because an AS can reject a replayed `jti`. |

`client_assertion` requires a usable `private_key` in the submitted or stored
config, validated with the same rules as `private_key_jwt`. Only a platform
admin can set, change, or remove the delegation keys, and both keys are
rejected on any grant other than `token-exchange`.

#### Sequence

1. A user calls a tool, reads a resource, or runs a manual refresh with their JWT.
2. On a tool call or manual refresh, ContextForge looks up the per-user exchanged-token cache. A hit skips the remaining steps. Resource reads have no exchanged-token cache and always continue to step 3.
3. ContextForge gets the actor token: from the service-token cache or a new `client_credentials` request, or by signing a new assertion.
4. ContextForge sends one exchange request with `subject_token` (the user's JWT), `actor_token`, and `actor_token_type`.
5. The AS returns a token with an `act` claim. On a tool call or manual refresh, ContextForge caches it per user. ContextForge forwards only that token upstream.

The tool-call, resource-read, and manual-refresh paths all resolve the actor
token through `resolve_actor_token()` in
`mcpgateway/services/token_exchange_actor.py`. ContextForge does not parse or
validate the returned `act` claim.

#### Fail-closed behavior

Delegation never falls back to impersonation:

- If the actor token request or signing fails, ContextForge sends no exchange request, and the tool call, resource read, or manual refresh fails.
- On tool calls and manual refresh, the per-user negative cache records the failure, so a retry inside the cooldown sends no request to the AS.
- Resource reads have no negative cache. Each read resolves the actor token and attempts the exchange again.
- `OAuthManager.token_exchange()` refuses a delegation config that arrives without an actor token. A new call site that forgets the actor token therefore fails instead of impersonating.
- If the AS rejects an exchange that carried a cached `client_credentials` actor token, ContextForge discards the cached actor token on every path, including resource reads. The next exchange requests a new one; on tool calls and manual refresh, it waits until the cooldown ends.

#### Cache behavior on a mode change

The per-user exchanged-token cache key includes the exchange mode. A gateway
without delegation keeps the earlier key. A delegation gateway adds
`actor:<actor_token_source>` to the key. When an admin turns delegation on,
off, or changes the source, every worker misses the entries cached under the
earlier mode and runs a new exchange. No invalidation message is needed, and a
cached impersonation token is never served after delegation is turned on.

#### Secret handling

`actor_token` is in `OAuthManager._SENSITIVE_TOKEN_KEYS`, and actor token
values are redacted from every logged token request, response, and error. The
delegation keys themselves are not secrets and are shown unmasked in gateway
reads. Without an [`actor` override](#actor-client-override) they store no new
credential: the actor uses the gateway's existing `client_secret` or
`private_key`. `actor.client_secret` is encrypted and masked like `client_secret`.

#### Authorization server support

ContextForge cannot detect whether the AS honored `actor_token`. Check the
issued token for an `act` claim during setup.

| Authorization server | `actor_token` support | Notes |
|----------------------|-----------------------|-------|
| Keycloak 26.2 to 26.7 | No | Standard token exchange supports impersonation only. `tests/integration/test_oauth_token_exchange_keycloak.py` covers impersonation only. |
| Keycloak with the `token-exchange-delegation` preview feature | Partial | Disabled by default. Accepts only `actor_token_type` `urn:ietf:params:oauth:token-type:access_token`, so use `client_credentials`. Requires a `may_act` claim in the subject token that names the actor. ContextForge JWTs carry no `may_act` claim, so `inbound_user_jwt` subject tokens are rejected. |
| Other servers (Okta, Microsoft Entra ID, Auth0, Ping, and others) | Needs vendor verification | Confirm `actor_token` support, accepted `actor_token_type` values, and any `may_act` or client policy before you turn on delegation. |

If the AS rejects `actor_token`, every exchange for the gateway fails. Set
`actor_token_source` to `none` to restore impersonation at once.

#### Actor client override

Some authorization servers ignore the RFC 8693 `audience` parameter. They
issue the exchanged token to the client that authenticates the exchange, so its
`aud` is that client. On such a server, the gateway entry must authenticate as
the upstream MCP server's own client. Without an override, the actor token then
also comes from that client, and `act` never names ContextForge.

The optional `actor` object separates the two clients. The exchange request
still authenticates with the parent `client_id`. The `client_credentials`
actor token request authenticates with the `actor` values instead:

```json
{
  "grant_type": "token-exchange",
  "token_url": "https://tenant.verify.ibm.com/oauth2/token",
  "client_id": "<mcp1 client ID>",
  "client_secret": "...",
  "target_audience": "<mcp1 client ID>",
  "actor_token_source": "client_credentials",
  "actor": {
    "client_id": "<contextforge client ID>",
    "client_secret": "..."
  }
}
```

| `actor` key | Effect |
|-------------|--------|
| `client_id` | Required. The client that requests the actor token. |
| `client_secret` | Secret of the actor client. Encrypted at rest, masked on read. An update that submits the masked placeholder keeps the stored secret. |
| `token_url` | Token endpoint for the actor token request only. Passes the same SSRF validation as `token_url`. Defaults to the parent `token_url`. |
| `token_endpoint_auth_method` | Client authentication for the actor token request. Defaults to the parent method. A different method other than `private_key_jwt` drops the parent's signing key from the actor request. |

- The actor token request carries no `scope`, `subject_token`, or `audience` parameter.
- The actor token cache key includes the effective actor client. A change to `actor` never serves a token cached for the earlier actor client.
- `actor` with `actor_token_source` `none` or `client_assertion` is rejected, and every grant other than `token-exchange` rejects it.
- Only a platform admin can set, change, or remove `actor`.
- Without `actor`, the actor token comes from the parent client, as before.

Use one gateway entry per upstream MCP server. Each entry authenticates as
that server's client and names the same ContextForge client in `actor`:

| Gateway entry | `client_id` | `actor.client_id` | Exchanged token |
|---------------|-------------|-------------------|-----------------|
| mcp1 | mcp1 | contextforge | `aud=mcp1`, `act={client_id: contextforge}` |
| mcp2 | mcp2 | contextforge | `aud=mcp2`, `act={client_id: contextforge}` |

Each entry stores its own encrypted copy of the actor secret. To rotate the
ContextForge client secret, update `actor.client_secret` on every entry.

##### IBM Security Verify

IBM Security Verify (ISV) ignores `audience`. It sets `aud` to the
authenticating client plus that client's **Audiences** list. A manual test
against an ISV tenant gave these results:

| Question | Result |
|----------|--------|
| Does ISV honor `audience`? | No. `audience=mcp1`, an unlisted `audience`, and no `audience` return the same `aud`. |
| Does ISV accept an actor token from another client? | Yes. Authenticated as mcp1 with a contextforge actor token, the result is `aud=[mcp1]`, `act={client_id: contextforge}`. |
| Does ISV write `act` itself? | Yes. No custom `act` attribute rule is needed. |
| Does ISV nest `act` on a second hop? | Yes. Authenticated as api1 with an mcp1 actor token, the result is `act={client_id: mcp1, act: {client_id: contextforge}}`. |
| Does ISV reject an exchange with no actor token, or with the wrong actor? | Yes. `CSIAQ5242E` for a missing actor token, and `CSIAQ5201E` for an actor that `may_act` does not name. |

ISV checks the `may_act` claim of the subject token against the actor token.
`may_act` names the next actor. Configure it per client:

| Client | Token it issues | `may_act` |
|--------|-----------------|-----------|
| The user's client (for example Claude Code) | User token | `{"client_id":"<contextforge client ID>"}` |
| mcpN | Hop 1 token | `{"client_id":"<mcpN client ID>"}`, when mcpN exchanges again for its API |
| apiN | Hop 2 token | none |

Also configure these ISV settings:

- Keep the **Audiences** list empty on every MCP and API client. ISV adds each entry to every token the client issues, so an entry can make a hop 1 token valid at the API.
- Turn on **Require actor token** on each mcpN and apiN client.
- Let each mcpN client accept subject tokens issued by the user's client.

### `subject_token_type`

Per RFC 8693 §3, `subject_token_type` tells the Authorization Server how to interpret `subject_token`:

- `urn:ietf:params:oauth:token-type:jwt` (default): the `subject_token` is a generic JWT — ContextForge's own inbound JWT, not a token previously issued by this AS. This is correct for the default `subject_token_source: inbound_user_jwt`.
- `urn:ietf:params:oauth:token-type:access_token`: signals that the `subject_token` is an access token the AS itself previously issued and can recognize as one of its own. Set this only if the configured `subject_token_source` actually returns an AS-issued access token (e.g. `user_oauth_token` against the same AS).

Some Authorization Servers (e.g. Keycloak) enforce this distinction and reject the exchange if `subject_token_type` doesn't match the actual token shape.

### Response `token_type` Validation

RFC 8693 §2.2.1 requires the AS to return a `token_type` field. `OAuthManager.token_exchange()` validates this field (case-insensitively) and only accepts `Bearer` — if the AS returns anything else (e.g. `N_A` for a non-access-token `issued_token_type`), the exchange fails with an `OAuthError` rather than silently forwarding a token under the wrong scheme. If `token_type` is absent from the response, it defaults to `Bearer` for compatibility with ASes that omit this REQUIRED field.

### Security Boundary: The Inbound JWT Is Never Forwarded

!!! warning "The user's ContextForge JWT never reaches the upstream MCP server"
    With `subject_token_source: inbound_user_jwt`, the user's inbound ContextForge JWT is POSTed to `token_url` as the `subject_token`. Therefore `token_url` MUST be a trusted Identity Provider — it is validated at config time (SSRF guard), but operators must treat the ability to create or modify token-exchange gateways as a **privileged action**.

    Only the **exchanged token** returned by the Authorization Server is ever sent to the downstream MCP server as the `Bearer` credential. The gateway's own JWT is used solely as the subject of the exchange request to the trusted IdP and is discarded afterward.

### Caching

Exchanged tokens are cached (`TokenExchangeCache`, Redis-backed with an in-memory fallback) under an identity derived from the gateway, authenticated user, `target_audience`, and a SHA-256 digest of the exact subject JWT. The JWT itself is not part of the cache key. Repeated use of the same JWT can reuse its cached exchange; a different JWT receives a separate Authorization Server decision, even when it belongs to the same user. This binds cache entries to the credential that was exchanged.

- **TTL**: Taken from the Authorization Server's `expires_in` response field.
- **Single-flight**: Concurrent requests with the same cache identity share one in-flight exchange. Different subject JWTs use separate locks and exchanges.
- **Negative caching**: A failed exchange is cached briefly under the same credential-specific identity, so it does not affect another JWT for that user. Callers see a "token exchange unavailable" degraded-mode error until the cooldown expires.
- **401 invalidation**: For REST-integration tool calls, if the downstream server rejects the exchanged token with `401`, only the matching credential-specific entry is evicted and exactly **one** re-exchange is attempted before failing. (MCP-protocol tool calls over SSE/streamable HTTP do not expose a retryable HTTP status and are out of scope for this retry.)

The cache key format changed with this behavior. New workers do not read entries written with the previous key format. During a mixed-version rollout, old workers can continue using the previous cache identity, so deploy the update to every Python gateway worker and stop or drain old workers before considering the rollout complete. Old-format Redis entries expire through their existing TTLs; do not flush shared Redis data for this rollout. Rolling back to older code restores the previous cache behavior and allows it to read old-format entries.

Credential-specific entries can increase Authorization Server requests when a user's JWT changes and increase cache cardinality. The existing bounded-memory eviction and Redis TTLs continue to apply. Per-process single-flight remains local to each process; it does not provide distributed locking across workers.

### Shared-Issuer Trust Requirement

The Authorization Server at `token_url` must **trust the ContextForge JWT issuer** — i.e., it must be configured (directly, or via federated SSO) to accept ContextForge-issued JWTs as valid `subject_token` values for RFC 8693 exchange. Without this trust relationship, every exchange will fail with a 4xx from the AS. See [Identity Propagation](../manage/identity-propagation.md#migrating-oauth-gateways-to-token-exchange) for migration guidance and the shared-issuer setup.

### Example Configuration

The following `oauth_config` exchanges the caller's inbound ContextForge JWT (`inbound_user_jwt`, the default `subject_token_source`):

```json
{
  "name": "downstream-mcp",
  "url": "https://downstream.example.com/mcp",
  "auth_type": "oauth",
  "oauth_config": {
    "grant_type": "token-exchange",
    "token_url": "https://idp.example.com/realms/cf/protocol/openid-connect/token",
    "client_id": "contextforge",
    "client_secret": "<encrypted-at-rest>",
    "target_audience": "https://downstream.example.com",
    "subject_token_source": "inbound_user_jwt",
    "scopes": ["mcp.invoke"]
  }
}
```

`client_secret` is stored encrypted at rest (same mechanism as other gateway OAuth credentials). `target_audience` is required — gateway creation/update fails validation without it. If `subject_token_source` is omitted, it defaults to `inbound_user_jwt`.

### Troubleshooting

| Symptom (caller) | Likely cause | Where to look |
|---|---|---|
| "User authentication required…" | No inbound bearer, or an opaque (non-JWT) bearer was presented with `subject_token_source: inbound_user_jwt` | Confirm the request carried a verifiable JWT; check client auth configuration |
| "Token exchange failed… Contact your administrator." | The Authorization Server returned a 4xx/5xx for the exchange request | Server WARNING log (with stack trace) and audit entry with `error` status, searchable by `correlation_id` |
| "Token exchange unavailable…" | Negative cache is open after a recent failure (degraded mode) | Wait for the cooldown to expire; investigate the original failure that triggered the negative cache entry |
| `ValueError: target_audience is required` / `token_url` rejected at config time | Invalid or incomplete `oauth_config` for a `token-exchange` gateway | Review the gateway create/update response; check for an SSRF-validation WARNING in logs |
| `OAuthError: Unsupported token_type '...'` | The Authorization Server returned a `token_type` other than `Bearer` (e.g. `N_A`) for the exchanged token | Check `requested_token_type`/`subject_token_type` against what the AS expects; the exchanged token cannot be forwarded as a `Bearer` credential |

## Token Verification

### Gateway OAuth Tokens

OAuth tokens obtained through the Authorization Code flow are used to authenticate requests to upstream MCP servers. These tokens are:

1. **Stored encrypted**: Using `AUTH_ENCRYPTION_SECRET`
2. **Scoped per user**: Each user's token is stored separately per gateway
3. **Automatically refreshed**: When access tokens expire and refresh tokens are available
4. **Forwarded with pre-validation**: Before forwarding, the gateway validates the token's `aud`, `scope`/`scp`, and `iss` claims against `oauth_config` (see [Audience handling and RFC 8707](#audience-handling-and-rfc-8707) above). Authoritative mismatches block forwarding with `GatewayConnectionError`; advisory mismatches (auto-derived audience only) are logged and the token is still forwarded so the upstream MCP server remains the final authority.

### Relationship to Gateway Authentication

This OAuth flow is **separate** from user authentication to ContextForge itself:

| Aspect | Gateway OAuth (this doc) | User Auth to Gateway |
|--------|-------------------------|---------------------|
| Purpose | Authenticate to upstream MCP servers | Authenticate users to the gateway |
| Token storage | `oauth_tokens` table | JWT in client, session in browser |
| Verification | By upstream MCP server | By gateway (`verify_jwt_token_cached`) |
| Scope | Per gateway + user pair | Gateway-wide |

For user authentication details, see [RBAC Configuration](../manage/rbac.md).

## Inbound External-Token Validation (M2M API Auth)

The flows above describe ContextForge as an OAuth **client** delegating to upstream MCP servers. ContextForge can also act as a **resource server** for its own API/MCP endpoints, accepting access tokens minted by a trusted external SSO provider directly as `Bearer` credentials — see [SSO: Machine-to-machine API auth with external IdP tokens](../manage/sso.md#machine-to-machine-api-auth-with-external-idp-tokens) for operator-facing setup.

This path is gated by `SSO_API_TOKEN_AUTH_ENABLED` (global) and `SSOProvider.trusted_for_api_auth` + `SSOProvider.api_audience` (per provider), and is dispatched from `mcpgateway/utils/verify_credentials.py`:

1. **Issuer discrimination** (`_maybe_verify_external`): the inbound bearer token is unsigned-decoded to read its `iss` claim. If no enabled provider has `trusted_for_api_auth=True`, this path is skipped entirely and the token is evaluated only as an internal JWT. Otherwise `resolve_trusted_provider_by_issuer(iss, db)` looks up the matching `SSOProvider`.
2. **Token validation** (`verify_external_idp_token`): the token is fully verified against the matched provider's JWKS — signature, expiry, issuer, and `aud == provider.api_audience`. ID tokens are rejected; only access tokens are accepted.
3. **JIT provisioning** (`build_external_identity`): the validated token is used to provision/look up a local `EmailUser` via the same SSO service used for browser logins. `client_credentials` tokens with no `email` claim are detected (`_is_clientless_token`) and provisioned as synthetic service principals (`svc-<client_id>@<provider-id>.service.local`); both human and service principals receive teams via the provider's existing role/group → team mapping.
4. **Session-semantics payload**: the resulting identity is returned with `token_use="session"` and `source="external_idp"`. `is_admin` is read from the persisted local user record (`db_user.is_admin`), and `teams` are resolved via `resolve_session_teams()` — both DB-authoritative, never derived directly from the external token's claims. This identity then flows through the normal Layer 1 (token scoping) / Layer 2 (RBAC) pipeline exactly like any other session token.
5. **Caching**: successful resolutions are cached per-token (SHA-256 of the raw token) for `EXTERNAL_IDENTITY_CACHE_TTL` seconds (clamped to the token's `exp`), shared via Redis when `CACHE_TYPE=redis`, to avoid re-provisioning on every M2M call.

!!! note "Revocation and role-sync caveats"
    ContextForge cannot revoke an externally-issued token before its own expiry — only local user-deactivation/team-membership changes take effect immediately. If role-sync is enabled for the provider, teams/admin status are re-derived from token claims into the local DB on each provisioning pass. See the [SSO documentation](../manage/sso.md#machine-to-machine-api-auth-with-external-idp-tokens) for details.

## Future Enhancements

-   Wire UI toggles for token storage and auto-refresh to backend logic.
-   Make PKCE method configurable.
-   Add Admin UI for managing token status and revocation.
-   Implement scheduled cleanup of expired OAuth tokens.
