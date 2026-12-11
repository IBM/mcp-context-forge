# Product & API Terminology

The React admin UI uses product-facing terms: **MCP server**, **virtual server**, and
**A2A agent**. The API predates those terms and still uses its original vocabulary —
`gateway` and `server` — in routes, models, permission strings, and audit records.

[#6544](https://github.com/IBM/mcp-context-forge/issues/6544) tracks renaming the API to
match. Until that lands, the two vocabularies coexist, and some fields accept both names. This page is the map between them so you don't have to guess whether a mismatch is a documentation gap or a bug.

## The mapping

| Product term | Where it lives in the API | Notes |
| --- | --- | --- |
| **MCP server** | `/v1/mcp-servers` routes (`/gateways` deprecated), the `Gateway` model and `gateways` table, RBAC permissions `gateways.*`, audit rows with `resource_type="gateway"` | |
| **Virtual server** | `/v1/virtual-servers` routes (`/servers` deprecated), the `Server` model and `servers` table, RBAC permissions `servers.*`, audit rows with `resource_type="server"` | The model's own docstring calls it "ORM model for MCP Servers Catalog" — the same confusion exists inside the backend, not just at the API surface. |
| **A2A agent** | `/a2a` routes | The A2A service logs through the structured logger (`StructuredLogEntry` table), not `AuditTrail`, so A2A actions do not reach the activity/audit feed the way MCP server and virtual server actions do. |

## "Server" is ambiguous — always qualify it

Don't use the bare word "server" in docs or UI copy. It means different things
depending on which side you're standing on:

- In the **API**, `/servers` (and `/v1/virtual-servers`) refers to virtual servers.
- In the **React UI**, `src/api/servers.ts` wraps the `/v1/mcp-servers` endpoint
  (migrated in [contextforge-web-ui#98](https://github.com/contextforge-org/contextforge-web-ui/pull/98)) —
  so "server" there means an MCP server.

Always write "virtual server" or "MCP server," never just "server."

## Prefer the `/v1` paths

The `/v1/mcp-servers` and `/v1/virtual-servers` paths are canonical
([#4956](https://github.com/IBM/mcp-context-forge/issues/4956), shipped in
[#6257](https://github.com/IBM/mcp-context-forge/pull/6257)) and are what
`build_v1_router` mounts in `mcpgateway/api/v1/__init__.py`. Lead with them.

`build_v1_router` also mounts `/v1/gateways` and `/v1/servers` (lines 87, 89 of
`mcpgateway/api/v1/__init__.py`) alongside the product-language aliases. These
paths are in-schema and not deprecated, but they use the original API vocabulary —
prefer the `/v1/mcp-servers` and `/v1/virtual-servers` aliases in new documentation
and client code.

The unversioned `/gateways` and `/servers` paths are a deprecated compatibility shim
(`build_legacy_router`):

- Gated on `legacy_api_enabled` (default `true`).
- Excluded from the OpenAPI schema — the `/v1` routes are the documented source of
  truth.
- Carry RFC 8594 `Sunset` headers, defaulting to `Sat, 26 Sep 2026`.

[contextforge-web-ui#85](https://github.com/contextforge-org/contextforge-web-ui/issues/85)
tracked moving the React UI itself onto the `/v1` paths for MCP servers and virtual
servers — that migration was completed by
[contextforge-web-ui#98](https://github.com/contextforge-org/contextforge-web-ui/pull/98)
(merged 2026-09-14). Tools, resources, prompts, teams, and tokens still call the
legacy paths directly, so the sunset date remains relevant for those endpoints.

## What already gets this right

The activity feed renders product terms correctly today. `_RESOURCE_LABELS` in
`mcpgateway/routers/log_search.py` translates wire-format `resource_type` values into
product language server-side, so a `gateway` audit row reaches the UI as "MCP server"
and a `server` row as "virtual server." Treat this as the model for how the two
vocabularies should reconcile elsewhere.

The remaining exposure of raw API terms is in request/response schemas, RBAC
permission strings, and raw audit/log fields — none of which are translated before
they reach a client, except the aliases listed in [Aliases that exist today](#aliases-that-exist-today).

## Aliases that exist today

The API adds product-term aliases at the edge. The original names keep working, and the
alias carries the same value. A request that sends both spellings with different values
returns `422`.

| Original | Product term | Where |
| --- | --- | --- |
| `gateway_id` | `mcp_server_id` | Request bodies and list filters. Tool, resource, and prompt responses also carry `mcpServerId`. |
| `server` | `virtual_server` | Top-level key of the virtual server create body. |
| `server_id` | `virtual_server_id` | Tool preview request body. Each protocol interface in a virtual server response also carries `virtual_server_id`. |
| `GATEWAY_TEST_ALLOWED_HOSTS` | `MCP_SERVER_TEST_ALLOWED_HOSTS` | Environment variable. See the precedence rule below. |
| `GATEWAY_TEST_ALLOW_REGISTERED_ONLY` | `MCP_SERVER_TEST_ALLOW_REGISTERED_ONLY` | Environment variable. See the precedence rule below. |
| `GATEWAY_TEST_DNS_TIMEOUT` | `MCP_SERVER_TEST_DNS_TIMEOUT` | Environment variable. See the precedence rule below. |

See [API usage](../manage/api-usage.md) for the request and response rules.

### Precedence of the environment variable aliases

The source decides first. The prefix decides only between two names in the same source.

1. A variable in the process environment beats the same setting in the `.env` file. This holds whichever name each one uses.
2. When both names are in the same source, the `MCP_SERVER_` name beats the `GATEWAY_` name.

For example, take `GATEWAY_TEST_DNS_TIMEOUT=9` in the environment and `MCP_SERVER_TEST_DNS_TIMEOUT=7` in `.env`. The timeout is `9`. With both names in `.env`, the timeout is `7`.

When both names are set with different values in the same source, the gateway logs a warning at startup. The warning names both settings, says which one is used, and does not print the values. Remove the `GATEWAY_TEST_` name to clear it.

## Status

The API vocabulary is unchanged except for the aliases above. These parts still use the
original names:

- Request and response fields that the alias table above does not list.
- Configuration names other than the three `GATEWAY_TEST_*` settings above, such as the other `GATEWAY_*` settings.
- RBAC permission strings (`gateways.*`, `servers.*`).
- Audit `resource_type` values (`gateway`, `server`). `_RESOURCE_LABELS` translates them for display.
- The models and tables.

[#6544](https://github.com/IBM/mcp-context-forge/issues/6544) tracks this work.
