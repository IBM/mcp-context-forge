# Changelog

> All notable changes to this project will be documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project **adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)**.

### Deprecation Notice

- The Rust MCP and A2A runtime sidecars are removed. Use the Python MCP transport and Python A2A invocation path.
- ValidationMiddleware remains deprecated since 2026-06-11, past its 2026-07-07 sunset. Use endpoint-level Pydantic or protocol-specific validation. See [Deprecations](docs/docs/deprecations.md).

## [Unreleased]

## [1.1.4] - A2A Task Creator Scoping, Virtual Server Visibility, Session Revocation Cache Invalidation, and Security Hardening

### Overview

Release 1.1.4 adds **A2A task scoping to creators, per-state task counts, and typed task responses**. It tightens **virtual-server component visibility and completion scoping**, hardens **session token revocation with cache eviction**, and strengthens **outbound connection pinning**.

- **API & Platform** - A2A task routes scope task access to the task creator, return per-state task counts, and provide typed OpenAPI responses. Feature flags report query parameter authentication availability.
- **Security & Auth** - Session token revocation evicts cached authentication contexts at once on the revoking worker, and on all workers when `CACHE_TYPE=redis`. Virtual server associations and completion queries respect component visibility and server boundaries. Outbound MCP client connections are validated and pinned against DNS rebinding. Nested agent visibility is honored.
- **Operations & Tooling** - The Web UI is updated to v0.5.0 with task management in the agent details panel, server-scoped virtual server reads, and OAuth timeout handling.

### Added

- **Virtual-server associations respect visibility** ([#7684](https://github.com/IBM/mcp-context-forge/issues/7684), [#7708](https://github.com/IBM/mcp-context-forge/pull/7708)) - Creating or updating a virtual server can attach only the tools, resources and prompts the caller can see. A missing ID and an invisible ID return the same not-found error, so the response does not reveal whether the item exists. An item already on the server stays allowed when a client sends back a read. The Admin UI and configuration import use the caller's token scope. Admin UI form submissions with unavailable IDs return HTTP 400; the error lists only the unavailable IDs supplied in the request.
- **A2A task list returns per-state counts** ([#7905](https://github.com/IBM/mcp-context-forge/issues/7905), [#7910](https://github.com/IBM/mcp-context-forge/pull/7910)) - `GET /v1/a2a/{agent_id}/tasks` includes `stateCounts`, the number of the agent's tasks in each stored state across all pages. A caller who does not manage the agent gets the counts of only the tasks they created. The counts ignore `pageSize`, `pageToken` and the `state` filter. Clients no longer count tasks on the loaded pages only.
- **Feature flags report query parameter authentication** ([#7670](https://github.com/IBM/mcp-context-forge/issues/7670), [#7710](https://github.com/IBM/mcp-context-forge/pull/7710)) - `GET /auth/email/me` includes `features.query_param_auth`, reflecting `INSECURE_ALLOW_QUERYPARAM_AUTH`. Clients can hide the Query parameter authentication option on deployments where it cannot succeed.
- **Typed A2A task route responses** ([#7796](https://github.com/IBM/mcp-context-forge/issues/7796), [#7835](https://github.com/IBM/mcp-context-forge/pull/7835)) - The task list, task read, cancel, and push notification config routes under `/v1/a2a/{agent_id}/tasks` now declare response models, so OpenAPI describes them and a generated client produces a typed model. Every task response adds `status.timestamp` (the state change time), `metadata.severity`, `metadata.createdAt`, and `metadata.completedAt` for terminal tasks. `severity` is one of `success`, `info`, `warning`, and `error`. Re-registering an existing push notification config explicitly declares its HTTP 200 response model.
- **Product-terminology aliases for virtual server IDs and test-endpoint settings** ([#6544](https://github.com/IBM/mcp-context-forge/issues/6544), [#7858](https://github.com/IBM/mcp-context-forge/pull/7858)) - Each protocol interface in a virtual server response now carries `virtual_server_id` next to `server_id`, with the same value. `POST /tools/preview/{name}` accepts `virtual_server_id` (and `virtualServerId`) for `server_id`. A body with different values under both spellings returns `422`. The settings `GATEWAY_TEST_ALLOWED_HOSTS`, `GATEWAY_TEST_ALLOW_REGISTERED_ONLY` and `GATEWAY_TEST_DNS_TIMEOUT` also read from `MCP_SERVER_TEST_ALLOWED_HOSTS`, `MCP_SERVER_TEST_ALLOW_REGISTERED_ONLY` and `MCP_SERVER_TEST_DNS_TIMEOUT`. A variable in the environment beats the same setting in `.env`, whichever name each uses. When both names are in the same source, the `MCP_SERVER_` name wins, and the gateway logs a warning at startup if their values differ. The original names keep working.

### Security

- **Evict auth cache on session token revocation** ([#7989](https://github.com/IBM/mcp-context-forge/pull/7989)) - Logout, session refresh, admin logout, and idle timeout revoke session tokens through a unified cache-aware helper that immediately marks the JTI revoked in the local auth cache. With `CACHE_TYPE=redis`, the helper also publishes an invalidation message to the other workers, so a revoked session token cannot authenticate against cached routes. Without Redis, other workers can keep the cached authentication context for up to `AUTH_CACHE_REVOCATION_TTL` seconds (default 30).
- **Outbound DNS resolution and connection pinning** ([#7895](https://github.com/IBM/mcp-context-forge/pull/7895)) - Outbound MCP proxy client connections resolve and pin the target IP address at connection time to protect against DNS rebinding attacks. Pre-pinned targets reuse existing validated transports without duplicate DNS lookups.
- **`POST /a2a` and `POST /v1/a2a` honor nested `agent.visibility`** ([#7819](https://github.com/IBM/mcp-context-forge/issues/7819), [#7825](https://github.com/IBM/mcp-context-forge/pull/7825)) - A request that set `visibility` only inside `agent` created a public agent, even for `private` or `team`. The route now reads the nested value when the top-level field is absent. A top-level value still takes precedence. Nested `team` with no team returns HTTP 400, as top-level `team` does. Agents already stored as `public` stay unchanged. Set their visibility again if they should not be public.

- **Plugin binding writes require permission in each target team** ([#7767](https://github.com/IBM/mcp-context-forge/pull/7767)).
  Team membership alone cannot authorize writes. Tool pruning preserves bindings in other teams that share a reference ID.
  Removing a team from an upsert preserves that team's bindings. Delete those bindings explicitly with an authorized token.
  Reference deletion removes bindings only in teams where the caller holds `tools.manage_plugins`.
  `POST /v1/a2a-agents/plugin-bindings` accepts `binding_reference_id` for reference filtering and deletion.
- **Global log routes require global grants** ([#7767](https://github.com/IBM/mcp-context-forge/pull/7767)).
  Team-scoped grants receive HTTP 403 on `/api/logs/search`, `/api/logs/trace/{correlation_id}`,
  `/api/logs/security-events`, and `/api/logs/audit-trails`. Grant the corresponding read permission globally to retain access.
- **`completion/complete` honors the caller's virtual server** ([#7899](https://github.com/IBM/mcp-context-forge/pull/7899)) - The method searched every prompt and resource the caller could see, not only those attached to the caller's virtual server. On `/servers/{id}/mcp`, and on `/rpc` with a `server_id` (named in the request or set by a server-scoped token), completion now covers only the prompts and resources attached to that server. A prompt or resource template outside the server returns `Prompt not found` or `Resource template not found`, and the gateway sends no completion request to its upstream. The resource URI list contains only resources attached to the server. A client that relied on completing items of another server now receives these errors. Global `/mcp` and `POST /protocol/completion/complete` stay gateway-wide.

- **REST gateway credential checks and ownership transfers** ([#7915](https://github.com/IBM/mcp-context-forge/pull/7915)).
  - Each worker caches REST credential denials for up to five seconds per tool and gateway. It evaluates allow decisions live.
    A cached denial can persist until expiry after a role or team membership grant. A bounded cache limits repeated denial logs.
  - The startup warning sorts tool IDs and adds `... and N more` when more than 20 tools are affected.
    Version 1.1.3 already reports the full affected count and samples up to 20 IDs.
  - The transfer audit entry caps `tools_kept` at 20 sorted IDs. The `tools_kept_count` field reports the full count.
  - A transfer returns HTTP 400 if the linked-tool snapshot changes, a linked-tool row lock blocks the transfer, or the gateway disappears before the snapshot check.
    Version 1.1.3 already returns HTTP 400 if the gateway owner, team, or visibility changes during transfer.
- **Gateway transfer retry message and REST identity opt-out** ([#7930](https://github.com/IBM/mcp-context-forge/issues/7930), [#7937](https://github.com/IBM/mcp-context-forge/pull/7937)).
  - If a linked-tool row lock blocks a transfer, HTTP 400 returns `A linked tool is locked. Try again.`
  - An explicit gateway `identity_propagation.enabled: false` disables identity headers for linked REST calls even when the gateway withholds its credentials.

### Changed

- **A2A task routes admit the task creator** ([#7790](https://github.com/IBM/mcp-context-forge/issues/7790), [#7838](https://github.com/IBM/mcp-context-forge/pull/7838)) - A caller who can invoke a visible agent but does not manage it received `404` from the task list, task read, cancel, and follow-up message routes under `/v1/a2a/{agent_id}/tasks`. The gateway now records the caller whose call creates a task in the new column `a2a_tasks.owner_email`, and never changes it afterward. A call creates a task row only when it is a send with no task ID. A read, a cancel, or a send that names a task never creates a row, so a caller cannot take a task ID the gateway never stored. The agent owner, a team owner, and a platform admin read every task on the agent. Any other caller who can see the agent reads, cancels, and sends follow-up messages to only the tasks they created, and the list route returns only those tasks. A caller who cannot see the agent receives `404`. A task stored before this change has no creator, so only the agent owner, a team owner, and a platform admin read or update it. Push notification config routes stay limited to the agent owner, a team owner, and a platform admin, because config rows store no creator. **Behavior change:** when an agent reply names a task that another caller created, or a task with no creator, and the caller does not manage the agent, the call now fails and the stored task does not change. This applies to `POST /a2a/{agent_name}/invoke`, `POST /a2a/invoke` and `POST /v1/a2a/{agent_id}/tasks/{task_id}/messages` (HTTP `400` with an agent error), `POST /a2a/{agent_name}/jsonrpc` (HTTP `400` with JSON-RPC error `-32603`) and `POST /v1/a2a/{agent_id}/test` (HTTP `502`, error type `agent_error`). The remote agent has already run when the gateway refuses the reply, and the call counts as a failure in the agent metrics. An agent that returns a fixed or shared task ID therefore fails for every non-manager caller after the first. Permission checks do not change: `a2a.read` for reads, `a2a.invoke` for cancel and the follow-up message, and `a2a.update` for push notification config writes. The internal routes do not change. Alembic revision `d7a3c5e9b1f4` adds `a2a_tasks.owner_email` and its index.
- **A2A agent endpoint URLs fit the database columns** ([#7606](https://github.com/IBM/mcp-context-forge/issues/7606), [#7655](https://github.com/IBM/mcp-context-forge/pull/7655)) - PostgreSQL rejected an agent endpoint of 768 to 2048 characters, because `a2a_agents.endpoint_url` and the `tools.url` of the agent tool held 767. A migration widens both columns to 2048. The A2A endpoint URL now has a fixed maximum of 2048 characters, even when `VALIDATION_MAX_URL_LENGTH` is higher. `POST /a2a` and `PUT /a2a/{agent_id}` return HTTP 422 for a longer URL. Downgrade fails on PostgreSQL when a row holds a URL longer than 767 characters.
- **A2A agent create requires OAuth client credentials** ([#7669](https://github.com/IBM/mcp-context-forge/issues/7669), [#7673](https://github.com/IBM/mcp-context-forge/pull/7673)) - `POST /a2a` and the Admin UI return HTTP 422 for an `oauth` agent that has no `oauth_config` or lacks `client_id` or `client_secret`. This includes a create from an Agent Card suggestion, which carries no credentials. `token_endpoint_auth_method` `none` needs neither field, and `private_key_jwt` needs `client_id` only. `PUT /a2a/{agent_id}` returns an error when it sets `auth_type` to `oauth` or sends an `oauth_config` that leaves the agent without those credentials. A masked secret keeps the stored one. An update that changes neither field is not checked.
- **Local prompt rendering requires Linux worker isolation by default** ([#7908](https://github.com/IBM/mcp-context-forge/pull/7908)).
  Native development can explicitly enable
  `PROMPT_RENDER_ALLOW_INPROCESS_DEV` with `ENVIRONMENT=development`. Production and staging reject this flag.
  `MAX_PROMPT_SIZE` now bounds rendered UTF-8 output. `PROMPT_CACHE_SIZE` applies per rendering process.
  Existing positive cache, output, and timeout values retain their ranges. See [configuration](docs/docs/manage/configuration.md#prompts).
  New settings: `PROMPT_RENDER_WORKERS`, `PROMPT_RENDER_MEMORY_MB`, `PROMPT_RENDER_MAX_INTERMEDIATE_BYTES`,
  `PROMPT_RENDER_MAX_ARGUMENT_BYTES`, `PROMPT_RENDER_QUEUE_SIZE` and `PROMPT_RENDER_QUEUE_TIMEOUT`.
  A busy or unavailable renderer returns HTTP 503 with `Retry-After: 1`. A render timeout returns HTTP 504.

- **MCP gateway header inheritance on upgrade** ([#6963](https://github.com/IBM/mcp-context-forge/issues/6963), [#6964](https://github.com/IBM/mcp-context-forge/pull/6964)).
  With `ENABLE_HEADER_PASSTHROUGH=true`, existing gateways with an unset allowlist start forwarding eligible global headers on tool calls.
  Set `passthrough_headers: []` on a gateway to keep blocking ordinary forwarding.
  If you already enabled `ENABLE_SENSITIVE_HEADER_PASSTHROUGH` for A2A, eligible global credentials can now reach those MCP gateways too.
  During a rolling upgrade, older cache entries can continue blocking inheritance until they expire.

- **gRPC management configuration** ([#7898](https://github.com/IBM/mcp-context-forge/pull/7898)).
  Team-less registrations require a global or personal `admin.grpc` grant.
  Metadata responses mask every value with `MASKED_AUTH_VALUE`. Ownership comes from the authenticated caller.
  Configuration errors return 400. Runtime failures retain a generic 500. Conflicts return a generic 409.
  See [gRPC management](docs/docs/using/grpc-services.md#team-management).

- **Bundled nginx derives the forwarded origin from the incoming connection.** ([#7804](https://github.com/IBM/mcp-context-forge/pull/7804))
  It sends its local scheme as
  `X-Forwarded-Proto` and clears inbound `X-Forwarded-Host`. The gateway now ignores `X-Forwarded-Host` and
  `X-Forwarded-Proto` from peers outside `FORWARDED_ALLOW_IPS`. Custom Uvicorn launch commands must pass
  `--no-proxy-headers`. The gateway accepts one HTTP protocol value of
  lowercase `http` or `https` from an allowlisted proxy. It uses the native scheme for invalid, repeated, or list values.
  If external TLS termination sends HTTP to bundled nginx, route HTTPS into nginx where available.
  On OpenShift, use a re-encrypt Route. To keep the HTTP hop, use a custom nginx configuration that
  accepts origin headers only from identified ingress peers. Configure those peers to replace incoming
  origin values and send one valid protocol value. See the [Compose TLS guide](docs/docs/deployment/compose.md#external-tls-termination).

- **Web UI v0.5.0** ([release notes](https://github.com/IBM/contextforge-web-ui/releases/tag/v0.5.0), [#8003](https://github.com/IBM/mcp-context-forge/pull/8003), [#8004](https://github.com/IBM/mcp-context-forge/pull/8004)) - The Web UI is updated to v0.5.0 and its image moves to `ghcr.io/ibm/contextforge-web-ui`. The default `WEB_UI_IMAGE` in `docker-compose.yml` now points to this image. Set `WEB_UI_IMAGE` explicitly if you pull the image from `ghcr.io/contextforge-org/contextforge-web-ui`. The release adds task listing and task response submission from the agent details panel, server-scoped virtual server reads, OAuth authorization timeout handling, and authorization guidance during component refresh.

- **JSON library `orjson` replaced by `meteorjson`** ([#7954](https://github.com/IBM/mcp-context-forge/pull/7954)) - The gateway now depends on `meteorjson>=3.13.0` instead of `orjson>=3.11.9`, and the `orjson` package is no longer a direct dependency. Code in `mcpgateway` and the bundled plugins imports it as `import meteorjson as orjson`, so the call interface does not change. Custom plugins and scripts that import `orjson` directly keep working only when they install `orjson` themselves.
- **CPEX dependency updates** - `cpex` requires version 0.1.5 or later. The minimums of seven plugins change: `cpex-encoded-exfil-detection` 0.3.12, `cpex-pii-filter` 0.3.12, `cpex-retry-with-backoff` 0.3.13, `cpex-output-length-guard` 0.1.4, `cpex-secrets-detection` 0.3.17, `cpex-sql-sanitizer` 0.1.6 and `cpex-url-reputation` 0.3.11. The CPEX release-age cutoffs in `pyproject.toml` move to 2026-12-21.

### Fixed

- **Verify tool ID in A2A agent responses** ([#7807](https://github.com/IBM/mcp-context-forge/pull/7807)) - Tests verify that A2A agent API read responses return the associated tool ID. The change also simplifies how the agent read builds its `metrics` field. It does not change the number of database queries.
- **Trace only A2A invocation routes in observability** ([#6527](https://github.com/IBM/mcp-context-forge/issues/6527), [#7711](https://github.com/IBM/mcp-context-forge/pull/7711)) - The default A2A observability include paths narrow to the invocation endpoints. `/rpc`, `/mcp`, `/sse` and `/message` are still traced by default. A2A management reads and writes, the A2A `/test` route and the task message routes are no longer recorded as executions, preventing probes of `GET /a2a` from inflating execution metrics.
- **Record JSON-RPC error in HTTP 200 response as failure** ([#7611](https://github.com/IBM/mcp-context-forge/issues/7611), [#7615](https://github.com/IBM/mcp-context-forge/pull/7615)) - An A2A agent can reject a call with an error payload in an HTTP 200 response. The bridged tool execution path now detects JSON-RPC errors in HTTP 200 responses, marks the result as an error, records the sanitized error message, and sets tool metrics to failed rather than reporting success.
- **The tool of an A2A agent stays in the team and owner of the agent** ([#7668](https://github.com/IBM/mcp-context-forge/issues/7668), [#7865](https://github.com/IBM/mcp-context-forge/pull/7865)) - Agent names are unique per team and owner, but the gateway looked up the agent tool `a2a_{slug}` across all teams. A second team that registered an agent with the same name got HTTP 409. The lookup now matches the `team_id` and `owner_email` of the agent, so each team and owner gets its own tool with its own endpoint. It resolves renamed agent tools by their `original_name`. Deleting one agent leaves the tool of the other agent. A public agent still gets HTTP 409 when a public tool holds the tool name. A team agent gets HTTP 409 when a team tool of the same team holds it. The check compares slugified names, so `a2a_router` and `a2a-router` conflict. The response keeps the generic message of #7604.
- **A2A agent plugin bindings now apply at invoke time** ([#7589](https://github.com/IBM/mcp-context-forge/issues/7589), [#7778](https://github.com/IBM/mcp-context-forge/pull/7778)) - An agent invocation read `tool_plugin_bindings`, so agent bindings never ran, and a tool binding with the same name (or a `*` tool binding) applied to the agent. Agent contexts now use the ID `a2a-agent::<team_id>::<agent_name>`. They read `a2a_agent_plugin_bindings` and keep their own cached managers. Binding writes evict only the agent contexts. The `GlobalContext.server_id` value does not change. The list routes accept an `agent_name` filter. During a rolling upgrade, older workers ignore `kind` on the team-wide frame and reload every context of the team. They hold no stale agent bindings, because they never read agent rows. An agent with no team still has no bindings, because the binding table requires a team.
- **A2A agent `reachable` reports an observation** ([#7603](https://github.com/IBM/mcp-context-forge/issues/7603), [#7751](https://github.com/IBM/mcp-context-forge/pull/7751)) - The gateway sets `reachable` and the new `last_seen` field (`lastSeen` in API responses) each time it invokes an agent through the A2A API or an MCP tool call. Agent Card fetches, refreshes, and extended-card calls do not change them. Any HTTP response marks the agent reachable, including a non-200 and a JSON-RPC error. A failed connection or a timeout marks it unreachable. Every other failure changes nothing: a request that the outbound URL policy blocks, one that fails before the gateway sends it, and one that fails after the agent began to answer. The tool call path skips the write when the stored state already matches and is under 30 seconds old, and never waits more than 250 ms for the row lock. A disabled agent reports `null` for both fields. The Admin UI shows `null` as "Not checked". `null` means no observation. Migration `c3e5a7b9d1f2` adds `last_seen` and sets `reachable` to `null` for existing agents, because the old default of `true` was never an observation. Clients that read `reachable` as a boolean must handle `null`. Deploy the migration and the code together. Code from before this change fails to read `null`, so roll the code back only after you run `alembic downgrade 8edbbca3e19d`.

### Breaking Changes

- **Clients that read `reachable` as a boolean must handle `null`** ([#7751](https://github.com/IBM/mcp-context-forge/pull/7751)) - Run migration `c3e5a7b9d1f2` with the code. To roll back the code, first run `alembic downgrade 8edbbca3e19d`. This also removes `a2a_tasks.owner_email`, so the recorded task creators are lost. On PostgreSQL, the downgrade fails if an agent or tool URL is longer than 767 characters.
- **An agent reply cannot update another caller's task** ([#7838](https://github.com/IBM/mcp-context-forge/pull/7838)) - A reply that names a task of another caller, or a task with no creator, now fails for a caller who does not manage the agent.
- **`POST /a2a` requires OAuth client credentials for `oauth` agents** ([#7673](https://github.com/IBM/mcp-context-forge/pull/7673)) - An `oauth` agent needs `client_id` and `client_secret`, or the request returns HTTP 422. With `token_endpoint_auth_method` `private_key_jwt`, only `client_id` is needed. With `none`, neither is needed.
- **Plugin binding writes and global log routes need specific grants** ([#7767](https://github.com/IBM/mcp-context-forge/pull/7767)) - Binding writes need `tools.manage_plugins` in each target team. Team-scoped grants receive HTTP 403 on the global log routes.
- **`completion/complete` covers only the components of the caller's virtual server** ([#7899](https://github.com/IBM/mcp-context-forge/pull/7899)) - A client that completed items of another server now receives `Prompt not found` or `Resource template not found`.
- **gRPC management needs a global or personal `admin.grpc` grant for team-less registrations** ([#7898](https://github.com/IBM/mcp-context-forge/pull/7898)) - Metadata responses mask every value.
- **Bundled nginx sets the forwarded origin itself** ([#7804](https://github.com/IBM/mcp-context-forge/pull/7804)) - Deployments that terminate TLS outside nginx need the changes in the [Compose TLS guide](docs/docs/deployment/compose.md#external-tls-termination). The gateway now ignores `X-Forwarded-Host` and `X-Forwarded-Proto` from peers outside `FORWARDED_ALLOW_IPS`. Custom Uvicorn launch commands must pass `--no-proxy-headers`.
- **Local prompt rendering needs Linux** ([#7908](https://github.com/IBM/mcp-context-forge/pull/7908)) - Native development on other systems needs `PROMPT_RENDER_ALLOW_INPROCESS_DEV=true` with `ENVIRONMENT=development`. `MAX_PROMPT_SIZE` (default 100 KB) is now enforced on rendered output, so a prompt with larger output now fails.

### Chores

| PR | Description |
|----|-------------|
| [#7900](https://github.com/IBM/mcp-context-forge/pull/7900) | Remove the npm quarantine exception for `cross-spawn` and update npm overrides. |
| [#7779](https://github.com/IBM/mcp-context-forge/pull/7779) | Add regression tests for cross-tenant ownership on configuration import. |
| - | Update the UBI 10 base images in the `Containerfile` and the project version to 1.1.4. |
| - | Refresh the dependencies in `uv.lock`, for example `cryptography` 51.0.1, `starlette-compress` 3.0.1 and `a2a-sdk` 1.4.0. |

## [1.1.3] - A2A Agent Card Refresh, RBAC Hardening, and Gateway Ownership Controls

### Overview

Release 1.1.3 adds **A2A Agent Card refresh with apply or reject**. It also tightens **role management, restricted-token, and gateway ownership checks**, and hardens **API token lifecycle** rules.

- **API & Platform** - A2A gains Agent Card refresh with pending, apply, and reject steps. A2A agents expose their tool on virtual servers.
- **Security & Auth** - Role management needs `admin.user_management`. Restricted tokens cannot administer the platform. A tool bound to a gateway needs gateway ownership. Deactivated API tokens are revoked.
- **Operations & Tooling** - Gateway configuration, header passthrough, and configuration import and export change as listed below.

### Added

- **Agent Card re-fetch with apply or reject** ([#7540](https://github.com/IBM/mcp-context-forge/issues/7540), [#7634](https://github.com/IBM/mcp-context-forge/pull/7634), [#7661](https://github.com/IBM/mcp-context-forge/issues/7661), [#7663](https://github.com/IBM/mcp-context-forge/pull/7663)) - `POST /a2a/{agent_id}/card` fetches the card of a registered agent again. It uses the `base_url` of the request, then the stored `source_url` with its `ETag` in `If-None-Match`, then the URLs derived from `endpoint_url`. A `base_url` in the request also needs `a2a.create`. The agent credential goes only to a URL on the origin of `endpoint_url`. `A2A_CARD_REFRESH_MIN_INTERVAL` limits calls per agent. The first refresh that stores a card applies it and returns `created`. An unchanged card returns `unchanged`, adds no version and sets `checked_at`. A changed card waits for a decision, because the card controls how the gateway calls the agent. The response `status` is `pending`, `version` is the applied version, `pendingVersion` is the new version, and `changedKeys` lists dotted paths such as `capabilities.streaming`. The refresh also clears `unverified` and `drifted` as described in the A2A guide. Call `POST /a2a/{agent_id}/card/apply` with `{"version": N}`, or `POST /a2a/{agent_id}/card/reject`. `GET /a2a/{agent_id}/stored-card/pending` returns the pending card beside the current card. `GET /a2a/{agent_id}/stored-card/versions` and `stored-card?version=N` read applied versions. Apply updates `endpoint_url`, `protocol_version`, `capabilities` and `skills`, runs the UAID allowlist check, updates the linked tool, and refuses an endpoint on another origin when the agent has credentials. A failed database write returns 500. The agent read has the new fields `drifted` and `unverified`. The extended card is outside the pending flow. The gateway stores it at once. For each agent, `A2A_CARD_RETAINED_VERSIONS` limits superseded and rejected versions separately. The gateway deletes the oldest versions above each limit and always keeps applied and pending versions. New settings: `A2A_CARD_RETAINED_VERSIONS` (1 to 1000, default 10), `A2A_CARD_SYNC_ENABLED` (default `false`) and `A2A_CARD_SYNC_INTERVAL` (60 to 604800 seconds, default 3600). Alembic revision `b9d2f4a6c8e1` adds `checked_at`. Alembic revision `c4e8a1d7f2b9` adds `a2a_agent_cards.status`, a unique index for one pending public card per agent, `a2a_agents.drifted` and `a2a_agents.unverified`. Its downgrade deletes every card that is not applied.

### Security

- **Role management requires `admin.user_management` and permission containment** ([#7830](https://github.com/IBM/mcp-context-forge/pull/7830)) - `POST /rbac/roles`, `PUT /rbac/roles/{role_id}` and `DELETE /rbac/roles/{role_id}` now require `admin.user_management`. Before, any administration permission (`admin.security_audit`, `admin.system_config`) satisfied these routes. Role create, update, delete, assign and revoke now also require the caller to hold every effective permission of the role, including permissions inherited through `inherits_from`. Only a `*` holder can manage a role that contains `*`. A failed check returns 403. Operators should review custom roles that a non-platform-admin created or changed, and check them for `*`, `admin.*` permissions or an `inherits_from` parent with high privileges.

- **Binding a tool to a gateway requires gateway ownership** ([#7831](https://github.com/IBM/mcp-context-forge/pull/7831), [#7860](https://github.com/IBM/mcp-context-forge/pull/7860)) - Breaking. A tool bound to a gateway (`gateway_id`) uses the gateway credentials. A REST tool receives them at its own URL: the token-exchange retry, an inherited SigV4 signature, and identity claims with the gateway as audience. Only the gateway owner, an owner of the team of a team-visibility gateway, or a platform administrator can bind a tool to a gateway. Visibility of the gateway is not enough.
  - `POST /tools` returns 403 for any other caller. `PUT /tools/{id}` and the Admin UI edit form return 403 when the update changes `url`, `auth`, or `integration_type`. A description-only edit still succeeds. Bulk registration reports the tool as failed and logs the bind denial. The Admin UI add form has no gateway field.
  - At invocation, a REST tool whose owner fails the check gets no gateway credential. Tools bound before this change stop authenticating through the gateway. A SigV4 tool that inherits the gateway credential fails with `SigV4 gateway credential withheld: the tool owner may not use the gateway`. The gateway logs `Gateway credential withheld from REST tool` once per tool and worker at `INFO`.
  - Gateway ownership transfer moves only the REST tools whose owner passed the check before the transfer. Tools of other integration types always move. The audit entry lists the REST tools that keep their owner in `tools_kept`. Every transfer clears the tool lookup cache of the gateway.
  - At startup, the primary worker logs a `WARNING` with the number and IDs of the affected REST tools. It counts a tool only when its gateway has a credential at stake: a token-exchange grant, an inherited SigV4 credential, or identity propagation. To list the candidates in SQL, run `SELECT t.id, t.name, t.owner_email, g.owner_email AS gateway_owner, g.team_id, g.visibility FROM tools t JOIN gateways g ON g.id = t.gateway_id WHERE t.integration_type = 'REST' AND t.owner_email IS DISTINCT FROM g.owner_email;`. A platform administrator is not affected, except on the private gateway of another user. A tool owner who owns `g.team_id` is not affected when `g.visibility = 'team'`. The gateway owner can create an affected tool again.

### Changed

- **Breaking: compliance and gateway ownership transfer need a specific permission** ([#7830](https://github.com/IBM/mcp-context-forge/pull/7830)) - `/compliance/*` routes now require `admin.security_audit`. `POST /admin/gateways/{gateway_id}/transfer-ownership` now requires `admin.user_management`. Before, any administration permission satisfied these routes. Grant the specific permission to delegates that use them. The `require_admin_permission()` decorator is removed.

- **Breaking: Restricted API and legacy tokens cannot administer the platform.** ([#7806](https://github.com/IBM/mcp-context-forge/pull/7806))
  Platform `admin.*` permissions and generic admin checks reject restricted team scopes, including public-only scope.
  Wildcard grants and inherited token permissions respect the same boundary.
  Eligible callers can still use the team dashboard and manage A2A bindings in authorized teams.
  Team owners can search for candidates from the team member management view.
  See [RBAC and token scope](docs/docs/manage/rbac.md#token-scoping-contract).

- **Web UI v0.4.0** ([release notes](https://github.com/contextforge-org/contextforge-web-ui/releases/tag/v0.4.0)) - The Web UI is updated to v0.4.0, which adds A2A agent management: stored Agent Cards with OAuth, edit agent, a Try it tab, skills, agents in the virtual server builder, and an A2A runtime card on the home page.

### Fixed

- **An A2A agent on a virtual server exposes its tool** ([#7672](https://github.com/IBM/mcp-context-forge/issues/7672), [#7674](https://github.com/IBM/mcp-context-forge/pull/7674)) - Adding an A2A agent to a virtual server now also adds the tool derived from the agent (`a2a_{slug}`), so the server lists it and MCP clients can call it. Before, only `server_a2a_association` changed, and the server listed no tool for the agent. A `PUT` that replaces `associated_tools` without the derived tool no longer detaches it. This includes a client that sends back the `associated_tools` of a read, where a disabled derived tool is hidden. A `PUT` that removes an agent also removes its derived tool, even when the same request lists that tool in `associated_tools`. Another agent on the server that uses the same tool keeps it attached. A tool that an operator attached by hand and that belongs to a removed agent leaves with the agent. A `PUT` that changes `associated_tools` or `associated_a2a_agents` attaches the derived tool of each remaining agent again, including one that the Admin UI form cleared. A `PUT` that changes neither field leaves the tools unchanged. Each attach and detach logs one INFO line. A caller can attach only the agents that the caller can see. `POST /servers` and `PUT /servers/{id}` return 400 for an agent ID that is missing or not visible to the caller, with the same message for both. An agent that is already attached stays allowed. `A2AAgentRead` gains `tool_id`. It is empty when registration did not create a tool.

- **One OTEL server span per request** ([#7607](https://github.com/IBM/mcp-context-forge/issues/7607), [#7643](https://github.com/IBM/mcp-context-forge/pull/7643)) - With FastAPI 0.142.0 or later and gateway OTEL tracing on, requests to gateway-traced paths such as `/rpc`, `/mcp`, `/servers/<id>/mcp` and A2A invoke had 2 sibling `SERVER` spans: one from `OpenTelemetryRequestMiddleware` and one from FastAPI native tracing. FastAPI now skips its span on those paths. They keep the gateway span and lose the `fastapi.dependencies`, `fastapi.endpoint` and `fastapi.serialization` child spans. Other routes, and all routes when gateway tracing is off, keep the FastAPI span. The minimum FastAPI version is now 0.142.0.

- **A2A agent team scoping** ([#7690](https://github.com/IBM/mcp-context-forge/pull/7690)) - Apply the same team scoping to A2A agents as to other resource types.

- **A2A OAuth discovery** ([#7594](https://github.com/IBM/mcp-context-forge/pull/7594)) - Do not suggest `authorization_code` for an A2A agent, and map OIDC discovery.

- **Observability metrics report the enabled state** ([#7326](https://github.com/IBM/mcp-context-forge/pull/7326)) - `GET /observability/metrics/timeseries` and `GET /observability/metrics/percentiles` now include the boolean field `enabled`. It defaults to `true`. When observability is disabled, both endpoints return `enabled: false` and empty series.

- **mTLS with system CA verification** ([#6771](https://github.com/IBM/mcp-context-forge/issues/6771), [#6772](https://github.com/IBM/mcp-context-forge/pull/6772)) - Gateways present client certificates without a custom CA. Handshake tests decrypt stored keys and preserve candidate credential isolation.

- **Outbound DNS address fallback** ([#7407](https://github.com/IBM/mcp-context-forge/issues/7407), [#7409](https://github.com/IBM/mcp-context-forge/pull/7409)) - OAuth token requests, LLM completions, cross-gateway A2A calls, and SSE health checks try all validated addresses after connection failures. Each attempt preserves the validated Host header and TLS hostname. Certificate verification failures stop immediately. Streaming requests retry connection setup only, without replaying caller, response-read, or cleanup failures. Each helper requires a client isolated to one validated hostname. A2A invocation through `a2a_protocol.py`, dynamic client registration, OpenAPI fetching, and REST tool invocation remain single-address paths. `PinnedTarget.pin()` now emits `DeprecationWarning`.

- **Gateway configuration handling** ([#7764](https://github.com/IBM/mcp-context-forge/pull/7764)) - New client TLS file references require platform administrator access.
  Inline PEM remains available. Unrelated edits preserve stored configuration.

- **Gateway authentication header passthrough** ([#7744](https://github.com/IBM/mcp-context-forge/pull/7744)) - ContextForge excludes its inbound authentication header from caller passthrough.
  The shared merge preserves base `Authorization` even with overwrite enabled. For eligible calls, the merge consumes
  `X-Upstream-Authorization` and sends it under the `Authorization` name only.
  New REST tool writes normalize `auth_type=none` to no auth. Existing tools stored with `none` can still forward a
  distinct downstream `Authorization` when `AUTH_HEADER_NAME` uses a different name.

- **CEL sandbox rebuild no longer races the per-call timeout** ([#7701](https://github.com/IBM/mcp-context-forge/pull/7701)) - After a runaway expression gets its worker killed, the replacement pool now starts and warms its workers before taking the next call, as the pool already did at startup. The first call after a kill no longer spends its own budget on process creation, which made the recovery test flaky on loaded CI runners. The warm-up runs outside the pool's state lock, so a slow rebuild never delays shutdown or a concurrent timeout. Killing a worker no longer lets the executor fork a replacement mid-shutdown, which could leave an orphaned worker that wedged interpreter exit.
- **Validate A2A agent plugin binding mode, priority, on_error, and plugin_id** ([#7590](https://github.com/IBM/mcp-context-forge/issues/7590), [#7718](https://github.com/IBM/mcp-context-forge/pull/7718)) - Behavior change: `POST /v1/a2a-agents/plugin-bindings` now rejects previously accepted inputs. `mode` is typed as `A2AAgentPluginBindingMode` (`enforce`, `enforce_ignore_error`, `permissive`, `disabled` — the four values `_LEGACY_MODE_TO_PLUGIN_MODE` can apply). `on_error` is restricted to `fail`/`ignore`/`disable`, and `priority` is bounded to 1–1000. Unknown `mode`/`on_error`/`priority` values such as `report` now return 422. When the plugin catalog is available, an unknown `plugin_id` is rejected with 400 and nothing is stored. Clients that re-POST an older binding with a free-form `mode`, an out-of-range `priority`, an invalid `on_error`, or an unknown `plugin_id` now fail instead of storing a row that cannot run. Validation is skipped when the plugin manager is not initialized or plugins are disabled. The admin form uses the same request schema and sets the priority input to `min="1"` `max="1000"`. Rows stored earlier with an unmapped `mode` are left in place and run with `mode=None`; a warning is logged when such a row is applied. Operators can find those rows with `SELECT id, team_id, agent_name, plugin_id, mode FROM a2a_agent_plugin_bindings WHERE mode NOT IN ('enforce', 'enforce_ignore_error', 'permissive', 'disabled');` and update or delete them.
- **A2A registration fails when the gateway cannot create the agent tool** ([#7604](https://github.com/IBM/mcp-context-forge/issues/7604), [#7753](https://github.com/IBM/mcp-context-forge/pull/7753)) - `POST /v1/a2a` previously returned 201 for an agent without a tool. No virtual server or MCP client could invoke that agent. The request now removes the agent, writes a failed `create_a2a_agent` entry to the audit trail, and returns an error. A tool name that conflicts with an existing tool returns HTTP 409 and tells the caller to change the agent name. Any other tool failure returns HTTP 500. The response has a generic message. The log and the audit entry keep the detail, so the response does not reveal a tool of another team. When the gateway cannot remove the agent, the request returns HTTP 500 and names the agent ID. The Admin UI uses the same status codes. `PUT /v1/a2a/{agent_id}` creates the missing tool for an agent that has none, so an existing agent needs no delete and re-registration. When the update is saved but the tool cannot be created, the request returns HTTP 400.

- **Admin UI encodes user fields in HTML fragments** ([#7725](https://github.com/IBM/mcp-context-forge/pull/7725)) - The user edit form encodes the full name, email, and update URL. Team member and join request messages encode member emails and error text.
- **Virtual-server reads include disabled tools, resources, and prompts** ([#7282](https://github.com/IBM/mcp-context-forge/pull/7282)) - `ServerRead` (`GET /servers`, `GET /servers/{id}`, and the Admin UI) includes disabled attachments in these lists so edit forms can preserve them. Invocation listings such as `list_server_tools(include_inactive=False)` exclude disabled components. Check each component's `enabled` state before counting it as active.
- **A2A tools and virtual servers** ([#7700](https://github.com/IBM/mcp-context-forge/pull/7700)) - Tool calls respect `MCPGATEWAY_A2A_ENABLED` and the caller's agent access.
  Virtual server responses list enabled agents within the caller's scope. An explicit API list replaces the caller-visible associations, including disabled ones.
  Register an agent to create its derived tool. Manual A2A tool creation is rejected.
  An update may repeat the existing A2A integration type. Valid requests that change agent-managed tool fields receive HTTP 400. Update the agent to change those fields.
- **Configuration imports and exports omit credentials** ([#7660](https://github.com/IBM/mcp-context-forge/pull/7660)) - Exports omit recognized credentials. Import ignores credentials in older files.
  Configure credentials again after restoring into an empty registry. A gateway that needs credentials stays pending.
  The CLI removes `--rekey-secret`, and the import API rejects `rekey_secret` with HTTP 400.
  Use `python -m mcpgateway.scripts.migrate_enc_secret` to [rotate the encryption secret](docs/docs/operations/auth-encryption-secret-rotation.md).
- **Instana 3.12 to 3.19 no longer return HTTP 500 for `traceparent`** ([#7696](https://github.com/IBM/mcp-context-forge/issues/7696), [#7698](https://github.com/IBM/mcp-context-forge/pull/7698)) - Instana Python 3.12 to 3.19
  raised `TypeError: parent_context must be an Instana SpanContext or None` for requests with a `traceparent` header. The Instana adapter now converts
  the OpenTelemetry parent into an Instana span context first. Instana 3.20 and later are unchanged.
- **A2A agent reads report the stored card version** ([#7605](https://github.com/IBM/mcp-context-forge/issues/7605), [#7719](https://github.com/IBM/mcp-context-forge/pull/7719)) - `A2AAgentRead` now includes `card_version`, set to the highest version in `a2a_agent_cards` for that agent across every card kind (public and extended) and status, or `null` when no card is stored. This can differ from the public card version returned by `GET /a2a/{id}/stored-card`. List requests resolve versions in one batched query, with large ID lists queried in chunks. Card refresh invalidates the agent list cache after a new card record is committed so subsequent `GET /a2a` responses are not stale.

### Breaking Changes

- **Breaking: a changed Agent Card waits for apply or reject** ([#7661](https://github.com/IBM/mcp-context-forge/issues/7661)) - Clients that read `updated` must read `pending` and use `pendingVersion` to apply the change or reject the pending card. The applied version stays active until a client applies the change.
- Other changes that require client or operator action include [gateway ownership for tool binding](https://github.com/IBM/mcp-context-forge/pull/7831), [credential changes for bound tools](https://github.com/IBM/mcp-context-forge/pull/7860), [role management permissions](https://github.com/IBM/mcp-context-forge/pull/7830), [compliance and ownership transfer permissions](https://github.com/IBM/mcp-context-forge/pull/7830), [administration with restricted tokens](https://github.com/IBM/mcp-context-forge/pull/7806), [plugin binding validation](https://github.com/IBM/mcp-context-forge/pull/7718), [A2A registration failures](https://github.com/IBM/mcp-context-forge/pull/7753), [removal of `rekey_secret`](https://github.com/IBM/mcp-context-forge/pull/7660), [administrator access for new client TLS file references](https://github.com/IBM/mcp-context-forge/pull/7764).
- **API token lifecycle hardening (breaking for `/tokens` clients)** ([#7712](https://github.com/IBM/mcp-context-forge/pull/7712)) - Deactivating a token and changing its scope now follow the rules of the issued bearer, which carries its scope and stays valid until its JTI is revoked.
    - `PUT /tokens/{token_id}` with `is_active=false` now revokes the token, so the issued bearer stops working immediately. Before, it only hid the token from listings.
    - `PUT /tokens/{token_id}` with `is_active=false` now also requires the `tokens.revoke` permission, in addition to `tokens.update`, because it revokes the token. Callers holding only `tokens.update` get HTTP 403. The built-in `team_admin`, `developer`, `viewer` and `platform_viewer` roles hold both permissions. Other updates still need only `tokens.update`.
    - Deactivation is permanent. `PUT /tokens/{token_id}` with `is_active=true` on a deactivated token returns HTTP 400.
    - `POST /tokens` and `POST /tokens/teams/{team_id}` with `is_active=false` return HTTP 400. Before, they returned a bearer for a token marked inactive.
    - `PUT /tokens/{token_id}` with a `scope` that differs from the issued scope (`server_id`, permissions, IP, time or usage restrictions) returns HTTP 400. Resending the issued scope is accepted. Every scope field, including usage limits, is fixed once issued, held fixed by policy.
    - API tokens deactivated before this change stop working. Authentication now rejects the bearer of any deactivated API token, and migration `8edbbca3e19d` records a revocation for each one. The migration does not undo on downgrade, because that would re-enable those bearers. Deploy the migration and the application together. The backfill does nothing when the token tables are absent. Any client still using the bearer of a deactivated token gets HTTP 401.
    - To reactivate a token or change its scope, create a new token and revoke the old one.

### Documentation

- **Release procedure** ([#7704](https://github.com/IBM/mcp-context-forge/pull/7704)) - Update the release end-to-end test and documentation versioning steps.

- **SigV4 registration** ([#7689](https://github.com/IBM/mcp-context-forge/pull/7689)) - Clarify SigV4 gateway and tool registration.

### Chores

| PR | Description |
|----|-------------|
| [#7755](https://github.com/IBM/mcp-context-forge/pull/7755) | Update UBI 10 base images to the latest builds. |
| [#7695](https://github.com/IBM/mcp-context-forge/pull/7695) | Share one SigV4 redaction-name constant across redaction lists. |
| [#7777](https://github.com/IBM/mcp-context-forge/pull/7777) | Update dependencies and resolve an npm security advisory. |
| [#5935](https://github.com/IBM/mcp-context-forge/pull/5935) | Remove the outdated `tests/compliance` suite. |

## [1.1.2] - MCP Subscriptions, A2A Agent Cards, AWS SigV4, and Security Hardening

### Overview

Release 1.1.2 adds **MCP subscriptions**, **A2A Agent Cards**, **AWS Signature V4 authentication**, and **Redis Cluster support**. It also changes tool response filters to CEL and adds approval for virtual-server OAuth. This section covers **78 PRs merged directly into `main`**.

- **Protocol & Transport** - Modern MCP clients can receive catalog and resource updates. The gateway relays client input requests for prompts and resources.
- **API & Platform** - A2A gains Agent Card fetch and storage, task follow-ups, agent testing, scoped metrics, and virtual-server interfaces.
- **Security & Auth** - SigV4 signs gateway and REST tool requests. Expiring JWS signatures cover propagated identity claims. Virtual-server OAuth requires administrator approval.
- **Operations & Tooling** - Redis Cluster support, upstream session tracing, and startup warnings help operators manage deployments.

### Deprecation Notice

- The Rust MCP and A2A runtime sidecars are removed. Use the Python MCP transport and Python A2A invocation path.

- ValidationMiddleware remains deprecated since 2026-06-11, past its 2026-07-07 sunset. Use endpoint-level Pydantic or protocol-specific validation. See [Deprecations](../docs/docs/deprecations.md).

### Added

#### **Protocol & Transport**

- **`subscriptions/listen` server support** ([#6573](https://github.com/IBM/mcp-context-forge/issues/6573), [#7414](https://github.com/IBM/mcp-context-forge/pull/7414)) - 2026-07-28 clients on streamable HTTP can open a `subscriptions/listen` stream and receive `tools`, `prompts`, and `resources` list-changed events. Each requested kind passes the same token-scope gate as its `*/list` call. Streams end at the token expiry or after `MCP_LISTEN_MAX_LIFETIME_SECONDS` (default `3600`); the gateway sends `notifications/cancelled` naming the listen request, then the completion result. Each worker limits concurrent streams to `MCP_LISTEN_MAX_STREAMS_PER_PRINCIPAL` (default `32`) per authenticated principal and `MCP_LISTEN_MAX_ANONYMOUS_STREAMS` (default `256`, `0` refuses anonymous streams) for all anonymous callers together; a stream past a limit gets `-32603` `Subscription limit reached`. Events cross workers only with `CACHE_TYPE=redis`. `POST /rpc` returns `-32601` for `subscriptions/listen`.

- **Upstream input requests for prompts and resources** ([#7487](https://github.com/IBM/mcp-context-forge/pull/7487)) - Relay requests for client input during `prompts/get` and `resources/read`.

#### **API & Platform**

- **`mcpServerId` in responses** ([#6544](https://github.com/IBM/mcp-context-forge/issues/6544), [#7457](https://github.com/IBM/mcp-context-forge/pull/7457)) - Tool, resource, and prompt records, the MCP-server refresh result, and the impact preview now carry `mcpServerId` next to `gatewayId`. Both keys hold the same value. `gatewayId` stays until a later release announces its removal. A client that rejects unknown response fields must accept `mcpServerId` on `ToolRead`, `ResourceRead`, `PromptRead`, `GatewayRefreshResponse`, and `GatewayImpactPreview`.

- **A2A agent test endpoint** ([#6696](https://github.com/IBM/mcp-context-forge/issues/6696), [#7362](https://github.com/IBM/mcp-context-forge/pull/7362)) - `POST /v1/a2a/{agent_id}/test` sends a test message to an agent and returns `result`, `agent_name`, and `test_timestamp`. It requires `a2a.invoke`. The optional body field `query` sets the message. Failures return 404, 502, 422, or 500 with a `detail` object holding `success`, `error`, `error_type` (`not_found`, `agent_error`, `agent_disabled`, `validation_error`, or `internal_error`), and `agent_id`. The Admin UI test route calls the same `A2AAgentService.test_agent()` method.

- **A2A aggregate metrics endpoint** ([#6697](https://github.com/IBM/mcp-context-forge/issues/6697), [#7363](https://github.com/IBM/mcp-context-forge/pull/7363)) - `GET /v1/a2a/metrics` returns `A2AAgentAggregateMetrics` for the agents the caller can see. It requires `a2a.read`, not `admin.metrics`. `A2AAgentService.aggregate_metrics()` now accepts `user_email` and `token_teams` and counts only visible agents, including disabled ones. The unscoped call used by `GET /v1/metrics` is unchanged. The route returns 404 when `MCPGATEWAY_A2A_METRICS_ENABLED` is `false`. The result can be lower than `a2aAgents` on `GET /v1/metrics`, because an admin context never counts the private agents of other users.

- **A2A agent `skills` field** ([#7349](https://github.com/IBM/mcp-context-forge/issues/7349), [#7433](https://github.com/IBM/mcp-context-forge/pull/7433)) - `A2AAgentCreate`, `A2AAgentUpdate`, and `A2AAgentRead` accept a typed top-level `skills` list. Each skill needs `id`, `name`, `description`, and `tags`; the API rejects a skill without them, markup in `id`, `name`, `description`, and `tags`, duplicate `id` values, more than 100 skills, and deeply nested extra fields. An update that sends only `skills` no longer touches `capabilities`. Agent cards and server cards read `skills` first and fall back to `capabilities["skills"]` for existing agents. Migration `e5a1c7b9d3f2` adds the `a2a_agents.skills` column.

- **A2A Agent Card fetch route** ([#4734](https://github.com/IBM/mcp-context-forge/issues/4734), [#7377](https://github.com/IBM/mcp-context-forge/pull/7377)) - `POST /a2a/fetch-card` (also `/v1/a2a/fetch-card`) fetches an Agent Card from an unregistered endpoint. It tries `/.well-known/agent-card.json`, then `/.well-known/agent.json`, and moves to the second path on any answer that is not a card, a 401/403, or a failed connection. It returns the card normalized to the A2A 1.0 shape, the card as fetched (`rawCard`, omitted when identical to `card`), and a suggested mapping onto `A2AAgentCreate` fields. The route needs `a2a.create` and applies the outbound URL policy with DNS pinning. A failed fetch returns `found: false` with an `outcome` of `no_card` (no card, or an invalid card), `auth_required` (401 or 403, with the `WWW-Authenticate` scheme name) or `unreachable`. A blocked address and a network failure share the identical `unreachable` response. An unsafe `path`, or a `baseUrl` with userinfo, a query or a fragment, returns 422. The card is not stored yet.

- **Continue an A2A task with a follow-up message** ([#6703](https://github.com/IBM/mcp-context-forge/issues/6703), [#7374](https://github.com/IBM/mcp-context-forge/pull/7374)) - `POST /v1/a2a/{agent_id}/tasks/{task_id}/messages` sends a follow-up message, such as the answer to an `input-required` or `auth-required` task. The body holds either `message` (an A2A message object) or `text`. The gateway sets `taskId` and `contextId` from the stored task, sets `role` to the user role, and generates `messageId`. It converts the message for 0.3 and 1.0 agents, and sends it with the normal invoke path. The stored task row takes the state from the agent response, and a `task_continued` event records the previous and new state. The route requires `a2a.invoke` and returns the agent response unchanged. An unknown or invisible task returns 404, a task in a terminal state returns 409, and a message with a different `taskId` or `contextId`, or a role other than the user role, returns 400. The caller must own the agent, as on the cancel route, so a non-owner gets 404. The route writes an audit entry. The `task_continued` event stores the message ID and the kind and length of each part, never the content. `message` accepts only message fields, at most 50 parts, and 65536 characters per text part.

- **Stored A2A Agent Cards** ([#4734](https://github.com/IBM/mcp-context-forge/issues/4734), [#7378](https://github.com/IBM/mcp-context-forge/pull/7378)) - `POST /a2a` accepts an optional `card_url`. The gateway fetches the card itself, sends the registration credentials to the card URL only when it shares an origin with `endpoint_url`, rejects the registration with a specific error when the card is missing, needs credentials, or cannot be reached, and stores the card as fetched in the new `a2a_agent_cards` table, with source URL, detected card version, `ETag`, `Cache-Control` max-age, and fetch time. A card sent by the client is never accepted. `GET /a2a/{agent_id}/stored-card` returns the current stored card to every caller with `a2a.read` who can see the agent, including when the card was fetched with credentials. `POST /a2a/fetch-card` also returns `etag` and `max_age`. Registration without `card_url` is unchanged. Alembic revision `a4c8e2f1b7d9` adds the table.

- **A2A extended Agent Card** ([#4734](https://github.com/IBM/mcp-context-forge/issues/4734), [#7533](https://github.com/IBM/mcp-context-forge/pull/7533)) - When a card declares `capabilities.extendedAgentCard` and credentials are present, `POST /a2a/fetch-card` and `POST /a2a` request the authenticated extended card through the JSON-RPC interface, only when that interface shares an origin with the card URL. `POST /a2a/fetch-card` returns `extendedOutcome`, `extendedCard`, and `extendedAdditions`. A rejected credential fails `POST /a2a` with 400. A returned extended card is stored with `kind` `extended`, and `GET /a2a/{agent_id}/stored-card/extended` returns it to callers with `a2a.update` who own the agent. Alembic revision `7a3a6305ddb6` adds the `kind` column.

- **OAuth for A2A agents** ([#5815](https://github.com/IBM/mcp-context-forge/issues/5815), [#7391](https://github.com/IBM/mcp-context-forge/pull/7391), [#7510](https://github.com/IBM/mcp-context-forge/pull/7510)) - An A2A agent with `auth_type="oauth"` now gets an agent-level `client_credentials` token on invocation. The token request carries the RFC 8707 `resource`: the configured value, else the origin of the agent endpoint. The gateway validates token audience, scopes, and issuer before it forwards the token, with the same rules as gateways, and `OAUTH_REQUIRE_CONFIGURED_RESOURCE` applies. The gateway caches the token per agent and drops it when the agent is deleted, disabled, or enabled. A token failure is not retried for 10 seconds, so an IdP outage costs one retry cycle for all waiting callers. Agent create and update reject an `oauth_config` with a grant type other than `client_credentials`, and validate `token_url` against the outbound URL policy, with a `422`. The Admin UI A2A create and edit forms again offer the **Resource (Audience)** field, and the grant type defaults to Client Credentials.

- **Virtual servers publish A2A interfaces through the API** ([#7028](https://github.com/IBM/mcp-context-forge/issues/7028), [#7438](https://github.com/IBM/mcp-context-forge/pull/7438)) - `POST /v1/virtual-servers` and `PUT /v1/virtual-servers/{server_id}` (and the same handlers on `/servers`) accept an `interfaces` list of at most 10 entries with `protocol`, `binding`, `version`, `tenant`, and `enabled`. `binding` is the agent endpoint URL that cards publish, and the API validates it like `A2AAgentCreate.endpoint_url`, including the SSRF hostname block. `ServerRead` returns the list. A server with an enabled `a2a` interface resolves as an agent. A disabled interface stops the resolution. An update that omits `interfaces` keeps the stored interfaces, and a list replaces them. Interfaces use the permissions and team scoping of the server.

#### **Security & Auth**

- **SigV4 credential hygiene, audit, and access-control tests** ([#7626](https://github.com/IBM/mcp-context-forge/issues/7626), [#6810](https://github.com/IBM/mcp-context-forge/issues/6810), [#7631](https://github.com/IBM/mcp-context-forge/pull/7631)) - ContextForge redacts SigV4 credentials in logs, traces, and SIEM exports, and audits SigV4 registration and rotation.
    - Redaction covers `secret_access_key`, `session_token`, `X-Amz-Security-Token`, `X-Amz-Signature`, and `X-Amz-Credential` in headers, query parameters, request logs, trace payloads, and SIEM events. The `OTEL_REDACT_FIELDS` and `SIEM_EXPORT_REDACT_FIELDS` defaults list these names. An existing explicit setting keeps its value, so add the names to it. SIEM redaction now matches field names without regard to letter case, so a configured name such as `token` also redacts `Token`. The request models of a gateway and a tool no longer print `sigv4_config` in `repr()` or `str()`, so the debug line for a gateway registration no longer shows the secret access key, the session token, or the access key ID. Free-text redaction also removes a SigV4 `Authorization` header value in any parameter order, and the value of `x-amz-signature`, `x-amz-credential`, and `x-amz-security-token` pairs outside a URL.
    - Gateway and tool create and update audit entries carry `sigv4_key_fingerprint`. A credential rotation adds `sigv4_credential_rotated` and `sigv4_previous_key_fingerprint`. A removal, such as a switch to another auth type, adds `sigv4_credential_removed` and `sigv4_previous_key_fingerprint`. A bulk import with `conflict_strategy=update` lists each changed tool as `tool_id`, `name`, and the same fields in the `sigv4_tools` list of the `bulk_update_tools` entry. The fingerprint is the first 12 hex characters of the SHA-256 of the access key ID. The entries never hold the access key ID, the secret, or the session token.
    - Header filtering now removes `X-Amz-Security-Token`, `X-Amz-Signature`, and `X-Amz-Credential` from plugin input. With `ENABLE_SENSITIVE_HEADER_PASSTHROUGH=false`, the default, it also removes them from downstream A2A agent calls, even when a passthrough allowlist names them. Set `ENABLE_SENSITIVE_HEADER_PASSTHROUGH=true` to forward them.
    - ContextForge audits registration and rotation only, not each signed request or health check. No role changes: the `developer` role keeps `gateways.create`, `gateways.update`, `tools.create`, and `tools.update`.
    - Adds deny-path tests for create, update, and the stored-credential handshake, a plaintext-at-rest regression test, a signing p99 benchmark, and live gateway deny tests. See [AWS SigV4 Gateway Authentication](../docs/docs/using/sigv4-gateway-auth.md#security-properties).

- **AWS Signature V4 signing for REST tools** ([#7561](https://github.com/IBM/mcp-context-forge/issues/7561), [#6810](https://github.com/IBM/mcp-context-forge/issues/6810), [#7586](https://github.com/IBM/mcp-context-forge/pull/7586)) - A REST tool accepts `auth_type: "sigv4"`. A standalone tool carries its own `sigv4_config`. A tool under a SigV4 gateway inherits the gateway credential.
    - ContextForge signs the final request, so the body hash covers the exact bytes sent and URL templates are substituted first. The tool `sigv4_config` takes precedence over the gateway one.
    - `unsigned_payload: true` in `sigv4_config` sends `UNSIGNED-PAYLOAD` for services that accept it. After an HTTP 401, the request is signed again once. A 403 is not retried.
    - The tool `sigv4_config` is stored encrypted and read back masked. A masked value on update keeps the stored secret. Export skips SigV4 tools.
    - A tool inherits a gateway credential only when the caller owns the gateway, holds the team owner role for it, or is a platform admin. A public gateway does not grant its credential.
    - The check fails closed without a caller identity. An unknown gateway and a hidden gateway return the same error. Bulk registration applies the check to each inheriting tool.
    - Both sends of a 401 re-sign share the tool timeout. The downgrade of `f6b8d3e1a5c2` disables tools with `auth_type: "sigv4"` and clears their `auth_type` before it drops the column.
    - A gateway `sigv4_config` rejects `unsigned_payload` with HTTP 422. A tool with `auth_type: "sigv4"` rejects a presigned URL.
    - Behavior change for gateways: a masked `secret_access_key` with no stored secret now fails with HTTP 400. Before, the gateway stored nothing.
    - A new migration, `f6b8d3e1a5c2`, adds the `tools.sigv4_config` column. See [AWS SigV4 Gateway Authentication](../docs/docs/using/sigv4-gateway-auth.md#sign-rest-tool-calls).

- **AWS Signature V4 gateway authentication** ([#6810](https://github.com/IBM/mcp-context-forge/issues/6810), [#6408](https://github.com/IBM/mcp-context-forge/issues/6408), [#7522](https://github.com/IBM/mcp-context-forge/pull/7522)) - A gateway accepts `auth_type: "sigv4"` with a `sigv4_config` object (`access_key_id`, `secret_access_key`, optional `session_token`, `region`, `service`). ContextForge signs each upstream request for SSE and StreamableHTTP gateways, including session traffic, tool discovery, and health checks. The `secret_access_key` and `session_token` fields are encrypted at rest and masked in API responses. An update that changes `sigv4_config` evicts pooled upstream sessions. An inbound `Authorization` header never overrides the signature. Adds migration `e5a7c2d9b4f1`.
    - Register a SigV4 gateway with `POST /gateways`. Set `auth_type` to `sigv4` and add a `sigv4_config` object. Use the API, not the Admin UI. See [AWS SigV4 Gateway Authentication](../docs/docs/using/sigv4-gateway-auth.md).

      ```bash
      curl -sS -X POST "$GW/gateways" \
        -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
        -d '{
          "name": "aws-lambda-sigv4",
          "url": "https://<id>.lambda-url.<region>.on.aws/mcp",
          "transport": "STREAMABLEHTTP",
          "auth_type": "sigv4",
          "sigv4_config": {
            "access_key_id": "<access-key-id>",
            "secret_access_key": "<secret-access-key>",
            "session_token": "<optional, temporary credentials only>",
            "region": "<region>",
            "service": "<service, for example lambda or execute-api>"
          }
        }'
      ```

    - `transport` is `STREAMABLEHTTP` or `SSE`. `region` and `service` use lowercase letters, digits, and hyphens. `sigv4_config` rejects unknown keys.
    - Registration signs the initialize call and tool discovery. An upstream 401 or 403 fails registration with `GatewayCredentialError`, and no gateway is saved.
    - Rotate credentials with `PUT /gateways/{id}` and a new `sigv4_config`. Send the masked value as `secret_access_key` to keep the stored secret. The update evicts pooled upstream sessions.
    - No new environment variable is needed. The gateway encrypts `secret_access_key` and `session_token` with `AUTH_ENCRYPTION_SECRET`.

    - Limits: the gateway stores static credentials and does not refresh an expired STS session token. The Admin UI edit form keeps the stored SigV4 settings when you save but cannot change them. Export skips SigV4 gateways, so signing credentials never reach an export file. The modern listener skips SigV4 gateways, so they get no list-changed push events.

- **OAuth access token retrieval** ([#6966](https://github.com/IBM/mcp-context-forge/issues/6966), [#7381](https://github.com/IBM/mcp-context-forge/pull/7381)) - `GET /oauth/token/{gateway_id}` returns the caller's own access token and requires `gateways.token_read`. `OAUTH_TOKEN_RETRIEVAL_ENABLED` defaults to `false`. `OAUTH_TOKEN_REFRESH_THRESHOLD_SECONDS` controls refresh timing, defaults to `600`, and accepts `0`–`3600`. The response excludes refresh tokens. A disabled endpoint returns 404.

- **Per-provider CA bundle for SSO/OIDC** ([#4026](https://github.com/IBM/mcp-context-forge/issues/4026), [#7558](https://github.com/IBM/mcp-context-forge/pull/7558)) - An SSO provider accepts an optional `ca_certificate` (PEM, at most 65536 characters). Set it on `POST /auth/sso/admin/providers` or `PUT /auth/sso/admin/providers/{id}`. The gateway trusts that CA, plus the system store, for requests to that provider. This covers OIDC discovery, token exchange, userinfo, JWKS, and external-IdP bearer-token verification. An invalid PEM returns 400 with the reason. An empty string on update clears the CA. A provider with a CA stays verified when `SKIP_SSL_VERIFY=true`. The gateway logs each CA change with the SHA-256 fingerprint, never the PEM. Metadata and JWKS caches key on the CA, so providers never share trust. A CA change drops the old cache entries. `mcpgateway/services/oidc_tls.py` now owns all SSO/OIDC TLS decisions, and a guard test fails if SSO or OIDC code builds its own `httpx` client. The Admin UI has no field for the CA yet. Adds migration `a7c3e9d1b5f2`.

- **OAuth client metadata** ([#7443](https://github.com/IBM/mcp-context-forge/pull/7443)) - Prefer Client ID Metadata Documents over Dynamic Client Registration when supported.

#### **Operations & Tooling**

- **Redis Cluster mode** ([#6490](https://github.com/IBM/mcp-context-forge/issues/6490), [#7559](https://github.com/IBM/mcp-context-forge/pull/7559)) - Set `REDIS_CLUSTER_MODE=true` to make the shared Redis client a `redis.asyncio.RedisCluster`, which follows `MOVED` and `ASK` redirects. The default is `false`. Cluster mode accepts only database 0 in `REDIS_URL`; any other value fails at startup. Clients that do not use the shared factory stay standalone. See [Redis Cluster Mode](../docs/docs/manage/scale.md#redis-cluster-mode).

- **Persistent upstream MCP session tracing** ([#7454](https://github.com/IBM/mcp-context-forge/pull/7454)) - Trace persistent MCP sessions to upstream servers.

- **Environment variable warnings** ([#7585](https://github.com/IBM/mcp-context-forge/pull/7585)) - Warn at startup when the environment sets deprecated or removed variables.

### Changed

- **Team-management authorization** ([#7593](https://github.com/IBM/mcp-context-forge/pull/7593)) - Protected team-management operations require a token that includes the target team and the required RBAC permissions. A personal-team token does not authorize management of other teams. For automation, create the token with the target `team_id`.
    - Admin UI edit, update, and delete require team ownership or platform-administrator permission. Platform-administrator permission also controls the member-limit exemption, matching REST behavior.
    - Requester cancellation requires the caller's pending request and matching URL team. An unavailable request returns `404` instead of `400`.
    - Invitation cancellation returns the same generic `404` for missing and out-of-scope invitations. Existing authentication and action-permission denials remain unchanged.

- **A2A agents with `auth_type="oauth"` need `client_credentials`** ([#5815](https://github.com/IBM/mcp-context-forge/issues/5815)) - Before this change the gateway ignored `oauth_config` and called these agents without credentials. Now it requests a token for every call. An agent with another grant type, or with an empty `oauth_config`, fails at invocation with an error instead of getting an anonymous `200`. A `passthrough_headers` entry for `Authorization` no longer reaches the agent: the minted token replaces it. Each configured `token_url` now receives outbound requests with the client secret. **Upgrade:** before you upgrade, list the affected agents with `SELECT id, name FROM a2a_agents WHERE auth_type = 'oauth' AND (oauth_config IS NULL OR CAST(oauth_config AS TEXT) IN ('null', '{}') OR (CAST(oauth_config AS TEXT) LIKE '%"grant_type"%' AND CAST(oauth_config AS TEXT) NOT LIKE '%"client_credentials"%'));`. Change each agent to `client_credentials`, or set its `auth_type` to `none`. Editing an agent that has another grant type fails with a `422` until you change the grant. An update that changes `oauth_config.token_url` must also send the client secret; a masked placeholder is refused with `400`, so the stored secret never goes to a new host. Registration also needs a `token_url` host that the gateway can resolve; an unresolvable host returns `422` when `SSRF_DNS_FAIL_CLOSED` is on.

- **`X-Forwarded-For` and `X-Forwarded-Proto` are trusted only from configured proxies** ([#7555](https://github.com/IBM/mcp-context-forge/pull/7555)) - The gateway sets the request client address and `request.url` scheme from `X-Forwarded-For` and `X-Forwarded-Proto` only for peers listed in the new `FORWARDED_ALLOW_IPS` setting. The default is `127.0.0.1,::1`, the same as uvicorn and gunicorn. Requests from other peers use the socket address and scheme for token IP restrictions, rate limits, and login and admin audit records. `X-Forwarded-Host` handling (`ForwardedHostMiddleware`) does not use `FORWARDED_ALLOW_IPS`. `run-gunicorn.sh` no longer passes `--forwarded-allow-ips="*"`. The login, admin, metadata, rate-limit and header-size helpers no longer read `X-Forwarded-For` or `X-Real-IP` directly, including when `TRUST_PROXY_AUTH` is set.
    - Behind a proxy that is not on loopback, set `FORWARDED_ALLOW_IPS` to the proxy address range. Otherwise client IPs show as the proxy address, so all clients share one per-IP rate-limit bucket, and `request.url` uses `http`.
    - The bundled Docker Compose stack defaults to loopback plus the RFC 1918 ranges, so every peer in those ranges is a trusted proxy. Narrow the value to the proxy address range. When you publish port 4444 directly, set it to `127.0.0.1,::1`.
    - The Helm chart defaults to loopback only. Set `mcpContextForge.config.FORWARDED_ALLOW_IPS` to the ingress or proxy CIDR to keep client IPs.

- **Per-resource subscriptions on `subscriptions/listen`** ([#6644](https://github.com/IBM/mcp-context-forge/issues/6644)) - A 2026-07-28 listen request can name resource URIs in `resourceSubscriptions`. The ack lists the URIs the caller can see that come from an enabled upstream server a standing stream can reach (not SSE, OAuth, query-parameter auth, private CA, or mTLS); they need `resources.read`. On `/servers/{id}/mcp` the resource must belong to that virtual server. An upstream `notifications/resources/updated` reaches the stream with the URI and the subscription ID in `_meta`. The worker that holds the stream keeps one shared upstream listen per server and URI, at most 256 per worker. A stream gets updates only from the upstream servers it was granted, even when two servers share a URI. One request considers at most 64 distinct URIs. 2026-07-28 capabilities advertise `resources.subscribe`.

- **Health-check and auto-refresh jitter** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - Health-loop ticks are now up to 10% shorter than the configured interval. Scheduled gateway auto-refresh can run up to 10% before its interval, and never later. The jitter keeps workers and gateways from refreshing in lockstep.

- **Failed auto-refresh backs off** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - A failed scheduled gateway auto-refresh now backs off exponentially, capped at the gateway's refresh interval. Before, the gateway retried on every health-loop tick.

- **Modern listeners run on the primary worker** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - With `GATEWAY_MODERN_LISTENERS_ENABLED=true`, only the primary worker holds `subscriptions/listen` streams to upstream servers. `PRIMARY_WORKER_ELECTION_BACKEND=filelock` elects one primary per host or pod. `PRIMARY_WORKER_ELECTION_BACKEND=redis` elects one primary per cluster.

- **Provider relinking requires a verified-email claim** ([#7564](https://github.com/IBM/mcp-context-forge/pull/7564)) - With `SSO_ALLOW_PROVIDER_LINKING=true`, the gateway rebinds an account to a different SSO provider only when that provider sends an explicit verified-email claim. Before, a login without the claim also relinked. GitHub and most Entra ID tenants send no claim, so relinking to them is now refused; ADFS identities count as verified. Sign-in through the account's own provider does not change. The gateway log records each refusal. See [SSO](../docs/docs/manage/sso.md).

- **Upstream elicitation capabilities** ([#7488](https://github.com/IBM/mcp-context-forge/pull/7488)) - Advertise the caller's elicitation support to upstream servers. Refuse undeclared input requests.

- **Canonical user identity** ([#6726](https://github.com/IBM/mcp-context-forge/pull/6726), [#6728](https://github.com/IBM/mcp-context-forge/pull/6728), [#6730](https://github.com/IBM/mcp-context-forge/pull/6730), [#6731](https://github.com/IBM/mcp-context-forge/pull/6731), [#7508](https://github.com/IBM/mcp-context-forge/pull/7508), [#6733](https://github.com/IBM/mcp-context-forge/pull/6733)) - Use the canonical user ID in authentication, RBAC, audit records, observability, and session team resolution. Key authentication caches by user ID and mode.

- **Unified configuration** ([#7576](https://github.com/IBM/mcp-context-forge/pull/7576)) - Organize settings into configuration sections and share settings across gateway components and CLI entry points.

### Removed

- **Remaining Rust sidecar code and configuration** ([#7449](https://github.com/IBM/mcp-context-forge/pull/7449)) - Remove the remaining internal runtime routes and sidecar deployment configuration. Preserve session affinity for the Python transport.

### Breaking Changes

- **Admin config endpoint masks all connection URLs** ([#7527](https://github.com/IBM/mcp-context-forge/pull/7527)) - `GET /admin/config/settings` now returns `settings.masked_auth_value` (`*****`) for any non-empty `database_url` or `redis_url`. Previously, URLs without credentials (such as default `sqlite:///./mcp.db` or `redis://localhost:6379/0`) appeared in cleartext. Clients and operators can no longer inspect backend hostnames or database types through this endpoint.

- **Virtual-server OAuth requires administrator approval** ([#7641](https://github.com/IBM/mcp-context-forge/pull/7641)) - Only unrestricted platform administrators can submit
  `oauth_enabled` or `oauth_config`. Non-admin clients must omit both fields, including unchanged values and defaults,
  or receive HTTP 403. Migration `b7e291a4c630` marks existing configurations unapproved while retaining their settings.
  Tokens from a pending server issuer receive HTTP 503. Protected-resource metadata excludes pending issuers.
  Deploy the migration and application together. Restart all workers to stop existing authenticated streams.
  Review each issuer with unrestricted administrator credentials, then approve the reviewed server version through
  `POST /servers/{server_id}/oauth/approve` or the Admin UI review action. Unrelated edits do not approve settings.
  See [OAuth approval and upgrade steps](../docs/docs/manage/sso.md#virtual-server-oauth-approval-and-upgrades).

- **disabled A2A returns one typed 404, and `/auth/email/me` reports feature flags** ([#6698](https://github.com/IBM/mcp-context-forge/issues/6698), [#7368](https://github.com/IBM/mcp-context-forge/pull/7368)) - With `MCPGATEWAY_A2A_ENABLED=false`, every A2A route returns 404 with `{"detail": {"error": "a2a_disabled", "message": "A2A is disabled on this gateway"}}`. Before, `/a2a/*` and `/v1/a2a/*` returned a generic 404 because the router was not mounted. The router is now always mounted behind a dependency that runs after authentication, and OpenAPI omits its operations when A2A is off. The admin routes `GET /admin/a2a`, `GET /admin/a2a/{agent_id}`, `/admin/a2a/ids`, `/admin/a2a/search`, `/admin/a2a/partial`, `POST /admin/a2a`, `POST /admin/a2a/{agent_id}/edit`, `/admin/a2a/plugin-bindings*`, and `POST /admin/a2a/{agent_id}/test`, and `POST /metrics/reset` for entity `a2a`, return the same response. They returned an empty page, 500, 200, 403 with `success: false`, 403 with `success: false`, and 400 with "A2A features are disabled" before. The admin state and delete form routes still redirect to the A2A tab. Token scoping now lets any token read `GET /auth/email/me`. That route adds `features`, for example `{"a2a": true}`, so any authenticated user can read whether A2A is enabled. A disabled-metrics reset still returns 400, now with the message "A2A metrics are disabled".

- **tool response filters are CEL expressions, not jq** ([#6899](https://github.com/IBM/mcp-context-forge/issues/6899), [#7562](https://github.com/IBM/mcp-context-forge/pull/7562)) - `jsonpath_filter` is now a CEL expression. It sees the tool response as `response` and returns any JSON value, for example `response.items.map(i, i.name)`. Filters run in their own forked sandbox under `CEL_FILTER_TIMEOUT_SECONDS` (default 2.0) and `CEL_FILTER_WORKERS`, separate from the policy pool. jq is no longer called, and the `JQ_FILTER_*` settings are deprecated and ignored until #6900 removes them. A filter that starts with `.` or `$` is rejected on create, update and import with "jq or JSONPath filter, which is no longer supported". A filter that does not compile, or names anything other than `response`, is rejected with `jsonpath_filter is not a valid CEL expression`. Migration `f2c3d4e5a6b7` rewrites stored jq filters of the shapes `.`, `.a.b`, `.[0]`, `.items[]` and `.items[].name` into CEL. It keeps jq's list wrapping, so `.a` becomes `[response.a]` and a migrated tool answers as before. Downgrading restores those jq filters. Any other stored filter is listed in a migration warning and left as stored. Its tool returns an error result on every call until the filter is rewritten. Find them before upgrading with `SELECT id, name, jsonpath_filter FROM tools WHERE jsonpath_filter <> '' AND jsonpath_filter NOT LIKE 'response%' AND jsonpath_filter NOT LIKE '[response%'`. jq filters that parse JSON held in a text block, such as `.[0].text | fromjson | .a`, have no CEL equivalent, because CEL has no JSON parser. A missing field, and `.[]` over an object, now return an error result instead of jq's `[null]` or the object's values. On the MCP path a filter replaces the whole response, structured content included. A filter result that is not a list of content blocks reaches an MCP client as one text block holding its JSON. Response filters and tool validation policies may use the CEL comprehension macros `map`, `filter`, `exists`, `exists_one` and `all`.

- **platform administration permissions are global-only** ([#7554](https://github.com/IBM/mcp-context-forge/pull/7554)) - `admin.user_management`, `admin.security_audit` and `admin.sso_providers:*` now come only from global or personal roles. A team-scoped grant of these permissions no longer takes effect on any route. **Migration:** move these grants to a global-scope role. See [RBAC](../docs/docs/manage/rbac.md).

- **a password change revokes all API tokens of the user** ([#7632](https://github.com/IBM/mcp-context-forge/pull/7632)) - A password reset, a password change, and an admin password reset now revoke every active API token of that user. Session tokens issued before the change are rejected. Automation that uses these tokens fails with `401` until you create new tokens. `PASSWORD_RESET_INVALIDATE_SESSIONS` controls both actions and defaults to `true`. Set it to `false` to disable the session check and the API token revocation. See [Configuration](../docs/docs/manage/configuration.md).

### Security

- **Identity claim signing covers every claim** ([#7625](https://github.com/IBM/mcp-context-forge/pull/7625)) - With `IDENTITY_SIGN_CLAIMS=true`, `X-Forwarded-User-Claims-Signature` and `_meta.user.claims_signature` now carry an HS256 JWS over all propagated identity claims, including the admin flag, teams, roles, groups, and delegation chain. The token has `iss`, `aud` (target gateway id), a 60-second `exp`, and a `jti`. Signing requires a dedicated `IDENTITY_CLAIMS_SECRET`; the gateway no longer falls back to `JWT_SECRET_KEY` and refuses to start without the secret or with a secret equal to `JWT_SECRET_KEY`. **Breaking:** upstream verifiers of the old hex HMAC must switch to JWS verification. See [Identity Propagation](../docs/docs/manage/identity-propagation.md#claim-signing). If an earlier deployment ran with signing on and no `IDENTITY_CLAIMS_SECRET`, rotate `JWT_SECRET_KEY`.

- **Elicitation session ownership** ([#7553](https://github.com/IBM/mcp-context-forge/pull/7553)) - Restrict `elicitation/create` to sessions owned by the caller.

- **Scoped tokens on import and export** ([#7552](https://github.com/IBM/mcp-context-forge/pull/7552)) - Apply route scope checks to configuration import and export.

- **Selective export authorization** ([#7633](https://github.com/IBM/mcp-context-forge/pull/7633)) - Apply visibility checks when resolving items for selective export.

- **Outbound MCP connections in LLM Chat** ([#7658](https://github.com/IBM/mcp-context-forge/pull/7658)) - Apply outbound URL checks and DNS pinning to MCP connections from LLM Chat.

### Fixed

- **An A2A agent on a virtual server exposes its tool** ([#7672](https://github.com/IBM/mcp-context-forge/issues/7672)) - Adding an A2A agent to a virtual server now also adds the tool derived from the agent (`a2a_{slug}`), so the server lists it and MCP clients can call it. Before, only `server_a2a_association` changed, and the server listed no tool for the agent. A `PUT` that replaces `associated_tools` without the derived tool no longer detaches it. This includes a client that sends back the `associated_tools` of a read, where a disabled derived tool is hidden. A `PUT` that removes an agent also removes its derived tool, even when the same request lists that tool in `associated_tools`. Another agent on the server that uses the same tool keeps it attached. A tool that an operator attached by hand and that belongs to a removed agent leaves with the agent. A `PUT` that changes `associated_tools` or `associated_a2a_agents` attaches the derived tool of each remaining agent again, including one that the Admin UI form cleared. A `PUT` that changes neither field leaves the tools unchanged. Each attach and detach logs one INFO line. A caller can attach only the agents that the caller can see. `POST /servers` and `PUT /servers/{id}` return 400 for an agent ID that is missing or not visible to the caller, with the same message for both. An agent that is already attached stays allowed. `A2AAgentRead` gains `tool_id`. It is empty when registration did not create a tool.
- **Anthropic requests omit the provider default temperature** ([#7385](https://github.com/IBM/mcp-context-forge/issues/7385)) - A chat completion to an Anthropic provider that does not set `temperature` no longer receives the provider-wide `default_temperature`; current Claude models (Opus 4.7+, Sonnet 5, Haiku 5.5) reject a non-default value with HTTP 400. An explicit client `temperature` is still forwarded.

- **Cancelled tool calls are no longer recorded as failures** ([#6646](https://github.com/IBM/mcp-context-forge/issues/6646), [#7530](https://github.com/IBM/mcp-context-forge/pull/7530)) - A tool call cancelled with no known failure, for example a client disconnect or `notifications/cancelled`, now logs `Tool '<name>' invocation cancelled` at INFO instead of an ERROR failure. Its `tool.invoke` database span ends with status `cancelled`, and it records no tool or server execution metric. Known failures, such as timeouts, upstream error results, and exceptions, keep the ERROR log, the `error` span status, and the failure metric, even when a cancel arrives later, for example during a plugin retry backoff or the timeout post-invoke hook. The OpenTelemetry `tool.invoke` span of a cancelled call ends with status OK, not ERROR, and gains a `cancelled` attribute. A cancel after a known failure keeps the ERROR status. A client disconnect cancels a running tool call only on `/rpc`, SSE `/message`, `/mcp` SSE streams (requests with a progress token), and stateful `/mcp` sessions (`notifications/cancelled`). On default `/mcp` (JSON responses, stateless), a disconnect does not cancel the call, so the call records its real outcome.

- **Auto-refresh reports the authorization_code gateways it cannot refresh** ([#7015](https://github.com/IBM/mcp-context-forge/issues/7015), [#7327](https://github.com/IBM/mcp-context-forge/pull/7327)) - With `AUTO_REFRESH_SERVERS` enabled, background refresh now skips an OAuth `authorization_code` gateway when the health check has no stored user token for it, and logs once per gateway at `info`: "Auto-refresh skipped for gateway <name>: authorization_code servers require a manual refresh". Before, the refresh fetched nothing and logged nothing, so the gateway's catalog went stale without a signal. The notice shows at `LOG_LEVEL=INFO` and repeats if the token is lost again after it was available. Gateways where the health check finds a stored token still refresh.

- **Terminal task states are recognised in both spellings** ([#6703](https://github.com/IBM/mcp-context-forge/issues/6703)) - `rejected` and the `TASK_STATE_*` spellings now count as terminal. `upsert_task` sets `completed_at` for them, and `cancel_task` returns such a task unchanged instead of moving it to `canceled`.

- **Gateway `refresh_interval_seconds` is persisted** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - Gateway create and update now store `refresh_interval_seconds`. Before, the API accepted the field and ignored it. Gateways with the field set now refresh on that schedule.

- **Stale catalog lists after writes** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - Resource, prompt, and server create, gateway update, delete, and ownership transfer, import team assignment, and gRPC service tool changes now invalidate the registry cache. Before, lists stayed stale for up to the cache TTL.

- **Debounced upstream `list_changed` no longer dropped** ([#6571](https://github.com/IBM/mcp-context-forge/issues/6571)) - An upstream `list_changed` notification inside the 5-second debounce window now schedules one trailing refresh. Before, the gateway dropped the notification and missed the change.

- **Team scope in audit records** ([#7212](https://github.com/IBM/mcp-context-forge/pull/7212)) - Use the persisted resource team for team-scoped audit events.

- **OAuth token issuer behind a gateway authorization server** ([#7519](https://github.com/IBM/mcp-context-forge/pull/7519)) - Support `token_issuer` for tokens signed by an external identity provider.

- **OAuth authorization flow** ([#7526](https://github.com/IBM/mcp-context-forge/pull/7526)) - Improve validation during the authorization flow.

- **A2A cache invalidation** ([#5912](https://github.com/IBM/mcp-context-forge/pull/5912)) - Supervise scheduled cache-invalidation tasks.

- **A2A invocation metrics** ([#7405](https://github.com/IBM/mcp-context-forge/pull/7405)) - Record JSON-RPC error responses as failed invocations.

- **A2A 0.3 task states** ([#7125](https://github.com/IBM/mcp-context-forge/pull/7125)) - Use hyphenated state names for tasks that require input or authentication.

- **A2A protocol binding** ([#7516](https://github.com/IBM/mcp-context-forge/pull/7516)) - Store the protocol binding and use it for agent requests.

- **Catalog OAuth defaults** ([#7470](https://github.com/IBM/mcp-context-forge/pull/7470)) - Preserve catalog OAuth defaults when registering a gateway.

### Documentation

- **Documentation style and secret scan findings** ([#7548](https://github.com/IBM/mcp-context-forge/pull/7548)) - Apply ASD-STE100 guidance and resolve documentation secret scan findings.

- **Contributor guidance** ([#7547](https://github.com/IBM/mcp-context-forge/pull/7547)) - Move task-specific contributor guidance into skills.

- **Documentation dependencies** ([#7598](https://github.com/IBM/mcp-context-forge/pull/7598)) - Move documentation dependency declarations into `pyproject.toml`.

### Testing

- **Application assembly tests** ([#7234](https://github.com/IBM/mcp-context-forge/pull/7234)) - Call assembly functions directly in tests that previously reloaded modules.

- **Unit tests in CI** ([#7563](https://github.com/IBM/mcp-context-forge/pull/7563)) - Reduce unit test runtime in CI.

- **Modern protocol benchmark** ([#7597](https://github.com/IBM/mcp-context-forge/pull/7597)) - Align the tool benchmark with a stateless gateway.

### Chores

| PR | Description |
|----|-------------|
| [#7504](https://github.com/IBM/mcp-context-forge/pull/7504) | Update the Web UI container image. |
| [#7506](https://github.com/IBM/mcp-context-forge/pull/7506) | Audit unaudited secret scan findings. |
| [#7480](https://github.com/IBM/mcp-context-forge/pull/7480) | Prevent pre-commit from changing the merged secret baseline. |
| [#7515](https://github.com/IBM/mcp-context-forge/pull/7515) | Add manual Web UI lint runs and use `actions/setup-node`. |
| [#7528](https://github.com/IBM/mcp-context-forge/pull/7528) | Update pinned UBI 10 image tags. |
| [#7531](https://github.com/IBM/mcp-context-forge/pull/7531) | Temporarily suppress `krb5-libs` scan findings pending a base image update. |
| [#7534](https://github.com/IBM/mcp-context-forge/pull/7534) | Update UBI 10 images. |
| [#7535](https://github.com/IBM/mcp-context-forge/pull/7535) | Update dependencies to address security findings. |
| [#7458](https://github.com/IBM/mcp-context-forge/pull/7458) | Remove obsolete Go license scanning. |
| [#6892](https://github.com/IBM/mcp-context-forge/pull/6892) | Adopt GitHub Issue Types in issue templates. |
| [#7556](https://github.com/IBM/mcp-context-forge/pull/7556) | Use `actions/setup-node` in lint and test workflows. |
| [#7520](https://github.com/IBM/mcp-context-forge/pull/7520) | Stage the refreshed secret baseline after rebase and install hooks with `prek`. |
| [#7578](https://github.com/IBM/mcp-context-forge/pull/7578) | Exclude contributor skills from the source distribution. |
| [#7580](https://github.com/IBM/mcp-context-forge/pull/7580) | Allowlist token-type URNs in the Admin UI template and refresh the secret baseline. |
| [#7582](https://github.com/IBM/mcp-context-forge/pull/7582) | Remove secret placeholders from `.env.example`. |
| [#7646](https://github.com/IBM/mcp-context-forge/pull/7646) | Update Python, Node.js, and UBI container dependencies. |
| [#7587](https://github.com/IBM/mcp-context-forge/pull/7587) | Remove the `krb5-libs` exceptions from Grype. |


## [1.1.1] - 2026-11-10 - Token Exchange Delegation, CEL Tool Validation, A2A v1 Routes, and Security Hardening

### Overview

Release 1.1.1 delivers **token exchange delegation and Admin UI support**, **CEL tool validation policies**, **A2A `/v1` task and agent card routes**, and **upstream progress relay to modern clients**. It also hardens ownership, OAuth discovery, credential masking, and token scoping, and it completes the removal of the repository-owned Rust runtime. This release consolidates **72 PRs** across:

- **Protocol & Transport** - Modern clients receive relayed upstream progress, and federated pagination results are deduplicated.
- **Security & Auth** - Added token exchange delegation, CEL tool validation policies, bearer-token precedence over auth cookies, create-time ownership derivation, issuer-scoped OAuth endpoint validation, credential masking, and removal of the emSign/eMudhra CA roots.
- **API & Platform** - Added `/v1` A2A task, push notification config, and agent card routes, A2A 1.0 agent cards, `mcp_server_id` and `virtual_server` aliases, and `server_id` on tool preview.
- **Operations & Tooling** - Added an Admin UI deprecation notice, dataplane publishing on control-plane changes, `prek`-based pre-commit hooks, and removal of the Rust build, CI, and benchmark infrastructure.
- **Testing** - Stabilised sandbox worker startup and the OTEL and A2A test suites, and split `main.py` startup helpers for direct test invocation.

### Added

#### **Protocol & Transport**

- **Progress for modern requests in JSON mode** ([#6647](https://github.com/IBM/mcp-context-forge/issues/6647), [#6648](https://github.com/IBM/mcp-context-forge/issues/6648), [#7270](https://github.com/IBM/mcp-context-forge/pull/7270)) - With `JSON_RESPONSE_ENABLED=true`, a 2026-07-28 request that carries `_meta.progressToken` and accepts `text/event-stream` may get a `text/event-stream` response once progress is sent or after 15 s without a response; a request that finishes earlier without progress gets JSON. On that stream, errors arrive as JSON-RPC errors with HTTP 200, and closing the stream cancels the request. Legacy clients see no change. The gateway now relays upstream progress to modern clients on `resources/read` and `prompts/get` ([#6648](https://github.com/IBM/mcp-context-forge/issues/6648)), `completion/complete`, and direct-proxy `tools/call`. The gateway no longer forwards the client `progressToken` upstream on `resources/read`, `prompts/get`, and `completion/complete`, including legacy and `/rpc` completion. A retried upstream resource read sends no progress callback, so progress values never restart.

- **Server instructions in the handshake** ([#4693](https://github.com/IBM/mcp-context-forge/issues/4693), [#7254](https://github.com/IBM/mcp-context-forge/pull/7254)) - A virtual server now sends `instructions` in its handshake answer for both `initialize` (`2025-11-25`) and `server/discover` (`2026-07-28`). When a virtual server uses tools from exactly one upstream server, the gateway sends that server's `instructions`, stored on `Gateway.upstream_instructions` at connect time and at each refresh. An operator can set `Server.instructions` through the REST API (`ServerCreate`, `ServerUpdate`) and the Admin UI. `null` selects the single-upstream rule, and an empty string sends no `instructions`. A server with tools from several upstream servers and no operator text sends the gateway default text. Two idempotent Alembic migrations add the columns. Merging instructions from several upstream servers remains open under #4693.

#### **API & Platform**

- **Product-terminology request aliases for `gateway_id` and the virtual-server `server` body key** ([#6544](https://github.com/IBM/mcp-context-forge/issues/6544), [#7179](https://github.com/IBM/mcp-context-forge/pull/7179)) - Tool, resource, and prompt create/update bodies, and the gateway/MCP-server handshake test request, now also accept `mcp_server_id` as an alias of `gateway_id` ("MCP server" is the product term for what the code calls a "gateway"). The tool, resource, and prompt list endpoints and `GET /v1/search` accept `mcp_server_id` as a query alias of `gateway_id`. `POST /servers` and `POST /v1/virtual-servers` also accept a top-level `virtual_server` key as an alias of `server`. Sending two spellings with different values returns 422. Existing field names and body keys keep working, OpenAPI property names are unchanged, and responses keep the existing key names. In OpenAPI, the `Body_create_server_*` request components are replaced by `ServerCreateRequest`. Output-side aliasing, RBAC permission strings, audit `resource_type` values, and config names remain tracked under #6544.
- **A2A task and push notification config routes** ([#6702](https://github.com/IBM/mcp-context-forge/issues/6702), [#7372](https://github.com/IBM/mcp-context-forge/pull/7372)) - Clients can now read and manage A2A task data through `/v1/a2a/{agent_id}/tasks`. `GET` lists tasks with `pageSize`, `pageToken`, and `nextPageToken` pagination, `GET .../{task_id}` returns one task, and `POST .../{task_id}/cancel` cancels it. `POST`, `GET`, and `DELETE` on `.../{task_id}/pushNotificationConfigs` manage push notification configs. Reads require `a2a.read`, cancel requires `a2a.invoke`, and config writes require `a2a.update`. Routes apply the same team and visibility scoping as the internal handlers, and return 404 for tasks the caller cannot see. Responses never include `auth_token`. The `/_internal/a2a/*` routes are unchanged.
- **Public A2A agent card lookup** ([#6700](https://github.com/IBM/mcp-context-forge/issues/6700), [#7182](https://github.com/IBM/mcp-context-forge/pull/7182)) - Added `GET /v1/a2a/{agent_id}/card`, gated on `a2a.read`. The route resolves a standalone A2A agent's card first, then falls back to a virtual server exposing an A2A interface. Previously the card was reachable only from the internal Rust-sidecar route.
- **`server_id` on tool preview** ([#7249](https://github.com/IBM/mcp-context-forge/pull/7249)) - `ToolPreviewRequest` accepts an optional `server_id`. The gateway verifies that the caller can access the virtual server, then considers only the tools attached to it. Preview without `server_id` keeps the global behavior.
- **Post-authorization validation of stored OAuth connections** ([#7314](https://github.com/IBM/mcp-context-forge/issues/7314), [#7343](https://github.com/IBM/mcp-context-forge/pull/7343)) - `POST /v1/mcp-servers/test-handshake` accepts `validation_mode=post_authorization`. The mode checks that the caller's stored OAuth token permits a live `tools/list` request on an enabled `authorization_code` gateway. It requires `gateways.read` and `gateways.update`, rejects caller-supplied credential overrides, and reads the stored token without refresh or persistence. The response reports separate token, negotiation, and listing outcomes within a shared ten-second deadline.
- **Dataplane publishing on control-plane changes** ([#5578](https://github.com/IBM/mcp-context-forge/issues/5578), [#5580](https://github.com/IBM/mcp-context-forge/issues/5580), [#6994](https://github.com/IBM/mcp-context-forge/pull/6994), [#6979](https://github.com/IBM/mcp-context-forge/pull/6979)) - Changes to virtual servers, tools, resources, prompts, gateways, users, and teams now notify the dataplane publisher. The publisher wakes on these events and publishes to Redis sooner. It uses a lock so that several instances can run. Published routes exclude gateways owned by inactive users.
- **OAuth completion signal to the parent app** ([#7185](https://github.com/IBM/mcp-context-forge/pull/7185)) - After the OAuth callback page fetches tools for a gateway, it posts an `oauth_callback` message with `status`, `gatewayId`, and `gatewayName` to the opener window and closes itself.

#### **Security & Auth**

- **Token exchange Admin UI** ([#7236](https://github.com/IBM/mcp-context-forge/issues/7236), [#7265](https://github.com/IBM/mcp-context-forge/pull/7265)) - Platform administrators can create and edit `token-exchange` gateways in the Admin UI. A `token-exchange` gateway can also hold an optional `discovery` client-credentials credential. Registration, Fetch Tools, refresh, and health checks use it. Tool calls keep the per-user RFC 8693 exchange.
- **Token exchange delegation** ([#7238](https://github.com/IBM/mcp-context-forge/issues/7238), [#7266](https://github.com/IBM/mcp-context-forge/pull/7266)) - A `token-exchange` gateway can send an RFC 8693 `actor_token` with each exchange. Set `oauth_config.actor_token_source` to `client_credentials` or `client_assertion`. The default `none` keeps impersonation, and the request body does not change. `actor_token_type` overrides the default token type. The optional `oauth_config.actor` object names a separate actor client through `client_id`, `client_secret`, `token_url`, and `token_endpoint_auth_method`. Delegation fails closed: when the actor token is unavailable, the call fails and no impersonation request is sent. Deploy the release to every worker before you enable delegation, because an older worker ignores `actor_token_source` and impersonates.
- **Tool validation policy** ([#5046](https://github.com/IBM/mcp-context-forge/issues/5046), [#7444](https://github.com/IBM/mcp-context-forge/pull/7444)) - A CEL expression, `tool_validation_policy`, on a gateway or a tool decides which discovered tools are stored enabled. A tool inherits its gateway's policy, and a gateway without one inherits the global `TOOL_DESCRIPTION_FORBIDDEN_PATTERNS` list. Setting a policy requires the new `validation_policy.manage` permission, held by platform administrators and, for records of shared teams, team administrators, and writes an audit entry. Expressions run in a forked sandbox (`CEL_EXECUTION`, `CEL_TIMEOUT_SECONDS`, `CEL_WORKERS`).
    - Upgrade note: a discovered tool the global list refuses is now stored disabled, with the reason in `validation_refusal`, instead of being skipped, and `skipped_tools` no longer lists it. `POST /tools` returns 400 instead of 422 for a refused description. `PUT /tools/{id}` saves a refused description and disables the tool instead of returning 422. A refused tool is never listed or invocable, as before.
- **Upstream OAuth flows follow the MCP 2026-07-28 authorization** ([#6639](https://github.com/IBM/mcp-context-forge/issues/6639), [#7333](https://github.com/IBM/mcp-context-forge/pull/7333)) - The OAuth callback validates the `iss` parameter against the authorization server issuer before it redeems the code (RFC 9207). A present `iss` must match exactly. An absent `iss` is refused only when the server advertises `iss` support. A gateway without a configured issuer skips the check. On a provider error callback with a mismatching `iss`, the gateway replaces the provider error text. Dynamic client registration requests send `application_type`, set by the new `DCR_APPLICATION_TYPE` setting (`auto` by default: `native` for a loopback redirect URI, `web` otherwise). When a gateway's OAuth issuer changes, the gateway deactivates registered clients bound to the old issuer and logs a warning if a static client ID carries over unchanged.
- **Webhook HMAC replay protection** ([#7329](https://github.com/IBM/mcp-context-forge/pull/7329), internal issue 1149, PSIRT ADV0369535) - The `webhook_notification` plugin accepts `hmac_include_timestamp: true`. The signature then covers `{timestamp}.{delivery_id}.{body}`, and the plugin sends `X-Timestamp` and `X-Delivery-Id` headers. Each retry is signed again with a fresh timestamp. The default stays `false`, so existing receivers keep verifying `HMAC(body)`. The default flips to `true` in a later minor release.

#### **Operations & Tooling**

- **Admin UI deprecation notice** ([#7297](https://github.com/IBM/mcp-context-forge/issues/7297), [#7301](https://github.com/IBM/mcp-context-forge/pull/7301)) - After login, the Admin UI shows a dismissible banner below the header. The banner announces that Admin UI support ends on 27 January 2027 and links to the new UI repository and its getting-started guide. The banner is on by default. Set `MCPGATEWAY_UI_DEPRECATION_NOTICE_ENABLED=false` and restart the gateway to hide it. The date is informational. The change adds no automatic expiry, redirect, or shutdown.
- **Multi-architecture builds skip the Admin UI on `s390x` and `ppc64le`** ([#7294](https://github.com/IBM/mcp-context-forge/issues/7294), [#7295](https://github.com/IBM/mcp-context-forge/pull/7295)) - The Containerfile and the multiplatform workflow skip the HTMX Admin UI and Node.js frontend build steps for `linux/s390x` and `linux/ppc64le`.
- **Faster pre-commit with `prek`** ([#7475](https://github.com/IBM/mcp-context-forge/pull/7475)) - `make pre-commit` runs the hooks through `prek` on all files. The new `make pre-commit-fast` runs them on files changed since `PRE_COMMIT_BASE_REF` (default `origin/main`), and pull request CI uses it. `PREK_VERSION` pins the `prek` release.
- **Web UI SSO client seed** ([#7050](https://github.com/IBM/mcp-context-forge/pull/7050)) - Added a seed for the Web UI SSO client.

### Changed

- **A2A agent cards follow the 1.0 schema (breaking for card consumers)** ([#7027](https://github.com/IBM/mcp-context-forge/issues/7027), [#7209](https://github.com/IBM/mcp-context-forge/pull/7209)) - Cards for agents with a stored protocol version of 1.x now use the A2A 1.0 `AgentCard` shape, with `supportedInterfaces`, `securitySchemes`, and `securityRequirements`. `protocol_version` defaults to `"1.0"`, so most existing agents change shape. These fields leave 1.x cards: `url`, `protocolVersion`, `supportsAuthenticatedExtendedCard`, and `capabilities.stateTransitionHistory`. A caller that sends `A2A-Version: 0.3` to the sidecar keeps the legacy shape for a 1.x agent. A caller that sends no version follows the stored version. Agents with a stored version of 0.x keep the legacy shape. Server cards now aggregate `streaming`, `pushNotifications`, and the default input and output modes from enabled associated agents instead of hardcoded values. Server cards skip malformed capability entries. Cards never expose credential values. Agents with `authheaders` auth, `query_param` auth without a stored parameter name, or an incomplete OAuth configuration omit the security scheme, because 1.0 requires a name or flow URLs that the stored configuration cannot supply. Scheme names are `basicAuth`, `bearerAuth`, `apiKeyAuth`, and `oauth2Auth`. OAuth schemes read the stored `scopes` list and always emit the scope map.
- **Token exchange audit events carry `purpose` and `mode`** ([#7236](https://github.com/IBM/mcp-context-forge/issues/7236), [#7238](https://github.com/IBM/mcp-context-forge/issues/7238)) - Each `token-exchange` audit event has a `purpose` key (`invocation` or `discovery`) and a `mode` key (`impersonation` or `delegation`). The log message changes from `token-exchange succeeded user=...` to `token-exchange succeeded purpose=... mode=... user=...`, and the failure message changes the same way. Update log-text alert rules that match the old prefix. Structured consumers of `extra["token_exchange"]` are not affected.
- **Plugin manager cache TTL removed** ([#7256](https://github.com/IBM/mcp-context-forge/issues/7256), [#7428](https://github.com/IBM/mcp-context-forge/pull/7428)) - Removed the unused `plugin_manager_cache_ttl` setting and the `DEFAULT_CACHE_TTL` constant. Plugin managers now live for the worker lifetime and change only through explicit invalidation (`invalidate_all`, `invalidate_team`, `reload_tenant`). Multi-worker deployments rely on Redis pub/sub invalidation. Multi-worker deployments without Redis need a worker restart after binding changes.
- **`main.py` startup helpers extracted** ([#7229](https://github.com/IBM/mcp-context-forge/pull/7229), [#7230](https://github.com/IBM/mcp-context-forge/pull/7230), [#7231](https://github.com/IBM/mcp-context-forge/pull/7231), [#7232](https://github.com/IBM/mcp-context-forge/pull/7232), [#7233](https://github.com/IBM/mcp-context-forge/pull/7233)) - Extracted `_register_middleware`, `_include_optional_routers`, `_register_ui_routes`, `_wait_for_redis_at_startup`, and `_enable_plugin_subsystem_if_configured` so that tests can call each helper directly. Behavior is unchanged.

### Removed

- **Repository-owned Rust runtime and workspace** ([#5817](https://github.com/IBM/mcp-context-forge/issues/5817), [#7258](https://github.com/IBM/mcp-context-forge/pull/7258), [#7354](https://github.com/IBM/mcp-context-forge/pull/7354), [#7359](https://github.com/IBM/mcp-context-forge/pull/7359), [#7369](https://github.com/IBM/mcp-context-forge/pull/7369)) - Remove `crates/mcp_runtime`, the root Cargo workspace, the Rust test suites and CI workflow, the Rust-vs-Python plugin benchmark targets, and Rust build infrastructure. The separate external Rust dataplane remains outside this removal.
- **`devpi` Makefile targets** ([#7280](https://github.com/IBM/mcp-context-forge/pull/7280)) - Removed the `devpi` Makefile targets and references.

### Breaking Changes

- **REST tool URL template values are percent-encoded** ([#7387](https://github.com/IBM/mcp-context-forge/pull/7387)) - Values now fill `{param}` as one encoded path segment or one query value. Before, the gateway inserted the raw value into the URL.
    - `/` reaches the backend as `%2F`. Tools that relied on a raw `/` in one parameter must use two parameters.
    - In a query placeholder, `&` and `=` stay inside the value, and `+` arrives as a literal `+`, not a space.
    - A space in a path placeholder used to fail URL validation and now goes out as `%20`.
    - A value that already holds `%XX` (for example `42%2F43`) used to pass and now returns an error.
    - A value with a `.` or `..` segment returns an error.
- **LLM gateway models authorization** ([#7388](https://github.com/IBM/mcp-context-forge/pull/7388)) - `GET /llm/gateway/models` and `GET /v1/llm/gateway/models` now require the `llm.read` RBAC permission. Previously, authentication alone passed this route. It now matches `GET /llmchat/gateway/models` and `GET /v1/models`. All built-in roles hold `llm.read`. Principals without `llm.read` (no roles, custom roles, or a custom `DEFAULT_USER_ROLE`) now receive `403`.
- **Credential updates require `auth_type`** ([#6704](https://github.com/IBM/mcp-context-forge/issues/6704), [#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - `PUT /a2a/{agent_id}` and `PUT /gateways/{gateway_id}` return 422 when a request sets `auth_token`, `auth_password`, or `auth_header_value` without `auth_type`. Before, the A2A route returned 200 and ignored the credential, and the gateway route returned 200 and wiped the stored credential. Empty strings count as unset. The Admin UI always sends `auth_type`. Partial-body REST clients must add `auth_type`.
- **Gateway test endpoints require `gateways.update` and ownership for stored credentials** ([#7390](https://github.com/IBM/mcp-context-forge/pull/7390)) - `POST /v1/mcp-servers/test` and `POST /admin/gateways/test` return 403 when the target MCP server has a stored basic, bearer, custom-header, or OAuth credential. An OAuth authorization-code token is the caller's own and is not affected. To pass, the caller needs `gateways.update` in the MCP server's team and must pass the ownership check of `PUT /gateways/{gateway_id}`. The owner, a team owner of a team MCP server, and a platform admin pass that check. For an MCP server without a team, `gateways.update` must come from a global role. `POST /v1/mcp-servers/test-handshake` applies the same rule when the request adds a path or headers. A bare handshake still needs only `gateways.read`. Tests against MCP servers without stored credentials also need only `gateways.read`. To test new headers with only `gateways.read`, use `credential_mode: candidate_only`.
- **Resource reads on token-exchange gateways fail closed** ([#7236](https://github.com/IBM/mcp-context-forge/issues/7236)) - `resources/read` on a `token-exchange` gateway now raises `ResourceError` when the request has no user JWT or the RFC 8693 exchange fails. Before, the read went upstream without an `Authorization` header. MCP clients and `GET /resources/{id}` callers now receive an error instead of an unauthenticated upstream response. Unauthenticated callers on deployments that set `MCP_REQUIRE_AUTH` to `false` and callers whose authorization server rejects the exchange are affected. Send an authenticated user JWT and verify the gateway's token-exchange configuration before upgrading.

### Security

- **`X-Upstream-Authorization` no longer overrides gateway-managed credentials** ([#7341](https://github.com/IBM/mcp-context-forge/pull/7341)) - The header is dropped, with a warning, for gateways with `auth_type` `oauth`, `bearer`, `basic`, or `authheaders`, and for REST tools and A2A agents with the same auth types. Previously any authenticated caller could replace the stored per-user upstream credential.
- **Per-gateway identity propagation on tool and resource calls** ([#7329](https://github.com/IBM/mcp-context-forge/pull/7329), internal issue 1149, PSIRT ADV0369535, CWE-200) - MCP and REST tool calls and resource reads ignored the gateway `identity_propagation` override and sent user identity headers when the global setting was on. A gateway set to `enabled: false` now receives no identity headers or `_meta`. Deployments with global propagation on and a gateway override of off no longer disclose user identity to that gateway.
- **Gateway connectivity test credential gate** ([#7390](https://github.com/IBM/mcp-context-forge/pull/7390)) - Gateway connectivity tests send stored MCP server credentials only for callers with `gateways.update` who pass the MCP server ownership check.
- **Create ownership derived from the authenticated caller** ([#7296](https://github.com/IBM/mcp-context-forge/pull/7296)) - `POST /servers`, `/resources`, `/prompts`, `/tools`, their bulk variants, and the Admin UI tool paths ignore the payload `owner_email` and `team_id`. The owner is the caller. A nested `team_id` that differs from the top-level `team_id`, lies outside the token's teams, or lacks the create permission returns 403, and a public-only token cannot create `team` or `private` records. Admin bulk tool import assigns items to the token team or the caller's personal team. `POST /admin/grpc` returns 403 for a `team_id` outside the caller's teams. Update routes check ownership and the target team before name or URI conflicts, so a 409 no longer confirms that a record exists in another team. Resources and prompts that gateway discovery creates keep the gateway's team and owner. Requests inside the caller's own team keep their status codes and bodies.
- **Discovered OAuth endpoints are validated against the issuer origin** ([#7268](https://github.com/IBM/mcp-context-forge/pull/7268)) - The gateway checks `token_endpoint` and `authorization_endpoint` from an authorization server metadata document before it stores them in `oauth_config`. Each endpoint must share the origin of the configured issuer and pass the outbound URL policy.
- **`ssrf_allow_localhost` applies to OAuth HTTP guards** ([#7165](https://github.com/IBM/mcp-context-forge/issues/7165), [#7196](https://github.com/IBM/mcp-context-forge/pull/7196)) - OAuth endpoints on loopback hosts no longer fail an extra HTTPS-only check when `ssrf_allow_localhost=true`. External HTTP URLs stay rejected, and localhost HTTP stays disabled by default.
- **`jq_guard` denies more built-ins** ([#7413](https://github.com/IBM/mcp-context-forge/pull/7413)) - The tool response filter gate now denies `halt`, `halt_error`, `builtins`, `while`, `until`, `recurse`, `recurse_down`, `foreach`, and `repeat`.
- **emSign and eMudhra CA roots revoked** ([#7300](https://github.com/IBM/mcp-context-forge/pull/7300)) - The container image removes the emSign Root CA G1/C1 and emSign ECC Root CA G3/C3 anchors from the OS trust store and from the Python `certifi` bundle.
- **`oauthlib` 4.0.1** ([#7471](https://github.com/IBM/mcp-context-forge/pull/7471)) - Raised the `oauthlib` floor to `>=4.0.1` for GHSA-3jp2-3mrg-2vxc.

### Fixed

- **A2A invocation metrics count JSON-RPC errors as failures** ([#7348](https://github.com/IBM/mcp-context-forge/issues/7348)) - A 200 response with `"jsonrpc": "2.0"` and a non-empty `error` member now records `success=False` and the error message. `a2aAgents.successRate` from `GET /v1/metrics` and `GET /v1/a2a/metrics` no longer counts these calls as successes. The `agent_post_invoke` hook now receives the JSON-RPC error envelope.
- **OIDC JWKS fetches honor `SKIP_SSL_VERIFY`** ([#4026](https://github.com/IBM/mcp-context-forge/issues/4026), [#7217](https://github.com/IBM/mcp-context-forge/pull/7217)) - JWKS retrieval for SSO and external-IdP token verification now uses the shared TLS verification setting, like OIDC discovery, token exchange, and user info. Before, an identity provider with a self-signed certificate failed at JWKS retrieval even with `SKIP_SSL_VERIFY=true`. With the flag set, the gateway logs a warning on each JWKS fetch, because unverified JWKS keys let a network attacker forge tokens. Use the flag in development only. Per-provider CA bundles remain open under #4026.
- **External-IdP tokens on `/mcp`** ([#7435](https://github.com/IBM/mcp-context-forge/issues/7435), [#7450](https://github.com/IBM/mcp-context-forge/pull/7450)) - Trusted external-IdP bearer tokens now authenticate on `/mcp`, matching `/rpc`. An `oauth_enabled` virtual server now also accepts trusted-provider tokens whose issuer is outside its `authorization_servers`. The gateway checks the audience against the provider `api_audience`, not the server `resource`. No per-server opt-out exists.
- **Persistent MCP sessions with tracing** ([#7434](https://github.com/IBM/mcp-context-forge/issues/7434)) - With `USE_STATEFUL_SESSIONS=true` and OTEL active, Python SSE and Streamable HTTP calls now reuse eligible upstream sessions. Before, traced calls opened a new upstream session each time and lost upstream state. Per-call spans include `gateway.upstream.session_id` when the upstream assigns an ID. The attribute holds the first 16 hex characters of the SHA-256 digest of the upstream ID, never the raw ID. Reused sessions no longer send `X-Correlation-ID` or the HTTP `traceparent`, `tracestate`, and `baggage` headers. Before, traced calls sent all four. Each call now carries fresh `traceparent`, `tracestate`, and policy-filtered `baggage` in MCP `_meta`. **Upgrade note:** upstream servers must read trace context from MCP `_meta` to join the gateway trace. Servers that read only HTTP headers lose trace linkage and `X-Correlation-ID` on reused sessions. Per-call connections keep the HTTP headers. The gateway keeps a caller `_meta.traceparent` and `_meta.tracestate` when gateway OTEL is off, and always drops caller `_meta.baggage`.
- **REST URL template reuses a placeholder** ([#7387](https://github.com/IBM/mcp-context-forge/pull/7387)) - A REST tool URL template that uses the same placeholder twice, such as `/{id}/x/{id}`, now fills both occurrences. Before, it failed with "Required URL parameter 'id' not found in arguments".
- **Actionable error when an upstream MCP server redirects** ([#7163](https://github.com/IBM/mcp-context-forge/issues/7163), [#7416](https://github.com/IBM/mcp-context-forge/pull/7416)) - Health checks, gateway registration, Test Connection, and the handshake test now report `Upstream redirected to <scheme://host/path>; update the gateway URL to the redirect target.` for an upstream 301, 302, 303, 307, or 308 response. The message drops the query string, fragment, and userinfo of the `Location` header. Before, the gateway showed a generic error. The gateway still does not follow the redirect, to keep SSRF and credential-forwarding protection. Register the redirect target URL directly, for example `https://host/mcp/` instead of `https://host/mcp`.
- **Observability sessions** ([#5073](https://github.com/IBM/mcp-context-forge/pull/5073)) - Reuse one observability session per HTTP trace lifecycle, instead of four to six, while preserving independent span and trace completion. Recover trace completion after span persistence failures and redact credentials from HTTP trace URLs and exception stack traces.
- **A2A and gateway credential masking** ([#6704](https://github.com/IBM/mcp-context-forge/issues/6704), [#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - `A2AAgentRead` and `GatewayRead` mask stored credentials on every `a2a.read` and `gateways.read` path. Regression tests cover basic, bearer, and authheaders auth types.
- **A2A agent credential rotation** ([#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - `PUT /a2a/{agent_id}` now persists a new basic, bearer, or custom-header credential. The update path ignored these values before.
- **Admin UI A2A edit keeps stored credentials** ([#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - The Admin UI form resubmits the mask for an unchanged credential. `update_agent` no longer stores the mask in place of the real credential, for basic, bearer, and multi-header auth.
- **Masked password with a new username** ([#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - An update that changes `auth_username` and keeps the masked `auth_password` now pairs the new username with the stored password, for A2A agents and gateways.
- **Gateway description-only update keeps credentials** ([#7172](https://github.com/IBM/mcp-context-forge/pull/7172)) - `PUT /gateways/{gateway_id}` with only unrelated fields, such as `description`, no longer wipes `auth_value`.
- **Instana tracer `context` keyword** ([#7208](https://github.com/IBM/mcp-context-forge/issues/7208), [#7174](https://github.com/IBM/mcp-context-forge/pull/7174)) - The OpenTelemetry request middleware retries the span start without the `context` keyword when the tracer rejects it with `TypeError`, so Instana tracers older than 3.12 no longer abort inbound requests that carry a `traceparent` header.
- **Plugin manager rebuilds** ([#6532](https://github.com/IBM/mcp-context-forge/issues/6532), [#7245](https://github.com/IBM/mcp-context-forge/pull/7245)) - Tools of a team without tool-specific plugin bindings share one cached plugin manager, so external plugins such as OPA initialise once per team instead of once per tool. Tools with their own bindings keep their own manager. The invalidation listener now rebuilds managers after each Redis resubscribe.
- **LLM Chat loads MCP tools with the MCP SDK client** ([#7090](https://github.com/IBM/mcp-context-forge/issues/7090), [#7332](https://github.com/IBM/mcp-context-forge/pull/7332)) - `langchain-mcp-adapters` has no release compatible with MCP SDK 2.x and is removed from the `llmchat` extra; LLM Chat lists and calls tools through `mcp.client.Client`.
- **Bearer token precedence over auth cookies** ([#7389](https://github.com/IBM/mcp-context-forge/pull/7389)) - When a request carries both a Bearer token in the configured auth header (`AUTH_HEADER_NAME`, default `Authorization`) and a `jwt_token` or `access_token` cookie, every auth layer (token scoping, `require_auth`, `require_admin_auth`, `/admin/*`, LLM chat `connect`) now authenticates the Bearer principal, and token scopes apply to that credential. Cookie-only and `Authorization: Basic` requests keep cookie authentication. LLM chat `connect` also accepts the `access_token` cookie.
- **Duplicate items in federated pagination** ([#6936](https://github.com/IBM/mcp-context-forge/issues/6936), [#7253](https://github.com/IBM/mcp-context-forge/pull/7253)) - An upstream MCP server that repeats an item across pagination responses no longer blocks gateway registration. The gateway deduplicates by tool and prompt `name`, resource `uri`, and template `uri_template`, and keeps the first object and the encounter order.
- **Admin UI edit forms return 422 for missing fields** ([#6937](https://github.com/IBM/mcp-context-forge/issues/6937), [#6980](https://github.com/IBM/mcp-context-forge/pull/6980)) - The Admin UI resource, prompt, gateway, and A2A edit forms return HTTP 422 when a required field is missing. A missing or blank prompt template is rejected. Partial updates of federated resources keep working.
- **Sandbox workers start before the pool serves requests** ([#7361](https://github.com/IBM/mcp-context-forge/pull/7361)) - `SandboxPool.start()` now warms every configured worker. Before, it warmed one, and a lazily spawned worker could exceed the one-second call timeout under parallel load.

### Documentation

- **Rust runtime removal** ([#5823](https://github.com/IBM/mcp-context-forge/issues/5823), [#7441](https://github.com/IBM/mcp-context-forge/pull/7441)) - Update deployment and contributor guidance, architecture diagrams, and the deprecation registry. ADR-058 records verified removals and remaining internal dispatch cleanup.
- **Developer role permissions** ([#6935](https://github.com/IBM/mcp-context-forge/issues/6935), [#7252](https://github.com/IBM/mcp-context-forge/pull/7252)) - The role summaries, RBAC guide, multi-tenancy guide, and provisioning tutorials now state that the built-in `developer` role grants resource CRUD and gateway management. Authorization behavior is unchanged.
- **Repeated pagination cursor contract** ([#6938](https://github.com/IBM/mcp-context-forge/issues/6938), [#7251](https://github.com/IBM/mcp-context-forge/pull/7251)) - The `get_list_paginated()` docstring now states that a repeated cursor logs a warning and stops pagination. It does not raise `ValueError`.

### Testing

- **A2A request context tests** ([#7331](https://github.com/IBM/mcp-context-forge/pull/7331)) - The tests use JWT-shaped bearer tokens.
- **OTEL span flush in tests** ([#7330](https://github.com/IBM/mcp-context-forge/pull/7330)) - Tests set `OTEL_BSP_MAX_EXPORT_BATCH_SIZE=1` to flush every span immediately.

### Chores

| PR | Description |
|----|-------------|
| [#7370](https://github.com/IBM/mcp-context-forge/pull/7370) | tolerate a dequeued merge-queue ref in SARIF upload |
| [#7092](https://github.com/IBM/mcp-context-forge/pull/7092) | suppress audited Makefile false positives inline |
| [#7384](https://github.com/IBM/mcp-context-forge/pull/7384) | suppress false-positive detect-secrets findings in Python files |
| [#7477](https://github.com/IBM/mcp-context-forge/pull/7477) | prune stale baseline entries and keep keys sorted |
| [#7235](https://github.com/IBM/mcp-context-forge/pull/7235) | gate the MCP conformance matrix with cf-integration 0.6.1 |
| [#7379](https://github.com/IBM/mcp-context-forge/pull/7379) | default tests to rstest on Python 3.14 |
| [#7495](https://github.com/IBM/mcp-context-forge/pull/7495) | update python, npm and container image dependencies |
| [#7290](https://github.com/IBM/mcp-context-forge/pull/7290) | update secrets baseline, README and SECURITY |
| [#7302](https://github.com/IBM/mcp-context-forge/pull/7302) | routine Python dependency updates |
| [#7342](https://github.com/IBM/mcp-context-forge/pull/7342) | resolve Dependabot security vulnerabilities |
| [#7356](https://github.com/IBM/mcp-context-forge/pull/7356) | audit found secrets in `.secrets.baseline` |
| [#7358](https://github.com/IBM/mcp-context-forge/pull/7358) | update CPEX plugin versions |
| [#7429](https://github.com/IBM/mcp-context-forge/pull/7429) | remove unused `pytype` |
| [#7492](https://github.com/IBM/mcp-context-forge/pull/7492) | match the renamed pre-commit workflow steps in the CI decision |

## [1.1.0] - 2026-10-19 - Modern MCP Protocol, New Redesigned Web UI, Federated Completions, and Catalog Pagination

### Overview

Release 1.1.0 delivers **modern MCP protocol negotiation on by default**, **federated completions**, **MCP catalog pagination**, **MCP Origin/Host transport security enforcement**, **federated gateway tool-name collision detection**, and **configuration import ownership enforcement**. It also removes deprecated anyio monkey-patch settings and the in-tree `mcp-servers/` directory. This release consolidates **69 PRs** across:

- **Protocol & Transport** - `MCP_CLIENT_CONNECT_MODE` and `MCP_INBOUND_PROTOCOL_MODE` now default to `auto`, inbound MCP era negotiation is complete, `completion/complete` is forwarded to the owning upstream, downstream MCP catalog lists are paginated, and federated resource names carry the gateway name as a prefix.
- **Security & Auth** - Added `private_key_jwt` token endpoint client authentication, MCP Origin/Host enforcement, configuration import ownership enforcement, call-time URL scheme allowlisting, DCR outbound request pinning, and external IdP token fallback on all auth paths.
- **API & Platform** - Added named A2A response models, the invitee invitations API, passwordless SSO user provisioning, per-user MCP server rate limiting, and success and error counts in the metrics timeseries.
- **Operations** - Added `make container-bump-image-versions`, moved CSS linting from Stylelint to Biome, migrated Tailwind CSS to v4, removed the anyio monkey-patch settings, the Rust MCP config surface, and the in-tree `mcp-servers/` directory.
- **Testing** - Eliminated pytest warnings and redundant tests, restored OAuth gateway membership coverage, verified resource template federation, and fixed the live-gateway E2E suite.

- **Gateway connect return arity** ([#4693](https://github.com/IBM/mcp-context-forge/issues/4693)) - `GatewayService._initialize_gateway`, `_initialize_gateway_with_timeout`, `connect_to_sse_server`, `connect_to_streamablehttp_server`, and `_connect_to_sse_server_without_validation` now return a 6-tuple `(capabilities, tools, resources, prompts, validation_errors, instructions)`. Previously they returned 5 items. Out-of-tree callers that unpack the return value must add the sixth binding. After upgrade, every single-upstream virtual server sends the upstream `instructions` text to connecting clients; add a per-server `instructions` override or an empty-string override (`""`) to opt out.

### Added

#### **Protocol & Transport**

- **Modern MCP protocol negotiation is on by default** ([#7061](https://github.com/IBM/mcp-context-forge/pull/7061)) - `MCP_CLIENT_CONNECT_MODE` and `MCP_INBOUND_PROTOCOL_MODE` now default to `auto` instead of `legacy`. Outbound upstream connections probe `server/discover` and negotiate the 2026-07-28 revision, with transparent fallback to the legacy `initialize` handshake. Inbound clients may send `mcp-protocol-version: 2026-07-28` instead of receiving a 400. Set either variable to `legacy` to restore the previous behaviour.
- **Inbound MCP era negotiation** ([#7156](https://github.com/IBM/mcp-context-forge/pull/7156)) - Completed inbound MCP era negotiation.
- **Federated completions** ([#6629](https://github.com/IBM/mcp-context-forge/issues/6629), [#6760](https://github.com/IBM/mcp-context-forge/pull/6760)) - Forward `completion/complete` to the owning upstream with request metadata. Both legacy and modern MCP connections remain supported through existing negotiation settings; forwarding has no modern-only gate.
- **Streamable HTTP `serverInfo` stamping** ([#6566](https://github.com/IBM/mcp-context-forge/issues/6566), [#7145](https://github.com/IBM/mcp-context-forge/pull/7145)) - The streamable HTTP server is configured with the app name and version for `serverInfo`.
- **Federated resource names prefixed with gateway names** ([#6780](https://github.com/IBM/mcp-context-forge/pull/6780)) - Federated resource names carry the owning gateway's name as a prefix.
- **`structuredContent` accepts any JSON value for 2026-era callers** ([#7244](https://github.com/IBM/mcp-context-forge/pull/7244)) - Tool results on the 2026-07-28 wire now accept any JSON value (string, number, array, null, or object) as `structuredContent`. The 2025 wire is unchanged: non-object values are stripped and the text copy in `content` is used instead.
- **Federated gateway tool-name collisions** ([#6534](https://github.com/IBM/mcp-context-forge/pull/6534)) - Gateway registration, refresh, OAuth discovery, reactivation, rename, and visibility updates now reject detected tool-name collisions in public, team, and private visibility scopes. Gateway automation must handle the endpoint's conflict response when a previously accepted colliding registration is rejected. Existing duplicate rows require administrator review before affected invocation names are usable. Operators can identify duplicates with:

  ```sql
  SELECT name, COUNT(*) AS duplicate_count FROM tools WHERE visibility = 'public' GROUP BY name HAVING COUNT(*) > 1 ORDER BY name;
  SELECT team_id, name, COUNT(*) AS duplicate_count FROM tools WHERE visibility = 'team' GROUP BY team_id, name HAVING COUNT(*) > 1 ORDER BY team_id, name;
  SELECT owner_email, name, COUNT(*) AS duplicate_count FROM tools WHERE visibility = 'private' GROUP BY owner_email, name HAVING COUNT(*) > 1 ORDER BY owner_email, name;
  ```

#### **API & Platform**

- **Server `instructions`** ([#4693](https://github.com/IBM/mcp-context-forge/issues/4693)) - A virtual server now sends `instructions` in the `initialize` result (legacy era) and in the `server/discover` result (modern era). An operator can set `instructions` on the virtual server, in the REST API and in the Admin UI. A virtual server whose tools, resources, and prompts all come from one registered gateway sends the text of that upstream server. Every other virtual server sends the default text, as before. An empty override sends no `instructions` field. A caller who cannot see the upstream gateway receives the default text. The gateway stores the upstream text at connect time and at refresh time. Configuration export and import carry `instructions`. The Admin UI edit form sends `instructions` only when the operator changes it. Two Alembic migrations add the `gateways.upstream_instructions` and `servers.instructions` columns. See [Server Instructions](docs/docs/manage/api-usage.md#server-instructions).
- **Named response models for A2A routes** ([#6820](https://github.com/IBM/mcp-context-forge/pull/6820), [#6699](https://github.com/IBM/mcp-context-forge/issues/6699)) - Added named response models for `POST /v1/a2a/{agent_name}/invoke`, `POST /v1/a2a/invoke`, and `POST /v1/a2a/{agent_name}/jsonrpc`. The OpenAPI schema now exposes typed components while preserving the routes' passthrough behavior.
- **Invitee invitations API** ([#6960](https://github.com/IBM/mcp-context-forge/pull/6960)) - Added an API for invitee invitations.
- **Per-user MCP server rate limiting** ([#7191](https://github.com/IBM/mcp-context-forge/pull/7191)) - Adopted per-user rate limiting for MCP servers.
- **Metrics timeseries counts** ([#7138](https://github.com/IBM/mcp-context-forge/pull/7138)) - The observability metrics timeseries returns success and error counts.

#### **Security & Auth**

- **`private_key_jwt` token endpoint client authentication** ([#6991](https://github.com/IBM/mcp-context-forge/pull/6991)) - OAuth token requests can authenticate with RFC 7523 `private_key_jwt`.
- **Passwordless SSO user provisioning** ([#6692](https://github.com/IBM/mcp-context-forge/pull/6692), [#7180](https://github.com/IBM/mcp-context-forge/pull/7180), [#7219](https://github.com/IBM/mcp-context-forge/pull/7219)) - Added a passwordless SSO user provisioning service and its API. #7180 gated the API behind a feature flag. #7219 removes that flag.
- **JWT lifecycle clarification after database reset** - Local JWTs remain cryptographically valid when database storage is lost but the signing key remains unchanged. Database cleanup is not credential rotation. Destructive resets must rotate `JWT_SECRET_KEY` when old-token invalidation is required. Persistent database storage and short-lived local tokens remain recommended for production deployments.

#### **Operations & Tooling**

- **Container image version bumper** ([#5811](https://github.com/IBM/mcp-context-forge/issues/5811)) - Added `make container-bump-image-versions` to bump container image version pins.
- **CSS linting moves from Stylelint to Biome** ([#7162](https://github.com/IBM/mcp-context-forge/pull/7162)) - `make lint-web` and the `lint-web` CI job now lint `mcpgateway/static/*.css` with Biome, configured in `biome.json`. The CI matrix entry is renamed from `stylelint` to `biome-css`. Stylelint and its configs leave the dev dependencies, which removes the `braces` advisory (GHSA-vfj7-8cjw-p6xm) from `npm audit`.
- **`make testing-up` web UI URL** ([#6415](https://github.com/IBM/mcp-context-forge/pull/6415)) - The startup summary now shows a `ContextForge Web UI` row whose port comes from the resolved Compose configuration. The printed URL now matches the port Compose publishes when `WEB_UI_PORT` is set only in `.env`. Resolution failure stops the target instead of printing a fallback URL.
- **Pinned-resource load test** ([#6984](https://github.com/IBM/mcp-context-forge/pull/6984)) - Added a pinned-resource performance benchmark stack and run history to the load test suite.
- **`mcp-servers/` directory removed** ([#7078](https://github.com/IBM/mcp-context-forge/pull/7078)) - The unsupported sample/test MCP servers, the Go/Python scaffolding templates, and the `mcp-url-to-markdown-tests` workflow leave the repository. The six Python servers now live in [IBM/contextforge-examples](https://github.com/IBM/contextforge-examples) under `mcp-servers/python/`; the scaffolding templates are deleted without migration. The performance compose generator and benchmark docs now use the published `ghcr.io/ibm/cfex-mcp-fast-time-server` and `ghcr.io/ibm/cfex-mcp-benchmark-server` images. The `/v1/mcp-servers` REST API is unchanged: it remains the product-language alias for the gateways API.

#### **ContextForge Web UI**

- **New Web UI v0.2.4** ([release notes](https://github.com/contextforge-org/contextforge-web-ui/releases/tag/v0.2.4)) - Introduces a redesigned, more user-friendly interface for ContextForge, separate from the built-in Admin UI. The Web UI runs as a separate application and targets ContextForge API v1.1.0.

- **Docker Compose startup** - From a configured gateway checkout, start the `ui` profile:

  ```bash
  make compose-pull PROFILE="--profile ui"
  make compose-up PROFILE="--profile ui"
  ```

  `PROFILE` replaces the Makefile's default profiles. On `linux/amd64`, use `PROFILE="--profile with-fast-time --profile ui"` in both commands to retain the default fast-time service.

  Open [http://localhost:3001](http://localhost:3001), or the port configured through `WEB_UI_PORT`. Compose starts the gateway, Web UI v0.2.4, and dedicated UI Redis session store. The UI connects to `http://gateway:4444` inside the Compose network.

- **Separate npm startup** - Install Node.js 22.22.1 or later and npm. Configure the gateway's `.env` and generate required secrets with `make setup` before the first run. For an existing `.env`, use `make init-secrets-patch-env` to replace weak or placeholder secrets. Start the configured gateway in one terminal:

  ```bash
  make dev
  ```

  In another terminal, clone the UI release and install both frontend and BFF dependencies:

  ```bash
  git clone --branch v0.2.4 --depth 1 https://github.com/contextforge-org/contextforge-web-ui.git
  cd contextforge-web-ui
  cp .env.example .env
  npm install
  npm install --prefix server
  ```

  Set `CONTEXTFORGE_URL=http://localhost:8000`, `COOKIE_SECURE=false`, and `PORT=3000` in the UI's `.env` for local HTTP. Adjust `CONTEXTFORGE_URL` to the gateway's actual address and port. Leave `REDIS_URL` unset to use the in-process development session store; sessions reset when the BFF restarts.

  ```bash
  npm run dev:all
  ```

  Open [http://localhost:3000](http://localhost:3000). This command starts the BFF and Vite frontend together. Access the UI through the BFF on port 3000, which proxies frontend requests to Vite on port 5173. See the [v0.2.4 setup guide](https://github.com/contextforge-org/contextforge-web-ui/blob/v0.2.4/README.md#getting-started) for configuration details.

### Breaking Changes

- **Downstream MCP catalog pagination** ([#6990](https://github.com/IBM/mcp-context-forge/issues/6990), [#7171](https://github.com/IBM/mcp-context-forge/pull/7171)) — Python MCP lists now return at most `MCP_LIST_PAGE_SIZE=100` items by default. Clients that ignore `nextCursor` receive only the first page. Database order changes from `created_at DESC` to `id ASC`. Server-scoped lists exclude other users' private rows for unrestricted administrators; administrators retain their own private rows. Multi-page direct-proxy lists now require Redis. Share `AUTH_ENCRYPTION_SECRET` across workers and keep traversals on one version during deployment. Restart traversals after reconnect, rotation, or rollback. Rust tools lists remain complete until the bridge forwards client cursors. This change delivers part of #6990. See [pagination configuration](docs/docs/manage/configuration.md#mcp-catalog-pagination).
- **Completion authorization** ([#6760](https://github.com/IBM/mcp-context-forge/pull/6760)) - `POST /protocol/completion/complete` now requires `tools.read` RBAC permission. Previously, authentication alone passed this endpoint's authorization check. Before upgrading from 1.0.11, grant `tools.read` to completion callers' roles and include it in replacement tokens with explicit permission scopes. Denied callers receive HTTP 403 before upstream access. See [completion permission migration](docs/docs/manage/api-usage.md#completion-compatibility-and-permission-migration).
- **Experimental anyio cancellation monkey-patch removed** ([#5427](https://github.com/IBM/mcp-context-forge/pull/5427)) - Removed the opt-in `ANYIO_CANCEL_DELIVERY_PATCH_ENABLED` and `ANYIO_CANCEL_DELIVERY_MAX_ITERATIONS` workaround from `mcpgateway/transports/sse_transport.py`, together with the `SSE_TASK_GROUP_CLEANUP_TIMEOUT` setting. The gateway now requires `anyio>=4.15.0`, which fixes the `_deliver_cancellation` CPU spin loop upstream (anyio issues [#695](https://github.com/agronholm/anyio/issues/695) and [#1111](https://github.com/agronholm/anyio/issues/1111)). Unknown environment keys are ignored, so existing deployments start without changes. Remove the retired variables from your configuration to keep it accurate. The matching Helm values and docker-compose entries are also removed. Dangling `MCP_SESSION_POOL_CLEANUP_TIMEOUT` references, which no code path ever read, are removed from docker-compose, the Helm chart, and `.env.example`. SSE connection protection and cleanup timeouts remain the containment strategy; see [`docs/docs/operations/cpu-spin-loop-mitigation.md`](docs/docs/operations/cpu-spin-loop-mitigation.md).
- **Rust MCP config surface removed** ([#7255](https://github.com/IBM/mcp-context-forge/pull/7255), [#6177](https://github.com/IBM/mcp-context-forge/pull/6177)) - Removed the Rust MCP configuration surface (closes #5819) and the Python Rust-runtime proxy integration (closes #5818), together with the remaining Rust MCP references in the Makefile, docs, and comments.
- **`x-mcp-header` annotation validation on tool registration** ([#6773](https://github.com/IBM/mcp-context-forge/pull/6773)) - `POST /tools` (create) and `PUT /tools/{id}` (update) now validate `x-mcp-header` annotations in `input_schema` against the MCP 2026-07-28 constraints. Payloads with invalid annotations are rejected with HTTP 422. Previously these passed validation silently. Update any tool registration payload that uses non-conforming `x-mcp-header` values before upgrading.

### Security

- **Configuration import ownership enforcement** ([#7243](https://github.com/IBM/mcp-context-forge/pull/7243)) - `POST /v1/import` with `conflict_strategy=update` no longer overwrites tools, resources, prompts, or gateways that the importer does not own. Bulk registration now runs `check_resource_ownership()` before it modifies an existing row and reports `Permission denied` for rows the caller does not own. Bulk update without a caller identity changes nothing. The import call to `update_gateway()` now passes the importer identity. The `admin.import` routes use `global_only=True`, so a team-scoped role no longer satisfies them. The Admin UI import now passes the authenticated email as `imported_by`. Deployments that grant `admin.import` through a team-scoped role must move that grant to a global role.
- **MCP Origin/Host enforcement** ([#6875](https://github.com/IBM/mcp-context-forge/pull/6875)) - Implements MCP 2025-11-25 §transport-security: a present-but-unlisted `Origin` header on `/mcp` is now rejected with HTTP 403. Set `MCP_ALLOWED_ORIGINS` to a comma-separated list of allowed origins to enable enforcement (default: empty, backward-compatible). An optional companion setting `MCP_ALLOWED_HOSTS` enforces exact `host:port` matching on the `Host` header. Enforcement runs at the public `/mcp` mount via `MCPOriginHostGate`, covering the Python ingress path.
- **A2A plugin header trust** ([#7157](https://github.com/IBM/mcp-context-forge/pull/7157)) - A2A pre-invoke plugins can supply credentials and custom headers without the agent caller-header allowlist. Plugin output now overrides configured agent authentication, and an empty `Authorization` value suppresses all fallback authorization. The gateway retains inbound caller filtering, sanitizes plugin input, resolves output case-insensitively, and strips `X-Vault-Tokens` before egress.
- **Outbound request validation in the DCR path** ([#6961](https://github.com/IBM/mcp-context-forge/pull/6961)) - Dynamic client registration validates and pins outbound requests.
- **Rate limit tier matching for `/v1` paths** ([#6879](https://github.com/IBM/mcp-context-forge/pull/6879)) - Rate limit tier matching normalizes `/v1` paths.
- **URL scheme allowlist at call time** ([#6881](https://github.com/IBM/mcp-context-forge/pull/6881)) - The gateway enforces the URL scheme allowlist at call time and scans the database on startup.
- **JSON Schema pattern evaluation** ([#6957](https://github.com/IBM/mcp-context-forge/pull/6957)) - The gateway bounds JSON Schema pattern evaluation in a worker process.
- **Outbound HTTP connection handling** ([#6965](https://github.com/IBM/mcp-context-forge/pull/6965)) - Hardened outbound HTTP connection handling. Outbound URL validation runs even when `SSRF_PROTECTION_ENABLED=false`. Dangerous-protocol, control-character, embedded-credential, and XSS checks apply unconditionally. A deployment that relied on the old side effect to reach a non-HTTP(S) URL will see it rejected. Pooled upstream MCP sessions no longer follow HTTP redirects. An upstream that answers `/sse` with a 307 redirect to `/sse/` fails instead of following it; register the redirected URL directly. Connection setup fails closed when a caller-supplied HTTP client's TLS context cannot be read. Some outbound requests connect to a single validated address; a dual-stack upstream whose first-sorted address is unreachable can fail. Requests to a validated address use a dedicated connection pool. Behavior is unchanged when an environment proxy (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`) applies to the target.
- **Candidate credential handshakes** ([#6877](https://github.com/IBM/mcp-context-forge/pull/6877)) - Candidate credential handshakes are isolated.
- **Virtual-server scoped tool invocation** ([#6672](https://github.com/IBM/mcp-context-forge/pull/6672)) - Hardened virtual-server scoped tool invocation.
- **Token scoping for plugin-binding and completion routes** ([#6709](https://github.com/IBM/mcp-context-forge/pull/6709)) - Token scoping maps plugin-binding routes. Token scoping maps the completion route to `tools.read`.
- **Input validation and output escaping tightening** ([#7076](https://github.com/IBM/mcp-context-forge/pull/7076)) - Tightened input validation and output escaping across gateway paths. ADR-056 CSP hardening applies.
- **Result body HTML escaping** ([#7239](https://github.com/IBM/mcp-context-forge/pull/7239)) - `escapeHtml` is applied to the tool result body before rendering, preventing stored XSS in result output.
- **DCR outbound request pinning** ([#7081](https://github.com/IBM/mcp-context-forge/pull/7081)) - Dynamic client registration pins outbound requests to the validated endpoint address.

### Fixed

#### **Auth & OAuth**

- **Email claim for generic OIDC providers** ([#6484](https://github.com/IBM/mcp-context-forge/pull/6484)) - SSO resolves an email claim for generic OIDC providers.
- **External-IdP verification in `get_current_user()`** ([#6424](https://github.com/IBM/mcp-context-forge/pull/6424), [#7049](https://github.com/IBM/mcp-context-forge/pull/7049)) - External-IdP verification is wired into `get_current_user()`, and all auth paths fall back to external IdP tokens.
- **`private_key_jwt` follow-ups** ([#7190](https://github.com/IBM/mcp-context-forge/pull/7190)) - Restored `private_key_jwt` follow-ups dropped from #6991.
- **OAuth token handling** ([#7240](https://github.com/IBM/mcp-context-forge/pull/7240)) - Improved OAuth token handling.
- **OAuth gateway catalog on empty fetch** ([#6049](https://github.com/IBM/mcp-context-forge/pull/6049)) - The gateway preserves its catalog when an OAuth fetch returns empty.

#### **Gateway, Catalog & Tools**

- **Frontend email routes** ([#6953](https://github.com/IBM/mcp-context-forge/pull/6953)) - Invitation and password emails include the React `/app` mount prefix. `UI_BASE_URL` accepts a deployment base or a full frontend root ending in `/app`. Full roots produce a startup warning and have only the final mount segment removed during normalization. For a deployment prefix `/contextforge/app`, set the full root `https://ui.example.com/contextforge/app/app` to preserve both segments in emailed links. The invitation frontend route remains tracked by #6776.
- **Modern MCP clients no longer see the deprecated logging capability** ([#6630](https://github.com/IBM/mcp-context-forge/issues/6630), [#6631](https://github.com/IBM/mcp-context-forge/issues/6631), [#7030](https://github.com/IBM/mcp-context-forge/pull/7030)) - `server/discover` responses for `2026-07-28` clients now omit `capabilities.logging`. MCP 2026-07-28 deprecates that capability (SEP-2577), and ContextForge sends no request-scoped log messages. Clients on `2025-11-25` and older still receive the capability and can call `logging/setLevel`. Use OpenTelemetry and structured logging for gateway observability. Modern clients reach the gateway only when `MCP_INBOUND_PROTOCOL_MODE=auto`; `docker-compose.yml` now passes that variable to the gateway, with a `legacy` default.
- **Session-affinity worker ID** ([#6688](https://github.com/IBM/mcp-context-forge/pull/6688)) - The gateway computes the session-affinity worker ID from the live PID after fork.
- **Refresh throttle anchor** ([#7130](https://github.com/IBM/mcp-context-forge/pull/7130)) - The refresh throttle anchors to `cycle_started_at`, so the gateway no longer skips refreshes.
- **Gateway URL rejection messages** ([#7096](https://github.com/IBM/mcp-context-forge/pull/7096)) - Gateway URL rejections name the cause. Fixed CA signing status.
- **Oversize `_meta`** ([#7259](https://github.com/IBM/mcp-context-forge/pull/7259)) - The gateway rejects oversize `_meta` with `-32602` and keeps the upstream resource error.
- **`psutil.cpu_freq()` on macOS** ([#7087](https://github.com/IBM/mcp-context-forge/pull/7087)) - Guarded `psutil.cpu_freq()` against `SystemError`.
- **Tool error translation** ([#7169](https://github.com/IBM/mcp-context-forge/pull/7169)) - Upstream JSON-RPC error codes are preserved in tool results. The error code is reported under `_meta["io.contextforge/errorCode"]` and the result retains the `isError` shape. Previously the code was lost and the SDK made up a transport-level code. Clients that rely on a specific error code from the gateway's own fallback will see the upstream code instead.
- **Prompt error translation** ([#7204](https://github.com/IBM/mcp-context-forge/pull/7204)) - Prompt calls that fail with missing required arguments return `-32602` (`INVALID_PARAMS`). Upstream JSON-RPC errors are relayed with their original code and sanitized `data`. Previously the shape and code varied across failure paths.
- **Error response format standardization** ([#7079](https://github.com/IBM/mcp-context-forge/pull/7079)) - JSON-RPC error response bodies are now formatted consistently across all gateway paths using a shared `ErrorFormatter`. Clients that parsed the raw `detail` or `message` field of error responses may need to update their parsers.

#### **Observability & A2A**

- **W3C trace context in A2A invocations** ([#7093](https://github.com/IBM/mcp-context-forge/pull/7093)) - A2A invocations propagate W3C trace context.
- **Tenantless background spans** ([#7155](https://github.com/IBM/mcp-context-forge/pull/7155)) - OpenTelemetry suppresses tenantless background spans.

#### **Admin UI**

- **Admin UI edit modals** ([#7271](https://github.com/IBM/mcp-context-forge/pull/7271)) - Table rows stay in the `innerHTML` guard. Edit modals use delegated handlers.

#### **Build, CI & Dependencies**

- **OS package refresh before Docker security scans** ([#7186](https://github.com/IBM/mcp-context-forge/pull/7186)) - CI refreshes OS packages before Docker security scans.
- **Checkov skip placement** - Moved the checkov skip off the nginx `FROM` line.

### Changed

- **Duplicate `Gateway.last_seen` annotation removed** ([#6682](https://github.com/IBM/mcp-context-forge/pull/6682)) - Removed the duplicate model annotation.

### Documentation

- **Container image version bumping** ([#7137](https://github.com/IBM/mcp-context-forge/pull/7137)) - Replaced the manual UBI tag steps with `make container-bump-image-versions`.
- **Deprecation lifecycle** ([#6996](https://github.com/IBM/mcp-context-forge/pull/6996)) - Adopted the MCP-style deprecation lifecycle and recorded the deprecation backlog.

### Testing

- **Pytest warnings and redundant tests** ([#6895](https://github.com/IBM/mcp-context-forge/pull/6895)) - Eliminated pytest warnings, dead test code, and redundant auth tests.
- **Resource template federation** ([#6962](https://github.com/IBM/mcp-context-forge/pull/6962)) - Verified resource template federation through the gateway.
- **OAuth gateway membership** ([#7210](https://github.com/IBM/mcp-context-forge/pull/7210)) - Restored OAuth gateway membership regression coverage.
- **Pre-provisioned SSO** ([#7183](https://github.com/IBM/mcp-context-forge/pull/7183)) - Validated pre-provisioned SSO authentication and documented onboarding.
- **Live-gateway E2E suite** - Fixed suite ordering, error shapes, and cleanup.

### Chores

| PR | Description |
|----|-------------|
| [#7132](https://github.com/IBM/mcp-context-forge/pull/7132) | routine dependencies update - 2026-10-05 |
| [#7135](https://github.com/IBM/mcp-context-forge/pull/7135) | migrate Tailwind CSS v3 to v4 and fix npm CVEs |
| [#6769](https://github.com/IBM/mcp-context-forge/pull/6769) | validate the Code Engine registry secret and clarify env logging |
| [#7213](https://github.com/IBM/mcp-context-forge/pull/7213) | rate limit middleware updates |
| [#7250](https://github.com/IBM/mcp-context-forge/pull/7250) | replace `mcp-server-filesystem` examples with `mcp-server-fetch` |
| [#7257](https://github.com/IBM/mcp-context-forge/pull/7257) | routine dependency update |
| [#7267](https://github.com/IBM/mcp-context-forge/pull/7267) | `docker-compose.yml` dual-era test configuration |
| [#7199](https://github.com/IBM/mcp-context-forge/pull/7199) | follow-up to #6877 |
| [#7201](https://github.com/IBM/mcp-context-forge/pull/7201) | follow-up to #7157; ADR-057 |
| [#7200](https://github.com/IBM/mcp-context-forge/pull/7200) | follow-up to #6996 |

Release preparation bumped every version reference to 1.1.0, refreshed npm dependencies (12 packages updated, 0 vulnerabilities), bumped the `NODEJS_IMAGE` pin to 10.2-1792386062, updated `uv.lock` and `Cargo.lock`, normalised `.bumpversion.cfg` indentation, and removed Rust MCP leftovers from the Makefile, docs, and comments.

## [1.0.11] - 2026-09-28 - MCP Python SDK 2.x, Tool Preview, SSO Controls, and Live E2E Coverage

### Overview

Release 1.0.11 consolidates **57 PRs** focused on **the MCP Python SDK 2.x migration**, **tool preview**, **SSO linking and group-mapping controls**, **catalog and OAuth registration fixes**, **CORS and schema-validation hardening**, and **live black-box E2E coverage**:

- **Protocol & Transport** - Moved to `mcp>=2.0.0` with `mcp-types`, added opt-in modern protocol negotiation (`MCP_CLIENT_CONNECT_MODE`, `MCP_INBOUND_PROTOCOL_MODE`, `GATEWAY_MODERN_LISTENERS_ENABLED`, all legacy/off by default), and paginated every upstream `list_*` call.
- **Security & Auth** - CORS origin reflection now requires an explicit allowlist, schema validation refuses remote `$ref`s, SSO cross-provider linking is fail-closed behind `SSO_ALLOW_PROVIDER_LINKING`, SSO and SIEM output is XSS-hardened, and tool lookup caches are isolated per tenant scope.
- **API & Platform** - Added the tool preview endpoint, per-caller OAuth token status, a team search filter, passwordless SSO-only users, and MCP-compliant tool execution errors.
- **Operations** - Removed the stdio wrapper in favour of FastMCP, migrated the output length guard to the Rust-backed CPEX package, fixed OCP PGO Helm deployment on fresh clusters, and refreshed Python, Node.js, and Rust dependencies.
- **Testing** - Consolidated the live MCP E2E suites and added virtual server, user, token, team, and gateway lifecycle coverage against a running gateway.

### Added

#### **API & Platform**

- **Tool preview endpoint** ([#6443](https://github.com/IBM/mcp-context-forge/pull/6443)) - Added `POST /tools/preview/{name}` (and its `/v1` mount), a dry-run counterpart to tool invocation that validates arguments against the tool's `input_schema`, resolves local vs. federated targeting, and reports which plugin pre-invoke hooks would run, without ever dispatching the tool. Gated behind `MCPGATEWAY_TOOL_PREVIEW_ENABLED` (off by default) and the `tools.preview` RBAC permission. Only plugins tagged `preview_safe` actually run during a preview; every other hook that would run live is reported as a warning instead.
- **Per-caller OAuth token status** ([#6620](https://github.com/IBM/mcp-context-forge/pull/6620)) - `/oauth/status` reports the calling user's own token state instead of a shared gateway-level state.
- **Team search filter** ([#6652](https://github.com/IBM/mcp-context-forge/pull/6652)) - `GET /v1/teams/` accepts a `search_query` filter.
- **`APP_DOMAIN`-derived server URL** ([#6656](https://github.com/IBM/mcp-context-forge/pull/6656)) - `ServerRead` exposes a `url` built from `APP_DOMAIN`, so clients behind ingress proxies receive a reachable address.

#### **Security & Auth**

- **`private_key_jwt` token endpoint client authentication** ([#6988](https://github.com/IBM/mcp-context-forge/issues/6988)) - `oauth_config.token_endpoint_auth_method` now supports RFC 7523 `private_key_jwt`. Token requests on the client-credentials, authorization-code, refresh, and password flows include `client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer` and a signed `client_assertion` carrying `iss`, `sub`, `aud`, `iat`, `exp`, `jti`, and an optional `kid`. Configuration is validated at the API boundary, and an unknown method now fails closed instead of silently falling back to `client_secret_post`. Supported signing algorithms are asymmetric only (`RS256`, `RS384`, `RS512`, `ES256`, `ES384`, `ES512`, `PS256`); `token_endpoint_auth_signing_alg` and `private_key_jwt_kid` are optional. Signing keys are validated before persistence and again before signing: the effective key is resolved first, so a masked placeholder is checked against the key it preserves and stored ciphertext is decrypted rather than skipped, and RSA keys must be at least 2048 bits (RFC 7518 Sections 3.3 and 3.5). An absent, null, empty, or whitespace-only `token_endpoint_auth_method` keeps the historical `client_secret_post` default at every boundary. <!-- pragma: allowlist secret -->

- **Passwordless SSO-only users** ([#6603](https://github.com/IBM/mcp-context-forge/pull/6603)) - Users provisioned through SSO exist without a local password instead of carrying an unusable placeholder credential.
- **`SSO_ALLOW_PROVIDER_LINKING`** ([#6616](https://github.com/IBM/mcp-context-forge/pull/6616)) - Explicit, fail-closed setting (default `false`) that gates cross-provider sign-in for an already-linked email.

#### **Catalog & Plugins**

- **OAuth discovery metadata in the bundled catalog** ([#6613](https://github.com/IBM/mcp-context-forge/pull/6613)) - Seeded discovery metadata into `mcp-catalog.yml`, so OAuth-protected catalog entries register without manual endpoint entry.
- **Rust-backed output length guard** ([#6846](https://github.com/IBM/mcp-context-forge/pull/6846)) - Migrated the output length guard plugin to the Rust-backed CPEX package.

### Breaking Changes

- **Configurable header sanitization limit** ([#6654](https://github.com/IBM/mcp-context-forge/pull/6654)) - Added `MAX_HEADER_VALUE_LENGTH` with a 4096 default. Existing deployments without this setting retain current behavior. Python integrations importing the removed `MAX_HEADER_VALUE_LENGTH` module constants must use `settings.max_header_value_length`. Invalid pre-existing `MAX_HEADER_VALUE_LENGTH` environment values now fail startup. For large OAuth tokens, raise `MAX_HEADER_VALUE_LENGTH`, `MAX_HEADER_FIELD_SIZE_BYTES`, and `MAX_HEADER_TOTAL_SIZE_BYTES` together.
- **stdio wrapper removed in favour of FastMCP** - `mcpgateway/wrapper.py` (`python -m mcpgateway.wrapper`) and the Rust `crates/wrapper/` binary are removed. Clients that already speak Streamable HTTP need no bridge — point them at `/servers/<server_id>/mcp/` directly. For stdio clients such as Claude Desktop, use FastMCP's bridge (`uvx fastmcp-remote`); see [`docs/docs/using/clients/`](docs/docs/using/clients/) for per-client configuration. ([#6201](https://github.com/IBM/mcp-context-forge/pull/6201))
- **`invoke_tool` now enforces input-schema validation** ([#6443](https://github.com/IBM/mcp-context-forge/pull/6443)) - Live tool invocation (`tools/call`) now validates `arguments` against the tool's `input_schema` before dispatch, raising `ToolInvocationError` on a mismatch, via the same `_validate_tool_input_arguments` check `POST /tools/preview/{name}` uses (#5629). Previously `invoke_tool` never checked `arguments` against `input_schema` at all, so a tool whose callers relied on that gap will now reject calls it previously accepted. To find affected callers before enabling, preview the same arguments against `POST /tools/preview/{name}`: a `validated: false` response with an `invalid_arguments` warning is exactly what live invocation will now reject. Remediate by correcting the caller's arguments or by relaxing the tool's published `input_schema` to match what it actually accepts.
- **Tool execution failures return MCP-compliant errors** ([#6181](https://github.com/IBM/mcp-context-forge/pull/6181)) - A failed tool execution returns a protocol-conformant error result instead of the previous ad-hoc shape. Clients that parsed the old payload must read the MCP error fields.
- **MCP Python SDK 2.x** ([#6868](https://github.com/IBM/mcp-context-forge/pull/6868)) - The gateway now requires `mcp>=2.0.0`, `mcp-types>=2.0.0`, and `cpex>=0.1.4`, the first CPEX release built for `mcp` 2.x. Python consumers that import the gateway next to `mcp` 1.x must upgrade. Protocol behaviour is unchanged by default: `MCP_CLIENT_CONNECT_MODE` and `MCP_INBOUND_PROTOCOL_MODE` both default to `legacy`, and `GATEWAY_MODERN_LISTENERS_ENABLED` defaults to `false`. Set them to `auto` and `true` to negotiate the 2026-07-28 revision.

### Security

- JSON Schema validation now runs in a killable worker process whenever the schema carries a
  `pattern` or `patternProperties` keyword. A catastrophic regex in a tool or prompt schema
  can no longer stall a gateway worker. Registration is unchanged: a schema carrying such a
  pattern is still accepted, and an operator warning names it.

- **Outbound connection hardening** - Outbound HTTP requests now establish connections against an
  address that the outbound URL policy validated, while preserving the original hostname for the
  `Host` header and for TLS certificate verification. No configuration change is required.

  Operators should note the following behavior changes:

  - Outbound URL validation now runs even when `SSRF_PROTECTION_ENABLED=false`. The scheme allowlist,
    dangerous-protocol, control-character, embedded-credential and XSS checks in `SecurityValidator`
    apply unconditionally. Disabling SSRF protection previously disabled these unrelated checks as a
    side effect; it no longer does. A deployment that relied on that side effect to reach a
    non-HTTP(S) URL will now see it rejected.
  - Pooled upstream MCP sessions no longer follow HTTP redirects. An upstream that answers `/sse`
    with a 307 redirect to `/sse/` now fails instead of following it. Register the redirected URL
    directly if you rely on that behavior.
  - Connection setup fails closed when a caller-supplied HTTP client's TLS context cannot be read,
    rather than continuing with default trust material. Under `SKIP_SSL_VERIFY=true` the previous
    fallback would have meant no certificate verification at all.
  - Some outbound requests now connect to a single validated address instead of retrying every
    address returned by DNS. A dual-stack upstream whose first-sorted address is unreachable may now
    fail where a plain resolution previously fell through to the next address.
  - Requests that connect to a validated address now use a dedicated connection rather than a shared
    pool, so two destinations that resolve to the same address can no longer share a connection whose
    certificate was verified for only one of them.
  - Connection handling is unchanged when an environment proxy (`HTTP_PROXY`, `HTTPS_PROXY`,
    `ALL_PROXY`) applies to the target, since the proxy performs name resolution.


### Deprecated

- **gRPC upstream services** - Deprecated as of 2026-10-20 and sunsets on 2027-01-18. Registering gRPC services as upstreams (`MCPGATEWAY_GRPC_ENABLED`, the gRPC admin routes, and the `grpc` install extra) has no replacement and stops working at the sunset date. See [Deprecations](docs/docs/deprecations.md).
- **WebSocket upstreams** - Deprecated as of 2026-10-20 and sunsets on 2027-01-18. Gateway and catalog registrations with `ws://` or `wss://` URLs or `transport=WEBSOCKET` must move to Streamable HTTP or SSE. The gateway's client-facing WebSocket endpoint is not affected. See [Deprecations](docs/docs/deprecations.md).
- **Local observability data store** - Deprecated as of 2026-10-20 and sunsets on 2027-01-18. The internal trace, span, and metric tables and the Admin UI views that read them are replaced by OTel export (`OTEL_ENABLE_OBSERVABILITY=true`, `OTEL_EXPORTER_OTLP_ENDPOINT`). See [Deprecations](docs/docs/deprecations.md).

### Fixed

#### **Security & Auth**

- **CORS origin reflection requires an explicit allowlist in every environment** - In `development` and `staging`, an empty `ALLOWED_ORIGINS` made `SecurityHeadersMiddleware` reflect any request `Origin` and send `Access-Control-Allow-Credentials: true`. A malicious site could then read credentialed responses cross-origin. The middleware now reflects only origins listed in `ALLOWED_ORIGINS`. Deployments that set an empty `ALLOWED_ORIGINS` in non-production and rely on cross-origin access must list each origin explicitly. ([#6941](https://github.com/IBM/mcp-context-forge/pull/6941)) <!-- pragma: allowlist secret -->
- **Catalog registration ownership and visibility** - Catalog registrations now default to private, attribute ownership to the authenticated caller, enforce token/team scope, and preserve ownership during gateway transfer and user deletion ([#6036](https://github.com/IBM/mcp-context-forge/issues/6036)).
- **OAuth token scope resolution fails closed for indeterminate state** - Admin users with missing or malformed `token_teams` state and no cached JWT payload now fail closed to public-only scope (`[]`/403) instead of receiving unrestricted admin bypass (`None`). This prevents indeterminate scope from being silently promoted to unrestricted access ([#5980](https://github.com/IBM/mcp-context-forge/issues/5980)). ([#6004](https://github.com/IBM/mcp-context-forge/pull/6004))
- **Schema validation no longer resolves remote `$ref`s** ([#6443](https://github.com/IBM/mcp-context-forge/pull/6443)) - Tool input/output schemas are tool-controlled data, and `jsonschema`'s default registry resolves remote `$ref` URIs by fetching them over the network, which is reachable from tool preview and from every live invocation with an output schema. Non-local references are now refused outright, and validators are built against a registry that never retrieves, so an unresolvable reference fails validation closed instead of issuing a request.
- **SSO cross-provider relink misconfiguration and admin carryover** ([#6616](https://github.com/IBM/mcp-context-forge/pull/6616)) - Cross-provider sign-in for an already-linked email is now gated behind an explicit, fail-closed `SSO_ALLOW_PROVIDER_LINKING` setting (default `false`) instead of an always-on, misleadingly-logged auto-link ([#6431](https://github.com/IBM/mcp-context-forge/issues/6431)). When linking is enabled, relinking re-vets admin status against the new provider and demotes regardless of how admin was originally granted (`api`, manual, or `sso`), closing a privilege-carryover path where a manually-granted admin could relink to a provider that never vets for admin and silently keep `*` permissions. The refuse-path log message wording changed from "account-linking required" to "login refused"; update any log-based alerting that matched the old string.
- **Stored XSS on SSO and SIEM surfaces** ([#6615](https://github.com/IBM/mcp-context-forge/pull/6615)) - Hardened SSO and SIEM rendering against stored cross-site scripting ([#5856](https://github.com/IBM/mcp-context-forge/issues/5856)).
- **Dict-shaped SSO groups and roles claims** ([#6427](https://github.com/IBM/mcp-context-forge/pull/6427)) - SSO normalization flattens `groups` and `roles` claims delivered as objects instead of dropping them.
- **IBM Verify group mapping** ([#6610](https://github.com/IBM/mcp-context-forge/pull/6610)) - Implemented `IBM_VERIFY_GROUP_MAPPING`, so IBM Verify groups map onto teams.
- **Forced password change with a custom admin password** ([#6717](https://github.com/IBM/mcp-context-forge/pull/6717)) - Bootstrap skips the forced password-change flag when `PLATFORM_ADMIN_PASSWORD` is explicitly configured.
- **Tenant isolation for the tool lookup cache** ([#6968](https://github.com/IBM/mcp-context-forge/pull/6968)) - Tool lookups are cached per tenant scope, so one tenant's entry can no longer satisfy another tenant's lookup.
- **Outbound spec fetching** ([#6933](https://github.com/IBM/mcp-context-forge/pull/6933)) - Spec retrieval uses the shared HTTP client with a bounded cache, DNS pinning against rebinding, and single-flight deduplication of concurrent fetches.

#### **Gateway, Catalog & Tools**

- **Upstream list pagination** ([#6809](https://github.com/IBM/mcp-context-forge/pull/6809)) - Tool, prompt, resource, and resource-template discovery follows `nextCursor` until the server stops returning one, with repeated-cursor protection, instead of importing only the first page.
- **Large REST response truncation** ([#6200](https://github.com/IBM/mcp-context-forge/pull/6200)) - REST tool responses, including non-JSON bodies and JSON parse errors, are bounded by `REST_RESPONSE_TEXT_MAX_LENGTH` on every path rather than only on the JSON error path.
- **Empty resource content versus fetch failure** ([#6705](https://github.com/IBM/mcp-context-forge/pull/6705)) - An upstream fetch failure is no longer reported as an empty resource body.
- **Catalog OAuth credential persistence on registration** ([#6588](https://github.com/IBM/mcp-context-forge/pull/6588)) - OAuth credentials submitted with a catalog server registration now persist onto the created gateway's `oauth_config` in the same call, and "OAuth2.1 & API Key" catalog entries registered with no API key skip the doomed connection test instead of failing registration ([#5967](https://github.com/IBM/mcp-context-forge/issues/5967)). `requires_oauth_config` no longer clears just because `oauth_config` is set - it now means "disabled OAuth gateway", so a previously-authorized OAuth gateway that was manually disabled (credential rotation, maintenance) now shows the "OAuth Config Required" card instead of "Already Registered". Display-only; no data or access is lost.
- **Catalog discovery with empty MCP capabilities** ([#6758](https://github.com/IBM/mcp-context-forge/pull/6758)) - Servers that advertise no capabilities are still discovered instead of being skipped.
- **`auth_type` spelling drift in `mcp-catalog.yml`** ([#6795](https://github.com/IBM/mcp-context-forge/pull/6795)) - Normalised inconsistent `auth_type` values in the bundled catalog.
- **Health-check failure reason** ([#6368](https://github.com/IBM/mcp-context-forge/pull/6368)) - Gateway health checks persist the failure reason, so the cause survives past the check.
- **Async gateway audit sessions** ([#6455](https://github.com/IBM/mcp-context-forge/pull/6455)) - Gateway audit logging uses its own session, matching the separate-session audit pattern.
- **Empty `structuredContent` dicts** ([#6182](https://github.com/IBM/mcp-context-forge/pull/6182)) - An empty dict in `structuredContent` is preserved instead of being coerced away.
- **CPEX deny-path control telemetry** ([#6806](https://github.com/IBM/mcp-context-forge/pull/6806)) - Deny-path control telemetry is persisted instead of dropped.

#### **Admin UI & Catalog Assets**

- **Object types in `anyOf`/`oneOf` schemas** ([#6421](https://github.com/IBM/mcp-context-forge/pull/6421)) - The schema-driven form renders object branches of `anyOf` and `oneOf` instead of failing.
- **Catalog icon weight** ([#6852](https://github.com/IBM/mcp-context-forge/pull/6852)) - Normalized icon visual weight and stripped pale badge surrounds.

#### **Build, CI & Dependencies**

- **OCP PGO on fresh clusters** ([#6196](https://github.com/IBM/mcp-context-forge/pull/6196)) - Fixed Helm OCP PGO deployment failures on clusters with no prior install.
- **`package-lock.json` mutation during local dev** ([#6782](https://github.com/IBM/mcp-context-forge/pull/6782)) - `make dev` and `make serve` no longer rewrite `package-lock.json`.
- **Rust dependency advisories** ([#6831](https://github.com/IBM/mcp-context-forge/pull/6831)) - Upgraded `rustls` to 0.23.45 and `chacha20` to 0.10.2.
- **OCI image version label** - The image `version` label reports 1.0.11 and is tracked by bumpversion, so it no longer drifts from the package version.

### Documentation

- **IBM Cloud Code Engine deployment guide** ([#6290](https://github.com/IBM/mcp-context-forge/pull/6290)) - Added the missing env secret to the deployment steps.
- **ADR-025 and altk references** ([#6788](https://github.com/IBM/mcp-context-forge/pull/6788)) - Corrected package and image references.
- **Agent prose and clean code standards** ([#6803](https://github.com/IBM/mcp-context-forge/pull/6803)) - Adopted the ASD-STE100 prose rules and clean code standards for agent-authored content.
- **API-to-product vocabulary mapping** ([#6770](https://github.com/IBM/mcp-context-forge/pull/6770)) - Documented how API `gateway` and `server` map to the product terms "MCP server" and "virtual server".
- **Release documentation** ([#6764](https://github.com/IBM/mcp-context-forge/pull/6764)) - Updated the release process documentation.
- **MkDocs math rendering** - Updated the `pymdownx.arithmatex` format functions for pymdownx 12.x.

### Testing

- **Consolidated live MCP E2E suites** ([#6786](https://github.com/IBM/mcp-context-forge/pull/6786)) - Merged the overlapping live MCP suites into one.
- **Lifecycle coverage in the live E2E suite** - Added virtual server ([#6792](https://github.com/IBM/mcp-context-forge/pull/6792)), user ([#6833](https://github.com/IBM/mcp-context-forge/pull/6833)), token ([#6838](https://github.com/IBM/mcp-context-forge/pull/6838)), team ([#6844](https://github.com/IBM/mcp-context-forge/pull/6844)), and gateway registration with tool sync ([#6848](https://github.com/IBM/mcp-context-forge/pull/6848)) coverage.
- **Cross-replica consistency** ([#6804](https://github.com/IBM/mcp-context-forge/pull/6804)) - Verified E2E behaviour across replicas.
- **RBAC deny tests** ([#6874](https://github.com/IBM/mcp-context-forge/pull/6874)) - Fixed deny-path tests that swallowed `AssertionError` and therefore always passed.
- **Playwright suite repair** ([#6572](https://github.com/IBM/mcp-context-forge/pull/6572)) - Fixed broken Playwright tests.
- **Vault A2A tool test argument** ([#6967](https://github.com/IBM/mcp-context-forge/pull/6967)) - Corrected the tool argument name in the vault A2A-wrapped MCP tool test.
- **External IdP integration tests** ([#6797](https://github.com/IBM/mcp-context-forge/pull/6797)) - Allowed real DNS passthrough, so external IdP integration tests resolve providers.
- **`ephemeral_gateway` fixture collision** - `TestGatewayLifecycle` no longer fails with a 409 when the fixture gateway is already registered.

### Chores

| PR | Description |
|----|-------------|
| [#6718](https://github.com/IBM/mcp-context-forge/pull/6718) | align the publisher schema with the dataplane API |
| [#6763](https://github.com/IBM/mcp-context-forge/pull/6763) | update the Mend configuration |
| [#6791](https://github.com/IBM/mcp-context-forge/pull/6791) | pin `cpex` to 0.1.3 |
| [#6801](https://github.com/IBM/mcp-context-forge/pull/6801) | align CI coverage thresholds to 90% to match the Makefile |
| [#6512](https://github.com/IBM/mcp-context-forge/pull/6512) | run legacy-to-legacy conformance with verified baselines |
| [#6851](https://github.com/IBM/mcp-context-forge/pull/6851) | preserve colors in conformance output |

Release preparation bumped every version reference to 1.0.11 and refreshed Python, Node.js, and Rust dependencies.

## [1.0.10] - 2026-09-07 - OAuth Security, Observability, Plugin Context, and Reliability

### Overview

Release 1.0.10 consolidates **10 PRs** focused on **OAuth security and reliability**, **observability and session-affinity performance**, **plugin context propagation**, **Vault support for A2A agents**, **team management reliability**, and **dependency security**:

- **Security & Auth** - Rejects default passwords when authentication features are enabled, adds a strict post-OAuth redirect allowlist, and fixes cached team-membership checks during gateway OAuth authorization.
- **Gateway & Plugins** - Preserves plugin context across MCP tool, prompt, and resource hooks; supports Vault token injection for A2A agents exposed as MCP tools; and uses the configured public application domain for Vault OAuth callbacks.
- **Observability & Performance** - Adds affinity-path tracing, W3C trace propagation, optional Redis/HTTPX/SQLAlchemy instrumentation, and bounded concurrent affinity forwarding while preserving per-session ordering.
- **Reliability & Tooling** - Returns clear client errors for duplicate active team names, centralizes interrogate configuration, and refreshes Python and Node.js dependencies with security updates.

### Added

#### **Security & OAuth**

- **Post-OAuth redirect allowlist** ([#6411](https://github.com/IBM/mcp-context-forge/pull/6411)) - Added optional `redirect_uri_after_oauth` gateway configuration for returning users to an external application after Authorization Code OAuth. Redirects require an exact HTTPS origin configured by `OAUTH_REDIRECT_ALLOWED_ORIGIN` and are validated at configuration and callback time.

#### **Observability & Performance**

- **Affinity-path tracing and concurrent forwarding** ([#6164](https://github.com/IBM/mcp-context-forge/pull/6164)) - Added affinity-path spans, W3C trace propagation across affinity hops, optional Redis/HTTPX/SQLAlchemy auto-instrumentation, and bounded concurrent forwarding while preserving per-session FIFO ordering and timeout fallback.

#### **Plugins**

- **Vault support for A2A agents exposed as MCP tools** ([#6395](https://github.com/IBM/mcp-context-forge/pull/6395)) - Vault plugin now detects A2A-backed MCP tools, injects matching bearer tokens for tagged agents, and strips `X-Vault-Tokens` headers from forwarded requests.

### Breaking Changes

- **Enabled authentication rejects default passwords** ([#6570](https://github.com/IBM/mcp-context-forge/pull/6570)) - When Basic Auth or email authentication is enabled, empty, placeholder, and known-weak password values now fail startup. Set `BASIC_AUTH_PASSWORD` for `API_ALLOW_BASIC_AUTH=true` or `DOCS_ALLOW_BASIC_AUTH=true`; set `PLATFORM_ADMIN_PASSWORD` and `DEFAULT_USER_PASSWORD` for `EMAIL_AUTH_ENABLED=true`. Existing deployments must run `make init-secrets-patch-env` or update their deployment Secret before restarting. See the [migration guide](../docs/docs/operations/default-password-fail-closed-migration.md). <!-- pragma: allowlist secret -->

### Fixed

#### **OAuth & Gateway Access**

- **Team gateway OAuth access with cached users** ([#6589](https://github.com/IBM/mcp-context-forge/pull/6589)) - Gateway OAuth authorization now checks team membership through `TeamManagementService`, avoiding false `403` responses caused by detached cached user records.
- **Vault OAuth callback origin behind reverse proxies** ([#6556](https://github.com/IBM/mcp-context-forge/pull/6556)) - Vault authorization now builds its callback URI from `APP_DOMAIN` instead of the internal request origin, preventing identity providers from rejecting redirects behind ingress proxies.

#### **MCP Transport & Plugins**

- **Plugin context propagation over `/mcp`** ([#6140](https://github.com/IBM/mcp-context-forge/pull/6140)) - Streamable HTTP tool calls, prompt fetches, and resource reads now receive context created by `HTTP_PRE_REQUEST`, preserving cross-hook plugin state on the MCP transport.

#### **Teams & API Reliability**

- **Active team name collision handling** ([#6558](https://github.com/IBM/mcp-context-forge/pull/6558)) - Duplicate active team names now return controlled client errors instead of an internal server error. Platform administrators receive a specific `400`; other callers receive a non-disclosing `409`, including during concurrent insert races.

### Chores

| PR | Description |
|----|-------------|
| [#6530](https://github.com/IBM/mcp-context-forge/pull/6530) | remove pre-commit interrogate arguments so checks use the shared `pyproject.toml` configuration |
| [#6658](https://github.com/IBM/mcp-context-forge/pull/6658) | update Python and Node.js dependencies, rebuild the Admin UI bundle, and bump `fast-uri` to address four high-severity advisories |


### Fixed

- **SSO cross-provider relink misconfiguration and admin carryover** ([#6431](https://github.com/IBM/mcp-context-forge/issues/6431)) - Cross-provider sign-in for an already-linked email is now gated behind an explicit, fail-closed `SSO_ALLOW_PROVIDER_LINKING` setting (default `false`) instead of an always-on, misleadingly-logged auto-link. When linking is enabled, relinking now re-vets admin status against the new provider and demotes regardless of how admin was originally granted (`api`, manual, or `sso`), closing a privilege-carryover path where a manually-granted admin could relink to a provider that never vets for admin and silently keep `*` permissions. The refuse-path log message wording changed from "account-linking required" to "login refused"; update any log-based alerting that matched the old string.
- **Catalog OAuth credential persistence on registration** ([#6588](https://github.com/IBM/mcp-context-forge/pull/6588)) - OAuth credentials submitted with a catalog server registration now persist onto the created gateway's `oauth_config` in the same call, and "OAuth2.1 & API Key" catalog entries registered with no API key skip the doomed connection test instead of failing registration ([#5967](https://github.com/IBM/mcp-context-forge/issues/5967)). `requires_oauth_config` no longer clears just because `oauth_config` is set - it now means "disabled OAuth gateway", so a previously-authorized OAuth gateway that was manually disabled (credential rotation, maintenance) now shows the "OAuth Config Required" card instead of "Already Registered". Display-only; no data or access is lost.

## [1.0.9] - 2026-08-31 - mTLS, OAuth Quick Wins, Tool Preview, Catalog Actions, and Security Hardening

### Overview

Release 1.0.9 consolidates **41 PRs** focused on **inbound mTLS client certificate auth**, **MCP server OAuth improvements**, **pluggable OAuth token storage**, **tool preview and schema publishing**, **catalog gateway actions**, **TLS/SSL enhancements**, and **security hardening**:

- **Security & Auth** - Inbound mTLS (client certificate authentication), pluggable OAuth token storage with HashiCorp Vault backend, MCP server OAuth form quick wins (read-only redirect URI, drop password grant), session refresh and validate endpoints, default token creation to creator's personal team, invisible Unicode stripping from stored auth credentials, and catalog registration scope enforcement.
- **API & Platform** - MCP handshake test endpoint for Test Connection and virtual servers, new tool preview permission and preview functions, tool schema publishing to dataplane, catalog gateway actions backend support, gateway-side TLS override for end-to-end HTTPS, versioned API aliases, recent activity feed endpoint, and durable observability metrics endpoints.
- **Operations** - Experimental UI added to compose, SSL/TLS exposed for gateway pods, TLS cipher suite exposure, automated catalog icon generation, and load test consolidation.
- **Documentation** - Dynamic env production risk documentation for translate, live black-box test requirement policy.

### Added

#### **Security & Auth**

- **Inbound mTLS (client certificate authentication)** ([#6352](https://github.com/IBM/mcp-context-forge/pull/6352)) - Added inbound mTLS support for client certificate authentication.
- **MCP server OAuth form quick wins** ([#6315](https://github.com/IBM/mcp-context-forge/pull/6315)) - Read-only redirect URI and dropped password grant from MCP server OAuth form.
- **Session refresh and validate endpoints** ([#6235](https://github.com/IBM/mcp-context-forge/pull/6235)) - Added session refresh and validate endpoints.
- **Pluggable OAuth token storage with HashiCorp Vault backend** ([#5599](https://github.com/IBM/mcp-context-forge/pull/5599)) - Pluggable OAuth token storage with HashiCorp Vault backend.

#### **API & Platform**

- **MCP handshake test endpoint for Test Connection** ([#5934](https://github.com/IBM/mcp-context-forge/pull/5934)) - Added MCP handshake test endpoint for Test Connection.
- **Tool preview permission** ([#6321](https://github.com/IBM/mcp-context-forge/pull/6321)) - Added new permission for tool preview.
- **Tool preview functions** ([#6360](https://github.com/IBM/mcp-context-forge/pull/6360)) - Added preview functions to the tools service.
- **Tool schema publishing to dataplane** ([#6348](https://github.com/IBM/mcp-context-forge/pull/6348)) - Publish tool schemas to the dataplane.
- **Catalog gateway actions backend** ([#6355](https://github.com/IBM/mcp-context-forge/pull/6355)) - Support catalog gateway actions in backend.
- **Gateway-side TLS override** ([#6422](https://github.com/IBM/mcp-context-forge/pull/6422)) - Added gateway-side TLS override for end-to-end HTTPS.
- **Versioned API aliases** ([#6257](https://github.com/IBM/mcp-context-forge/pull/6257)) - Two new paths added as versioned API aliases.
- **Recent activity feed endpoint** ([#6292](https://github.com/IBM/mcp-context-forge/pull/6292)) - Recent activity feed endpoint (audit + security union).
- **Durable observability metrics endpoints** ([#6293](https://github.com/IBM/mcp-context-forge/pull/6293)) - Durable observability metrics endpoints for the home dashboard.

#### **Operations & Tooling**

- **Experimental UI in compose** ([#6320](https://github.com/IBM/mcp-context-forge/pull/6320)) - Added experimental UI to docker-compose.
- **SSL/TLS exposed for gateway pods** ([#6362](https://github.com/IBM/mcp-context-forge/pull/6362)) - SSL/TLS exposed for gateway pods.
- **TLS cipher suite exposure** ([#6483](https://github.com/IBM/mcp-context-forge/pull/6483)) - Exposed TLS cipher suite configuration.
- **Automated MCP server catalog icon generation** ([#6397](https://github.com/IBM/mcp-context-forge/pull/6397)) - Automated MCP server catalog icon generation.

### Breaking Changes

- **Enabled authentication rejects default passwords** - When Basic Auth or email authentication is enabled, empty, placeholder, and known-weak password values now fail startup. Set `BASIC_AUTH_PASSWORD` for `API_ALLOW_BASIC_AUTH=true` or `DOCS_ALLOW_BASIC_AUTH=true`; set `PLATFORM_ADMIN_PASSWORD` and `DEFAULT_USER_PASSWORD` for `EMAIL_AUTH_ENABLED=true`. Existing deployments must run `make init-secrets-patch-env` or update their deployment Secret before restarting. See the [migration guide](docs/docs/operations/default-password-fail-closed-migration.md). <!-- pragma: allowlist secret -->

### Fixed

#### **Security & Auth**

- **Default token creation to creator's personal team** ([#6354](https://github.com/IBM/mcp-context-forge/pull/6354)) - Token creation now defaults to the creator's personal team.
- **Reject/strip invisible Unicode in stored auth credentials** ([#6350](https://github.com/IBM/mcp-context-forge/pull/6350)) - Gateway rejects or strips invisible Unicode in stored auth credentials.
- **Enforce component-aware directory confinement on admin log download** ([#6393](https://github.com/IBM/mcp-context-forge/pull/6393)) - Enforced component-aware directory confinement on admin log download.
- **Harden local A2A egress handling** ([#6399](https://github.com/IBM/mcp-context-forge/pull/6399)) - Hardened local A2A egress handling.
- **Security hardening: catalog registration scope enforcement** ([#6247](https://github.com/IBM/mcp-context-forge/pull/6247)) - Security hardening for catalog registration scope enforcement.

#### **Gateway & Platform**

- **Missing migration columns in migrate_enc_secret** ([#6324](https://github.com/IBM/mcp-context-forge/pull/6324)) - Added missing migration columns to migrate_enc_secret.
- **MCP handshake test endpoint for virtual servers** ([#6405](https://github.com/IBM/mcp-context-forge/pull/6405)) - Added MCP handshake test endpoint for virtual servers.
- **Gateway/tool/prompt/resource audit rows in activity feed** ([#6351](https://github.com/IBM/mcp-context-forge/pull/6351)) - Render gateway/tool/prompt/resource audit rows correctly in activity feed.
- **Cache StatefulHTTP JWT admin lookups** ([#6437](https://github.com/IBM/mcp-context-forge/pull/6437)) - Cached StatefulHTTP JWT admin lookups.
- **Normalize bundled catalog icon bounds** ([#6441](https://github.com/IBM/mcp-context-forge/pull/6441)) - Normalized bundled catalog icon bounds.

#### **Deprecations & Cleanup**

- **Remove deprecated PUT /admin/users endpoint** ([#6304](https://github.com/IBM/mcp-context-forge/pull/6304)) - Removed deprecated PUT /admin/users endpoint and added sunset marker pre-commit hook.

#### **Build & CI**

- **CI venv recreation for broken Python symlink** ([#6302](https://github.com/IBM/mcp-context-forge/pull/6302)) - Recreate CI venv when cached Python symlink is broken.
- **Raise clippy large-error-threshold for mcp_runtime** ([#6349](https://github.com/IBM/mcp-context-forge/pull/6349)) - Raised clippy large-error-threshold for mcp_runtime.
- **Bump pinned UBI10 base image tags** ([#6413](https://github.com/IBM/mcp-context-forge/pull/6413)) - Bumped pinned UBI10 base image tags to pick up python3 CVE fix.

### Changed

- **Remove fast_test_server; consolidate load tests** ([#6192](https://github.com/IBM/mcp-context-forge/pull/6192)) - Removed fast_test_server and consolidated load tests.

### Documentation

- **Document dynamic env production risk** ([#6388](https://github.com/IBM/mcp-context-forge/pull/6388)) - Documented dynamic env production risk for translate.
- **Require live black-box tests where applicable** ([#6326](https://github.com/IBM/mcp-context-forge/pull/6326)) - Required live black-box tests where applicable.

### Chores

| PR | Description |
|----|-------------|
| [#6301](https://github.com/IBM/mcp-context-forge/pull/6301) | remove temporary min-release-age-exclude pins from .npmrc |
| [#6312](https://github.com/IBM/mcp-context-forge/pull/6312) | bump dependency-review-action from v4.9.0 to v5.0.0 |
| [#6319](https://github.com/IBM/mcp-context-forge/pull/6319) | .env.example cleanup |
| [#6325](https://github.com/IBM/mcp-context-forge/pull/6325) | tool invoke function refactor |
| [#6306](https://github.com/IBM/mcp-context-forge/pull/6306) | add MCP Apps live stack tests to TestRawJsonRpc |
| [#6398](https://github.com/IBM/mcp-context-forge/pull/6398) | fix Playwright gateway OAuth and team flakiness |
| [#6375](https://github.com/IBM/mcp-context-forge/pull/6375) | routine python/node dependency updates |


## [1.0.8] - 2026-08-17 - Plugin Discovery, MCP Apps Bridge, Catalog Registration, and Security Hardening

### Overview

Release 1.0.8 consolidates **29 PRs** focused on **plugin discovery and catalog registration**, **MCP Apps bridge messaging**, **security hardening**, **auth-secret migration tooling**, and **operational reliability**:

- **API & Platform** - Added v1 plugin discovery API, non-admin v1 catalog registration endpoint and frontend-compatible email links.
- **MCP Apps** - Standard MCP message support over the AppBridge for broader client compatibility.
- **Security** - Centralized Layer-1 visibility filtering across REST endpoints, sandboxed jq filter execution, login CSRF cookie binding to email and session jti, and admin team listing scoping by token teams.
- **Plugins** - A2A agent support in Vault plugin.
- **Operations** - Auth-secret migration script, benchmark CSV/HTML output, Python 3.12 minimum enforcement, unconditional `AUTH_ENCRYPTION_SECRET` strength restoration, and dependency updates.

### Breaking Changes

- **`AUTH_ENCRYPTION_SECRET` must now be a strong secret in every environment** ([#6113](https://github.com/IBM/mcp-context-forge/issues/6113)) - `AUTH_ENCRYPTION_SECRET` is now unconditionally required to be ≥ 32 characters, high-entropy, and not a known-weak value across all environments. Operators who were previously running with a weak value face two breaking changes on upgrade:

  1. **Startup failure** — the gateway refuses to start until a strong `AUTH_ENCRYPTION_SECRET` is set.
  2. **Silent decryption failure** — credentials stored under the old weak key (OAuth tokens, SSO secrets, tool/agent/LLM auth) become unreadable under the new strong key.

  **Action required before upgrading:** run the one-shot re-encryption script (`mcpgateway/scripts/migrate_enc_secret.py`) with the old and new keys while the gateway is stopped. See the full rotation guide at [`docs/docs/operations/auth-encryption-secret-rotation.md`](docs/docs/operations/auth-encryption-secret-rotation.md) for step-by-step instructions, deployment-specific commands, and special cases (Helm/Kubernetes, Python package consumers, rollback).

- **Python 3.11 no longer supported** - The minimum supported Python version is now **3.12**. Python 3.11 interpreters are rejected at install time via `requires-python = ">=3.12,<3.14"` in `pyproject.toml`. Upgrade to Python 3.12 or 3.13 before updating.

- **uv 0.6.9 or later required** - `pyproject.toml` now declares `required-version = ">=0.6.9"` under `[tool.uv]`. The `exclude-newer = "10 days"` relative duration syntax was introduced in uv 0.6.9; older versions silently fail to parse it, discard the lockfile, and re-resolve freely — which can pull in packages lacking Linux wheels. Upgrade uv before running `uv sync` or `uv lock`.


- **Admins see more rows from visibility-filtered endpoints** ([#4451](https://github.com/IBM/mcp-context-forge/issues/4451)) - Layer-1 visibility derivation in `main.py` is now centralized on `get_scoped_resource_access_context()` instead of being re-implemented inline at each call site. Response shapes, error codes, and non-admin visibility are unchanged; what changes is how many rows an **admin** token sees. No configuration or migration step is required, and the boundary that hides *other* users' private rows is unchanged and covered by deny-path tests. Two distinct changes are bundled here:

    - **Basic-auth and dev-mode admins gain admin bypass across every migrated call site** (27 in this change). The superseded inline derivation read `is_admin` only from a verified JWT payload, so an admin authenticating without one - basic auth, or `AUTH_REQUIRED=false` local setups - was narrowed to public-only. Such callers now receive the intended bypass: public + team + their own private rows. This is the wider-reaching of the two changes and affects an entire authentication mode.
    - **JWT-authenticated admins now see their own private rows on 10 endpoints** that previously discarded the caller's email when granting bypass, which dropped *every* private row including the admin's own: `GET /tags`, `GET /tags/{tag}/entities`, the JSON-RPC `completion/complete` method, the internal MCP `tools/list`, `resources/list`, `resources/read`, `prompts/list`, `prompts/get`, and `completion/complete` handlers, and `POST /appbridge/sessions`. On the AppBridge endpoint the effect was a hard failure rather than a short list: an admin opening a session against a `ui://` resource they own received `404 Resource not found`.
- **OAuth registered-client routes require named permissions** ([#6109](https://github.com/IBM/mcp-context-forge/pull/6109)) - `GET /oauth/registered-clients`, `GET /oauth/registered-clients/{gateway_id}`, and `DELETE /oauth/registered-clients/{client_id}` now enforce `admin.oauth_clients:read` / `admin.oauth_clients:delete` with admin bypass disabled. Admins holding `platform_admin` (assigned by every supported admin-provisioning path) are unaffected. Deployments that set `is_admin` directly in the database, or that point `DEFAULT_ADMIN_ROLE` at a custom role with no inherited path to `*`, must grant the new permissions. See [RBAC troubleshooting](docs/docs/manage/rbac.md) for an audit query.

- **Sample Python Sandbox Server** Sample MCP Server has been removed due to security concerns with the example and it will not be maintained as part of the ContextForge project. Note this is not part of the contextforge application.

### Added

#### **API & Platform**

- **v1 Plugin Discovery API** ([#5983](https://github.com/IBM/mcp-context-forge/pull/5983)) - Added v1 plugin discovery API.
- **Non-Admin v1 Catalog Register Endpoint** ([#5974](https://github.com/IBM/mcp-context-forge/pull/5974)) - Added non-admin v1 catalog registration endpoint.
- **Frontend-Compatible Email Links** ([#6209](https://github.com/IBM/mcp-context-forge/pull/6209)) - Added frontend-compatible email links.

#### **MCP Apps**

- **Standard MCP Messages over AppBridge** ([#5765](https://github.com/IBM/mcp-context-forge/pull/5765)) - Support standard MCP messages over the AppBridge.

#### **Plugins**

- **A2A Agents in Vault Plugin** ([#6079](https://github.com/IBM/mcp-context-forge/pull/6079)) - Support A2A agents in the Vault plugin.

#### **Operations & Tooling**

- **Benchmark CSV and HTML Output** ([#6210](https://github.com/IBM/mcp-context-forge/pull/6210)) - Added `--csv` and `--html` output to `benchmark-mcp-tools`.
- **Auth-Secret Migration Script** ([#6216](https://github.com/IBM/mcp-context-forge/pull/6216)) - Added migration script for `AUTH_ENCRYPTION_SECRET` rotation.

### Fixed

#### **Security & Auth**

- **Centralized Layer-1 Visibility Filter** ([#4654](https://github.com/IBM/mcp-context-forge/pull/4654)) - Centralized Layer-1 visibility filter across REST endpoints.
- **Login CSRF Cookie Binding** ([#6111](https://github.com/IBM/mcp-context-forge/pull/6111)) - Bound login CSRF cookie to email and session jti.
- **Sandboxed jq Filter Execution** ([#6205](https://github.com/IBM/mcp-context-forge/pull/6205)) - Sandboxed jq filter execution for tool `jsonpath_filter`.
- **Admin Team Listing Scoping** ([#6091](https://github.com/IBM/mcp-context-forge/pull/6091)) - Scoped admin team listings by token teams.

#### **Gateway & OAuth**

- **Unauthorized Auth-Code Gateway Refresh** ([#6128](https://github.com/IBM/mcp-context-forge/pull/6128)) - Report failure when refreshing an unauthorized auth-code gateway.
- **Token-Exchange Tool Discovery Trigger** ([#6162](https://github.com/IBM/mcp-context-forge/pull/6162)) - Added tool-discovery trigger for token-exchange gateways.
- **Test Connection Error Messages** ([#5930](https://github.com/IBM/mcp-context-forge/pull/5930)) - Improved Test Connection error messages.
- **Dataplane Transport Config** ([#6174](https://github.com/IBM/mcp-context-forge/pull/6174)) - Omitted transport from dataplane config.

#### **Admin UI**

- **CSRF Header on Import and Config Writes** ([#6161](https://github.com/IBM/mcp-context-forge/pull/6161)) - Attached CSRF header to import preview and configuration writes.

#### **Build & CI**

- **Make Dist Venv Preservation** ([#6093](https://github.com/IBM/mcp-context-forge/pull/6093)) - `make dist` no longer wipes the venv; fixed `MANIFEST.in` toml glob breaking `make verify`.
- **Benchmark Tool Drift** ([#6082](https://github.com/IBM/mcp-context-forge/pull/6082), [#6136](https://github.com/IBM/mcp-context-forge/pull/6136)) - Fixed `benchmark-mcp-tools` tool-argument, denylist, and pool-cap drift.
- **Branch Coverage Scope** ([#6208](https://github.com/IBM/mcp-context-forge/pull/6208)) - Scoped branch coverage to the pytest step to fix combine crash.

#### **Search & Catalog**

- **Opt-In Catalog Results** ([#6245](https://github.com/IBM/mcp-context-forge/pull/6245)) - Included opt-in catalog results in search.

### Chores

| PR | Description |
|----|-------------|
| [#6131](https://github.com/IBM/mcp-context-forge/pull/6131) | chore: patch timeouts for additionals span |
| [#6158](https://github.com/IBM/mcp-context-forge/pull/6158) | chore: update python dependencies/update min supported version to py3.12 |
| [#6160](https://github.com/IBM/mcp-context-forge/pull/6160) | chore: routine npm/rust dependency updates |
| [#6133](https://github.com/IBM/mcp-context-forge/pull/6133) | chore: remove experimental Rust request-logging masking extension |
| [#6108](https://github.com/IBM/mcp-context-forge/pull/6108) | chore: added AUTH_ENCRYPTION_SECRET unconditional strength enforcement |
| [#6125](https://github.com/IBM/mcp-context-forge/pull/6125) | test: replace fastmcp with the official mcp SDK in live-gateway tests |
| [#6234](https://github.com/IBM/mcp-context-forge/pull/6234) | chore: remove stale suggestion-mode option from .pylintrc |
| [#6231](https://github.com/IBM/mcp-context-forge/pull/6231) | chore: remove cpex_compat.py shim since cpex>=0.1.2 is declared |
| [#6217](https://github.com/IBM/mcp-context-forge/pull/6217) | test(sso): move Entra ID integration test to tests/integration |

## [1.0.7] - 2026-08-04 - Security Hardening, Unified Search, OAuth Improvements, Dataplane Enhancements, and Operational Reliability

### Overview

Release 1.0.7 consolidates **57 PRs** focused on **security hardening**, **unified search and catalog APIs**, **OAuth and CSRF improvements**, **dataplane publishing**, **CPEX control-execution telemetry**, **MCP Apps compatibility**, and **CI/operational reliability**:

- **Security** - Root URI policy hardening, token-scope enforcement, safer admin demotion, A2A authorization, REST outbound validation, CSRF response correctness, and patched container dependencies.
- **API & Platform** - Added v1 catalog and unified search endpoints, bulk team member creation, popup-based OAuth authorization, GatewayRead counts, and improved OAuth resource handling.
- **Dataplane & MCP** - Added per-backend header publication, opaque dataplane subject IDs, session-token identity resolution, and deprecated MCP Apps metadata compatibility.
- **Observability & Plugins** - Added CPEX control-execution telemetry and improved upstream MCP session diagnostics; replaced the in-tree SQL sanitizer with the maintained CPEX plugin.
- **Operations** - Improved Redis session recovery and connection handling, health-check recovery, s390x builds, production smoke checks, dependency security, and developer tooling.

### Breaking Changes

- **Unconditional weak-secret rejection** - `JWT_SECRET_KEY` placeholder and known-weak values now cause `SecurityConfigurationError` at startup in every environment, including development. The `__REPLACE_ME__` placeholder value is always rejected and will block startup. Update the `JWT_SECRET_KEY` manually to a strong secret (length > 32).

- **Root URI policy now defaults to deny** ([internal#294](https://github.ibm.com/contextforge-org/internal_issues/issues/294)) - Set `ROOT_ALLOWED_SCHEMES` before restart for every network scheme used by `DEFAULT_ROOTS` or new root registrations. `file://` roots additionally require `ROOT_ALLOW_FILE_SCHEME=true` and non-empty `ROOT_ALLOWED_FILE_PREFIXES`. Invalid `DEFAULT_ROOTS` abort gateway startup; configure policy before upgrading, not after.
  - **Root management API payloads are strict** - `POST /roots` rejects unknown fields. `PUT /roots/{root_uri}` accepts only optional `name`; existing full-root PUT payloads containing `uri`, `_meta`, or custom fields now return HTTP 422.
  - **Root-inclusive exports require unrestricted platform administration** - Unfiltered export includes roots and returns HTTP 403 for team-scoped administrators. Run backup exports with unrestricted platform-admin credentials, or explicitly exclude roots when a scoped export is intended.
  - **Root registrations are runtime state** - Roots are held in memory and are not database-persisted. Manual registrations do not survive process restart; configure `DEFAULT_ROOTS` together with matching root policy when persistent startup roots are required.

- **OAuth DCR endpoints now enforce un-narrowed admin scope** ([internal#460](https://github.ibm.com/contextforge-org/internal_issues/issues/460)) - `GET /oauth/registered-clients`, `GET /oauth/registered-clients/{gateway_id}`, and `DELETE /oauth/registered-clients/{client_id}` now reject narrowed and public-only admin tokens with `403 Forbidden`.

### Security

- Fixed SSRF vulnerability in `url_to_markdown_server` MCP server (CWE-918), including DNS-rebinding protection through connection pinning and configurable allowlisting.
- **API token scope enforcement** ([#4737](https://github.com/IBM/mcp-context-forge/pull/4737)) - Enforced scope-based access control for API tokens.
- **Search Token Scoping** ([#5668](https://github.com/IBM/mcp-context-forge/pull/5668)) - Applied token-scoped team filtering to unified search results for administrators.
- **Safe admin demotion** ([#5644](https://github.com/IBM/mcp-context-forge/pull/5644)) - Enforced safe rules when demoting administrators.
- **A2A admin edit authorization** ([#5922](https://github.com/IBM/mcp-context-forge/pull/5922)) - Hardened authorization for A2A administrative edits.
- **REST outbound validation** ([#5925](https://github.com/IBM/mcp-context-forge/pull/5925)) - Hardened validation of outbound REST tool requests.
- **Patched libpq dependency** ([#5809](https://github.com/IBM/mcp-context-forge/pull/5809)) - Bumped `UBI_MINIMAL` to include the patched libpq.

### Added

#### **API & Platform**

- **v1 Catalog API** ([#5544](https://github.com/IBM/mcp-context-forge/pull/5544)) - Added the v1 catalog API.
- **Unified Search API** ([#5610](https://github.com/IBM/mcp-context-forge/pull/5610)) - Added versioned `GET /v1/search` unified search endpoint.
- **Bulk Team Member Creation** ([#5626](https://github.com/IBM/mcp-context-forge/pull/5626)) - Added bulk member creation support to `TeamCreateRequest`.
- **Popup-Based OAuth Authorization** ([#5661](https://github.com/IBM/mcp-context-forge/pull/5661)) - Added popup authorization support with CSP-nonce'd `postMessage` responses for success and error paths.
- **Gateway Counts** ([#5657](https://github.com/IBM/mcp-context-forge/pull/5657)) - Added prompt and resource counts to `GatewayRead`.

#### **Dataplane & Observability**

- **Per-Backend Header Publication** ([#5924](https://github.com/IBM/mcp-context-forge/pull/5924)) - Published per-backend `add_headers` and `remove_headers` configuration.
- **CPEX Control-Execution Telemetry** ([#6003](https://github.com/IBM/mcp-context-forge/pull/6003)) - Added structured per-plugin enforcement observability on tool invocations. Requires CPEX >= 0.1.2 and is a silent no-op on older builds. Added `cpex.control.summary` and `cpex.control.result` spans, configurable result flattening and limits, attribute policies, and optional reason and agent-id emission.
- **Upstream MCP Session Diagnostics** ([#5631](https://github.com/IBM/mcp-context-forge/pull/5631)) - Improved diagnostics for upstream MCP session errors.

### Removed

- **`lint-install-hooks`, `lint-pre-commit`, `lint-pre-push` Make targets** - Removed with the legacy `lint-staged` hook scripts. Remediation: remove stale `.git/hooks/pre-commit` and `.git/hooks/pre-push`, then run `make configure-git`.
- **Granian HTTP server option** ([#5607](https://github.com/IBM/mcp-context-forge/pull/5607)) - Removed the Granian server option.
- **Obsolete Redis fallback references** ([#5645](https://github.com/IBM/mcp-context-forge/pull/5645)) - Removed obsolete `redis_fallback` configuration references.

### Changed

#### **Auth, OAuth & Transport**

- **OAuth Resource UI and Origin Handling** ([#4476](https://github.com/IBM/mcp-context-forge/pull/4476)) - Added the OAuth Resource UI field, origin fallback, and softened auto-derived validation.
- **Authorization-Code OAuth Reliability** ([#5244](https://github.com/IBM/mcp-context-forge/pull/5244)) - Resolved offline issues for authorization-code OAuth gateways.
- **Session-Token Identity Resolution** ([#5802](https://github.com/IBM/mcp-context-forge/pull/5802)) - Resolved session-token subject UUIDs to email in streamable HTTP authentication.
- **LLM Chat Session Resume** ([#5790](https://github.com/IBM/mcp-context-forge/pull/5790)) - Allowed any worker to resume LLM Chat sessions from Redis.
- **MCP Apps Metadata Compatibility** ([#5764](https://github.com/IBM/mcp-context-forge/pull/5764)) - Honoured deprecated flat `ui/resourceUri` metadata.

#### **Dataplane, Plugins & Middleware**

- **Opaque Dataplane Subject IDs** ([#5708](https://github.com/IBM/mcp-context-forge/pull/5708)) - Switched dataplane subjects to opaque identifiers.
- **SQL Sanitizer Plugin** ([#5961](https://github.com/IBM/mcp-context-forge/pull/5961)) - Replaced the in-tree `sql_sanitizer` with `cpex-sql-sanitizer`.
- **Auth-Context Middleware Refactor** ([#6008](https://github.com/IBM/mcp-context-forge/pull/6008)) - Extracted auth-context middleware registration into a testable submodule.

### Fixed

#### **Security, Auth & API**

- **RBAC Seeder Race** ([#4636](https://github.com/IBM/mcp-context-forge/pull/4636)) - Added unique constraints and migration remapping for active roles and user-role assignments, with savepoint/retry handling for concurrent bootstrap.
- **CSRF Status Code** ([#5917](https://github.com/IBM/mcp-context-forge/pull/5917)) - Returned `401` for unauthenticated write requests instead of misleading `403` responses.
- **LLM Settings CSRF** ([#5780](https://github.com/IBM/mcp-context-forge/pull/5780)) - Fixed CSRF failures when saving LLM settings in the Admin UI.
- **Resource URI Conflict Message** ([#5920](https://github.com/IBM/mcp-context-forge/pull/5920)) - Showed a specific message for duplicate resource URI conflicts.
- **Vite Rollup Fallback on s390x** ([#5779](https://github.com/IBM/mcp-context-forge/pull/5779), [#5836](https://github.com/IBM/mcp-context-forge/pull/5836), [#5958](https://github.com/IBM/mcp-context-forge/pull/5958)) - Fixed and force-installed the rollup fallback, including a Vite downgrade from 8 to 7 for s390x.
- **CSRF Name Override Startup Warning** ([#6078](https://github.com/IBM/mcp-context-forge/pull/6078)) - Emitted a startup warning when `CSRF_COOKIE_NAME` or `CSRF_TOKEN_NAME` are overridden to non-default values, surfacing the misconfiguration at boot rather than at request time as intermittent `403 CSRF_TOKEN_INVALID` errors.

#### **Reliability & Infrastructure**

- **Redis Connection Leak** ([#5711](https://github.com/IBM/mcp-context-forge/pull/5711)) - Fixed a Redis connection leak.
- **Health Check Recovery** ([#4862](https://github.com/IBM/mcp-context-forge/pull/4862)) - Increased health-check timeout from 5 seconds to 30 seconds and reset the failure counter after recovery.
- **Docker Compose Startup** ([#5808](https://github.com/IBM/mcp-context-forge/pull/5808)) - Restored gateway `HOST` binding and fast-time-server startup.
- **OAuth Callback JavaScript** ([#5997](https://github.com/IBM/mcp-context-forge/pull/5997)) - Removed a Python comment from JavaScript in the OAuth callback.
- **DCR Client Uniqueness** ([#5198](https://github.com/IBM/mcp-context-forge/pull/5198)) - Removed a blocking unique constraint for multi-user DCR clients.
- **Startup secret validation** - `JWT_SECRET_KEY` are validated at startup with a minimum 32-byte length requirement and a comprehensive blocklist of known-weak values.The `__REPLACE_ME__` placeholder value is always rejected and will block startup. Update the `JWT_SECRET_KEY` manually to a strong secret (length > 32).

- **Hardened Helm chart defaults** - `JWT_SECRET_KEY` in `charts/mcp-stack/values.yaml` now defaults to an empty string with deployment guidance, rather than shipping a sample weak key.
- **Docker Compose and entrypoint hardening** - Compose `:?` variable guards and entrypoint secret checks updated to match the new enforcement policy.
- **Helm non-root container startup** ([#6041](https://github.com/IBM/mcp-context-forge/pull/6041)) - Set `runAsUser` for postgres (999), redis (999), and fast-time-server (1001) so pods with `runAsNonRoot: true` no longer fail with `CreateContainerConfigError`. Also corrected `migration.image.tag` from `v1.0.6` to `v1.0.7` to ensure the four new Alembic migrations are applied by the init job.
- **E2E test view-modal race** ([#6084](https://github.com/IBM/mcp-context-forge/pull/6084)) - Re-checked the resources table and row count before reading the second row in the view-modal test, eliminating a re-render race that could cause a 60-second hang.

### Changed

#### **Security & Configuration**

- **`JWT_SECRET_KEY` placeholder rejection hardened** ([#6073](https://github.com/IBM/mcp-context-forge/pull/6073)) - The `__REPLACE_ME__` placeholder value for `JWT_SECRET_KEY` is now unconditionally rejected at startup in all environments. Update the `JWT_SECRET_KEY` manually to a strong secret (length > 32).

#### **Observability & Security**

- **Support bundle secret redaction** ([#6080](https://github.com/IBM/mcp-context-forge/pull/6080)) - Secret exclusion in generated bundles is now derived from the `Settings` model rather than a hand-maintained list, ensuring newly added secret-typed fields are automatically covered. Credentials are stripped from all string-valued `*_url` settings and `*_URL` environment variables uniformly. `csrf_secret_key` and `identity_claims_secret` are now typed as `SecretStr`.

### Documentation

- **OCP PGO Documentation** ([#5749](https://github.com/IBM/mcp-context-forge/pull/5749)) - Updated OCP PGO documentation.
- **CSRF, Middleware, and LLM Admin Documentation** ([#5979](https://github.com/IBM/mcp-context-forge/pull/5979)) - Documented CSRF protection, middleware ordering, and LLM admin endpoints.
- **Architecture Roadmap and Release History** ([#6037](https://github.com/IBM/mcp-context-forge/pull/6037)) - Updated the architecture roadmap and added release history.

### Known Issues

- **CSRF Validation Failure Saving LLM Provider/Model** ([#5739](https://github.com/IBM/mcp-context-forge/issues/5739)) - Saving an LLM Provider or Model in the Admin UI can fail with `403 CSRF validation failed`. Recurrence of the class of failure documented in [#5151](https://github.com/IBM/mcp-context-forge/issues/5151).
  - **Workaround:** Copy `CSRF_EXEMPT_PATHS` from `.env.example` into `.env` and restart the application.
- **LLM Chat Sessions Are In-Memory Only** ([#5740](https://github.com/IBM/mcp-context-forge/issues/5740)) - `redis_client` is hardcoded to `None`, so chat sessions are not shared across workers and are lost on process restart.
  - **Workaround:** Run a single worker (`--workers 1`) when session continuity is required.
- **LLM Chat Cannot Connect to a Same-Gateway Virtual Server** ([#5215](https://github.com/IBM/mcp-context-forge/issues/5215)) - The forwarded session token is rejected with `401` when LLM Chat targets a virtual server on the same gateway instance.
- **Tools Table Row Action Button Not Found** ([#5526](https://github.com/IBM/mcp-context-forge/issues/5526)) - The row action button is not found for the JSON-schema test tool in the Tools table.

### Chores

| PR | Description | Author |
|----|-------------|--------|
| [#5751](https://github.com/IBM/mcp-context-forge/pull/5751) | ci: enable all arch build for workflow_dispatch manual trigger | madhu-mohan-jaishankar |
| [#5269](https://github.com/IBM/mcp-context-forge/pull/5269) | fix(helm): resolve Helm chart linting issues | cafalchio |
| [#5775](https://github.com/IBM/mcp-context-forge/pull/5775) | chore(deps): bump cpex-secrets-detection to 0.3.10 | lucarlig |
| [#5788](https://github.com/IBM/mcp-context-forge/pull/5788) | fix detect secrets | prakhar-singh1928 |
| [#4453](https://github.com/IBM/mcp-context-forge/pull/4453) | chore: developer tooling housekeeping — git hooks, secrets-scan tooling, agent docs, ignore files | jonpspri |
| [#5756](https://github.com/IBM/mcp-context-forge/pull/5756) | ci: add compose production smoke check | madhu-mohan-jaishankar |
| [#5787](https://github.com/IBM/mcp-context-forge/pull/5787) | chore: fix pip-audit | prakhar-singh1928 |
| [#5840](https://github.com/IBM/mcp-context-forge/pull/5840) | chore: pin mcp>=1.28.1,<2 ahead of MCP Python SDK v2 stable release | Altamimi-Dev |
| [#5919](https://github.com/IBM/mcp-context-forge/pull/5919) | chore: update python dependencies | prakhar-singh1928 |
| [#5923](https://github.com/IBM/mcp-context-forge/pull/5923) | ci: create .env before compose-up in prod smoke check | madhu-mohan-jaishankar |
| [#5927](https://github.com/IBM/mcp-context-forge/pull/5927) | test: Remove redundant waits | gcgoncalves |
| [#5438](https://github.com/IBM/mcp-context-forge/pull/5438) | Follow-on refinements to Docker Security Scan job | jonpspri |
| [#6035](https://github.com/IBM/mcp-context-forge/pull/6035) | chore: bump cryptography to 50.0.0 | msureshkumar88 |
| [#6041](https://github.com/IBM/mcp-context-forge/pull/6041) | fix(helm): set runAsUser so non-root containers can start | madhu-mohan-jaishankar |
| [#6073](https://github.com/IBM/mcp-context-forge/pull/6073) | feat: relax AUTH_ENCRYPTION_SECRET enforcement in development environment | prakhar-singh1928 |
| [#6078](https://github.com/IBM/mcp-context-forge/pull/6078) | fix: warn at startup when CSRF cookie or header names are overridden | madhu-mohan-jaishankar |
| [#6080](https://github.com/IBM/mcp-context-forge/pull/6080) | chore: improve support bundle redaction and settings secret typing | msureshkumar88 |
| [#6084](https://github.com/IBM/mcp-context-forge/pull/6084) | fix(tests): re-check resources table before reading second row in view-modal test | gcgoncalves |

## [1.0.6] - 2026-07-22 - OAuth Token Exchange, Vault Credentials, MCP Apps, Dataplane Publishing, and Security Hardening

### Overview

Release 1.0.6 consolidates **61 PRs** focused on **OAuth RFC 8693 token exchange**, **HashiCorp Vault per-user credential resolution**, **MCP Apps support**, **dataplane resource and tool publishing**, **SSRF/TLS security hardening**, **plugin observability**, and **CI/DevOps improvements**:

- **Security** - SSRF/TLS validation in gRPC endpoint, SSRF validation for all OAuth config URLs, CSP modernisation, output neutralisation (CWE-117), global SSRF flag respected in gateway test endpoint, output-length guard resource bypass fix, and stricter auth-header key validation.
- **OAuth & Auth** - RFC 8693 On-Behalf-Of token exchange for OAuth gateways, unified email extraction across all resource operations, and Keycloak test-user collision fix.
- **Vault** - Per-user credential resolution from HashiCorp Vault for all auth types.
- **MCP Apps** - New MCP Apps support added to the platform.
- **Dataplane** - Publish original tool names, streamable-HTTP-only backends, resource URIs and capabilities, per-worker lock IDs with safer key TTL.
- **Plugins** - CPEX plugin trace context and metrics (G0+G1), metrics from 5 remaining bundled cpex-* plugins, single-worker initialisation across instances, fork-poisoned FileLock rebuild.
- **API & Fixes** - Bootstrap race condition fix, resource proxy templated reads, savepoint for personal-team cascade delete, 404 for missing server/gateway deletes, team invitation duplicate membership check.
- **CI / DevOps** - PR-scoped pyright workflow, s390x build flag, remove Slack direct-merge notification, remove Renovate in favour of Dependabot, Redis maxclients increase.

### Breaking Changes

- **Stricter `auth_headers` Key Validation (Gateways, Tools, A2A Agents)** ([#5314](https://github.com/IBM/mcp-context-forge/pull/5314)) - Header-key validation is now shared across all create/update schemas and the admin form. Keys with embedded whitespace (e.g. `X Api Key`) were previously accepted and stored as invalid HTTP header names that failed at invocation time; they are now rejected with a 422 at config time, and surrounding whitespace is trimmed before storage. Gateway or A2A configs relying on the old behaviour will need their header keys corrected on the next update.

  | | Before 1.0.6 | From 1.0.6 |
  |---|---|---|
  | Header key `X Api Key` | Accepted, stored, failed at invocation | Rejected with HTTP 422 at config time |
  | Header key ` Authorization ` | Accepted with leading/trailing spaces | Stored as `Authorization` (trimmed) |

### Added

#### **API & Platform**

- **POST /v1/mcp-servers/test Endpoint** ([#5443](https://github.com/IBM/mcp-context-forge/pull/5443)) - Added POST endpoint for connection testing.
- **GET /v1/resources/test/{resource_uri} Endpoint** ([#5455](https://github.com/IBM/mcp-context-forge/pull/5455)) - Added public resource test endpoint.
- **MCP Apps Support** ([#5079](https://github.com/IBM/mcp-context-forge/pull/5079)) - Added MCP Apps support to the platform.

#### **OAuth & Auth**

- **RFC 8693 Token Exchange** ([#5224](https://github.com/IBM/mcp-context-forge/pull/5224)) - Added On-Behalf-Of token exchange for OAuth gateways per RFC 8693.

#### **Vault**

- **Per-User Vault Credential Resolution** ([#5651](https://github.com/IBM/mcp-context-forge/pull/5651)) - Resolve per-user credentials from HashiCorp Vault for all auth types.

#### **Plugins & Observability**

- **CPEX Plugin Trace Context and Metrics** ([#5470](https://github.com/IBM/mcp-context-forge/pull/5470)) - Build and consume CPEX plugin trace context and metrics (G0+G1).
- **Remaining CPEX Plugin Metrics** ([#5611](https://github.com/IBM/mcp-context-forge/pull/5611)) - Consume metrics from 5 remaining bundled cpex-* plugins.

#### **Dataplane**

- **Publish Resource URIs and Capabilities** ([#5588](https://github.com/IBM/mcp-context-forge/pull/5588)) - Publish dataplane resource URIs and capabilities.

### Changed

#### **API**

- **Custom Auth Headers on Tools** ([#5314](https://github.com/IBM/mcp-context-forge/pull/5314)) - `POST /tools` and `PUT /tools/{tool_id}` now correctly persist the `auth_headers` array instead of silently storing `auth_value: null`. Invalid header keys/values are rejected with a 422 rather than an unhandled 500.

#### **Build & Packaging**

- **JS Libraries Packaged** ([#5481](https://github.com/IBM/mcp-context-forge/pull/5481)) - All JS libraries are now packaged into the bundle.
- **Move Rust and Go MCP Servers** ([#5425](https://github.com/IBM/mcp-context-forge/pull/5425)) - Moved Rust and Go MCP servers to the `contextforge-examples` repository.
- **Python Dependencies Update** ([#5605](https://github.com/IBM/mcp-context-forge/pull/5605)) - Updated Python dependencies.
- **Secrets Detection Version Bump** ([#5635](https://github.com/IBM/mcp-context-forge/pull/5635)) - Bumped SecretsDetection and updated field filter config.

### Fixed

#### **Security**

- **gRPC SSRF/TLS Validation** ([#5410](https://github.com/IBM/mcp-context-forge/pull/5410)) - Enforced SSRF and TLS validation in `GrpcEndpoint.start()`.
- **OAuth Config URL SSRF Validation** ([#5601](https://github.com/IBM/mcp-context-forge/pull/5601)) - Validated all `oauth_config` URLs to prevent SSRF during gateway registration.
- **Global SSRF Flag in Gateway Test** ([#5023](https://github.com/IBM/mcp-context-forge/pull/5023)) - Respected `ssrf_protection_enabled` global flag in the gateway test endpoint.
- **Output Length Guard Resource Bypass** ([#5619](https://github.com/IBM/mcp-context-forge/pull/5619)) - Fixed output length guard bypass via resource path.
- **CWE-117 Log Output Neutralisation** ([#5441](https://github.com/IBM/mcp-context-forge/pull/5441)) - Fixed improper output neutralisation in log statements.
- **CSP Modernisation** ([#5111](https://github.com/IBM/mcp-context-forge/pull/5111)) - Modernised Content Security Policy configuration.

#### **Auth**

- **Unified Email Extraction** ([#4821](https://github.com/IBM/mcp-context-forge/pull/4821)) - Unified email extraction across all resource operations.
- **Keycloak Test User Collision** ([#5647](https://github.com/IBM/mcp-context-forge/pull/5647)) - Renamed Keycloak test user to avoid email collision with default admin.

#### **API & Database**

- **Missing Server and Gateway Deletes** ([#5672](https://github.com/IBM/mcp-context-forge/pull/5672)) - `DELETE /servers/{id}` and `DELETE /gateways/{id}` now return `404 Not Found` instead of `403 Forbidden` when the target does not exist.
- **Personal Team Cascade Delete** ([#5659](https://github.com/IBM/mcp-context-forge/pull/5659)) - Used savepoint for personal team cascade delete and reordered FK deletes.
- **Team Invitation Duplicate Membership** ([#5543](https://github.com/IBM/mcp-context-forge/pull/5543)) - Check for existing team membership before accepting an invitation.
- **Bootstrap Resource Assignments Race** ([#5003](https://github.com/IBM/mcp-context-forge/pull/5003)) - Fixed race condition in `bootstrap_resource_assignments` on concurrent pod restart.
- **Resource Name Conflict Message** ([#5158](https://github.com/IBM/mcp-context-forge/pull/5158)) - Show meaningful conflict message for duplicate resource names.
- **Resource Name Uniqueness Constraint Revert** ([#5664](https://github.com/IBM/mcp-context-forge/pull/5664)) - Reverted resource name uniqueness constraint introduced in #5158.

#### **Dataplane & Transport**

- **Publish Original Tool Names** ([#5510](https://github.com/IBM/mcp-context-forge/pull/5510)) - Published `original_name` in `allowed_tool_names` from the dataplane publisher.
- **Streamable-HTTP Only Backends** ([#5519](https://github.com/IBM/mcp-context-forge/pull/5519)) - Dataplane publisher now publishes streamable-HTTP backends only.
- **Per-Worker Lock ID and Key TTL** ([#5517](https://github.com/IBM/mcp-context-forge/pull/5517)) - Fixed per-worker lock ID and made key TTL safer.
- **Templated Resource Proxy Reads** ([#5569](https://github.com/IBM/mcp-context-forge/pull/5569)) - Fixed templated resource proxy reads.
- **Content-Length Headers Causing Compression Errors** ([#5663](https://github.com/IBM/mcp-context-forge/pull/5663)) - Removed manual Content-Length headers that caused compression errors.

#### **A2A**

- **Safe Headers to Tool Pre-Invoke Hooks** ([#4925](https://github.com/IBM/mcp-context-forge/pull/4925)) - Pass safe headers to tool pre-invoke hooks in A2A.

#### **Plugins**

- **Single-Worker Plugin Initialisation** ([#5406](https://github.com/IBM/mcp-context-forge/pull/5406), [#5430](https://github.com/IBM/mcp-context-forge/pull/5430)) - Restricted non-hook plugin initialisation to a single worker across instances.
- **Fork-Poisoned FileLock Rebuild** ([#5654](https://github.com/IBM/mcp-context-forge/pull/5654)) - Rebuilt fork-poisoned FileLock and added back-off on health-check errors.

#### **Build & Infrastructure**

- **Redis maxclients Increase** ([#4724](https://github.com/IBM/mcp-context-forge/pull/4724)) - Raised Redis `maxclients` from 10000 to 15000 and reduced max connections.
- **Containerfile Premature Exit** ([#5596](https://github.com/IBM/mcp-context-forge/pull/5596)) - Removed premature exit in Containerfile and restored Go linting targets.
- **CI a2a-echo-agent Docker Scan** ([#5590](https://github.com/IBM/mcp-context-forge/pull/5590)) - Removed deleted a2a-echo-agent from docker-scan workflow and fixed Makefile actionlint quote.
- **ppc64le and s390x CSS Builds** ([#5620](https://github.com/IBM/mcp-context-forge/pull/5620)) - Fixed ppc64le and s390x CSS builds.

### Documentation

- **Generic MCP Extension Framework ADR** ([#5007](https://github.com/IBM/mcp-context-forge/pull/5007)) - Added ADR for the generic MCP extension framework.

### Known Issues

- **🔒 CSRF Validation Failure Saving LLM Provider/Model** ([#5739](https://github.com/IBM/mcp-context-forge/issues/5739)) – Saving an LLM Provider or Model in the Admin UI fails with `403 CSRF validation failed`. Recurrence of the class of failure documented in [#5151](https://github.com/IBM/mcp-context-forge/issues/5151).
  - **Workaround:** Copy the `CSRF_EXEMPT_PATHS` value from `.env.example` into your `.env` and restart the application.
- **💬 LLM Chat Sessions Are In-Memory Only** ([#5740](https://github.com/IBM/mcp-context-forge/issues/5740)) – `redis_client` is hardcoded to `None`, so chat sessions are not shared across workers and are lost on process restart. Under multi-worker gunicorn (the default for `make serve`), sessions will drop intermittently with no diagnostic message.
  - **Workaround:** Run a single worker (`--workers 1`) if session continuity is required.
- **🔗 LLM Chat Cannot Connect to a Same-Gateway Virtual Server** ([#5215](https://github.com/IBM/mcp-context-forge/issues/5215)) – The forwarded session token is rejected with a 401 by `/servers/{id}/mcp` when LLM Chat targets a Virtual Server on the same gateway instance.
- **🧪 Tools Table Row Action Button Not Found** ([#5526](https://github.com/IBM/mcp-context-forge/issues/5526)) – Row action button is not found for the JSON-schema test tool in the Tools table.

### Chores

| PR | Description | Author |
|----|-------------|--------|
| [#5545](https://github.com/IBM/mcp-context-forge/pull/5545) | ci: temporarily disable s390x builds on push to main | madhu-mohan-jaishankar |
| [#5513](https://github.com/IBM/mcp-context-forge/pull/5513) | ci(plugins): replace fast-time-server source build with pre-built Docker image | madhu-mohan-jaishankar |
| [#5503](https://github.com/IBM/mcp-context-forge/pull/5503) | ci: remove direct-merge Slack notification | madhu-mohan-jaishankar |
| [#4518](https://github.com/IBM/mcp-context-forge/pull/4518) | Improve test coverage on rbac admin delete tool | cafalchio |
| [#5515](https://github.com/IBM/mcp-context-forge/pull/5515) | test: wait for per-server route before compliance gateway_virtual runs | lucarlig |
| [#5523](https://github.com/IBM/mcp-context-forge/pull/5523) | test: align admin private-server listing test with owner matching | lucarlig |
| [#5482](https://github.com/IBM/mcp-context-forge/pull/5482) | test: retry live RBAC per-server access | lucarlig |
| [#5603](https://github.com/IBM/mcp-context-forge/pull/5603) | test(protocol): remove xfail for GAP-001/GAP-002 — log and progress notifications now relayed | jonpspri |
| [#5622](https://github.com/IBM/mcp-context-forge/pull/5622) | Update secrets and reset .secrets.baseline | brian-hussey |
| [#5623](https://github.com/IBM/mcp-context-forge/pull/5623) | FIX(CHORE): Remove renovate json file and update security.md to include dependabot | claudia-gray |
| [#5625](https://github.com/IBM/mcp-context-forge/pull/5625) | Fix playwright tests | gcgoncalves |
| [#5653](https://github.com/IBM/mcp-context-forge/pull/5653) | test: Fix pw test | gcgoncalves |
| [#5646](https://github.com/IBM/mcp-context-forge/pull/5646) | chore(templates): remove CSP-violating airgapped Tailwind JS branch | prakhar-singh1928 |
| [#5576](https://github.com/IBM/mcp-context-forge/pull/5576) | chore: update-release documentation | prakhar-singh1928 |
| [#5634](https://github.com/IBM/mcp-context-forge/pull/5634) | ci(pyright): add PR-scoped type check workflow and pyright-pr make target | madhu-mohan-jaishankar |
| [#5637](https://github.com/IBM/mcp-context-forge/pull/5637) | Update fix_file_headers to have generic default AUTHOR and defined COPYRIGHT | brian-hussey |
| [#5669](https://github.com/IBM/mcp-context-forge/pull/5669) | Update python call in fix_file_headers pre-commit to use uv run | brian-hussey |
| [#5703](https://github.com/IBM/mcp-context-forge/pull/5703) | Disable pyright (unintended consequence requiring full compliance) | brian-hussey |
| [#5605](https://github.com/IBM/mcp-context-forge/pull/5605) | chore: updated python dependencies | prakhar-singh1928 |
| [#5635](https://github.com/IBM/mcp-context-forge/pull/5635) | Version bump SecretsDetection and update field filter config | gandhipratik203 |
| [#5710](https://github.com/IBM/mcp-context-forge/pull/5710) | Update roadmap for 1.0.6 | jonpspri |

## [1.0.5] - 2026-07-07 - API Versioning, Auth Hardening, A2A Compatibility, and Build Consolidation

### Overview

Release 1.0.5 consolidates **60 PRs** focused on **API versioning and schema generation**, **security and auth hardening**, **A2A and MCP transport compatibility**, **Admin UI stability**, and **container/CI reliability**. This release introduces the `/v1` API surface, improves external identity-provider token handling, tightens sensitive-header behavior, and consolidates image build paths:

- **Security & Auth** - Environment-bound JWT validation, external OIDC bearer-token support, session-token admin bypass fixes, inbound passthrough-header denylist expansion, CSRF issuance fixes, and suppressed Pydantic validation details in HTTP responses.
- **API & MCP** - `/v1` API prefix support with legacy route aliases, OpenAPI-to-MCP tool schema generation, MCP tool title serialization, gateway transport validation, and gateway refresh validation-error propagation.
- **A2A & Transport** - JSON-RPC passthrough endpoint for SDK compatibility, A2A sensitive-header passthrough feature flag, A2A echo streaming and v1 agent card support, dataplane passthrough-header normalization, and MCP traceparent synchronization.
- **Admin UI & Tests** - Fixes for Firefox blur handling, roots panel menu state, registry partial registrations, maintenance panel CSP parser errors, flaky iframe team-selector tests, and broader plugin E2E coverage.
- **Build, Containers & CI** - Single Containerfile consolidation, UBI-minimal Rust runtime images, Python version updates, Rust lockfile checks, merge-queue Docker validation improvements, Slack merge-queue notifications, and package verification fixes.
- **Dependencies & Release Maintenance** - NPM audit fixes, `undici` upgrade, `prometheus-fastapi-instrumentator` bump, CPEX plugin package updates, and 1.0.5 release package refresh.

### Added

#### **API & MCP**

- **OpenAPI to MCP Tool Schema Generation** ([#5261](https://github.com/IBM/mcp-context-forge/pull/5261), [#5142](https://github.com/IBM/mcp-context-forge/issues/5142)) - Added `POST /v1/tools/generate-schemas-from-openapi` for generating MCP tool schemas from OpenAPI specifications without Admin UI dependencies.
- **MCP Tool Title Serialization** ([#5019](https://github.com/IBM/mcp-context-forge/pull/5019)) - Added `title` field support to MCP tool serialization paths.
- **Versioned API Prefix** ([#4403](https://github.com/IBM/mcp-context-forge/pull/4403)) - Served API endpoints under the `/v1` prefix, with compatibility work in follow-up fixes for legacy unversioned aliases.

#### **A2A & Transport**

- **A2A JSON-RPC Passthrough** ([#5313](https://github.com/IBM/mcp-context-forge/pull/5313)) - Added JSON-RPC passthrough endpoint for SDK compatibility.
- **A2A Sensitive Header Passthrough Flag** ([#5183](https://github.com/IBM/mcp-context-forge/pull/5183)) - Added `ENABLE_SENSITIVE_HEADER_PASSTHROUGH` support for controlled A2A passthrough-header behavior.
- **Fast-Time MCP Transport** ([#5299](https://github.com/IBM/mcp-context-forge/pull/5299)) - Added `rmcp` `/mcp` transport support plus a legacy SSE shim for the fast-time server.
- **MCP Trace Context Sync** ([#5465](https://github.com/IBM/mcp-context-forge/pull/5465)) - Synchronized MCP `_meta` traceparent values with outbound trace headers.

#### **Security & Auth**

- **External OIDC Bearer Tokens** ([#5200](https://github.com/IBM/mcp-context-forge/pull/5200)) - Added support for trusted external OIDC bearer tokens on API and MCP endpoints.

#### **Tests**

- **CPEX Plugin Gateway E2E Tests** ([#5332](https://github.com/IBM/mcp-context-forge/pull/5332)) - Added end-to-end integration tests for CPEX plugins in the gateway.

### Changed

#### **Security**

- **Environment-Bound JWTs** ([internal#292](https://github.ibm.com/contextforge-org/internal_issues/issues/292)) - Fixed cross-environment JWT acceptance. Gateway-issued tokens now carry an `env` claim and reject environment mismatches by default (`EMBED_ENVIRONMENT_IN_TOKENS=true`, `VALIDATE_TOKEN_ENVIRONMENT=true`). Added optional `DERIVE_KEY_PER_ENVIRONMENT` to bind HS* signing keys to the deployment environment, including explicit-secret mints.
- **Upgrade Guidance** - Use a distinct `JWT_SECRET_KEY` per environment and rotate long-lived tokens. Enabling `DERIVE_KEY_PER_ENVIRONMENT` invalidates tokens issued before it was turned on. RS*/ES* deployments must use distinct key pairs per environment.
- **Inbound Passthrough Header Denylist** ([#4726](https://github.com/IBM/mcp-context-forge/pull/4726)) - Expanded inbound passthrough denylist to block protocol-level headers.
- **Recursive Plugin Filter Scanning** ([#5243](https://github.com/IBM/mcp-context-forge/pull/5243)) - Added recursive scanning to `regex_filter` and `deny_filter`.

#### **Build & Containers**

- **Single Containerfile Consolidation** ([#5468](https://github.com/IBM/mcp-context-forge/pull/5468)) - Consolidated container builds to a single `Containerfile`.
- **UBI-Minimal Rust Runtime Images** ([#5404](https://github.com/IBM/mcp-context-forge/pull/5404)) - Migrated Rust server runtime images from `debian:trixie-slim` to `ubi-minimal`.
- **Python Version Updates** ([#5416](https://github.com/IBM/mcp-context-forge/pull/5416)) - Updated supported Python versions.
- **Rust Lockfile CI Checks** ([#5381](https://github.com/IBM/mcp-context-forge/pull/5381)) - Enforced Rust lockfile checks in CI.
- **Rust Workspace Coverage** ([#5305](https://github.com/IBM/mcp-context-forge/pull/5305)) - Added missing Rust crates to the workspace.

#### **CI / DevOps**

- **Merge Queue Docker Validation** ([#5371](https://github.com/IBM/mcp-context-forge/pull/5371)) - Sped up merge queue Docker validation.
- **Merge Queue Architecture Scope** ([#5476](https://github.com/IBM/mcp-context-forge/pull/5476)) - Excluded `s390x` and `ppc64le` from the merge queue gate.
- **Merge Queue Detection** ([#5483](https://github.com/IBM/mcp-context-forge/pull/5483)) - Detected queue merges by replaying PR timeline queue membership.
- **Slack Merge Queue Notifications** ([#5479](https://github.com/IBM/mcp-context-forge/pull/5479), [#5480](https://github.com/IBM/mcp-context-forge/pull/5480)) - Added and fixed Slack notifications for merge-queue ejection and direct merges.
- **Release Workflow Cleanup** ([#5423](https://github.com/IBM/mcp-context-forge/pull/5423)) - Removed redundant release workflows.

#### **Dependencies**

- **CPEX Plugin Packages** ([#5362](https://github.com/IBM/mcp-context-forge/pull/5362)) - Bumped CPEX plugin packages.
- **NPM Packages for 1.0.5** ([#5494](https://github.com/IBM/mcp-context-forge/pull/5494)) - Updated NPM packages for the 1.0.5 release.
- **Pre-commit Ruff Tooling** ([#5169](https://github.com/IBM/mcp-context-forge/pull/5169)) - Added Ruff check and formatter to pre-commit.

### Fixed

#### **Security & Auth**

- **Session Token Admin Bypass** ([#5239](https://github.com/IBM/mcp-context-forge/pull/5239)) - Fixed session-token admin bypass in `get_rpc_filter_context`.
- **Admin CSRF Issuance** ([#5497](https://github.com/IBM/mcp-context-forge/pull/5497)) - Fixed admin CSRF issuance for non-email platform-admin sessions.
- **Pydantic Validation Detail Exposure** ([#5087](https://github.com/IBM/mcp-context-forge/pull/5087)) - Suppressed Pydantic validation error details in HTTP responses.
- **Admin Personal Team Visibility** ([#5392](https://github.com/IBM/mcp-context-forge/pull/5392)) - Included an admin user's own personal team in `GET /teams`.

#### **API & Gateway**

- **Versioned Plugin Binding Routes** ([#5504](https://github.com/IBM/mcp-context-forge/pull/5504)) - Resolved double `/v1/v1` prefixes on tool plugin binding routes and restored legacy unversioned aliases.
- **FastAPI Router Path Compatibility** ([#5447](https://github.com/IBM/mcp-context-forge/pull/5447)) - Fixed router path behavior after FastAPI 0.137 changes.
- **Gateway Transport Validation** ([#5312](https://github.com/IBM/mcp-context-forge/pull/5312)) - Validated transport type on `GatewayCreate` and `GatewayUpdate`.
- **Gateway Refresh Validation Errors** ([#5317](https://github.com/IBM/mcp-context-forge/pull/5317)) - Propagated tool validation errors in gateway refresh responses.
- **Gateway Update Connection Errors** ([#5204](https://github.com/IBM/mcp-context-forge/pull/5204)) - Propagated connection errors during gateway update.
- **Multi-worker Session Affinity** ([#5393](https://github.com/IBM/mcp-context-forge/pull/5393)) - Eliminated multi-worker session-affinity forward amplification.
- **Dataplane Passthrough Headers** ([#5459](https://github.com/IBM/mcp-context-forge/pull/5459)) - Normalized dataplane passthrough headers.

#### **Admin UI**

- **Firefox Closest Blur Handling** ([#5315](https://github.com/IBM/mcp-context-forge/pull/5315)) - Fixed Firefox `closest` blur behavior.
- **Roots Panel Open Menu State** ([#5291](https://github.com/IBM/mcp-context-forge/pull/5291)) - Fixed roots panel open-menu undefined behavior.
- **MCP Registry Partial Registrations** ([#5197](https://github.com/IBM/mcp-context-forge/pull/5197)) - Restored missing `window.Admin` registrations in `mcp_registry_partial.html`.
- **Maintenance Panel CSP Parser Errors** ([#5163](https://github.com/IBM/mcp-context-forge/pull/5163)) - Resolved CSP parser errors in the maintenance panel.

#### **A2A & MCP Servers**

- **A2A Echo Healthcheck and Streaming** ([#5360](https://github.com/IBM/mcp-context-forge/pull/5360)) - Dropped broken `wget` healthcheck and added SSE streaming plus a v1 agent card.
- **Live Gateway IPv4 URLs** ([#5230](https://github.com/IBM/mcp-context-forge/pull/5230)) - Pinned MCP live-gateway client URLs to IPv4 to avoid localhost IPv6 stalls.

#### **Database & Multi-tenancy**

- **Tenant Isolation Constraints** ([#5161](https://github.com/IBM/mcp-context-forge/pull/5161)) - Removed global unique constraints that broke multi-tenant isolation.
- **Audit Trail Session Handling** ([#3178](https://github.com/IBM/mcp-context-forge/pull/3178)) - Removed shared DB session usage from audit trail calls to prevent inactive transaction errors.

#### **Build, Packaging & Dependencies**

- **Package Verification** ([#5491](https://github.com/IBM/mcp-context-forge/pull/5491)) - Fixed package verification.
- **Tagged Image Signing** ([#5363](https://github.com/IBM/mcp-context-forge/pull/5363)) - Fixed image signing on tagged versions.
- **Plugin Shutdown** ([#5400](https://github.com/IBM/mcp-context-forge/pull/5400)) - Fixed failed plugin shutdown behavior.
- **Admin Login Dependency Crash** ([#5397](https://github.com/IBM/mcp-context-forge/pull/5397)) - Bumped `prometheus-fastapi-instrumentator` to 8.0.1 to fix an admin login 500 crash.
- **Undici NPM Audit Fix** ([#5464](https://github.com/IBM/mcp-context-forge/pull/5464)) - Upgraded `undici` to 7.28.0.
- **Tailwind CDN Asset Removal** ([#5193](https://github.com/IBM/mcp-context-forge/pull/5193)) - Removed Tailwind CSS from `download-cdn-assets.sh`.
- **Load Test Tooling** ([#5277](https://github.com/IBM/mcp-context-forge/pull/5277), [#5456](https://github.com/IBM/mcp-context-forge/pull/5456)) - Removed JMeter load testing in favor of Locust and eliminated harness false positives across 30+ admin endpoints.

#### **Tests**

- **Playwright HTMX Race** ([#5310](https://github.com/IBM/mcp-context-forge/pull/5310)) - Fixed `test_should_handle_object_parameter_validation` by resolving an HTMX race and async evaluate error.
- **Iframe Team Selector Flake** ([#5444](https://github.com/IBM/mcp-context-forge/pull/5444)) - Stabilized flaky iframe team-selector tests.

#### **CI**

- **Anchore Scan Action** ([#5436](https://github.com/IBM/mcp-context-forge/pull/5436)) - Upgraded `anchore/scan-action` to v7.4.0 for Node 24 and skipped unfixable CVEs.

### Deprecation Notice

- Rust MCP runtime sidecar, Rust A2A runtime sidecar, and `ValidationMiddleware` are deprecated as of 2026-06-11 and will sunset on 2026-07-07. Use the Python MCP transport path, the Python A2A invocation path, and endpoint-level Pydantic or protocol-specific validation instead. See [Deprecations](../docs/docs/deprecations.md).

### Documentation

- **BeeAI Framework MCP Integration Guide** ([#5185](https://github.com/IBM/mcp-context-forge/pull/5185)) - Added BeeAI Framework MCP integration documentation.
- **Session Affinity Alternatives** ([#5083](https://github.com/IBM/mcp-context-forge/pull/5083)) - Added architecture trade-off documentation for session-affinity alternatives.

### Chores

| PR | Description | Author |
|----|-------------|--------|
| [#4695](https://github.com/IBM/mcp-context-forge/pull/4695) | cleanup/2373-sonar-code-duplication-list-tools | Nayana-R-Gowda |
| [#5354](https://github.com/IBM/mcp-context-forge/pull/5354) | Fix chores changelog | cafalchio |
| [#5387](https://github.com/IBM/mcp-context-forge/pull/5387) | chore: rename .pre-commit-lite.yaml to .pre-commit-config.yaml | jonpspri |
| [#5423](https://github.com/IBM/mcp-context-forge/pull/5423) | chore(ci): remove redundant release workflows | madhu-mohan-jaishankar |
| [#5483](https://github.com/IBM/mcp-context-forge/pull/5483) | ci: detect queue merges by replaying PR timeline queue membership | madhu-mohan-jaishankar |
| [#5480](https://github.com/IBM/mcp-context-forge/pull/5480) | Ci/slack merge queue fixes | madhu-mohan-jaishankar |
| [#5479](https://github.com/IBM/mcp-context-forge/pull/5479) | ci: add Slack notifications for merge queue ejection and direct merges | madhu-mohan-jaishankar |
| [#5476](https://github.com/IBM/mcp-context-forge/pull/5476) | ci: exclude s390x/ppc64le from merge queue gate | madhu-mohan-jaishankar |
| [#5464](https://github.com/IBM/mcp-context-forge/pull/5464) | fix: upgrade undici to 7.28.0 (npm audit) | marekdano |
| [#5416](https://github.com/IBM/mcp-context-forge/pull/5416) | update python versions | cafalchio |
| [#5371](https://github.com/IBM/mcp-context-forge/pull/5371) | chore: speed up merge queue Docker validation | lucarlig |
| [#5362](https://github.com/IBM/mcp-context-forge/pull/5362) | chore: bump cpex plugin packages | lucarlig |
| [#5305](https://github.com/IBM/mcp-context-forge/pull/5305) | chore: add missing rust crates to workspace | lucarlig |
| [#5277](https://github.com/IBM/mcp-context-forge/pull/5277) | Fix: Remove JMeter load testing to rely only on locust load testing | claudia-gray |
| [#5169](https://github.com/IBM/mcp-context-forge/pull/5169) | Added ruff check and formatter to pre-commit | cafalchio |
| [#5494](https://github.com/IBM/mcp-context-forge/pull/5494) | chore: update npm packages for 1.0.5 | cafalchio |


## [1.0.4] - 2026-06-23 - Rust Server Migration, Security Fixes, and Build Hardening

### Overview

Release 1.0.4 consolidates **35+ PRs** focused on **Rust server migration**, **security and auth correctness**, **multi-architecture build hardening**, and **database reliability**. This release migrates test servers to Rust and resolves a broad set of auth, CSRF, login, and container build issues:

- **🔐 Security & Auth** - Keycloak SSO role merging from `access_token`, `client_secret_basic` support for SSO token exchange, CSRF exempt-path fixes, login redirect loop fix, and OAuth `auth_type` propagation fix for tool creation.
- **🦀 Rust Servers** - Slow-time MCP test server migrated to Rust (breaking binary path change), Rust benchmark server added replacing Go, Rust A2A echo agent added for integration testing.
- **🛡️ FedRAMP / Build** - s390x `rustup` fix, hermetic wheel closure for s390x/ppc64le multiplatform builds, `Containerfile.lite` venv fix, PyPI UI bundle fix, PyO3 and Rust CI dependency updates.
- **🗄️ Database & Performance** - DB connection pool multiplication resolved, lazy log formatting migration across services, tag length made configurable via env vars.
- **🌐 API** - RFC 6585 HTTP status code compliance (429, etc.), HTTP 202 Accepted response support for async operations.
- **🔧 CI / DevOps** - Hadolint via Docker image, docker-scan scoped to merge queue, linting-full moved to merge queue, npm audit fixes, release dependency lock refresh, `cpex-rate-limiter` bump to 0.1.4.

### Added

#### **🔐 Security & Auth**

- **🔑 client_secret_basic SSO Token Exchange** ([#5132](https://github.com/IBM/mcp-context-forge/pull/5132)) – `client_secret_basic` HTTP Basic Auth support for SSO token exchange. Broadens compatibility with OAuth 2.0 compliant identity providers.

#### **🌐 API**

- **📋 RFC 6585 HTTP Status Code Compliance** ([#4797](https://github.com/IBM/mcp-context-forge/pull/4797)) – RFC 6585 compliant HTTP status codes (429, etc.). Improves API standards conformance.
- **✅ HTTP 202 Accepted Response** ([#5210](https://github.com/IBM/mcp-context-forge/pull/5210)) – HTTP 202 Accepted response support for async operations. Enables proper async API patterns.

#### **🦀 Rust Servers**

- **⚡ Rust Benchmark Server** ([#5091](https://github.com/IBM/mcp-context-forge/pull/5091)) – Rust benchmark server replaces the Go benchmark server; benchmark compose profiles rewired to build from `mcp-servers/rust/benchmark-server`. **Breaking:** binary paths move from `./dist/benchmark-server` to `./target/release/benchmark-server`.
- **🤖 Rust A2A Echo Agent** ([#5092](https://github.com/IBM/mcp-context-forge/pull/5092)) – Rust implementation of an A2A echo agent for integration testing. Provides a fast, low-overhead test target.

### Changed

#### **🦀 Rust Servers**

- **⚡ Slow-Time Server Migrated to Rust** ([#5090](https://github.com/IBM/mcp-context-forge/pull/5090)) – Slow-time MCP test server migrated from Python to Rust. **Breaking:** binary paths and compose targets change; update any local scripts referencing the old Python entrypoint.

#### **🔧 Infrastructure & DevOps**

- **🔒 Security Policy — IBM PSIRT** ([#5225](https://github.com/IBM/mcp-context-forge/pull/5225)) – Security vulnerability reporting redirected to IBM PSIRT. Aligns with IBM security disclosure process.
- **📦 cpex-rate-limiter Bump to 0.1.4** ([#5242](https://github.com/IBM/mcp-context-forge/pull/5242)) – Bumped `cpex-rate-limiter` dependency to 0.1.4. Picks up upstream rate-limiter fixes.
- **📝 Lazy Log Formatting** ([#4749](https://github.com/IBM/mcp-context-forge/pull/4749)) – Migrated f-string log calls to lazy `%`-style across services. Avoids string interpolation overhead when log level is suppressed.
- **🔒 Configurable Tag Length** ([#5178](https://github.com/IBM/mcp-context-forge/pull/5178)) – Tag length now configurable via environment variables. Enables site-specific tag truncation policy.
- **🔒 CODEOWNERS Update** ([#5275](https://github.com/IBM/mcp-context-forge/pull/5275)) – Updated code owners for certain topics. Ensures correct review routing.

#### **🖥️ CI**

- **🔍 Linting-Full Moved to Merge Queue** ([#5189](https://github.com/IBM/mcp-context-forge/pull/5189)) – Full repo lint sweep moved to merge queue gate. Reduces PR feedback noise while maintaining merge quality.
- **🔒 Docker-Scan Scoped to Merge Queue** ([#5209](https://github.com/IBM/mcp-context-forge/pull/5209)) – Docker vulnerability scan scoped to PR lint + merge-queue gate. Avoids redundant scans on every push.
- **⬛ Hadolint via Docker Image** ([#5259](https://github.com/IBM/mcp-context-forge/pull/5259)) – Hadolint run via Docker image to satisfy org Actions allowlist. Removes dependency on non-allowlisted GitHub Action.
- **⏩ Skip CI for Secrets Baseline Commits** ([#5012](https://github.com/IBM/mcp-context-forge/pull/5012)) – Full CI skipped for `detect-secrets` baseline-only commits. Reduces unnecessary CI load.
- **📌 Pin buildx Version** – Pinned `setup-buildx-action` to a fixed version to avoid Docker Hub rate-limit failures. Prevents intermittent CI build failures from upstream rate limiting.

### Fixed

#### **🔐 Security & Auth**

- **🔑 Keycloak SSO Role Merging from access_token** ([#5330](https://github.com/IBM/mcp-context-forge/pull/5330)) – Merge Keycloak realm/client roles from `access_token` instead of only `userinfo`/`id_token`. Fixes missing roles for clients with roles only in `access_token`.
- **🔒 CSRF Exempt Paths** ([#5157](https://github.com/IBM/mcp-context-forge/pull/5157)) – Added missing API paths to `csrf_exempt_paths`; fixed env drift between config and middleware. Prevents spurious CSRF rejections on valid API calls.
- **🔄 Login Redirect Loop** ([#5203](https://github.com/IBM/mcp-context-forge/pull/5203)) – Fixed login redirect loop. Prevents infinite redirect cycle after authentication.
- **🔧 OAuth auth_type Ignored in Tool Creation** ([#5180](https://github.com/IBM/mcp-context-forge/pull/5180)) – OAuth `auth_type` offered in Add Tool form was silently ignored by `POST /tools` and `POST /admin/tools`. Fix propagates auth type through tool creation pipeline.

#### **🧪 Tests**

- **🧪 Playwright: FK Cascade and Team Delegation** ([#5211](https://github.com/IBM/mcp-context-forge/pull/5211)) – Fixed user deletion FK cascade and team selector delegation in Playwright tests. Stabilizes E2E test suite.

#### **🛡️ FedRAMP / FIPS Compliance**

- **🔧 python3 Symlink After subscription-manager** ([#5119](https://github.com/IBM/mcp-context-forge/pull/5119)) – Re-assert `python3` symlink after `subscription-manager` clobbers it in FedRAMP builds. Fixes Python invocation failure in RHEL-based FedRAMP images.

#### **🦀 Rust / Build**

- **📦 PyO3 Dependency Update** ([#5208](https://github.com/IBM/mcp-context-forge/pull/5208)) – Updated PyO3 dependency. Resolves compatibility issue with newer Rust toolchain.
- **🔧 Rust CI Dependencies** ([#5227](https://github.com/IBM/mcp-context-forge/pull/5227)) – Updated Rust CI dependencies. Fixes CI failures from stale dependency pins.
- **🔧 s390x Containerfile rustup** ([#5207](https://github.com/IBM/mcp-context-forge/pull/5207)) – Updated s390x Containerfile to use `rustup` for the latest Rust compiler. Fixes s390x builds broken by toolchain version mismatch.
- **📦 A2A Image Workspace Members** ([#5268](https://github.com/IBM/mcp-context-forge/pull/5268)) – Include workspace members in the A2A image build. Fixes missing crates in multi-workspace Docker builds.
- **🐳 Containerfile.lite Empty Venv** ([#5278](https://github.com/IBM/mcp-context-forge/pull/5278)) – Fixed `Containerfile.lite` shipping an empty venv masked by a stray `|| true`. Restores correct Python environment in the lite image.
- **🐳 Hermetic Wheel Closure s390x/ppc64le** ([#5287](https://github.com/IBM/mcp-context-forge/pull/5287)) – Hermetic wheel closure for s390x/ppc64le multiplatform builds. Prevents platform-specific wheel contamination in multi-arch images.
- **📦 PyPI Bundle UI Files** ([#5202](https://github.com/IBM/mcp-context-forge/pull/5202)) – Bundle UI files on PyPI build. Fixes missing Admin UI assets in PyPI-installed package.

#### **🗄️ Database & Infrastructure**

- **🔗 DB Connection Pool Multiplication** ([#4696](https://github.com/IBM/mcp-context-forge/pull/4696)) – Resolved database connection pool multiplication. Prevents pool exhaustion under concurrent load.
- **📦 Duplicate python-multipart in uv.lock** ([#5316](https://github.com/IBM/mcp-context-forge/pull/5316)) – Removed duplicate `python-multipart` entry in `uv.lock`. Fixes dependency resolution warnings.
- **📦 npm Audit Fix** ([#5301](https://github.com/IBM/mcp-context-forge/pull/5301)) – Applied `npm audit fix` for UI dependency vulnerabilities.

### Chores

| PR | Description | Author |
|----|-------------|--------|
| [#5179](https://github.com/IBM/mcp-context-forge/pull/5179) | chore: deprecate runtime sidecars and validation middleware | lucarlig |
| [#5302](https://github.com/IBM/mcp-context-forge/pull/5302) | chore: refresh release dependency locks | lucarlig |
| [#5308](https://github.com/IBM/mcp-context-forge/pull/5308) | docs: add cargo-vet prune release step | lucarlig |
| [#5173](https://github.com/IBM/mcp-context-forge/pull/5173) | docs: add LLM Gateway feature documentation | jonpspri |
| [#4846](https://github.com/IBM/mcp-context-forge/pull/4846) | docs: clarify contribution guidelines | lucarlig |
| [#4897](https://github.com/IBM/mcp-context-forge/pull/4897) | docs: clarify section 14 manual testing expected behaviours | msureshkumar88 |
| [#5242](https://github.com/IBM/mcp-context-forge/pull/5242) | chore: bump cpex-rate-limiter to 0.1.4 | gandhipratik203 |
| [#5275](https://github.com/IBM/mcp-context-forge/pull/5275) | chore: update code owners for certain topics | brian-hussey |
| [#5012](https://github.com/IBM/mcp-context-forge/pull/5012) | chore: skip full CI for secrets baseline commits | lucarlig |
| [#4749](https://github.com/IBM/mcp-context-forge/pull/4749) | chore(logging): migrate f-string log calls to lazy %-style | msureshkumar88 |
| [#5311](https://github.com/IBM/mcp-context-forge/pull/5311) | chore: Release  | cafalchio |

## [1.0.3] - 2026-06-10 - Auth & JWT Cleanup, Admin UI Fixes, FedRAMP/FIPS Hardening, and Bug Fixes

### Overview

Release 1.0.3 consolidates **61 PRs** focused on **authentication and JWT hardening**, **FedRAMP/FIPS compliance**, **rate-limiter and plugin improvements**, **performance/caching**, and a broad set of **bug fixes**. This release cleans up the JWT token model, strengthens FIPS/STIG compliance, and improves multi-architecture builds and CI reliability:

- **🔐 Security & Auth** - JWT token cleanup (UUID-based subjects, JIT credential resolution), OAuth audience parameter support, CSRF cookie name standardization, same-origin cookie auth for OAuth callbacks, API-token idle-timeout handling, SSO callback redirect fixes, PII redaction in logs, and CA-cert validation handling for authless MCPs.
- **🖥️ Admin UI** - Alpine.js CSP migration and component consolidation, Teams panel loading fix, script-defer race-condition fix, SRI hash fixes, and plugin operator labels.
- **🛡️ FedRAMP / FIPS Compliance** - Opt-in FIPS compliance mode with parameterized base images, additional STIG controls, dotfile permission modes, and `/app` ownership adjustments.
- **🧩 Plugins & Rate Limiting** - Tightened plugin-bindings payload surface, dedicated Redis instance support for the rate limiter, CPEX plugin regression fixes and metadata resolution, and tool pre-invoke diagnostics.
- **⚡ Performance & Caching** - AuthCache full-team-object storage, token-revocation caching, team cache hardening, metrics aggregation throttling, and a faster Rust fast-test server.
- **🏗️ Build & CI** - Multi-architecture (s390x) wheels, merge-queue gates, FIPS-capable base images, container hardening, and node/Playwright CI fixes.
- **🐛 Bug Fixes** - Observability Resources tab, migration blockers, gateway CRUD REST API, DB CHECK-constraint ordering, edge-mode health convergence, and Streamable HTTP `/mcp` redirect handling.

### Added

#### **🔐 Security & Auth**

- **🎫 OAuth Audience Parameter** ([#4795](https://github.com/IBM/mcp-context-forge/pull/4795)) – Added OAuth `audience` parameter support for Atlassian and Auth0. Improves OAuth interoperability with providers that require an audience claim.
- **🕵️ PII Redaction in Logs** ([#5013](https://github.com/IBM/mcp-context-forge/pull/5013)) – Redact PII from log output. Strengthens privacy and compliance posture.

#### **🛡️ FedRAMP / FIPS Compliance**

- **🔒 Opt-in FIPS Compliance Mode** ([#4810](https://github.com/IBM/mcp-context-forge/pull/4810)) – Parameterized base images and added an opt-in FIPS compliance mode. Enables FedRAMP-aligned deployments.

#### **🧩 Plugins & Rate Limiting**

- **🧪 Tool Pre-Invoke Diagnostics** ([#4937](https://github.com/IBM/mcp-context-forge/pull/4937)) – Added diagnostics for tool pre-invoke modified payloads. Improves plugin debugging.
- **🚦 Separate Redis for Rate Limiter** ([#4859](https://github.com/IBM/mcp-context-forge/pull/4859)) – Enabled a dedicated Redis instance for the rate limiter. Isolates rate-limit state from the shared cache.

#### **🏗️ Infrastructure**

- **📡 Redis Configuration Publisher** ([#4926](https://github.com/IBM/mcp-context-forge/pull/4926)) – Added a Redis-based configuration publisher for the experimental dataplane. Lays groundwork for distributed config propagation.

### Changed

#### **🔐 Security & Auth**

- **🎫 JWT Cleanup** ([#4816](https://github.com/IBM/mcp-context-forge/pull/4816)) – Removed unused data from JWT tokens, moved token subjects to user IDs (UUID), and resolved credentials just-in-time. Simplifies the token model and reduces token payload surface.
- **🧩 Alpine.js CSP Build** ([#4676](https://github.com/IBM/mcp-context-forge/pull/4676)) – Migrated Alpine.js to the Vite-bundled `@alpinejs/csp` build and eliminated `unsafe-eval`. Strengthens Content Security Policy compliance.

#### **🗄️ Database & API**

- **🔧 Admin Gateway CRUD REST Endpoints** ([#4808](https://github.com/IBM/mcp-context-forge/pull/4808)) – Added JSON support and RESTful endpoints for admin gateway CRUD operations. Improves API consistency and automation.

#### **⚡ Performance & Caching**

- **👥 AuthCache Full Team Objects** ([#4550](https://github.com/IBM/mcp-context-forge/pull/4550)) – Store full team objects in AuthCache to eliminate a secondary DB query. Reduces auth hot-path latency.
- **🎫 Token Revocation Caching** ([#4527](https://github.com/IBM/mcp-context-forge/pull/4527)) – Cache `get_token_revocation` / `is_token_revoked` to eliminate hot-path DB queries. Improves request throughput.
- **🦀 Rust Fast-Test Server Speedup** ([#5059](https://github.com/IBM/mcp-context-forge/pull/5059)) – Sped up the Rust fast-test server. Reduces benchmark/test cycle time.
- **🦀 Benchmark Server Rust Migration** ([#5091](https://github.com/IBM/mcp-context-forge/pull/5091)) – Replaced the Go benchmark server with the Rust benchmark server and rewired benchmark compose profiles to build from `mcp-servers/rust/benchmark-server`. Breaking: local benchmark-server binary paths move from `./dist/benchmark-server` to Cargo targets such as `./target/release/benchmark-server`.

#### **🖥️ Admin UI**

- **🧹 Alpine.js Component Setup Consolidation** ([#5024](https://github.com/IBM/mcp-context-forge/pull/5024)) – Consolidated Alpine.js component setup. Simplifies UI initialization.

### Fixed

#### **🔐 Security & Auth**

- **🎫 OAuth Token Endpoint Auth Method** ([#4717](https://github.com/IBM/mcp-context-forge/pull/4717)) – Honor `token_endpoint_auth_method` in OAuth token exchange. Fixes auth-method negotiation with stricter providers.
- **🍪 Same-Origin Cookie Auth for OAuth Callback** ([#4868](https://github.com/IBM/mcp-context-forge/pull/4868)) – Allow cookie auth for same-origin OAuth callback fetch requests. Fixes OAuth callback flows in the React UI.
- **⏱️ API Token Idle Timeout** ([#5000](https://github.com/IBM/mcp-context-forge/pull/5000)) – Skip idle timeout for API tokens and fix the `is_admin` fallback chain. Prevents premature API-token expiry.
- **🔁 SSO Callback Redirect for Team Members** ([#4777](https://github.com/IBM/mcp-context-forge/pull/4777)) – Fixed SSO callback redirect for non-admin users with team memberships. Resolves post-login redirect failures.
- **🔒 CA Cert Validation on Authless MCPs** ([#5075](https://github.com/IBM/mcp-context-forge/pull/5075)) – Disable CA cert validation on authless MCPs. Fixes connectivity to authless upstreams.
- **👁️ Admin Private Resource Visibility** ([#4878](https://github.com/IBM/mcp-context-forge/pull/4878)) – Admin users can now view and edit their own private resources (tools, prompts, resources, servers, gateways). Fixes admin UX inconsistency.

#### **🖥️ Admin UI**

- **🏷️ Plugin Operator Labels** ([#4718](https://github.com/IBM/mcp-context-forge/pull/4718)) – Return operator labels in `GET /admin/plugins` to match PUT input. Fixes plugin admin round-trips.
- **🔁 Script Defer / Alpine Race** ([#5117](https://github.com/IBM/mcp-context-forge/pull/5117)) – Added `defer` to script tags to prevent an Alpine.js race condition. Fixes intermittent UI initialization failures.
- **👥 Teams Panel Loading** ([#5085](https://github.com/IBM/mcp-context-forge/pull/5085)) – Fixed the Admin UI Teams panel stuck on loading. Restores team management visibility.
- **🔑 Alpine.js SRI Hashes** ([#5025](https://github.com/IBM/mcp-context-forge/pull/5025)) – Fixed the Alpine.js SRI hashes. Restores subresource-integrity validation.

#### **🛡️ FedRAMP / FIPS Compliance**

- **📋 STIG Controls in FIPS Block** ([#5033](https://github.com/IBM/mcp-context-forge/pull/5033)) – Extended the FedRAMP FIPS compliance block with missing STIG controls. Improves compliance coverage.
- **🔍 Remaining STIG Failures** ([#5053](https://github.com/IBM/mcp-context-forge/pull/5053)) – Resolved the remaining 4 STIG failures from the 2026-06-03 OpenSCAP scan. Closes audit gaps.
- **🔐 /app Dotfile Modes** ([#5069](https://github.com/IBM/mcp-context-forge/pull/5069)) – Set mode 0740 on `/app` dotfiles in the FIPS compliance block. Aligns file permissions with FIPS requirements.
- **🔒 /app Group Ownership for FIPS** ([#5112](https://github.com/IBM/mcp-context-forge/pull/5112)) – Keep `/app` group-owned by root so FIPS 0750 mode survives arbitrary-UID runtimes. Fixes FIPS file-mode enforcement.

#### **🧩 Plugins**

- **🔧 CPEX Plugin Regressions** ([#4629](https://github.com/IBM/mcp-context-forge/pull/4629)) – Covered CPEX plugin regressions. Restores plugin behavior parity.
- **📦 Plugin Metadata Resolution** ([#4916](https://github.com/IBM/mcp-context-forge/pull/4916)) – Resolve plugin metadata from packages. Fixes plugin discovery from installed packages.

#### **🗄️ Database & Migrations**

- **🧱 on_error Column Ordering** ([#4980](https://github.com/IBM/mcp-context-forge/pull/4980)) – Ensure the `on_error` column exists before adding the CHECK constraint. Fixes migration ordering failures.
- **🔑 Migration Blocked by Missing Gateway Secret** ([#4787](https://github.com/IBM/mcp-context-forge/pull/4787)) – Fixed migration blocked by a missing gateway secret (#4400). Restores upgrade path.

#### **📊 Observability, Metrics & Caching**

- **📑 Observability Resources Tab Empty** ([#3977](https://github.com/IBM/mcp-context-forge/pull/3977)) – Fixed the Observability Resources tab always empty due to a span-name mismatch and session isolation. Restores resource traces.
- **⏱️ Metrics Aggregation Throttling** ([#4468](https://github.com/IBM/mcp-context-forge/pull/4468)) – Throttle `aggregate_all_components` with a pg advisory lock and configurable interval. Prevents metrics-aggregation overload.
- **👥 Team Cache Hardening** ([#5008](https://github.com/IBM/mcp-context-forge/pull/5008)) – Team cache hardening: cross-worker eviction, `update_team`, transient ORM, and nullable safety. Improves cache correctness.

#### **🔌 MCP & Transport**

- **🔁 Streamable HTTP /mcp Redirects** ([#4446](https://github.com/IBM/mcp-context-forge/pull/4446)) – Prevent 307 redirects for Streamable HTTP `/mcp` probes. Fixes client probe handling.
- **🩺 Edge-Mode Health Mirror Convergence** ([#4606](https://github.com/IBM/mcp-context-forge/pull/4606)) – Fixed edge-mode health mirror convergence (#4440). Improves edge-mode reliability.

#### **🏗️ Build & Multi-Architecture**

- **🧱 s390x Wheels** ([#5014](https://github.com/IBM/mcp-context-forge/pull/5014), [#5057](https://github.com/IBM/mcp-context-forge/pull/5057)) – Fixed the s390x wheel and connected s390 wheels with the build. Enables s390x distribution.
- **🐳 Image Bug / Postgres** ([#5039](https://github.com/IBM/mcp-context-forge/pull/5039)) – Fixed an image bug and added Postgres. Restores image build correctness.
- **🟢 Node.js / File Rename** ([#5042](https://github.com/IBM/mcp-context-forge/pull/5042)) – Renamed a file and fixed Node.js. Fixes build tooling.
- **🧪 Node Install on Playwright Workflow** ([#5063](https://github.com/IBM/mcp-context-forge/pull/5063)) – Fixed Node installation on the Playwright workflow. Restores UI test CI.
- **📦 fast_test_server Build Context** ([#5118](https://github.com/IBM/mcp-context-forge/pull/5118)) – Repointed the `fast_test_server` build context to the renamed Rust crate. Fixes compose builds.
- **🔒 Container Image Hardening** ([#4973](https://github.com/IBM/mcp-context-forge/pull/4973)) – Hardened container images on fast-test, slow-test, and a2a-test-echo servers. Strengthens test-image security.
- **🦀 Rust Dependency Pins** ([#4832](https://github.com/IBM/mcp-context-forge/pull/4832)) – Updated Rust dependency pins. Keeps the Rust toolchain current.

#### **🔧 CI**

- **📢 Slack Notify JSON Payload** ([#5028](https://github.com/IBM/mcp-context-forge/pull/5028)) – Use a valid JSON string in the Slack notify payload instead of YAML. Fixes CI notifications.
- **🔀 Merge Queue Support** ([#5032](https://github.com/IBM/mcp-context-forge/pull/5032)) – Enabled merge queue support in `docker-multiplatform.yml`. Unblocks merge-queue builds.
- **✅ Docker Build Complete Gate** ([#5060](https://github.com/IBM/mcp-context-forge/pull/5060)) – Added a Docker Build Complete gate for the merge queue. Improves merge-queue signal.

#### **🧰 Developer Experience**

- **💾 make serve Preserves .venv** ([#4944](https://github.com/IBM/mcp-context-forge/pull/4944)) – `make serve` no longer silently deletes an existing `.venv`. Prevents accidental environment loss.

### Chores

- **📊 SQL Sanitizer Logging** ([#4708](https://github.com/IBM/mcp-context-forge/pull/4708)) – Basic logging for the SQL sanitizer. Improves observability of sanitization.
- **👥 CODEOWNERS Updates** ([#4941](https://github.com/IBM/mcp-context-forge/pull/4941), [#5055](https://github.com/IBM/mcp-context-forge/pull/5055)) – Removed test ownership and moved global code owners to the bottom. Refines review routing.
- **🔐 Pre-commit Hashed External Repos** ([#4983](https://github.com/IBM/mcp-context-forge/pull/4983)) – Added hashed versions to external repositories installed in pre-commit. Improves supply-chain pinning.
- **🔑 Secrets Correction** ([#5029](https://github.com/IBM/mcp-context-forge/pull/5029)) – Corrected secrets following a bad addition and linting issues. Fixes secret-detection baseline.
- **🧹 YAML Whitespace Cleanup** ([#5120](https://github.com/IBM/mcp-context-forge/pull/5120)) – Removed extra spaces introduced in YAML files (#4983). Restores YAML lint cleanliness.
- **📦 CPEX Plugin Bumps** ([#4979](https://github.com/IBM/mcp-context-forge/pull/4979), [#4985](https://github.com/IBM/mcp-context-forge/pull/4985)) – Bumped CPEX detection plugins and updated CPEX to 0.1.1.dev1 for `CopyOnWriteDict` support. Keeps plugins current.
- **📦 Dependency Upgrades** ([#5006](https://github.com/IBM/mcp-context-forge/pull/5006)) – Upgraded `prometheus-fastapi-instrumentator` to 8.0.0, updated `starlette`. Maintains dependency freshness and security.
- **📝 Rate-Limiter Plugin-Bindings Docs** ([#4848](https://github.com/IBM/mcp-context-forge/pull/4848)) – Tightened the plugin-bindings payload surface documentation. Clarifies binding configuration scope.
- **🧪 gRPC Integration Test Depth** ([#4658](https://github.com/IBM/mcp-context-forge/pull/4658)) – Expanded gRPC integration test depth for PR #3202. Improves protocol coverage.
- **🧪 Loadtest Gaps** ([#4698](https://github.com/IBM/mcp-context-forge/pull/4698)) – Closed load-test gaps. Improves performance-test coverage.
- **🧪 Playwright admin_api Fixture** ([#4265](https://github.com/IBM/mcp-context-forge/pull/4265)) – Stopped the Playwright `admin_api` fixture from duplicating JWT auth and fixed linting. Improves UI-test reliability.

### Known Issues

- **🔒 CSRF Validation Failure on Some Admin UI Actions** ([#5151](https://github.com/IBM/mcp-context-forge/issues/5151)) – Several Admin UI actions may fail with `{"detail":"CSRF validation failed","code":"CSRF_TOKEN_INVALID"}`. This happens when the `jwt_token` cookie is set with the `HttpOnly` flag: the global `CSRFMiddleware` applies to all non-exempt routes, and some Admin UI endpoints are currently missing from `csrf_exempt_paths`.
  - **Workaround:** Set `CSRF_EXEMPT_PATHS` in your `.env`. Copy the `CSRF_EXEMPT_PATHS` value from `.env.example` into `.env`, then restart the application.

---

## [1.0.2] - 2026-05-25 - Admin UI Rewrite, Database Migrations, Security Enhancements, and Bug Fixes

### Overview

Release 1.0.2 consolidates **59 PRs** focused on **Admin UI rewrite completion**, **database migration improvements**, **security enhancements**, and **bug fixes**. This release completes the React-based Admin UI migration, strengthens database schema management with Alembic, enhances OAuth flows, and improves multi-replica deployment reliability:

- **🖥️ Admin UI Rewrite** - React-based UI components for virtual servers, tools, users, teams, navigation improvements, OAuth popup authorization flow, loading states, CSRF validation fixes, cookie authentication support.
- **🗄️ Database & Migrations** - Full migration to Alembic for schema management, UUID migration, migration lock contention elimination, multi-replica startup reliability, Alembic history branch detection.
- **🔐 Security & Auth** - CSP nonce support for OAuth callbacks, RBAC admin bypass fixes, vault plugin header normalization, generic OIDC platform_admin promotion, Redis TLS support, secrets baseline updates.
- **🧩 Plugins & A2A** - A2A agent integration into plugin framework, CPEX plugin package updates, baggage attribute mapping for span customization, A2A protocol version dropdown, type validation improvements.
- **🔧 Infrastructure & DevOps** - Docker Compose security hardening, OTLP insecure exporter setting, Slack CI failure notifications, Helm unit test suites, pre-commit hooks for client code.
- **🐛 Bug Fixes** - Password validation feedback alignment, search state preservation across pagination, private A2A agent visibility for admins, OAuth tool discovery button fix, upstream MCP session persistence, rate-limit cleanup optimization.
### Breaking Changes

#### **🔒 HTTP Redirect Handling - Security Hardening**

As part of ongoing security hardening, ContextForge now disables HTTP redirect following on all outbound requests. This defense-in-depth security enhancement ensures all outbound requests go to explicitly registered destinations, preventing unintended request routing.

**Impact**: Systems relying on HTTP redirects (302/301/307/308) for REST tools, gateway health checks, SSE connections, StreamableHTTP endpoints, or A2A agent invocations may experience apparent breaking behavior.

**Mitigation**: Register final destination URLs directly instead of redirect-based URLs. For detailed migration guidance and testing procedures, see the [HTTP Redirect Handling Migration Guide](../docs/docs/operations/ssrf-redirect-protection-migration.md).

**Rationale**: This change implements defense-in-depth security by adding redirect blocking as a second layer of protection (in addition to URL validation at registration), strengthening the overall security posture against SSRF attacks.


### Added

#### **🖥️ Admin UI Rewrite**

- **📋 Virtual Server Management** ([#4806](https://github.com/IBM/mcp-context-forge/pull/4806), [#4858](https://github.com/IBM/mcp-context-forge/pull/4858)) – Virtual server detail drawer and create flow in React UI. Enables full virtual server lifecycle management in new UI.
- **🔧 Tools Page Cards** ([#4646](https://github.com/IBM/mcp-context-forge/pull/4646)) – Cards component to list MCP server tools on Tools page. Improves tool discovery and visualization.
- **👥 User Management Screen** ([#4839](https://github.com/IBM/mcp-context-forge/pull/4839)) – User screen and create user form in React UI. Enables user administration in new UI.
- **🎨 Navigation Improvements** ([#4762](https://github.com/IBM/mcp-context-forge/pull/4762), [#4752](https://github.com/IBM/mcp-context-forge/pull/4752)) – Updated nav sidebar and main top navbar components. Improves navigation UX and consistency.
- **⚡ Loading State Improvements** ([#4781](https://github.com/IBM/mcp-context-forge/pull/4781)) – Enhanced loading state and icon components. Provides better user feedback during async operations.
- **🔐 OAuth Popup Authorization Flow** ([#4842](https://github.com/IBM/mcp-context-forge/pull/4842)) – OAuth 2.0 popup authorization flow for MCP servers in React UI. Streamlines OAuth authorization UX.
- **🔧 MCP Server Edit Mode** ([#4745](https://github.com/IBM/mcp-context-forge/pull/4745)) – MCP server edit mode with OAuth password grant validation and auth type refactoring. Enables comprehensive server configuration management.

#### **🔐 Security & Auth**

- **🔒 Redis TLS Support** ([#4809](https://github.com/IBM/mcp-context-forge/pull/4809)) – Redis TLS support for production deployments. Enables encrypted Redis connections for enhanced security.
- **🛡️ CSP Nonce Support for OAuth** ([#4776](https://github.com/IBM/mcp-context-forge/pull/4776)) – CSP nonce support added to OAuth callback page. Strengthens Content Security Policy compliance.
- **👥 Generic OIDC Platform Admin Promotion** ([#4277](https://github.com/IBM/mcp-context-forge/pull/4277)) – Generic OIDC providers can now promote users to platform_admin role. Improves SSO integration flexibility.

#### **🧩 Plugins & A2A**

- **🔌 A2A Plugin Framework Integration** ([#4775](https://github.com/IBM/mcp-context-forge/pull/4775)) – Integrates A2A agents into plugin framework for header handling and RBAC (ICACF-43). Unifies plugin and agent security model.
- **📊 Baggage Attribute Mapping** ([#4705](https://github.com/IBM/mcp-context-forge/pull/4705)) – Baggage attribute mapping for span customization in observability. Enables custom OTEL span attributes via baggage propagation.
- **🔢 A2A Protocol Version Dropdown** ([#4761](https://github.com/IBM/mcp-context-forge/pull/4761)) – A2A protocol version dropdown in agent form. Enables explicit protocol version selection.
- **🔧 Tool Deprecation Flag** ([#4829](https://github.com/IBM/mcp-context-forge/pull/4829)) – Deprecated flag for tool lifecycle management. Enables graceful tool deprecation without deletion.

#### **🔧 Infrastructure & DevOps**

- **📢 Slack CI Failure Notifications** ([#4851](https://github.com/IBM/mcp-context-forge/pull/4851), [#4854](https://github.com/IBM/mcp-context-forge/pull/4854)) – Slack failure notifications for main branch builds. Improves CI/CD visibility and incident response.
- **🧪 Helm Unit Test Suites** ([#4875](https://github.com/IBM/mcp-context-forge/pull/4875)) – Fixed linting-helm-unittest CI gate and added Helm unit test suites. Improves Helm chart quality and reliability.
- **🔒 Docker Compose Security Hardening** ([#4469](https://github.com/IBM/mcp-context-forge/pull/4469)) – Hardened gateway service with no-new-privileges, cap_drop, read_only, and tmpfs. Strengthens container security posture.
- **🎣 Pre-commit Hooks for Client** ([#4880](https://github.com/IBM/mcp-context-forge/pull/4880)) – Pre-commit hook to run lint, formatter, and test before git push on client code. Improves code quality enforcement.

### Changed

#### **🗄️ Database & Migrations**

- **🔄 Full Alembic Migration** ([#4690](https://github.com/IBM/mcp-context-forge/pull/4690)) – Moved DB creation and migrations fully to Alembic. Eliminates dual schema management and improves migration reliability.
- **🆔 UUID Migration** ([#4614](https://github.com/IBM/mcp-context-forge/pull/4614)) – Migrated primary keys and foreign keys to UUID format. Improves distributed system compatibility and security.
- **🔓 Migration Lock Contention Elimination** ([#4784](https://github.com/IBM/mcp-context-forge/pull/4784)) – Eliminated migration lock contention on multi-replica startup. Improves deployment reliability in clustered environments.
- **🔍 Alembic History Branch Detection** ([#4703](https://github.com/IBM/mcp-context-forge/pull/4703)) – Added Alembic history branches check. Prevents migration conflicts and ensures single-head chain.

#### **🖥️ Admin UI**

- **🍪 Cookie Authentication for React App** ([#4782](https://github.com/IBM/mcp-context-forge/pull/4782)) – Enabled React app cookie authentication for API endpoints. Fixes authentication flow for new UI.
- **🔐 CSRF Validation Fixes** ([#4833](https://github.com/IBM/mcp-context-forge/pull/4833), [#4837](https://github.com/IBM/mcp-context-forge/pull/4837)) – Fixed CSRF validation failures for React app API calls on localhost:8000 and CSRF library imports. Resolves CSRF token validation issues in development.
- **📦 Vite Bundle Config Update** ([#4853](https://github.com/IBM/mcp-context-forge/pull/4853)) – Updated Vite bundle configuration. Optimizes client bundle size and performance.

#### **🔧 Infrastructure**

- **📊 OTLP Exporter Setting** ([#4692](https://github.com/IBM/mcp-context-forge/pull/4692)) – Applied OTLP insecure exporter setting. Fixes observability export configuration.
- **🔧 Bootstrap Reliability** ([#4444](https://github.com/IBM/mcp-context-forge/pull/4444), [#4872](https://github.com/IBM/mcp-context-forge/pull/4872)) – Improved startup reliability for multi-replica deploys with env var alignment, advisory lock release fixes, and connect_args passing. Enhances deployment stability.

### Fixed

#### **🔐 Security & Auth**

- **🔒 RBAC Admin Bypass Token Teams** ([#4824](https://github.com/IBM/mcp-context-forge/pull/4824)) – Fixed RBAC admin bypass token teams upsert. Resolves admin token creation edge cases.
- **🔧 Vault Plugin Header Normalization** ([#4668](https://github.com/IBM/mcp-context-forge/pull/4668)) – Normalized vault plugin headers to lowercase for ASGI compliance. Fixes header handling compatibility issues.
- **🔓 Logout Functionality** ([#4845](https://github.com/IBM/mcp-context-forge/pull/4845)) – Fixed logout functionality in React UI. Resolves session termination issues.

#### **🖥️ Admin UI**

- **🔍 Globally-Public Items Visibility** ([#4773](https://github.com/IBM/mcp-context-forge/pull/4773)) – Fixed globally-public items hidden when team filter is active in Admin UI. Resolves visibility filtering bug.
- **👥 Team Management Functions** ([#4728](https://github.com/IBM/mcp-context-forge/pull/4728)) – Registered team management functions with window.Admin namespace. Fixes team management functionality in UI.
- **🔍 Search State Preservation** ([#4840](https://github.com/IBM/mcp-context-forge/pull/4840)) – Preserved search state across pagination and unlocked _loading on htmx:swapError. Improves search UX and error handling.

#### **🧩 Plugins & A2A**

- **🔧 A2A Type Validation** ([#4699](https://github.com/IBM/mcp-context-forge/pull/4699)) – Added type validation for email extraction in list_agents_for_user. Prevents type errors in agent listing.
- **👁️ Private A2A Agent Visibility** ([#4788](https://github.com/IBM/mcp-context-forge/pull/4788)) – Admin users can now view and edit their own private A2A agents. Fixes admin UX inconsistency.
- **🔧 OAuth Tool Discovery Button** ([#4841](https://github.com/IBM/mcp-context-forge/pull/4841)) – Resolved OAuth "Fetch Tools from MCP Server" button not triggering tool discovery. Fixes OAuth tool registration workflow.

#### **🔧 Infrastructure & Performance**

- **🔄 Upstream MCP Session Persistence** ([#4799](https://github.com/IBM/mcp-context-forge/pull/4799)) – Fixed upstream MCP session persistence. Resolves session management issues with upstream servers.
- **⏱️ Rate-Limit Cleanup Optimization** ([#4505](https://github.com/IBM/mcp-context-forge/pull/4505)) – Rate-limited _cleanup_table DELETEs with configurable inter-batch sleep. Prevents database overload during cleanup operations.
- **🔧 Password Validation Feedback** ([#4778](https://github.com/IBM/mcp-context-forge/pull/4778)) – Aligned validation feedback and showed correct policy requirements. Improves password policy UX.
- **🧪 Playwright CI Smoke Tests** ([#4870](https://github.com/IBM/mcp-context-forge/pull/4870)) – Supplied CI env vars so playwright-ci-smoke gateway starts. Fixes CI test reliability.

### Chores

- **👥 Codeowners Updates** ([#4769](https://github.com/IBM/mcp-context-forge/pull/4769), [#4847](https://github.com/IBM/mcp-context-forge/pull/4847)) – Updated CODEOWNERS to include additional code owners. Improves code review coverage.
- **📦 Dependency Updates** ([#4794](https://github.com/IBM/mcp-context-forge/pull/4794), [#4881](https://github.com/IBM/mcp-context-forge/pull/4881)) – Updated transitive dependencies and CPEX plugin packages. Maintains dependency freshness and security.
- **🧹 Test Cleanup** ([#4796](https://github.com/IBM/mcp-context-forge/pull/4796), [#4635](https://github.com/IBM/mcp-context-forge/pull/4635)) – Test cleanup and alignment of integration + load tests with current main + CPEX contracts. Improves test maintainability.
- **🔧 Linting Fixes** ([#4759](https://github.com/IBM/mcp-context-forge/pull/4759), [#4798](https://github.com/IBM/mcp-context-forge/pull/4798)) – Corrected linting issues following release and format fixup. Maintains code quality standards.
- **🔐 Secrets Baseline Update** ([#4835](https://github.com/IBM/mcp-context-forge/pull/4835)) – Updated secrets baseline to allow fake secrets in codebase. Reduces false positives in secret detection.
- **📝 Alembic History Files** ([#4818](https://github.com/IBM/mcp-context-forge/pull/4818)) – Updated Alembic history files to pass pre-commit. Ensures migration file quality.
- **🐳 LangChain Dependencies** ([#3922](https://github.com/IBM/mcp-context-forge/pull/3922)) – Added missing LangChain/LangGraph dependencies in Containerfiles. Fixes container build completeness.
- **🔧 SQL Sanitizer Nested Strings** ([#4730](https://github.com/IBM/mcp-context-forge/pull/4730)) – Enhanced SQL sanitizer to handle nested strings. Improves SQL injection protection.
- **🔧 Gunicorn Script Fix** ([#4767](https://github.com/IBM/mcp-context-forge/pull/4767)) – Used project .venv exclusively in run-gunicorn.sh. Fixes virtual environment isolation.

---


## [1.0.1] - 2026-05-12 - Security Hardening, UI Improvements, and Bug Fixes

### Overview

Release 1.0.1 consolidates **59 PRs** focused on **security hardening**, **UI/UX improvements**, **authentication enhancements**, and **bug fixes**. This release addresses pentesting findings, improves OAuth flows, enhances the Admin UI rewrite, and strengthens RBAC enforcement:

- **🔐 Security & Auth** - CSRF token validation, comprehensive password policy, nonce-based CSP, UAID cross-gateway auth forwarding, secrets generation CLI, environment-aware defaults, SIEM integration, HTTP Basic Auth for OAuth, configurable JWT headers, regex timeout detection, sanitized error messages, host allowlist validation.
- **🖥️ Admin UI** - Gateways table, MCP server form with advanced settings, useMCPServerForm hook, OAuth redirect_uri hint improvements, A2A agent list refresh fix, team whitespace normalization, SSO admin team access fix, DOM detachment hardening.
- **🧩 Plugins** - CPEX framework migration, rate-limiter config alignment, detailed violation information in OTEL spans, plugin logging respects LOG_LEVEL.
- **🌐 API & Transport** - gRPC methods as MCP tools, Generic OIDC group-to-team mapping, compliance report generator, OAuth endpoint discovery, PATCH endpoint for user updates, client disconnect middleware, migrate Gateways component to /servers endpoint.
- **🔧 Infrastructure** - Alembic migration safety improvements, cargo-vet release workflow documentation, unified live-gateway test directories, Buildx cache scope unification, single-head Alembic chain enforcement.
- **🐛 Bug Fixes** - Playwright test suite fixes, pubsub close handling, tool validation hardening, A2A HTTP 500 prevention, SSO code length increase, OAuth scope claim type handling, tool reachability restoration, FK cascade constraints, UUID validation, mTLS preservation, JSON-RPC error codes, content pattern scan performance.

### ⚠️ Breaking Changes

#### **🔒 HTTP Redirect Handling – Security Hardening**

**Security Hardening**: All HTTP clients now have `follow_redirects=False` to strengthen defense-in-depth security by ensuring outbound requests go to explicitly registered destinations

**What breaks**:

- **Shared HTTP client** (`http_client_service.py:124`) – Used by Gateway health checks, SSE/StreamableHTTP connections, and A2A Python runtime – now returns 302 responses instead of following redirects.
- **Gateway clients** (`gateway_service.py:3784, 5752, 5924`) – Health checks, SSE, and StreamableHTTP transports no longer follow redirects.
- **Tools/Gateways/A2A endpoints that legitimately use redirects** will now receive 302 responses instead of the final destination content.

**Impact**: Integrations relying on HTTP redirects (URL shorteners, CDN redirects, load balancer routing) will break.

**Migration**:

1. Audit your registered Tools, Gateways, and A2A endpoints for redirect usage.
2. Update upstream services to return final URLs directly instead of redirects.
3. Register final destination URLs in ContextForge configurations.
4. Test tool invocations, gateway health checks, and A2A calls after upgrade.

**Documentation**:
- **Migration Guide**: [`docs/docs/operations/ssrf-redirect-protection-migration.md`](docs/docs/operations/ssrf-redirect-protection-migration.md) - Comprehensive breaking scenarios and mitigations

#### **🧩 Plugin Framework Extracted to CPEX** ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754), [#3753](https://github.com/IBM/mcp-context-forge/issues/3753))

**Action Required**: The internal plugin framework (`mcpgateway/plugins/framework/`, `mcpgateway/plugins/tools/`, `plugin_templates/`) has been replaced by the external [CPEX](https://github.com/contextforge-org/contextforge-plugins-framework) package (`cpex>=0.1.0`).

**What breaks**:

- All `from mcpgateway.plugins.framework import ...` imports → `from cpex.framework import ...`
- All `from mcpgateway.plugins.tools import ...` imports → `from cpex.tools import ...`
- `PromptPosthookPayload.name` → `.prompt_id`
- `ToolPreInvokePayload.arguments` → `.args`
- Plugin mode vocabulary expanded: `enforce` → `sequential`, `permissive` → `transform`, `enforce_ignore_error` → `sequential` + `on_error: ignore`

**What still works (backward compatible)**:

- Legacy mode names (`enforce`, `enforce_ignore_error`, `permissive`, `disabled`) in `plugins/config.yaml` and Redis overrides — translated automatically at runtime.
- The API accepts both legacy and native mode values for `PluginModeUpdateRequest` and `PluginPolicyItem.mode`.

**Migration**:

1. Update all plugin imports from `mcpgateway.plugins.framework` → `cpex.framework`.
2. Rename `payload.name` → `payload.prompt_id` in prompt posthook handlers, `payload.arguments` → `payload.args` in tool pre-invoke handlers.
4. (Optional) Update config mode values: `enforce` → `sequential`, `permissive` → `transform`.
5. (Optional) Replace `enforce_ignore_error` with `mode: sequential` + `on_error: ignore`.
6. Run `pytest tests/acceptance/plugins/test_cpex_contract.py` to verify.

**Full migration guide**: [`docs/docs/using/plugins/migration-to-cpex.md`](docs/docs/using/plugins/migration-to-cpex.md)

**Rollback**: Not possible without reverting the PR — the internal framework is deleted. Pin to the pre-CPEX release if rollback is needed.

#### **🔒 Environment-Aware Security Defaults** ([#3197](https://github.com/IBM/mcp-context-forge/pull/3197))

**Action Required**: `REQUIRE_STRONG_SECRETS` now defaults to `true` when `ENVIRONMENT=production`. Production deployments using default or weak secrets will now fail to start by default to ensure a "fail-safe" state.

**Impact**: Production deployments must use strong, randomly-generated secrets for `JWT_SECRET_KEY`, `AUTH_ENCRYPTION_SECRET`, and other security-sensitive configuration values. Deployments with weak secrets will fail startup validation.

**Migration**: Use the new secrets generation CLI (`python -m mcpgateway.utils.generate_keys`) to generate strong secrets, or set `REQUIRE_STRONG_SECRETS=false` temporarily (not recommended for production).

### Added

#### **🔐 Security & Auth**

- **🛡️ CSRF Token Validation** ([#3248](https://github.com/IBM/mcp-context-forge/pull/3248)) – Comprehensive CSRF protection for all state-changing requests (POST, PUT, PATCH, DELETE). Tokens are generated per-session and validated via middleware. Addresses pentesting findings on session security.
- **🔒 Comprehensive Password Policy** ([#4412](https://github.com/IBM/mcp-context-forge/pull/4412)) – Enforces minimum length (12 chars), complexity requirements (uppercase, lowercase, digit, special char), password history (prevents reuse of last 5 passwords), and configurable expiration. New config: `PASSWORD_MIN_LENGTH`, `PASSWORD_REQUIRE_UPPERCASE`, `PASSWORD_REQUIRE_LOWERCASE`, `PASSWORD_REQUIRE_DIGIT`, `PASSWORD_REQUIRE_SPECIAL`, `PASSWORD_HISTORY_COUNT`, `PASSWORD_EXPIRY_DAYS`. Addresses pentesting findings.
- **🔐 Nonce-Based CSP** ([#4424](https://github.com/IBM/mcp-context-forge/pull/4424)) – Removes `unsafe-inline` and `unsafe-eval` from Content Security Policy by implementing nonce-based script execution. Each response generates a unique nonce for inline scripts and styles. Significantly hardens XSS defenses.
- **🌐 UAID Cross-Gateway Auth Forwarding** ([#4342](https://github.com/IBM/mcp-context-forge/pull/4342), [#4236](https://github.com/IBM/mcp-context-forge/issues/4236)) – Implements fail-closed domain allowlist for cross-gateway routing with bearer token forwarding for RBAC enforcement. New config: `UAID_ALLOWED_DOMAINS`, `UAID_ALLOW_ALL_DOMAINS`. Startup validation logs ERROR if A2A enabled but allowlist not configured.
- **🔑 Secrets Generation CLI** ([#3196](https://github.com/IBM/mcp-context-forge/pull/3196)) – New CLI tool for generating cryptographically secure secrets for JWT, encryption, and other security-sensitive configuration values.
- **🛡️ Environment-Aware Defaults** ([#3197](https://github.com/IBM/mcp-context-forge/pull/3197)) – Implements fail-closed secrets validation. `REQUIRE_STRONG_SECRETS` defaults to `true` in production environments. Production deployments with weak secrets fail to start by default.
- **📊 SIEM Integration** ([#3171](https://github.com/IBM/mcp-context-forge/pull/3171)) – Security event export for SIEM systems. Structured security events with severity levels, correlation IDs, and forensic context.
- **🔐 HTTP Basic Auth for OAuth** ([#4407](https://github.com/IBM/mcp-context-forge/pull/4407)) – Adds HTTP Basic Authentication support for OAuth token exchange endpoints, improving compatibility with OAuth providers that require client credentials in Authorization header.
- **🎫 Configurable JWT Authentication Header** ([#4494](https://github.com/IBM/mcp-context-forge/pull/4494)) – Allows customization of JWT authentication header name via `JWT_AUTH_HEADER` config. Supports non-standard header requirements for enterprise SSO integrations.
- **⏱️ Regex Timeout Detection** ([#4641](https://github.com/IBM/mcp-context-forge/pull/4641)) – Runtime detection of Python regex timeout support (Python 3.13+). Falls back to thread-based timeout on older versions. Improves ReDoS defense reliability.
- **🔒 Sanitized Error Messages** ([#4368](https://github.com/IBM/mcp-context-forge/pull/4368)) – API validation error messages sanitized to prevent information disclosure. Removes sensitive field values and internal paths from error responses.
- **🚫 Host Allowlist Validation** ([#4329](https://github.com/IBM/mcp-context-forge/pull/4329), [#4489](https://github.com/IBM/mcp-context-forge/pull/4489)) – Gateway test endpoint now validates outbound requests against approved host allowlist. Prevents SSRF attacks via test endpoint. New config: `GATEWAY_TEST_ALLOWED_HOSTS`.
- **🔐 Admin-Delegated Token Creation** ([#4487](https://github.com/IBM/mcp-context-forge/pull/4487)) – Admins can create tokens on behalf of other users via `user_email` parameter. Supports service account workflows and delegated access patterns.
- **🎫 Admin Bypass for Team Token Creation** ([#4488](https://github.com/IBM/mcp-context-forge/pull/4488)) – Platform admins can create team-scoped tokens via `POST /tokens/teams/{team_id}` without team membership. Supports service account provisioning workflows.

#### **🖥️ Admin UI**

- **📋 Gateways Table** ([#4537](https://github.com/IBM/mcp-context-forge/pull/4537)) – New gateways management table in Admin UI with filtering, sorting, and bulk operations.
- **📝 MCP Server Form Advanced Settings** ([#4597](https://github.com/IBM/mcp-context-forge/pull/4597)) – Complete advanced settings section in MCP server creation/edit form including OAuth configuration, rate limiting, and transport options.
- **🎣 useMCPServerForm Hook** ([#4561](https://github.com/IBM/mcp-context-forge/pull/4561)) – Reusable React hook for MCP server form state management, validation, and submission. Supports both create and edit workflows.
- **🔗 OAuth Redirect URI Hint** ([#4417](https://github.com/IBM/mcp-context-forge/pull/4417)) – Improved OAuth redirect_uri hint for proxied/iframe deployments. Automatically detects and suggests correct redirect URI based on deployment context.
- **🔄 A2A Agent List Refresh** ([#4260](https://github.com/IBM/mcp-context-forge/pull/4260)) – A2A agent list now refreshes correctly after deletion. Fixes stale UI state issue.
- **✅ Team Whitespace Normalization** ([#4235](https://github.com/IBM/mcp-context-forge/pull/4235)) – Normalizes team_id whitespace checks across all edit functions and server-side visibility guards. Prevents whitespace-related access control bypasses.
- **👥 SSO Admin Team Access** ([#4080](https://github.com/IBM/mcp-context-forge/pull/4080)) – SSO users with platform_admin role can now access teams in Admin UI. Fixes visibility issue for SSO-authenticated admins.
- **🔍 DOM Detachment Hardening** ([#3937](https://github.com/IBM/mcp-context-forge/pull/3937)) – Hardens `ensureNoResultsElement()` against stale DOM IDs in Playwright tests. Improves test reliability.
- **🎭 Playwright Test Fixes** ([#4264](https://github.com/IBM/mcp-context-forge/pull/4264)) – Resolves HTMX DOM detachment issues in Playwright tests. Improves E2E test stability.
- **👥 Public Team Join Button** ([#4089](https://github.com/IBM/mcp-context-forge/pull/4089)) – Admins now see join button for public teams in UI. Fixes admin UX inconsistency.

#### **🧩 Plugins**

- **🔌 CPEX Framework Migration** ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754)) – Replaces internal plugin framework with external CPEX package. See breaking changes section for migration details.
- CPEX external plugin framework dependency (`cpex>=0.1.0rc1`) replacing the in-tree implementation ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- New plugin execution modes: `concurrent`, `audit`, `fire_and_forget` ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- `on_error` field for tool plugin bindings: `fail`, `ignore`, `disable` ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- Acceptance tests for CPEX API contract (`tests/acceptance/plugins/test_cpex_contract.py`) ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- Admin UI compatibility layer: unified mode labels, dynamic filter dropdown, deduplicated badges ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- Playwright E2E tests for plugins page ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- **⚙️ Rate Limiter Config Alignment** ([#4582](https://github.com/IBM/mcp-context-forge/pull/4582), [#4596](https://github.com/IBM/mcp-context-forge/pull/4596)) – Aligns rate-limiter plugin config with gateway conventions. Bumps cpex-rate-limiter to 0.0.6.
- **📊 Plugin Violation Details in OTEL** ([#4272](https://github.com/IBM/mcp-context-forge/pull/4272)) – Adds detailed plugin violation information to OpenTelemetry spans. Improves observability for plugin enforcement.
- **📝 Plugin Logging Respects LOG_LEVEL** ([#4363](https://github.com/IBM/mcp-context-forge/pull/4363)) – Plugin logging configuration now respects `LOG_LEVEL` environment variable. Fixes verbose plugin logging in production.

#### **🌐 API & Transport**

- **🔌 gRPC Methods as MCP Tools** ([#3202](https://github.com/IBM/mcp-context-forge/pull/3202)) – Exposes gRPC methods as MCP tools. Enables MCP clients to invoke gRPC services through the gateway.
- **🔐 Generic OIDC Group-to-Team Mapping** ([#3695](https://github.com/IBM/mcp-context-forge/pull/3695), [#2120](https://github.com/IBM/mcp-context-forge/issues/2120)) – Implements generic OIDC group claim mapping to ContextForge teams for SSO. Supports custom group claim paths and mapping rules.
- **📋 Compliance Report Generator** ([#3671](https://github.com/IBM/mcp-context-forge/pull/3671), [#2224](https://github.com/IBM/mcp-context-forge/issues/2224)) – Generates compliance reports for audit and regulatory requirements. Exports tool usage, access patterns, and security events.
- **🔍 OAuth Endpoint Discovery** ([#3571](https://github.com/IBM/mcp-context-forge/pull/3571), [#1435](https://github.com/IBM/mcp-context-forge/issues/1435)) – Wires OAuth endpoint discovery into gateway UI and service. Automatically discovers OAuth configuration from provider metadata.
- **🔧 PATCH Endpoint for User Updates** ([#3145](https://github.com/IBM/mcp-context-forge/pull/3145)) – Adds `PATCH /users/{user_id}` endpoint for partial user updates. Supports field-level updates without full resource replacement.
- **🔌 Client Disconnect Middleware** ([#3138](https://github.com/IBM/mcp-context-forge/pull/3138)) – Adds middleware to detect and handle client disconnects. Prevents CLOSE_WAIT socket accumulation.
- **🔄 Migrate Gateways Component** ([#4604](https://github.com/IBM/mcp-context-forge/pull/4604)) – Migrates Gateways component from `/gateways` to `/servers` endpoint. Unifies server management API surface.
- **📊 Redis-Backed Rate Limiting** ([#4423](https://github.com/IBM/mcp-context-forge/pull/4423)) – Implements Redis-backed rate limiting with tier-based limits. Supports distributed rate limiting across gateway instances.

#### **🔧 Infrastructure & Development**

- **🗄️ Alembic Migration Safety** ([#4479](https://github.com/IBM/mcp-context-forge/pull/4479)) – Improves Alembic migration safety with idempotent patterns and validation checks. Prevents migration conflicts and data loss.
- **📦 Cargo-Vet Release Workflow** ([#4600](https://github.com/IBM/mcp-context-forge/pull/4600)) – Documents cargo-vet release workflow for Rust dependency auditing. Improves supply chain security.
- **🧪 Unified Live-Gateway Test Directories** ([#4448](https://github.com/IBM/mcp-context-forge/pull/4448)) – Consolidates live-gateway test directories and uses `uv run` for test execution. Improves test organization and reliability.
- **🏗️ Buildx Cache Scope Unification** ([#4634](https://github.com/IBM/mcp-context-forge/pull/4634)) – Unifies Docker Buildx cache scope and enforces single-head Alembic chain in CI. Improves build performance and prevents migration conflicts.
- **📝 populate-tiny Makefile Target** ([#4563](https://github.com/IBM/mcp-context-forge/pull/4563)) – Adds `make populate-tiny` target for minimal test data population. Speeds up local development setup.
- **🧹 Remove RC3 References** ([#4567](https://github.com/IBM/mcp-context-forge/pull/4567)) – Removes release candidate references from documentation and configuration. Cleanup for GA release.

### Changed

#### **🔐 Security & Auth**

- **🔒 Inline Event Handler Removal** ([#4673](https://github.com/IBM/mcp-context-forge/pull/4673)) – Removes inline event handlers for strict CSP compliance. All event handlers now use addEventListener pattern.
- **🔐 Layer-1 Visibility Filter Centralization** ([#4669](https://github.com/IBM/mcp-context-forge/pull/4669)) – Centralizes Layer-1 visibility filter in streamablehttp_transport.py and fixes SSO admin bypass. Ensures consistent token scoping across transports.
- **🔐 A2A Service Admin Bypass Alignment** ([#4513](https://github.com/IBM/mcp-context-forge/pull/4513)) – Aligns A2A service with post-#4341 admin-bypass private-deny rule. Ensures consistent RBAC enforcement.
- **🔐 OAuth Scope Claim Type Handling** ([#4594](https://github.com/IBM/mcp-context-forge/pull/4594)) – Handles OAuth scope claim as both string and list types. Improves OAuth provider compatibility.
- **🔒 SSO Code Length Increase** ([#4633](https://github.com/IBM/mcp-context-forge/pull/4633)) – Increases SSO authorization code max_length from 512 to 4096 characters. Supports OAuth providers with long authorization codes.
- **🔐 mTLS Preservation for Token Requests** ([#4425](https://github.com/IBM/mcp-context-forge/pull/4425)) – Preserves mTLS configuration for OAuth token requests. Ensures certificate-based authentication works end-to-end.
- **🔒 Tailwind CSS Local Build** ([#3181](https://github.com/IBM/mcp-context-forge/pull/3181)) – Moves Tailwind CSS from CDN to local compiled build. Eliminates external dependency and improves CSP compliance.
- **Audit Logging** – Added explicit audit-friendly logging when `REQUIRE_STRONG_SECRETS=false` is used as an override in production environments ([#3197](https://github.com/IBM/mcp-context-forge/pull/3197)).
- **Configuration Documentation** – Updated `.env.example` to document the new environment-aware default behavior and security enforcement logic ([#3197](https://github.com/IBM/mcp-context-forge/pull/3197)).

#### **🌐 API & Performance**

- **⚡ User Email Lookup Caching** ([#4595](https://github.com/IBM/mcp-context-forge/pull/4595)) – Caches `get_user_by_email` at service level to reduce database hot-path queries. Improves authentication performance.
- **⚡ Content Pattern Scan Performance** ([#4470](https://github.com/IBM/mcp-context-forge/pull/4470)) – Speeds up content pattern scans with optimized regex compilation and execution. Reduces scan latency.
- **🔧 FastAPI Query Validator Centralization** ([#4540](https://github.com/IBM/mcp-context-forge/pull/4540)) – Centralizes FastAPI Query validators to prevent drift. Ensures consistent validation across all endpoints.
- **🔧 User Email Extraction Unification** ([#4539](https://github.com/IBM/mcp-context-forge/pull/4539)) – Unifies user-email extraction with email-over-sub precedence. Ensures consistent identity resolution across codebase.

### Removed

- `mcpgateway/plugins/framework/` — entire internal plugin framework (moved to `cpex` package) ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- `mcpgateway/plugins/tools/` — CLI tools (moved to `cpex` package) ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))
- `plugin_templates/` — bootstrap templates (now provided by `mcpplugins bootstrap` CLI from `cpex`) ([#3754](https://github.com/IBM/mcp-context-forge/pull/3754))

### Fixed

#### **🔐 Security & Auth**

- **🔒 Internal Exception Details Leakage** ([#4427](https://github.com/IBM/mcp-context-forge/pull/4427)) – Prevents internal exception details from leaking in HTTP responses. Sanitizes error messages for security.
- **🔐 RBAC Plugin Binding DELETE** ([#4405](https://github.com/IBM/mcp-context-forge/pull/4405)) – Enforces team-membership check on plugin binding DELETE endpoints. Fixes RBAC bypass vulnerability.
- **🔐 JSON-RPC Unknown Method Error Code** ([#4356](https://github.com/IBM/mcp-context-forge/pull/4356)) – Returns -32601 for unknown JSON-RPC methods instead of -32000. Fixes protocol compliance issue.
- **🔐 Rust Plugin Exception Format** ([#4137](https://github.com/IBM/mcp-context-forge/pull/4137)) – Returns proper JSON-RPC format for plugin exceptions in Rust internal endpoints. Fixes error handling consistency.

#### **🐛 Bug Fixes**

- **🧪 UI Test Suite Failures** ([#4701](https://github.com/IBM/mcp-context-forge/pull/4701)) – Resolves UI test suite failures across auth, CSRF, and password policy tests. Improves test reliability.
- **🧪 Playwright Test Failures** ([#4691](https://github.com/IBM/mcp-context-forge/pull/4691)) – Resolves Playwright test failures and container build improvements. Fixes E2E test stability issues.
- **🔌 Pubsub Close Handling** ([#4661](https://github.com/IBM/mcp-context-forge/pull/4661)) – Fixes pubsub connection close handling. Prevents resource leaks on connection termination.
- **🔧 Tool Validation Hardening** ([#4656](https://github.com/IBM/mcp-context-forge/pull/4656)) – Adds tool name length limit and skipped-tool feedback. Prevents tool registration failures from invalid names.
- **🔌 A2A HTTP 500 Prevention** ([#4637](https://github.com/IBM/mcp-context-forge/pull/4637)) – Prevents HTTP 500 when user dict passed to SQL query in agent listing. Fixes type error in A2A service.
- **🔧 Tool Reachability Restoration** ([#4499](https://github.com/IBM/mcp-context-forge/pull/4499)) – Restores tool reachability status during gateway refresh. Fixes tool availability tracking.
- **🗄️ FK Cascade Constraints** ([#4501](https://github.com/IBM/mcp-context-forge/pull/4501)) – Adds `ondelete="CASCADE"` to 6 FK constraints that prevented tool/resource/prompt deletion after invocation. Fixes orphaned record cleanup.
- **🔧 UUID Format Validation** ([#4457](https://github.com/IBM/mcp-context-forge/pull/4457)) – Validates UUID format in server association fields to prevent silent tool assignment failures. Improves error reporting.

### Security

- CSRF token validation for state-changing requests ([#3248](https://github.com/IBM/mcp-context-forge/pull/3248))
- Comprehensive password policy implementation ([#4412](https://github.com/IBM/mcp-context-forge/pull/4412))
- Nonce-based CSP removing unsafe-inline and unsafe-eval ([#4424](https://github.com/IBM/mcp-context-forge/pull/4424))
- UAID cross-gateway auth forwarding with fail-closed allowlist ([#4342](https://github.com/IBM/mcp-context-forge/pull/4342))
- Environment-aware security defaults with fail-closed secrets ([#3197](https://github.com/IBM/mcp-context-forge/pull/3197))
- SIEM integration for security event export ([#3171](https://github.com/IBM/mcp-context-forge/pull/3171))
- Host allowlist validation for gateway test endpoint ([#4329](https://github.com/IBM/mcp-context-forge/pull/4329), [#4489](https://github.com/IBM/mcp-context-forge/pull/4489))
- Sanitized API validation error messages ([#4368](https://github.com/IBM/mcp-context-forge/pull/4368))
- Internal exception details leakage prevention ([#4427](https://github.com/IBM/mcp-context-forge/pull/4427))
- RBAC enforcement on plugin binding DELETE endpoints ([#4405](https://github.com/IBM/mcp-context-forge/pull/4405))
- Inline event handler removal for CSP compliance ([#4673](https://github.com/IBM/mcp-context-forge/pull/4673))
- Regex timeout detection for ReDoS defense ([#4641](https://github.com/IBM/mcp-context-forge/pull/4641))

---

## [1.0.0] - 2026-04-30 - General Availability - Technical Debt, Security Hardening, Catalog Improvements, A2A Improvements, MCP Standard Review and Sync

### Overview

Release 1.0.0 marks the **General Availability** of ContextForge, consolidating **93 PRs** with production-ready features, security hardening, and comprehensive testing. This release focuses on **auth and OAuth improvements**, **Rust runtime maturity**, **plugin framework enhancements**, **React-based Admin UI rewrite**, **MCP protocol compliance**, and **production deployment readiness**:

- **🔐 Auth & OAuth** - End-user identity propagation, OAuth token validation with JWKS, audience learning and enforcement, Microsoft Entra ID support, account lockout protection, JWT security improvements, form-encoded token refresh support.
- **🦀 Rust** - A2A 1.0 runtime support, MCP runtime proxy security validation, SSRF protection, dependency updates, coverage reporting.
- **🧩 Plugins** - Runtime plugin management with global toggle and per-plugin modes, multi-tenancy support, SpanAttributeCustomizer for OTEL, SQL sanitizer, secrets detection, PII filter updates, rate-limiter tenant context fixes.
- **🖥️ Admin UI** - React-based UI rewrite with shadcn/ui, dark/light mode theme toggle, navigation sidebar redesign, TypeScript Playwright E2E tests, HTMX bundling from package.json.
- **🔌 MCP Protocol** - 2025-11-25 protocol compliance harness, session isolation per downstream connection, GET /mcp server-to-client stream restoration (ADR-052), FastMCP client migration for E2E tests.
- **🌐 API & Transport** - Health API expansion with database/Redis status, multipart/form-data and form-urlencoded support for REST tools, non-JSON response handling, root_path support for reverse proxy deployments, request body size limiting.
- **📊 Observability** - Observability documentation restructure, metrics flush transaction isolation to prevent FK violations.
- **🏗️ Infrastructure** - Containerfile.lite consolidation, OCP deployment with managed PGO, multi-arch support, CI optimizations with path filters and ubuntu-slim runners, Docker Compose image selection flexibility.

### Added

#### **🔐 Auth, OAuth & Security**

- **🔒 JWT Token Security – Server-Side Revocation, Idle Timeout, Logout** ([#4371](https://github.com/IBM/mcp-context-forge/pull/4371), [#4317](https://github.com/IBM/mcp-context-forge/issues/4317)) – New `TokenBlocklistService` (Redis-cached, DB-persisted) for immediate JWT invalidation. Idle-timeout enforcement on every authenticated request, with activity tracking in Redis (falls back to JWT `iat` when Redis is unavailable). New `POST /auth/logout` (Bearer auth) and enhanced `POST /admin/logout` (cookie auth) revoke the caller's token in the blocklist before clearing session state. Comprehensive audit-log fields (`security_event`, `security_severity`, `jti`, `reason`) for every revocation/idle-timeout event. New config: `TOKEN_IDLE_TIMEOUT`, `TOKEN_BLOCKLIST_CLEANUP_HOURS`. Addresses X-Force Red audit findings on session-token management.
- **🛡️ Content Security – Malicious Pattern Detection (US-3)** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072), [#538](https://github.com/IBM/mcp-context-forge/issues/538)) – Regex-based scanning for XSS, SQL injection, command injection, and template-injection patterns. Applied on the single **and** bulk create/update paths for resources, prompts, and tools (tool `name`, `description`, and JSON-serialized `inputSchema`). New config: `CONTENT_PATTERN_DETECTION_ENABLED`, `CONTENT_BLOCKED_PATTERNS`, `CONTENT_PATTERN_VALIDATION_MODE` (`strict` | `moderate` | `lenient`). Lenient mode logs every matched pattern in a payload (was: only the first).
- **🔒 Content Security – Prompt Template Validation (US-4)** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072), [#538](https://github.com/IBM/mcp-context-forge/issues/538)) – Pre-render validation of prompt templates: balanced-brace check, Jinja2 syntax check, and dangerous-pattern scan (`__import__`, `eval(`, dunders, etc.). New config: `CONTENT_VALIDATE_PROMPT_TEMPLATES`, `CONTENT_BLOCKED_TEMPLATE_PATTERNS`.
- **⚡ ReDoS Defense for Pattern Scanning** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072)) – `CONTENT_PATTERN_MAX_SCAN_SIZE` (default 200 KB) caps scan input length deterministically; `CONTENT_PATTERN_REGEX_TIMEOUT` (default 1.0 s) per-pattern. Patterns are pre-compiled once at service init instead of re-compiled per request.
- End-user identity propagation to upstream MCP servers ([#3152](https://github.com/IBM/mcp-context-forge/pull/3152))
- OAuth token validation via JWKS for virtual-server MCP endpoints ([#4066](https://github.com/IBM/mcp-context-forge/pull/4066))
- OAuth audience auto-learning and persistence for token validation ([#4404](https://github.com/IBM/mcp-context-forge/pull/4404))
- Microsoft Entra ID email verification claims support ([#4396](https://github.com/IBM/mcp-context-forge/pull/4396))
- Account lockout strengthening to prevent brute-force attacks ([#4348](https://github.com/IBM/mcp-context-forge/pull/4348))
- Database-backed admin bypass for visibility filtering ([#4107](https://github.com/IBM/mcp-context-forge/pull/4107))
- Non-owner users can authorize on accessible OAuth gateways ([#3935](https://github.com/IBM/mcp-context-forge/pull/3935))
- Request body size limiting ([#4382](https://github.com/IBM/mcp-context-forge/pull/4382))
- Comprehensive input validation for all router query parameters ([#4337](https://github.com/IBM/mcp-context-forge/pull/4337))
- URL-encoded injection pattern blocking in SecurityValidator ([#4335](https://github.com/IBM/mcp-context-forge/pull/4335))
- Security hardening for startup logs to prevent credential exposure ([#4507](https://github.com/IBM/mcp-context-forge/pull/4507))

#### **🦀 Rust**

- Rust A2A 1.0 runtime support ([#3704](https://github.com/IBM/mcp-context-forge/pull/3704))
- Backend URL validation for SSRF protection in mcp_runtime ([#4383](https://github.com/IBM/mcp-context-forge/pull/4383))
- Rust coverage reports ([#4458](https://github.com/IBM/mcp-context-forge/pull/4458))
- Runtime-mutable RUST_MCP_MODE + A2A_MODE via admin API ([#4296](https://github.com/IBM/mcp-context-forge/pull/4296))

#### **🧩 Plugins**

- Runtime plugin management with global toggle, per-plugin mode, and cross-instance propagation ([#4292](https://github.com/IBM/mcp-context-forge/pull/4292))
- SpanAttributeCustomizer plugin for customizable OpenTelemetry span attributes ([#4331](https://github.com/IBM/mcp-context-forge/pull/4331))
- SQL sanitizer plugin E2E workflow and CI test ([#4313](https://github.com/IBM/mcp-context-forge/pull/4313))
- HCS-14 UAID support for A2A agents ([#4125](https://github.com/IBM/mcp-context-forge/pull/4125))
- Plugin config schema validation and tool binding key lookup improvements ([#4286](https://github.com/IBM/mcp-context-forge/pull/4286))

#### **🖥️ Admin UI**

- shadcn/ui installation for React-based UI ([#4201](https://github.com/IBM/mcp-context-forge/pull/4201))
- Dark/light mode theme toggle ([#4347](https://github.com/IBM/mcp-context-forge/pull/4347))
- Navigation sidebar redesigned to Figma specifications ([#4224](https://github.com/IBM/mcp-context-forge/pull/4224))
- TypeScript Playwright E2E test framework ([#4255](https://github.com/IBM/mcp-context-forge/pull/4255))
- Modal with form for adding MCP servers ([#4414](https://github.com/IBM/mcp-context-forge/pull/4414))
- HTMX bundled from package.json ([#4203](https://github.com/IBM/mcp-context-forge/pull/4203))
- Lint, formatter, and test checks for React client in CI ([#4231](https://github.com/IBM/mcp-context-forge/pull/4231))

#### **🔌 API & Transport**

- Health API expansion with database and Redis status ([#3826](https://github.com/IBM/mcp-context-forge/pull/3826))
- Multipart/form-data and form-urlencoded support for REST tool invocations ([#4139](https://github.com/IBM/mcp-context-forge/pull/4139))
- Non-JSON response and query parameter handling in REST tools ([#3873](https://github.com/IBM/mcp-context-forge/pull/3873))
- root_path support in MCPPathRewriteMiddleware for reverse proxy deployments ([#4217](https://github.com/IBM/mcp-context-forge/pull/4217), [#4270](https://github.com/IBM/mcp-context-forge/pull/4270))
- GET /mcp server-to-client stream restoration (ADR-052) ([#4346](https://github.com/IBM/mcp-context-forge/pull/4346))
- MCP 2025-11-25 protocol compliance harness ([#4301](https://github.com/IBM/mcp-context-forge/pull/4301))

#### **🏗️ Infrastructure & Deployment**

- Preliminary experimental OCP deployment with managed PGO and MCP benchmark ([#4053](https://github.com/IBM/mcp-context-forge/pull/4053))
- Docker Compose image selection flexibility ([#4381](https://github.com/IBM/mcp-context-forge/pull/4381))
- Improved resource limits and process management for Docker-based deployments ([#4432](https://github.com/IBM/mcp-context-forge/pull/4432))

### ⚠️ Behavior Changes

#### **⏱️ `TOKEN_EXPIRY` default reduced from 10080 minutes (~7 days) to 20 minutes** ([#4371](https://github.com/IBM/mcp-context-forge/pull/4371), [#4317](https://github.com/IBM/mcp-context-forge/issues/4317))

**Impact**: Any deployment that does not set `TOKEN_EXPIRY` explicitly will now issue session tokens that expire after **20 minutes** instead of ~7 days. Existing tokens already in circulation are unaffected (they retain the `exp` claim baked in at issuance), but every newly-issued token after upgrade has the shorter lifetime. Automation that re-uses a single login token for hours or days will start receiving HTTP 401 mid-flight.

**Why**: Short-lived tokens are the primary mitigation for stolen-token replay, per the X-Force Red security audit (#4317). 7-day session tokens were previously called out as a finding. The new default brings the gateway in line with industry guidance (5–20 minutes for session tokens).

**Migration**:
- **Interactive sessions** — no action needed; the new `/auth/logout` endpoint and idle-timeout enforcement (60 min default) work transparently.
- **CI/automation that needs longer-lived tokens** — set `TOKEN_EXPIRY` explicitly in `.env` (range: 5–1440 minutes), e.g. `TOKEN_EXPIRY=480` for an 8-hour shift, and pair it with `TOKEN_IDLE_TIMEOUT=0` if the workload bursts after long quiet periods.
- **Long-running scripts using `mcpgateway.utils.create_jwt_token --exp <minutes>`** — the `--exp` flag is unaffected (it overrides the default).

**Rollback**: Set `TOKEN_EXPIRY=10080` to restore the previous 7-day default.

#### **🧪 Prompt templates are now rendered in a Jinja2 sandbox** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072))

**Impact**: `prompt_service` now uses `jinja2.sandbox.SandboxedEnvironment` instead of plain `jinja2.Environment`. Templates that previously reached Python internals at render time will raise `PromptError: sandbox rejected unsafe operation`.

**What breaks at render time**:
- `{{ x.__class__ }}`, `{{ obj.__repr__ }}` and similar attribute traversal into Python internals
- `{{ ''.join(items) }}` and other calls to non-whitelisted methods
- Templates relying on `getattr()` chains or hex-escaped attribute access

**Why**: The regex-based template blocklist can only match literals in the template source; Jinja2 SSTI bypasses via hex escapes (`\x5f\x5fclass\x5f\x5f`), `attr()` filter chains, or string concatenation defeat it trivially. `SandboxedEnvironment` is Jinja2's upstream-recommended defense and enforces the restriction at runtime — the regex list stays as a pre-flight hint.

**Migration**: Audit stored prompt templates for attribute access on user-supplied or internal objects. Move reflection-style operations into application code; keep templates focused on data substitution.

**Rollback**: If an emergency rollback is required, revert the one-line change in `mcpgateway/services/prompt_service.py::_get_jinja_env()` and restart. The regex template blocklist will continue to provide the (weaker) prior level of protection.

#### **📏 Content scan-size cap (new rejection path)** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072))

**Impact**: `detect_malicious_patterns()` now rejects content larger than `CONTENT_PATTERN_MAX_SCAN_SIZE` (default 200 KB) with `ContentPatternError(violation_type="content_too_large_to_scan")` → HTTP 400. This is independent of `CONTENT_MAX_RESOURCE_SIZE`.

**Why**: Hard upper bound on regex execution time is the primary ReDoS defense (CWE-400). The prior thread-based timeout on Python < 3.13 was a soft timeout only — the worker thread could not be killed and kept running in the background after `join()` returned.

**Migration**: If you store resources with body > 200 KB that need pattern scanning, raise `CONTENT_PATTERN_MAX_SCAN_SIZE`. Be aware that larger values raise the ReDoS blast radius proportionally — prefer keeping very large content out of pattern-scanned fields where practical.

#### **🔔 Pattern detection and template validation default to enabled** ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072))

`CONTENT_PATTERN_DETECTION_ENABLED=true` and `CONTENT_VALIDATE_PROMPT_TEMPLATES=true` ship as defaults (in contrast to `CONTENT_STRICT_MIME_VALIDATION=false` which had a soft-launch default for US-2). Existing deployments containing any of the default blocked patterns in stored resources or prompts (e.g. Jinja2 `{{ config }}` access, shell metacharacters, `UNION SELECT`) will start returning 400s on subsequent update calls. Set either flag to `false` temporarily to audit and clean existing content before re-enabling.

#### **🔒 Admin bypass no longer reveals other users' private resources** ([#4323](https://github.com/IBM/mcp-context-forge/issues/4323), [#4341](https://github.com/IBM/mcp-context-forge/pull/4341))

**Action Required for integrators relying on admin-bypass reads of other users' private resources.**

Admin bypass (`is_admin=true` with `teams: null` in the JWT, or dev-mode basic-auth admin) now grants access only to **public** and **team** resources via the public HTTP routes. Another user's private resources (visibility=`private`) are only accessible to their owner — admin bypass can no longer read, update, delete, list, or enumerate another user's private tools, prompts, resources, servers, gateways, or A2A agents.

The service layer additionally implements an own-private carve-out for the DB-resolved admin shape `(email, None)`: a session that resolves to admin in the database AND has not been narrowed by a token scope can still access its own private rows. The verified path that exercises this carve-out today is the trusted internal A2A endpoint (`mcpgateway/main.py::_get_internal_a2a_scope_context`), which forwards the admin email through to the service layer. Other internal/in-process callers will hit the same carve-out *only* if they preserve the email on the `(email, None)` shape; OAuth token refresh, for example, performs its own owner check at `token_storage_service._refresh_access_token` and does not exercise the hybrid branch. The carve-out is **not** reachable from the public HTTP routes: `mcpgateway.auth_context.get_scoped_resource_access_context` collapses HTTP admin requests to `(None, None)`, so a normal browser-driven admin gets the same anonymous-bypass treatment as everyone else and is denied their own private rows on `GET /tools/{my_private_tool}`. Use `team`-scoped tokens or own-the-resource workflows if you need a HTTP admin to see their own private rows directly.

**Enforcement applied at the service layer for:**

- `ToolService.get_tool`, `list_tools`
- `PromptService.get_prompt`, `get_prompt_details`, `list_prompts`
- `ResourceService.get_resource_by_id`, `read_resource`, `list_resources`
- `ServerService.get_server`, `list_servers`
- `GatewayService.get_gateway`, `list_gateways`
- `A2AAgentService.get_agent`, `get_agent_by_name`, `get_agent_card`, `cancel_task`, `get_task`
- `BaseService._apply_access_control` and `BaseService._apply_visibility_scope` (list endpoints inheriting from `BaseService`, plus completion / tag enumeration)

**Behavior for denied access:**

- Direct-ID reads return `404 Not Found` (not 403) to avoid disclosing the existence of private resources.
- A structured log event (`*_access_denied`, e.g. `tool_access_denied`) is emitted for forensics.

**What's unchanged:**

- Public-resource access for admin bypass — unchanged.
- Team-resource access for admin bypass — unchanged.
- Resource owners can still access their own private resources via owner-email matching at the service layer.
- DB-resolved admin sessions can still see their own private rows via internal / non-HTTP call paths that preserve the admin email on a `(email, None)` shape — the trusted internal A2A endpoint is the verified example today. HTTP admin requests are intentionally collapsed to `(None, None)` and do not fire the own-private carve-out — by design, to avoid HTTP being a stealthy escalation surface.
- Scoped tokens (`teams: [...]`) continue to use their scoped team list; admin-bypass detection still requires both `is_admin=true` **and** `teams: null`.

**Migration guidance for integrators:**

- Audit tokens/scripts that currently rely on an admin listing or reading another user's private data. Transfer resource ownership or switch them to `team`-scoped visibility if the cross-user access is intentional.
- If an admin genuinely needs cross-user visibility for an operational scenario, prefer a properly scoped token (`teams: ["<target_team>"]`) over relying on bypass.
- Callers of `server_service.get_server`, `gateway_service.get_gateway`, `prompt_service.get_prompt_details`, `resource_service.get_resource_by_id`, and `a2a_service.get_agent_by_name`/`get_agent_card` now accept new optional `user_email` / `token_teams` parameters. Omitting them evaluates as admin-bypass (public + team access, other-users' private denied). Call sites in `mcpgateway/main.py` and `mcpgateway/admin.py` have been updated to forward the caller's scope via `get_scoped_resource_access_context` (now in `mcpgateway/auth_context.py`).

**Related security invariants (see `AGENTS.md`):**

- `public` is platform-public scope, not internet-anonymous.
- Token-team interpretation continues to flow through `normalize_token_teams()` / `resolve_session_teams()` in `mcpgateway/auth.py`.
- Non-JWT admin (basic-auth / dev-mode) retains unrestricted access to public and team resources, but is now also denied direct reads of other users' private resources.

### Changed

- Consolidated Rust workspace under `crates/` ([#4087](https://github.com/IBM/mcp-context-forge/pull/4087))
- Containerfile.lite consolidation; deprecated other Containerfiles ([#4297](https://github.com/IBM/mcp-context-forge/pull/4297))
- Removed Alpine container references ([#4170](https://github.com/IBM/mcp-context-forge/pull/4170))
- Parallelized pylint with --jobs 0 ([#4256](https://github.com/IBM/mcp-context-forge/pull/4256))
- Moved scan-style tests to pre-commit hooks and optimized slow tests ([#4257](https://github.com/IBM/mcp-context-forge/pull/4257))
- Updated CI uv action and linted YAML ([#4364](https://github.com/IBM/mcp-context-forge/pull/4364))
- Routed lightweight workflow jobs to ubuntu-slim runners ([#4409](https://github.com/IBM/mcp-context-forge/pull/4409))
- Enabled path filters for lint and pytest workflows ([#4411](https://github.com/IBM/mcp-context-forge/pull/4411))
- Updated pyspelling to use uv tool run with transitive dependency pins ([#4386](https://github.com/IBM/mcp-context-forge/pull/4386))
- Migrated E2E MCP tests from wrapper to FastMCP Client ([#4421](https://github.com/IBM/mcp-context-forge/pull/4421))
- Restructured observability documentation for clarity and neutrality ([#4249](https://github.com/IBM/mcp-context-forge/pull/4249))
- Updated plugin-bindings-api documentation ([#4199](https://github.com/IBM/mcp-context-forge/pull/4199), [#4355](https://github.com/IBM/mcp-context-forge/pull/4355))
- Updated documentation for various features ([#4279](https://github.com/IBM/mcp-context-forge/pull/4279))

### Removed

- Removed hardcoded home paths ([#4161](https://github.com/IBM/mcp-context-forge/pull/4161))
- Removed obsolete Claude skills and completed 0.7.0 migration artifacts ([#4251](https://github.com/IBM/mcp-context-forge/pull/4251))
- Removed PII filter plugin tests ([#4333](https://github.com/IBM/mcp-context-forge/pull/4333))
- Removed qr_code_server from mcp-servers ([#4388](https://github.com/IBM/mcp-context-forge/pull/4388))

### Fixed

#### **🔐 Security & Auth**

- Protocol and transport hardening for auth and lifecycle consistency ([#3344](https://github.com/IBM/mcp-context-forge/pull/3344))
- Use check_any_team for API tokens in MCP transports ([#3687](https://github.com/IBM/mcp-context-forge/pull/3687))
- OAuth flows now use gateway CA certificates for self-signed servers ([#4048](https://github.com/IBM/mcp-context-forge/pull/4048))
- Server ID validation in Rust MCP runtime proxy to prevent unauthorized access ([#4066](https://github.com/IBM/mcp-context-forge/pull/4066))
- Proxy auth database lookup for team/admin context ([#4320](https://github.com/IBM/mcp-context-forge/pull/4320))
- Admin bypass prevented from accessing private resources ([#4341](https://github.com/IBM/mcp-context-forge/pull/4341))
- Form-encoded response parsing in OAuth `refresh_token()` ([#4259](https://github.com/IBM/mcp-context-forge/pull/4259))
- Vault plugin can inject auth for OAuth authorization_code gateways ([#4416](https://github.com/IBM/mcp-context-forge/pull/4416))
- Skip audience enforcement for virtual servers when resource is not configured ([#4410](https://github.com/IBM/mcp-context-forge/pull/4410))
- Handle missing expires_in in OAuth token response ([#4447](https://github.com/IBM/mcp-context-forge/pull/4447))
- OAuth audience-learning regressions ([#4475](https://github.com/IBM/mcp-context-forge/pull/4475))

#### **🧩 Plugins**

- Content security US-3 and US-4 ([#4072](https://github.com/IBM/mcp-context-forge/pull/4072))
- Process content when structuredContent is null ([#4252](https://github.com/IBM/mcp-context-forge/pull/4252))
- Populate tenant_id in GlobalContext for by_tenant rate limiting ([#4380](https://github.com/IBM/mcp-context-forge/pull/4380))
- Trimmed secrets detection plugin coverage ([#4250](https://github.com/IBM/mcp-context-forge/pull/4250))
- Bumped cpex-secrets-detection to 0.2.0 ([#4338](https://github.com/IBM/mcp-context-forge/pull/4338))
- Updated cpex-url-reputation to 0.2.0 ([#4350](https://github.com/IBM/mcp-context-forge/pull/4350))
- Bumped cpex-pii-filter to 0.2.1 ([#4376](https://github.com/IBM/mcp-context-forge/pull/4376))

#### **🔌 API & Transport**

- Cache API hang on Redis failure with no fallback ([#4074](https://github.com/IBM/mcp-context-forge/pull/4074))
- Tool error response validation ([#4204](https://github.com/IBM/mcp-context-forge/pull/4204))
- Clean up server_tool_association before tool deletion ([#4263](https://github.com/IBM/mcp-context-forge/pull/4263))
- Return 405 on session-less GET /mcp ([#4284](https://github.com/IBM/mcp-context-forge/pull/4284))
- Isolate upstream MCP sessions per downstream session ([#4299](https://github.com/IBM/mcp-context-forge/pull/4299))
- Reinitialize logging after bootstrap_db ([#4379](https://github.com/IBM/mcp-context-forge/pull/4379))
- Establish MCP session before notification/id-less envelope tests ([#4439](https://github.com/IBM/mcp-context-forge/pull/4439))
- Metrics flush split into separate transactions to prevent FK violation rollbacks ([#4433](https://github.com/IBM/mcp-context-forge/pull/4433))
- Harden cache control and improve test coverage ([#4461](https://github.com/IBM/mcp-context-forge/pull/4461))
- Correct failing tests on main ([#4474](https://github.com/IBM/mcp-context-forge/pull/4474))

#### **🖥️ Admin UI**

- npm vulnerabilities ([#4366](https://github.com/IBM/mcp-context-forge/pull/4366))
- Docker build failure ([#4369](https://github.com/IBM/mcp-context-forge/pull/4369))
- Added client build output to .gitignore ([#4372](https://github.com/IBM/mcp-context-forge/pull/4372))

#### **🏗️ Infrastructure & Dependencies**

- Missing dev dependencies ([#4326](https://github.com/IBM/mcp-context-forge/pull/4326), [#4351](https://github.com/IBM/mcp-context-forge/pull/4351))
- Use check-runs API and peel annotated tags in docker-release ([#4242](https://github.com/IBM/mcp-context-forge/pull/4242))
- Pinned brotli transitive dependency version ([#4243](https://github.com/IBM/mcp-context-forge/pull/4243))
- Testing-up image local interpolation in echo ([#4385](https://github.com/IBM/mcp-context-forge/pull/4385))
- Resolved Rust Cargo dependency - updated rustls-webpki ([#4408](https://github.com/IBM/mcp-context-forge/pull/4408))

### Security

- End-user identity propagation with proper validation ([#3152](https://github.com/IBM/mcp-context-forge/pull/3152))
- Comprehensive auth and transport hardening ([#3344](https://github.com/IBM/mcp-context-forge/pull/3344))
- Server ID validation in Rust MCP runtime ([#4066](https://github.com/IBM/mcp-context-forge/pull/4066))
- SSRF protection in mcp_runtime backend URL validation ([#4383](https://github.com/IBM/mcp-context-forge/pull/4383))
- JWT token security improvements ([#4371](https://github.com/IBM/mcp-context-forge/pull/4371))
- Account lockout protection against brute-force attacks ([#4348](https://github.com/IBM/mcp-context-forge/pull/4348))
- Input validation across all router query parameters ([#4337](https://github.com/IBM/mcp-context-forge/pull/4337))
- URL-encoded injection pattern blocking ([#4335](https://github.com/IBM/mcp-context-forge/pull/4335))
- Admin bypass prevented from accessing private resources ([#4341](https://github.com/IBM/mcp-context-forge/pull/4341))
- Request body size limiting ([#4382](https://github.com/IBM/mcp-context-forge/pull/4382))

## [1.0.0-RC3] - 2026-04-14 - Auth Hardening, Plugin Multi-Tenancy, Rust Runtime & Multi-Arch

### Overview

Release Candidate 3 is the final pre-1.0 candidate and consolidates **242 commits** across the stack. It focuses on **auth and RBAC hardening**, **plugin framework multi-tenancy**, the introduction of an **experimental Rust MCP runtime**, **multi-architecture container support** (s390x, ppc64le), and continued **Admin UI polish**:

- **🔐 Auth & RBAC** - Token-teams narrowing across Layer 2 RBAC, session-token scope support, OAuth claim validation, JWKS verification for virtual-server MCP, SSO provider fixes (ADFS, Ollama OIDC, email_verified-optional), SSE/message endpoint auth hardening, service-account support.
- **🧩 Plugins** - Multi-tenancy with per-tool plugin config, condition evaluation rewritten to hybrid AND/OR, new plugins (output length guard, retry with exponential backoff, Granite Guardian, Rust url_reputation), PII filter hardening, Rust pre-invoke hooks.
- **🦀 Rust** - Experimental Rust MCP runtime and session core, pluggable rate-limiter algorithms backed by Rust, top-level Cargo workspace, enforced Rust in build process.
- **🌐 Multi-arch** - s390x and ppc64le wheel builders and Containerfile support; native GitHub runners for s390x/ppc64le Docker builds; protobuf segfault resolution on s390x.
- **🖥️ Admin UI** - Overflow (three-dot) menu standardization, admin.js module split, role-based visibility gating, table filter persistence across HTMX pagination, 40+ UI/UX fixes.
- **📊 Observability** - Langfuse LLM observability via OTEL, W3C Baggage propagation, MCP root/client spans, separate-session writeback pattern for traces, top-performers accuracy fixes.
- **🗄️ Backends** - MySQL/MariaDB/MongoDB support removed; PostgreSQL and SQLite only.

### ⚠️ Breaking Changes

#### **🔌 Plugin Condition Evaluation: Hybrid AND/OR Logic** ([#3930](https://github.com/IBM/mcp-context-forge/issues/3930), [#4078](https://github.com/IBM/mcp-context-forge/pull/4078))

**Action Required**: Plugin condition evaluation has changed from pure OR logic to hybrid AND/OR logic.

**Previous Behavior (OR Logic):** ANY field match in ANY condition triggered plugin execution.

**New Behavior (Hybrid AND/OR Logic):**
- **Within a condition object:** ALL fields must match (AND logic)
- **Across condition objects:** ANY object can match (OR logic)

**Impact:** Plugins with multiple fields in a single condition object will have different execution behavior. Security policies become more precise and restrictive by default. Enables defense-in-depth with multiple required conditions.

**Migration Steps:**

1. Audit configuration: `python scripts/validate_plugin_conditions.py`
2. Redesign conditions — AND desired → keep fields in same object; OR desired → split into separate condition objects.
3. Test thoroughly with `LOG_LEVEL=DEBUG`.

```yaml
# OLD (implicit OR): executed if tenant=healthcare OR tool=patient_reader
conditions:
  - tenant_ids: ["healthcare"]
    tools: ["patient_reader"]

# NEW Option 1 — AND (no YAML change): executes ONLY if tenant=healthcare AND tool=patient_reader
conditions:
  - tenant_ids: ["healthcare"]
    tools: ["patient_reader"]

# NEW Option 2 — OR (split into separate objects)
conditions:
  - tenant_ids: ["healthcare"]
  - tools: ["patient_reader"]
```

**Resources:**
- Migration Guide: `docs/docs/architecture/MIGRATION-PLUGIN-CONDITIONS.md`
- Validation Script: `scripts/validate_plugin_conditions.py`
- Architecture Docs: `docs/docs/architecture/plugins.md#plugin-condition-evaluation`

**Rollback**: Keep configuration backups. Restore previous `plugins/config.yaml` if issues arise.

### Changed

- Consolidated the repository-owned Rust workspace under `crates/`, kept root-level `cargo build` / `cargo test` / `cargo check` support, and documented that `mcp-servers/rust/` stays outside the shared workspace for now. ([#4087](https://github.com/IBM/mcp-context-forge/pull/4087))
- Added workspace-level Rust policy notes for contributors, tracked `cargo-vet` exemption reduction in [#4173](https://github.com/IBM/mcp-context-forge/issues/4173), and tracked Rust CI workflow factoring in [#4174](https://github.com/IBM/mcp-context-forge/issues/4174).

#### **👥 `MAX_MEMBERS_PER_TEAM` No Longer Baked Into Team Rows** ([#3682](https://github.com/IBM/mcp-context-forge/pull/3682), [#3588](https://github.com/IBM/mcp-context-forge/issues/3588))

**Action Required**: New teams now store `NULL` for `max_members` and resolve the limit at check time from the `MAX_MEMBERS_PER_TEAM` environment variable. Existing teams created before this change still have the old default baked into the DB and will **not** automatically pick up env var changes.

To apply the new behavior to existing teams, set each team's `max_members` to `null` via the API:

```bash
curl -X PUT "http://localhost:8080/teams/<team_id>" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"max_members": null}'
```

Teams with an explicit non-null `max_members` value will continue to use that value, ignoring the global setting.

#### **🗄️ MySQL/MariaDB/MongoDB Support Removed** ([#3684](https://github.com/IBM/mcp-context-forge/pull/3684), [#1688](https://github.com/IBM/mcp-context-forge/issues/1688))

**Action Required**: MySQL, MariaDB, and MongoDB database backends are no longer supported.

| Backend | Status |
|---------|--------|
| **PostgreSQL** | **Supported** — production |
| **SQLite** | **Supported** — development only |
| MySQL / MariaDB | **Removed** |
| MongoDB | **Removed** |

* The `pymysql` and `mariadb` optional dependency groups have been removed from `pyproject.toml`
* The default `db_driver` is now `postgresql+psycopg` (was `mariadb+mariadbconnector`)
* MySQL/MariaDB-specific code has been removed from `db.py`, `bootstrap_db.py`, `alembic/env.py`, and all Alembic migrations
* `docker-compose.mariadb.yml` has been deleted; MariaDB/MySQL/MongoDB/PHPMyAdmin/mongo-express services removed from debug and performance compose files
* Attempting to use an unsupported database backend now raises `ValueError` at startup

> **Migration**: Switch to PostgreSQL for production. Update `DATABASE_URL` to a `postgresql+psycopg://` connection string. SQLite (`sqlite:///./mcp.db`) remains available for local development and testing.

### Added

#### **🔐 Auth, SSO & RBAC**
* OAuth access token verification via JWKS for virtual-server MCP endpoints ([#3715](https://github.com/IBM/mcp-context-forge/pull/3715))
* OAuth token claim validation before forwarding to MCP servers ([#3941](https://github.com/IBM/mcp-context-forge/pull/3941))
* Session-token team-narrowing enforced in Layer 2 RBAC permission checks ([#3919](https://github.com/IBM/mcp-context-forge/pull/3919))
* Team-scope support for session tokens ([#3217](https://github.com/IBM/mcp-context-forge/pull/3217))
* Token time-restriction validation ([#3888](https://github.com/IBM/mcp-context-forge/pull/3888))
* ADFS SSO authorization provider ([#3798](https://github.com/IBM/mcp-context-forge/pull/3798))
* Generic OIDC groups-claim extraction (from `id_token` where available) ([#3597](https://github.com/IBM/mcp-context-forge/pull/3597), [#3719](https://github.com/IBM/mcp-context-forge/pull/3719))
* Service-account support and pre-invoke security hardening ([#3714](https://github.com/IBM/mcp-context-forge/pull/3714))
* Role-based Admin UI visibility gating ([#3479](https://github.com/IBM/mcp-context-forge/pull/3479))
* `tools.execute` permission added to team-scoped `viewer` role ([#3882](https://github.com/IBM/mcp-context-forge/pull/3882), [#3881](https://github.com/IBM/mcp-context-forge/issues/3881))
* Decrypt bearer token before sending to a2a agents ([#4019](https://github.com/IBM/mcp-context-forge/pull/4019))

#### **🧩 Plugins**
* Plugin framework multi-tenancy with per-tool plugin config ([#4068](https://github.com/IBM/mcp-context-forge/pull/4068))
* Automatic tool discovery with hot/cold classification ([#3839](https://github.com/IBM/mcp-context-forge/pull/3839))
* Output-length guard plugin ([#3841](https://github.com/IBM/mcp-context-forge/pull/3841))
* Retry-with-exponential-backoff plugin ([#3774](https://github.com/IBM/mcp-context-forge/pull/3774))
* Granite Guardian content-moderation plugin and configurable plugin config ([#3301](https://github.com/IBM/mcp-context-forge/pull/3301))
* Rust `url_reputation` plugin ([#3728](https://github.com/IBM/mcp-context-forge/pull/3728))
* Encoded-exfiltration detection plugin: tests, hardening, documentation ([#3906](https://github.com/IBM/mcp-context-forge/pull/3906))
* In-tree plugins migrated to PyPI (`cpex-*`) packages ([#3965](https://github.com/IBM/mcp-context-forge/pull/3965))
* `PLUGINS_CAN_OVERRIDE_AUTH_HEADERS` feature flag for WXO auth ([#3663](https://github.com/IBM/mcp-context-forge/pull/3663))

#### **🦀 Rust**
* Experimental Rust MCP runtime and session core ([#3617](https://github.com/IBM/mcp-context-forge/pull/3617))
* Rust MCP runtime pre-invoke plugin hooks and WXO auth support ([#3705](https://github.com/IBM/mcp-context-forge/pull/3705))
* Pluggable rate-limiter algorithms with Rust-backed execution engine, benchmarks, and validation ([#3809](https://github.com/IBM/mcp-context-forge/pull/3809))
* Rust plugins restructured as independent crates ([#3147](https://github.com/IBM/mcp-context-forge/pull/3147))
* ADR-0041 Top-Level Rust Workspace ([#3289](https://github.com/IBM/mcp-context-forge/pull/3289)), ADR-0042 Enforce Rust in build process ([#3294](https://github.com/IBM/mcp-context-forge/pull/3294))

#### **🌐 Multi-arch & Infra**
* s390x wheel-builder Containerfile and workflow ([#3797](https://github.com/IBM/mcp-context-forge/pull/3797))
* Node.js support on s390x and ppc64le in `Containerfile.lite` ([#4075](https://github.com/IBM/mcp-context-forge/pull/4075))
* Native GitHub runners for s390x and ppc64le Docker builds ([#3775](https://github.com/IBM/mcp-context-forge/pull/3775))
* Configurable platform support for multi-arch container builds ([#3507](https://github.com/IBM/mcp-context-forge/pull/3507), [#3506](https://github.com/IBM/mcp-context-forge/issues/3506))
* Helm chart lint and OCI publish workflow ([#3454](https://github.com/IBM/mcp-context-forge/pull/3454))

#### **📊 Observability**
* Langfuse LLM observability integration via OTEL ([#3900](https://github.com/IBM/mcp-context-forge/pull/3900))
* OpenTelemetry W3C Baggage support for distributed tracing ([#4008](https://github.com/IBM/mcp-context-forge/pull/4008))
* OTEL root and client spans for MCP flows ([#3872](https://github.com/IBM/mcp-context-forge/pull/3872))
* Interactive browsable architecture explorer in docs ([#4064](https://github.com/IBM/mcp-context-forge/pull/4064))

#### **🔌 API**
* Auto-populate REST tool schemas from OpenAPI specs ([#3167](https://github.com/IBM/mcp-context-forge/pull/3167))
* Gateway-ID filtering on prompts and resources listing endpoints ([#3676](https://github.com/IBM/mcp-context-forge/pull/3676))
* Configurable tool-description forbidden patterns; `auth_value` encoding fix ([#3263](https://github.com/IBM/mcp-context-forge/pull/3263))
* Content-size limits for resources and prompts (US-1) ([#3251](https://github.com/IBM/mcp-context-forge/pull/3251), [#538](https://github.com/IBM/mcp-context-forge/issues/538))
* MIME-type restrictions for resources (US-2) ([#3847](https://github.com/IBM/mcp-context-forge/pull/3847))

#### **🖥️ Admin UI**
* Overflow (three-dot) menu standardized across Gateways, Tools, Servers, Resources, Prompts, Agents, Roots; shared `Admin.overflowMenu()` factory ([#3519](https://github.com/IBM/mcp-context-forge/pull/3519), [#4060](https://github.com/IBM/mcp-context-forge/pull/4060))
* `admin.js` split into modules ([#3137](https://github.com/IBM/mcp-context-forge/pull/3137))
* Roots added to global search ([#3169](https://github.com/IBM/mcp-context-forge/pull/3169))
* MCP tool refresh button ([#3802](https://github.com/IBM/mcp-context-forge/pull/3802))
* Admin table filters persisted across HTMX pagination and partial refresh ([#3647](https://github.com/IBM/mcp-context-forge/pull/3647))

#### **🧪 Testing**
* End-to-end wrapper test workflow for `mcpgateway` ([#3612](https://github.com/IBM/mcp-context-forge/pull/3612))
* OWASP A01 direct and ZAP DAST test suites ([#3219](https://github.com/IBM/mcp-context-forge/pull/3219))
* MCP protocol load test, performance tuning guide, and profiling docs ([#3553](https://github.com/IBM/mcp-context-forge/pull/3553))
* CONC-01 gateway parallel-create manual test runner ([#3299](https://github.com/IBM/mcp-context-forge/pull/3299))
* CONC-02 gateway read-during-write manual runner ([#3403](https://github.com/IBM/mcp-context-forge/pull/3403))

### Changed

* Performance: defer DB bootstrap and lazy-load admin / Rust proxy / llmchat ([#4132](https://github.com/IBM/mcp-context-forge/pull/4132))
* Performance: set `TCP_NODELAY` on sockets for stateful MCP server parity with REST RPS ([#4007](https://github.com/IBM/mcp-context-forge/pull/4007))
* Observability writeback uses separate, independent DB sessions (not atomic with main request; see `CLAUDE.md` *Observability Transaction Behavior*) ([#4050](https://github.com/IBM/mcp-context-forge/pull/4050), [#3883](https://github.com/IBM/mcp-context-forge/issues/3883))
* Makefile: parameterize target families; add deprecation framework ([#3353](https://github.com/IBM/mcp-context-forge/pull/3353))
* Makefile: standardize virtual-environment execution; replace bare `uv` with `$(UV_BIN)` ([#4118](https://github.com/IBM/mcp-context-forge/pull/4118), [#4123](https://github.com/IBM/mcp-context-forge/pull/4123))
* Helm chart `values.yaml` hardened with secure production defaults ([#3550](https://github.com/IBM/mcp-context-forge/pull/3550))

### Removed

* MySQL, MariaDB, and MongoDB backends (see Breaking Changes above) ([#3684](https://github.com/IBM/mcp-context-forge/pull/3684))
* Unused `PaginationParams`, `ObservabilityQueryParams`, `PerformanceHistoryParams` schemas ([#3706](https://github.com/IBM/mcp-context-forge/pull/3706), [#3708](https://github.com/IBM/mcp-context-forge/pull/3708))
* `linting-security-trufflehog` make target (replaced by gitleaks + detect-secrets) ([#3874](https://github.com/IBM/mcp-context-forge/pull/3874))
* `flake8`, `darglint`, `dlint` — replaced by ruff D417 ([#3933](https://github.com/IBM/mcp-context-forge/pull/3933))
* Unmaintained `rustls-pemfile` dependency from MCP runtime ([#3887](https://github.com/IBM/mcp-context-forge/pull/3887))
* Legacy hidden agents table (eliminated Playwright modal test flake) ([#3370](https://github.com/IBM/mcp-context-forge/pull/3370))

### Fixed

#### **🔐 Security & Auth**
* Enforce `token_teams` narrowing across all Layer 2 RBAC paths ([#3932](https://github.com/IBM/mcp-context-forge/pull/3932))
* Validate Server ID in Streamable HTTP to prevent unauthorized access ([#3892](https://github.com/IBM/mcp-context-forge/pull/3892))
* Close auth bypass on `/mcp/{server_id}` virtual-server endpoints ([#3812](https://github.com/IBM/mcp-context-forge/pull/3812))
* Harden auth for SSE and message endpoints ([#3796](https://github.com/IBM/mcp-context-forge/pull/3796))
* SSO team-membership stale-revocation ([#3856](https://github.com/IBM/mcp-context-forge/pull/3856))
* SSO login blocked for providers that omit `email_verified` ([#3635](https://github.com/IBM/mcp-context-forge/pull/3635))
* Eliminate duplicate DB sessions in auth and RBAC middleware ([#3886](https://github.com/IBM/mcp-context-forge/pull/3886))
* Set `teams=None` instead of `[]` for All-Teams API tokens ([#3686](https://github.com/IBM/mcp-context-forge/pull/3686))
* Harden legacy OAuth state handling and document token-audience gap ([#3228](https://github.com/IBM/mcp-context-forge/pull/3228))
* Logging hardening and sanitization ([#3604](https://github.com/IBM/mcp-context-forge/pull/3604))
* Dependency security-hardening updates ([#3474](https://github.com/IBM/mcp-context-forge/pull/3474))
* Update cryptography package and pin transitive dependency ([#4102](https://github.com/IBM/mcp-context-forge/pull/4102))
* Bump dependency pins; resolve grpc/protobuf version conflict ([#3718](https://github.com/IBM/mcp-context-forge/pull/3718))
* Replace unsafe shell-invocation with `shutil.rmtree()` in `run_mutmut.py` ([#3944](https://github.com/IBM/mcp-context-forge/pull/3944))
* Observability `service.version` now derived dynamically from `__version__` (no more hardcoded version in `observability.py`)

#### **🧩 Plugins**
* Honor `fail_on_plugin_error` during plugin init ([#4034](https://github.com/IBM/mcp-context-forge/pull/4034))
* Tighten PII-filter behavior and Rust masking strategy ([#3803](https://github.com/IBM/mcp-context-forge/pull/3803))
* Comprehensive Rust PII-filter hardening and regression tests ([#3840](https://github.com/IBM/mcp-context-forge/pull/3840))
* Rate-limiter: shared state, eviction, thread safety, config validation ([#3750](https://github.com/IBM/mcp-context-forge/pull/3750))
* Rate-limiter returns proper HTTP status codes and headers ([#2668](https://github.com/IBM/mcp-context-forge/pull/2668))
* Remove duplicate disabled badge and tag/hook truncation on plugin cards ([#3885](https://github.com/IBM/mcp-context-forge/pull/3885))
* Add `TOOLS_MANAGE_PLUGINS` permission constant ([#4081](https://github.com/IBM/mcp-context-forge/pull/4081))

#### **🔌 MCP & API**
* Separate query params from body payload in REST tool POST requests ([#3720](https://github.com/IBM/mcp-context-forge/pull/3720))
* Apply query and header mappings on tool invocation ([#3369](https://github.com/IBM/mcp-context-forge/pull/3369), [#1405](https://github.com/IBM/mcp-context-forge/issues/1405))
* Propagate `title` field for tools, resources, and prompts ([#3182](https://github.com/IBM/mcp-context-forge/pull/3182))
* Prioritize name-based prompt lookup per MCP spec ([#3651](https://github.com/IBM/mcp-context-forge/pull/3651), [#1704](https://github.com/IBM/mcp-context-forge/issues/1704))
* Convert `PromptArgument` types in `prompts/list` MCP handler ([#3953](https://github.com/IBM/mcp-context-forge/pull/3953))
* Restore MCP handshake for public tokens ([#3636](https://github.com/IBM/mcp-context-forge/pull/3636))
* Forwarded RPC non-2xx responses no longer masked as success ([#3371](https://github.com/IBM/mcp-context-forge/pull/3371), [#3365](https://github.com/IBM/mcp-context-forge/issues/3365))
* Accept parameterized MIME types in resource validation ([#3273](https://github.com/IBM/mcp-context-forge/pull/3273))
* Annotate import-endpoint params as `Body()` and validate `import_data` ([#3166](https://github.com/IBM/mcp-context-forge/pull/3166))
* Move JSONPath modifier to query parameter with improved error handling ([#3159](https://github.com/IBM/mcp-context-forge/pull/3159))
* Accept camelCase fields on gateway creation ([#3685](https://github.com/IBM/mcp-context-forge/pull/3685))
* Enforce visibility literals across entity schemas ([#3701](https://github.com/IBM/mcp-context-forge/pull/3701))
* Update Ollama default endpoints to use native API ([#3265](https://github.com/IBM/mcp-context-forge/pull/3265))
* Direct proxy paths use shared passthrough header utility ([#3677](https://github.com/IBM/mcp-context-forge/pull/3677))

#### **🧵 Sessions, Transport & Reliability**
* Resolve MCP session-pool memory leak, dead-worker locks, polling inefficiency ([#4029](https://github.com/IBM/mcp-context-forge/pull/4029))
* Session-pool resource exhaustion ([#3952](https://github.com/IBM/mcp-context-forge/pull/3952))
* Session pool: isolate cancel scopes via background task ownership ([#3739](https://github.com/IBM/mcp-context-forge/pull/3739))
* Restore multi-instance HA leader election ([#3949](https://github.com/IBM/mcp-context-forge/pull/3949))
* MCP Plugin session reconnection ([#3639](https://github.com/IBM/mcp-context-forge/pull/3639))
* SSE resource subscribe endpoint yields SSE-formatted strings (not raw dicts) ([#3595](https://github.com/IBM/mcp-context-forge/pull/3595))
* Forward passthrough headers in SSE/WebSocket loopback calls ([#3675](https://github.com/IBM/mcp-context-forge/pull/3675))
* Consolidate loopback RPC URLs and TLS verification into shared helper ([#3696](https://github.com/IBM/mcp-context-forge/pull/3696), [#3543](https://github.com/IBM/mcp-context-forge/issues/3543))
* SSL context cache for mTLS + rotation and HTTP bypass ([#3758](https://github.com/IBM/mcp-context-forge/pull/3758))
* Disable IPv6 listener in nginx config ([#3320](https://github.com/IBM/mcp-context-forge/pull/3320))
* Eliminate retry latency in load test for accurate RPS measurement ([#4101](https://github.com/IBM/mcp-context-forge/pull/4101))
* Restore runtime metric writeback and cover `mcp_runtime` in CI ([#4124](https://github.com/IBM/mcp-context-forge/pull/4124))
* Resolve `psycopg` import error on s390x ([#3804](https://github.com/IBM/mcp-context-forge/pull/3804), [#3805](https://github.com/IBM/mcp-context-forge/pull/3805))
* Resolve s390x container build and protobuf segfault ([#3700](https://github.com/IBM/mcp-context-forge/pull/3700), [#3699](https://github.com/IBM/mcp-context-forge/issues/3699))

#### **📊 Observability & Metrics**
* Top-performers data loss, dead guards, display bugs, response-time unit conversion ([#3794](https://github.com/IBM/mcp-context-forge/pull/3794))
* Duplicate DB session in observability middleware ([#3600](https://github.com/IBM/mcp-context-forge/pull/3600))
* Metrics returning 0 after cleanup; extend `include_metrics` support ([#3649](https://github.com/IBM/mcp-context-forge/pull/3649))
* Resolve Alpine.js `MutationObserver` race condition in observability sub-views ([#3967](https://github.com/IBM/mcp-context-forge/pull/3967))

#### **🖥️ Admin UI**
* Hide deactivated entities in admin UI catalog and API ([#3462](https://github.com/IBM/mcp-context-forge/pull/3462))
* Remove duplicate on-click causing double-click on CA cert upload ([#4090](https://github.com/IBM/mcp-context-forge/pull/4090))
* Fix MCP Tool Refresh button ([#4083](https://github.com/IBM/mcp-context-forge/pull/4083))
* Token revoke button sends DELETE with empty token ID ([#4047](https://github.com/IBM/mcp-context-forge/pull/4047), [#4046](https://github.com/IBM/mcp-context-forge/issues/4046))
* "Select All" respects search filters for tools/resources/prompts ([#3968](https://github.com/IBM/mcp-context-forge/pull/3968))
* Preserve tag filters across page navigation on Virtual Servers ([#3717](https://github.com/IBM/mcp-context-forge/pull/3717))
* Preserve search filters across pagination ([#3492](https://github.com/IBM/mcp-context-forge/pull/3492))
* Preserve pagination page after edit modal save ([#3389](https://github.com/IBM/mcp-context-forge/pull/3389))
* Reset scroll position on tab navigation ([#3921](https://github.com/IBM/mcp-context-forge/pull/3921))
* Permission-based menu hiding ([#3566](https://github.com/IBM/mcp-context-forge/pull/3566))
* Clean z-index structure ([#3698](https://github.com/IBM/mcp-context-forge/pull/3698))
* Show toast notification when user deletion returns an error ([#3205](https://github.com/IBM/mcp-context-forge/pull/3205))
* Reinit Alpine.js on OOB-swapped pagination controls ([#3206](https://github.com/IBM/mcp-context-forge/pull/3206))
* Model selection dropdown appearance and interaction ([#3806](https://github.com/IBM/mcp-context-forge/pull/3806))
* LLM Chat message animation ([#3656](https://github.com/IBM/mcp-context-forge/pull/3656))
* Redirect authenticated users from login page to dashboard ([#3461](https://github.com/IBM/mcp-context-forge/pull/3461))
* Redirect to login page on manual `/admin/logout` ([#3564](https://github.com/IBM/mcp-context-forge/pull/3564))
* Resolve JS syntax error in pagination and login redirect loop ([#3645](https://github.com/IBM/mcp-context-forge/pull/3645))
* Populate issuer field when editing OAuth gateway ([#3756](https://github.com/IBM/mcp-context-forge/pull/3756))
* Display OAuth 2.0 support and configuration in Server Administration UI ([#3573](https://github.com/IBM/mcp-context-forge/pull/3573))
* Show federated prompt arguments in Admin UI ([#3602](https://github.com/IBM/mcp-context-forge/pull/3602))
* Clear stale test results when reopening tool/prompt/gateway test modals ([#3633](https://github.com/IBM/mcp-context-forge/pull/3633))
* JSON validation with 422 error for tool form fields ([#3477](https://github.com/IBM/mcp-context-forge/pull/3477))
* Exclude display name from required-field validation in tool form ([#3464](https://github.com/IBM/mcp-context-forge/pull/3464))
* Virtual servers select-all count ([#3849](https://github.com/IBM/mcp-context-forge/pull/3849))
* Padding for input/select/textarea consistency ([#3697](https://github.com/IBM/mcp-context-forge/pull/3697))
* Admin-token visibility filter ([#3693](https://github.com/IBM/mcp-context-forge/pull/3693))
* "+N more" badges clickable in server details modal ([#3511](https://github.com/IBM/mcp-context-forge/pull/3511))
* Remove non-functional Show/Hide toggles ([#3508](https://github.com/IBM/mcp-context-forge/pull/3508))
* Team-members modal shows only non-members ([#3610](https://github.com/IBM/mcp-context-forge/pull/3610))
* Resource test modal buttons no longer refresh page ([#3614](https://github.com/IBM/mcp-context-forge/pull/3614))
* Infinite `/partial` request loop on search input ([#3863](https://github.com/IBM/mcp-context-forge/pull/3863))
* Default `include_inactive` to true for servers and gateways ([#3404](https://github.com/IBM/mcp-context-forge/pull/3404))
* Include public MCP objects in team-scoped server associations ([#3514](https://github.com/IBM/mcp-context-forge/pull/3514))

#### **🗄️ Teams / Bootstrap**
* `MAX_MEMBERS_PER_TEAM` set in team forms ([#3650](https://github.com/IBM/mcp-context-forge/pull/3650))
* Pass `max_members` from admin UI team create/edit forms ([#3487](https://github.com/IBM/mcp-context-forge/pull/3487))
* Fix team-join RBAC permissions ([#3981](https://github.com/IBM/mcp-context-forge/pull/3981))
* Team-join validation and error handling ([#3623](https://github.com/IBM/mcp-context-forge/pull/3623))
* Fix `MultipleResultsFound` in `get_user_role_assignment` ([#3661](https://github.com/IBM/mcp-context-forge/pull/3661), [#3505](https://github.com/IBM/mcp-context-forge/issues/3505))
* Synchronize `is_admin` flag when `platform_admin` role is assigned during bootstrap ([#3608](https://github.com/IBM/mcp-context-forge/pull/3608))
* Backfill `admin.overview` and `servers.use` permissions to viewer roles ([#3390](https://github.com/IBM/mcp-context-forge/pull/3390))
* Rename orphaned resources to resolve team/name assignment conflict during bootstrap ([#3987](https://github.com/IBM/mcp-context-forge/pull/3987))

#### **🧰 Misc**
* Preserve per-resource visibility on gateway refresh ([#3678](https://github.com/IBM/mcp-context-forge/pull/3678))
* Preserve server `team_id` during admin UI edits ([#3780](https://github.com/IBM/mcp-context-forge/pull/3780))
* `_prepare_gateway_for_read` no longer mutates ORM object ([#3570](https://github.com/IBM/mcp-context-forge/pull/3570))
* Naive vs aware datetime comparison crashes on SQLite ([#3562](https://github.com/IBM/mcp-context-forge/pull/3562))
* Restore transaction control to `get_db()` for middleware sessions ([#3813](https://github.com/IBM/mcp-context-forge/pull/3813), [#3731](https://github.com/IBM/mcp-context-forge/pull/3731))
* Align Bedrock `GatewayProvider` config keys with DB schema ([#3732](https://github.com/IBM/mcp-context-forge/pull/3732))
* LLM chat: mark tool/parsing errors as recoverable in streaming ([#3733](https://github.com/IBM/mcp-context-forge/pull/3733))
* Cascade A2A agent state changes to associated MCP tools ([#3173](https://github.com/IBM/mcp-context-forge/pull/3173))
* A2A test endpoint 500 for admin users ([#3725](https://github.com/IBM/mcp-context-forge/pull/3725))
* Preserve OAuth auth-code guard on `set_gateway_state` stale cleanup ([#3792](https://github.com/IBM/mcp-context-forge/pull/3792))
* Helm chart: ingress template YAML rendering and disable TLS for minikube ([#3556](https://github.com/IBM/mcp-context-forge/pull/3556))
* Helm chart: `TRANSPORT_TYPE` validation and enable testing in minikube overlay ([#3552](https://github.com/IBM/mcp-context-forge/pull/3552))
* Tool-description forbidden-pattern check added to `ToolUpdate.validate_description` ([#3785](https://github.com/IBM/mcp-context-forge/pull/3785))
* Remove semicolon from tool-description forbidden patterns ([#3916](https://github.com/IBM/mcp-context-forge/pull/3916))
* MCP tool validation fix ([#3749](https://github.com/IBM/mcp-context-forge/pull/3749))
* Handle `ResourceNotFoundError` when resource is not found ([#3628](https://github.com/IBM/mcp-context-forge/pull/3628))
* Fix `orjson.JSONDecodeError` in prompt editing endpoints with proper validation ([#3582](https://github.com/IBM/mcp-context-forge/pull/3582))

### Security

See the **Fixed → Security & Auth** subsection above for enumerated security fixes. Highlights:

* Layer 2 RBAC now enforces session-token team narrowing ([#3919](https://github.com/IBM/mcp-context-forge/pull/3919), [#3932](https://github.com/IBM/mcp-context-forge/pull/3932))
* Server ID validation in Streamable HTTP ([#3892](https://github.com/IBM/mcp-context-forge/pull/3892))
* SSE / message / `/mcp/{server_id}` auth hardening ([#3796](https://github.com/IBM/mcp-context-forge/pull/3796), [#3812](https://github.com/IBM/mcp-context-forge/pull/3812))
* OAuth claim validation before MCP forwarding; legacy state handling hardened ([#3941](https://github.com/IBM/mcp-context-forge/pull/3941), [#3228](https://github.com/IBM/mcp-context-forge/pull/3228))
* PII filter hardened (Python + Rust) ([#3803](https://github.com/IBM/mcp-context-forge/pull/3803), [#3840](https://github.com/IBM/mcp-context-forge/pull/3840))
* Logging sanitization ([#3604](https://github.com/IBM/mcp-context-forge/pull/3604))
* Cryptography package and transitive pins updated ([#4102](https://github.com/IBM/mcp-context-forge/pull/4102))

## [1.0.0-RC2] - 2026-03-09 - Hardening, Admin UI Polish, Plugin Framework & Quality

### Overview

Release Candidate 2 focuses on **security hardening**, **Admin UI polish**, **plugin framework decoupling**, and **quality improvements** with **148 issues resolved** across the board:

- **🔐 Hardening** - SSRF strict defaults, OIDC id_token verification, OAuth secret at-rest protection, WebSocket/reverse-proxy gating, token scoping default-deny, session ownership enforcement, resource visibility scoping, 40+ security controls tightened
- **🖥️ Admin UI** - 30+ fixes for virtual server editing, team selectors, pagination, search/filter, iframe/proxy support, plugin management, and OAuth forms
- **🔌 API & Auth** - Token lifecycle fixes, team-scoped permission enforcement, CSRF multi-pod support, metrics consistency, gateway visibility propagation
- **🧩 Plugins** - Plugin framework decoupled from core, Cedar RBAC plugin, IP-based rate limiting
- **🧪 Testing** - Comprehensive Playwright automation, MCP protocol e2e via mcp-cli, 100% Locust API coverage, 12 manual test plans completed
- **🚀 Features** - RBAC role management API, ALLOW_PUBLIC_VISIBILITY flag, unified search/filter, mTLS support, multiarch builds, EntraID group limits

> **Highlights**: SSRF protection now defaults to strict mode (block localhost, private networks, fail-closed DNS). WebSocket relay and reverse-proxy transports are disabled by default behind opt-in feature flags. OIDC SSO flows verify `id_token` signatures cryptographically. The Admin UI received extensive polish for virtual server workflows, team scoping, and embedded/iframe deployments. The plugin framework is now fully decoupled from gateway internals.

### ⚠️ Breaking Changes

#### **🛡️ SSRF Protection Defaults Inverted to Strict** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), S-01)

**Action Required**: Three SSRF defaults have changed from permissive to strict.

| Setting | Old Default | New Default |
|---------|------------|------------|
| `SSRF_ALLOW_LOCALHOST` | `true` | **`false`** |
| `SSRF_ALLOW_PRIVATE_NETWORKS` | `true` | **`false`** |
| `SSRF_DNS_FAIL_CLOSED` | `false` | **`true`** |

* Localhost/loopback addresses (127.0.0.0/8, ::1) are now **blocked by default**
* RFC 1918 private IPs (10.x, 172.16.x, 192.168.x) are now **blocked by default**
* Unresolvable hostnames are now **rejected by default** (fail-closed)
* New setting `SSRF_ALLOWED_NETWORKS` provides explicit CIDR allowlist for private destinations without globally relaxing `SSRF_ALLOW_PRIVATE_NETWORKS`

> **Migration**: Deployments that register gateways or tools pointing to internal services must update configuration:
>
> * **Explicit allowlist (recommended)**: Set `SSRF_ALLOWED_NETWORKS=["10.20.0.0/16","192.168.50.0/24"]` to allow specific internal ranges
> * **Restore previous behavior**: Set `SSRF_ALLOW_LOCALHOST=true`, `SSRF_ALLOW_PRIVATE_NETWORKS=true`, `SSRF_DNS_FAIL_CLOSED=false`
>
> The `.env.example` and `docker-compose.yml` files include local-friendly overrides for development environments.

#### **🔌 WebSocket Relay & Reverse Proxy Disabled by Default** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), EXTRA-01)

**Action Required**: Two transport endpoints are now gated behind opt-in feature flags.

| Setting | Default | Endpoint |
|---------|---------|----------|
| `MCPGATEWAY_WS_RELAY_ENABLED` | `false` | `/ws` WebSocket JSON-RPC relay |
| `MCPGATEWAY_REVERSE_PROXY_ENABLED` | `false` | `/reverse-proxy/*` endpoints |

* Clients connecting to `/ws` receive close code `1008` ("WebSocket relay is disabled") when the flag is off
* The reverse-proxy router is not included in the application when the flag is off

> **Migration**: If your deployment uses the `/ws` WebSocket relay or `/reverse-proxy/*` endpoints, set the corresponding feature flag to `true` in your environment. These endpoints now also require proper RBAC permissions (see below).

#### **🔐 WebSocket & Reverse Proxy Authentication Hardened** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), EXTRA-01)

* `/ws` WebSocket relay now requires authentication and at least one MCP interaction permission (`tools.read`, `tools.execute`, `resources.read`, `prompts.read`, `servers.use`, or `a2a.read`)
* `/reverse-proxy/ws` now requires server management permissions (`servers.create`, `servers.update`, or `servers.manage`)
* Bearer token in query parameters is no longer accepted on WebSocket auth paths; use the `Authorization` header
* Unauthenticated or unauthorized connections are closed with code `1008`

> **Migration**: Ensure WebSocket clients send a valid bearer token via the `Authorization` header and that the associated user has appropriate RBAC permissions.

#### **🔑 OIDC ID Token Verification Enforced** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), O-01)

* SSO callback now cryptographically verifies `id_token` signatures using the provider's JWKS endpoint
* Validates expiration, audience, issuer, and nonce claims
* Supports RS256, ES256, EdDSA, and other standard algorithms
* Provider JWKS metadata is discovered automatically from `.well-known/openid-configuration` and cached for 5 minutes
* New optional setting `SSO_GENERIC_JWKS_URI` allows explicit JWKS endpoint configuration

> **Migration**: Ensure your OIDC provider issues valid `id_token` values with correct audience and issuer claims. Providers that do not return an `id_token` in the token response will cause SSO login to fail. Set `SSO_GENERIC_JWKS_URI` if automatic discovery does not work for your provider.

#### **🔒 OAuth DCR Endpoints Require Admin** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), O-05)

* `GET /oauth/registered-clients`, `GET /oauth/registered-clients/{gateway_id}`, and `DELETE /oauth/registered-clients/{client_id}` now require admin permissions
* Non-admin users receive HTTP 403

> **Migration**: Ensure only admin users manage OAuth Dynamic Client Registration clients.

#### **🛑 Token Scoping Default Deny** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), C-15)

* API paths not explicitly mapped in the token scoping permission matrix now **default to deny** (previously allowed)
* New permission patterns added for `/tokens` CRUD endpoints (`TOKENS_READ`, `TOKENS_CREATE`, `TOKENS_UPDATE`, `TOKENS_REVOKE`)
* Bearer scheme parsing is now case-insensitive (`bearer` and `Bearer` both accepted)

> **Migration**: If you have custom API extensions or routes, add corresponding permission patterns to the token scoping middleware. Standard ContextForge endpoints are already mapped.

#### **🚫 Cancellation Authorization Required** ([#3101](https://github.com/IBM/mcp-context-forge/pull/3101), C-10)

* `notifications/cancelled` and JSON-RPC `notifications/cancelled` now check that the requester is the run owner, a team member of the owner, or an admin
* Non-admin users cannot cancel runs that were not found on the current worker (session-affinity protection)
* The cancellation service now tracks `owner_email` and `owner_team_ids` for authorization

> **Migration**: Cancellation requests from users who are not the run owner, a shared-team member, or an admin will receive HTTP 403. No configuration change needed; authorization is automatic based on the requesting user's token.

#### **🔒 Session, Resource, and Roots Authorization Tightened** (C-04, C-07, C-11, C-28, C-29)

* `POST /message` and `POST /servers/{server_id}/message` now require session owner or admin authorization
* JSON-RPC `initialize` now rejects capability writes to existing sessions owned by a different user
* `POST /resources/subscribe` SSE delivery is now filtered to events visible within caller scope
* JSON-RPC `resources/subscribe` now enforces resource visibility before creating subscriptions
* `GET /roots`, JSON-RPC `list_roots`, and JSON-RPC `roots/list` now require `admin.system_config`

> **Migration**: Clients must use caller-owned sessions, and automation relying on global roots/resource visibility must run under identities with the required scope and permissions.

#### **🔐 RBAC and Ownership Hardening for RPC, Roots, Gateway Sync, Server Usage, and Import** (C-05, C-18, C-19, C-20, C-35, C-39)

* JSON-RPC tool execution now requires `tools.execute` permission for both `tools/call` and backward-compatible `method=<tool_name>` requests
* All `/roots*` management endpoints now require `admin.system_config`
* `POST /oauth/fetch-tools/{gateway_id}` now requires `gateways.update` and enforces scoped gateway ownership checks with normalized token-team semantics (including empty-team admin guard)
* `POST /gateways/{gateway_id}/tools/refresh` now validates gateway existence and scoped access before refresh
* `GET /servers/{server_id}/sse` now validates server existence before stream setup and returns `404` when the server is missing
* Scoped ownership checks now fail closed for missing IDs (`server`, `tool`, `resource`, `prompt`, `gateway`)
* Import processing now strips untrusted `team_id`, `owner_email`, `visibility`, and `team` payload fields for scoped entities before persistence

> **Migration**: Automation that relied on permissive behavior for RPC tool execution, root endpoints, OAuth fetch-tools, invalid server SSE IDs, or import ownership override fields must be updated to satisfy the new RBAC/scope requirements.

#### **📦 Helm Chart: MinIO Default Disabled + Legacy BETA-2 Upgrade Workaround**

* `charts/mcp-stack` now defaults `minio.enabled=false`
* MinIO in this chart is used for PostgreSQL major-upgrade backup/restore flow and is not on the regular gateway request path
* For PostgreSQL major upgrade workflow, enable both `minio.enabled=true` and `postgres.upgrade.enabled=true`
* Chart template rendering now fails fast if PostgreSQL upgrade mode is enabled while MinIO is disabled
* Releases originally installed from chart/app `1.0.0-BETA-2` may fail direct upgrade on MinIO Deployment immutable selector (`spec.selector ... field is immutable`)

> **Migration**:
> 1. If you need to keep MinIO on an existing release, pin `minio.enabled=true` in your values before upgrade (otherwise MinIO resources can be pruned)
> 2. For PostgreSQL major upgrade workflow, explicitly enable MinIO in your values
> 3. For normal deployments not using that workflow, leave MinIO disabled
> 4. For legacy BETA-2 upgrades, perform one-time MinIO Deployment recreation and retry:
>    `kubectl delete deployment -n <namespace> <release>-minio`
>    `helm upgrade <release> charts/mcp-stack -n <namespace> --wait --timeout 15m`

#### **🗄️ Helm Chart: PostgreSQL Single-Writer Upgrade Safety Defaults**

* Internal PostgreSQL Deployment now always uses `strategy.type=Recreate` to avoid overlapping old/new DB pods mounting the same PVC during upgrades
* Internal PostgreSQL now defaults `terminationGracePeriodSeconds=120` and enables a `preStop` clean shutdown hook (`pg_ctl ... stop`)
* Internal PostgreSQL persistence now defaults `postgres.persistence.useReadWriteOncePod=true` (strict single-pod mount semantics where supported)

> **Migration**:
> 1. Before Postgres image/tag upgrades, take a restorable backup (snapshot or `pg_dump`)
> 2. If your storage class does not support `ReadWriteOncePod`, set:
>    `postgres.persistence.useReadWriteOncePod=false`
>    `postgres.persistence.accessModes=[ReadWriteOnce]`
> 3. Long-term roadmap remains StatefulSet for PostgreSQL; current immediate hardening keeps Deployment with enforced `Recreate`

### Added

#### **🛡️ SSRF CIDR Allowlist** (S-01)
* New `SSRF_ALLOWED_NETWORKS` setting accepts a JSON array of CIDR ranges (e.g., `["10.20.0.0/16"]`) to explicitly allow specific private network destinations when `SSRF_ALLOW_PRIVATE_NETWORKS=false`

#### **🔐 OIDC Metadata Discovery & JWKS Caching** (O-01)
* Automatic OIDC provider metadata discovery from `.well-known/openid-configuration`
* JWKS client caching with 5-minute TTL for provider public keys
* New optional `SSO_GENERIC_JWKS_URI` setting for explicit JWKS endpoint configuration

#### **🔌 Transport Feature Flags**
* `MCPGATEWAY_WS_RELAY_ENABLED` controls `/ws` WebSocket JSON-RPC relay endpoint
* `MCPGATEWAY_REVERSE_PROXY_ENABLED` controls `/reverse-proxy/*` transport endpoints

#### **🔑 MCP Transport Token Revocation** (U-05)
* Streamable HTTP transport now checks JTI-based token revocation and user active status
* Fail-open behavior when revocation/user store is unavailable to preserve availability
* Disabled users are rejected; unknown users rejected when `REQUIRE_USER_IN_DB=true`

#### **👤 User Deletion Referential Integrity**
* User deletion now reassigns audit trail FK references (invitations, roles, revocations) to a replacement admin before deleting the user record
* Nullable references (team memberships, join requests) are nullified instead of cascading

#### **🏛️ Team Governance Feature Flags** ([#3483](https://github.com/IBM/mcp-context-forge/pull/3483), [#3473](https://github.com/IBM/mcp-context-forge/issues/3473))
* Three new feature flags to control self-service team operations (all default `true` for backward compatibility):
  * `ALLOW_TEAM_CREATION` — disable non-admin team creation (admins always bypass)
  * `ALLOW_TEAM_JOIN_REQUESTS` — disable join requests on public teams
  * `ALLOW_TEAM_INVITATIONS` — disable team invitations
* `MAX_TEAMS_PER_USER` now enforced across all membership paths: team creation, member addition, invitation acceptance, and join-request approval (admins bypass in team creation)
* `REQUIRE_EMAIL_VERIFICATION_FOR_INVITES` now enforced at both invitation creation and acceptance time (previously defined but never checked)
* `PERSONAL_TEAM_PREFIX` now used when generating personal team slugs (previously hardcoded to `personal`)
* `ensure_personal_team()` now respects `AUTO_CREATE_PERSONAL_TEAMS` flag (previously unconditionally created)
* Admin-created users automatically get `email_verified_at` set (admin vouches for them)
* Admins can now set email verification status on users via API (`PUT /auth/email/admin/users/{email}`) and Admin UI checkbox
* `@require_permission("teams.join")` added to `accept_team_invitation`, `request_to_join_team`, and `leave_team` endpoints

#### **🏷️ Role Assignment Provenance Tracking** ([#3484](https://github.com/IBM/mcp-context-forge/issues/3484), [#3502](https://github.com/IBM/mcp-context-forge/pull/3502))
* New `grant_source` column on `user_roles` table tracks the origin of role assignments (`'sso'`, `'manual'`, `'bootstrap'`, `'auto'`)
* SSO role sync uses `grant_source='sso'` to distinguish SSO-granted roles from manually or auto-assigned roles, enabling correct revocation without affecting non-SSO roles
* Alembic migration `e1f2a3b4c5d6` adds the column (nullable, backward-compatible with existing rows)

#### **RBAC Role Management API** ([#3071](https://github.com/IBM/mcp-context-forge/issues/3071))
* Full RBAC role management API — create, list, read, update, delete roles; assign/revoke roles per user; check permissions via `/rbac/*` endpoints

#### **ALLOW_PUBLIC_VISIBILITY Flag** ([#3286](https://github.com/IBM/mcp-context-forge/issues/3286))
* New `ALLOW_PUBLIC_VISIBILITY` feature flag prevents non-admin team users from setting entity visibility to `public`
* Admin UI edit forms respect the flag by disabling the public radio option when `ALLOW_PUBLIC_VISIBILITY=false` ([#3318](https://github.com/IBM/mcp-context-forge/issues/3318))

#### **View Public Checkbox for Virtual Servers** ([#3274](https://github.com/IBM/mcp-context-forge/issues/3274))
* Virtual Servers listing now includes a "View Public" checkbox to toggle visibility of public resources alongside team-scoped ones

#### **Display MCP Gateway ID in Admin UI** ([#3282](https://github.com/IBM/mcp-context-forge/issues/3282))
* MCP Gateway ID is now visible in the admin interface for easier debugging and reference

#### **Unsaved Changes Warning** ([#3357](https://github.com/IBM/mcp-context-forge/issues/3357))
* Admin UI forms now warn users about unsaved changes when navigating away

#### **Virtual Server Description Truncation** ([#3362](https://github.com/IBM/mcp-context-forge/issues/3362))
* Virtual Servers listing screen now truncates long descriptions for better readability

#### **Standardized RBAC/Permission Error Responses** ([#3485](https://github.com/IBM/mcp-context-forge/issues/3485))
* Permission and RBAC error responses are now standardized across all API endpoints for consistent client handling

#### **Server-Scoped Token Enforcement for /rpc** ([#2743](https://github.com/IBM/mcp-context-forge/issues/2743))
* `/rpc` endpoint now enforces `server_id` scoping when using server-scoped tokens, preventing cross-server tool execution

#### **RPC Token Scope Enforcement** ([#3422](https://github.com/IBM/mcp-context-forge/issues/3422))
* Token scopes and permissions are now enforced per RPC/MCP method in `handle_rpc` and Streamable HTTP transports

#### **IP-Based Rate Limiting Plugin** ([#3349](https://github.com/IBM/mcp-context-forge/issues/3349))
* New IP-based rate limiting capability for anonymous/unauthenticated requests in the rate limiter plugin

#### **EntraID Group Fetch Limit** ([#2201](https://github.com/IBM/mcp-context-forge/issues/2201))
* Configurable limit for number of groups fetched from Microsoft Entra ID during SSO, preventing timeouts for users with many group memberships

#### **Curated MCP Server Catalog** ([#2221](https://github.com/IBM/mcp-context-forge/issues/2221))
* Curated secure MCP server catalog with trust tiers for pre-registered server discovery

#### **Unified Search and Filter** ([#1365](https://github.com/IBM/mcp-context-forge/issues/1365))
* Consistent cross-tab search and filter discovery experience across all admin UI tables

#### **Server Creation UI Enhancements** ([#743](https://github.com/IBM/mcp-context-forge/issues/743))
* Enhanced server creation/editing UI with prompt and resource association support

#### **mTLS Support** ([#568](https://github.com/IBM/mcp-context-forge/issues/568))
* Mutual TLS (mTLS) support for gateway-to-backend connections

#### **MCP Server Registration Validation** ([#654](https://github.com/IBM/mcp-context-forge/issues/654))
* Tool schema validation and capability discovery during gateway registration, rejecting invalid configurations before tools are exposed

#### **Cedar RBAC Plugin** ([#1429](https://github.com/IBM/mcp-context-forge/issues/1429))
* RBAC plugin using AWS Cedar policy engine for fine-grained authorization decisions

#### **Multiarch Build Platforms Configuration** ([#3506](https://github.com/IBM/mcp-context-forge/issues/3506), [#2049](https://github.com/IBM/mcp-context-forge/issues/2049))
* Multiarch container build platforms are now configurable via a `PLATFORMS` variable

### Fixed

#### **🔐 Security** (S-01, S-02, S-03, A-02, A-05, A-06, O-01, O-05, O-10, O-17, U-05, C-03, C-04, C-07, C-09, C-10, C-11, C-14, C-15, C-28, C-29, EXTRA-01)
* **SSRF defaults inverted to strict** - localhost, private networks blocked; DNS fail-closed by default (S-01)
* **OIDC id_token now verified** - cryptographic signature validation in SSO callback (O-01)
* **OAuth DCR admin gate** - non-admin users denied access to client management endpoints (O-05)
* **MCP transport revocation checks** - JTI revocation and user status validated in streamable HTTP auth (U-05)
* **Bearer scheme case-insensitive** - `bearer` and `Bearer` both accepted in token scoping (C-03)
* **Token scoping default deny** - unmapped paths now denied instead of allowed (C-15)
* **WebSocket relay authentication** - `/ws` requires auth and MCP interaction permissions (EXTRA-01)
* **Reverse proxy WebSocket auth** - `/reverse-proxy/ws` requires server management permissions (EXTRA-01)
* **WebSocket query-token auth removed** - WebSocket auth now accepts bearer tokens only from `Authorization` headers (C-14)
* **Cancellation authorization** - only run owner, shared-team members, or admins can cancel (C-10)
* **Session ingress ownership enforcement** - message endpoints now require session owner or admin authorization (C-04)
* **Initialize ownership enforcement** - JSON-RPC `initialize` rejects cross-user session capability updates (C-11)
* **Roots admin authorization parity** - `/roots`, `list_roots`, and `roots/list` all enforce `admin.system_config` (C-07)
* **Resource SSE scope enforcement** - resource event streams are filtered by visibility/team/owner context (C-28)
* **Resource subscribe visibility enforcement** - JSON-RPC `resources/subscribe` checks visibility before persistence (C-29)
* **Resource subscriber ID compatibility** - safe email-style subscriber IDs are now accepted (C-29)
* **RPC tool execute authorization** - JSON-RPC `tools/call` and backward-compatible direct tool method invocation now enforce `tools.execute` before invocation (C-05)
* **Get-by-ID defense in depth** - server/tool/gateway/resource handlers plus `GET /resources/{resource_id}/info` now apply explicit scoped ownership checks (C-18)
* **Root endpoint RBAC parity** - all `/roots*` management routes now enforce `admin.system_config` (C-19)
* **Gateway sync authorization parity** - OAuth fetch-tools and manual refresh now enforce RBAC plus scoped ownership checks with normalized token-team fallback behavior (C-20)
* **Server SSE existence/scope hardening** - `/servers/{id}/sse` now validates server existence and scope before stream setup (C-35)
* **Import ownership sanitization** - untrusted `team_id`/`owner_email`/`visibility`/`team` are stripped from scoped import entities (C-39)
* **OAuth auth-code identity binding** - resource invocation now uses caller identity for auth-code token lookup; service-account token fallback removed (O-02)
* **SSO account-linking hardening** - existing users are no longer auto-linked across providers; provider mismatch is denied without explicit linking flow (O-03)
* **GitHub SSO email-claim compatibility** - GitHub logins no longer fail when `/user` omits `email_verified`; explicit false verification claims are still denied (O-03 follow-up)
* **SSO approval-state hardening** - expired pending approvals no longer fall through to user creation; approval statuses now fail closed (O-04)
* **SSO scope policy enforcement** - requested scopes are normalized and constrained to provider policy; invalid scopes rejected with HTTP 400 (O-06)
* **SSO role assignment FK constraint violation** - `_sync_user_roles()` used `granted_by='sso_system'` which violated the `user_roles.granted_by` foreign key to `email_users.email` on PostgreSQL; now uses `granted_by=<user_email>` with a new `grant_source` column to track provenance ([#3484](https://github.com/IBM/mcp-context-forge/issues/3484), [#3502](https://github.com/IBM/mcp-context-forge/pull/3502))
* **Keycloak SSO issuer mismatch** - Keycloak OIDC discovery rewrote `authorization_url` to `public_base_url` but not `issuer`; tokens issued via browser flow contain the public-facing issuer, causing `id_token` verification to fail with "Invalid issuer" when `SSO_KEYCLOAK_PUBLIC_BASE_URL` differs from `SSO_KEYCLOAK_BASE_URL` ([#3502](https://github.com/IBM/mcp-context-forge/pull/3502))
* **OAuth grant fallback removal** - `authorization_code` no longer falls back to `client_credentials` in non-interactive token retrieval (O-11)
* **SSO callback session binding** - state is bound to browser session marker and callback requires matching session binding (O-14)
* **OAuth authorize/status ownership checks** - gateway visibility/team/owner checks now enforced consistently on authorize/status endpoints (O-16)
* **OAuth fetch-tools access hardening** - `/oauth/fetch-tools/{gateway_id}` now reuses centralized gateway access enforcement and fails closed for non-admin null-scope contexts, with targeted regression coverage (O-15)
* **OAuth config secrets now protected at rest across service CRUD** - sensitive `oauth_config` fields are encrypted on gateway/server/A2A create+update paths, with backward-compatible handling for already-encrypted values (A-02, O-10, O-17)
* **Server OAuth read masking parity** - server read/list schema responses now mask sensitive OAuth keys the same way as gateway/A2A responses (A-05)
* **Failed-login timing hardening** - email auth now applies dummy Argon2 verification on early failures plus a configurable minimum failed-login response floor (A-06)
* **Admin gateway-test SSRF validation** - `/admin/gateways/test` now validates user-supplied target URLs before outbound requests (S-02)
* **LLM chat connect SSRF validation** - `/llmchat/connect` now validates user-supplied MCP server URLs before session setup (S-03)
* **OAuth DCR credential persistence hardening** - DCR-populated gateway credentials are protected before persisting to `oauth_config` (A-02, O-17)
* **JWT rich-token teams semantics** - `_create_jwt_token` now preserves explicit `teams=None` as JSON `null` while still allowing omitted teams claims, restoring deterministic admin-token scope behavior for fail-closed ownership checks
* **Token revocation fail-open documented** - security-features and securing docs updated to reflect availability trade-off (U-05)
* **Health diagnostics auth consistency** - `/health/security` now uses standard bearer JWT validation flow.
* **RPC/REST permission parity for logging controls** - `logging/setLevel` over `/rpc` now enforces `admin.system_config`, aligned with `POST /logging/setLevel`.
* **Utility transport permission consistency** - `/sse` and `/message` now enforce canonical `tools.execute`.
* **Shared auth dependency consistency** - `require_auth` now applies the same token/account validity checks used across authenticated flows.
* **Shared admin auth dependency consistency** - `require_admin_auth` now applies the same token/account validity checks before admin authorization.

#### **👥 RBAC / Teams**
* **`PERSONAL_TEAM_PREFIX` now respected** — the `before_insert` listener on `EmailTeam` unconditionally overwrote the slug with `slugify(name)`, discarding the prefix-based slug set by `create_personal_team()`. The listener now guards with `if not target.slug` so explicitly-set slugs survive insertion. Default prefix changed from `"personal"` to `""` (empty) for zero behavior change on existing deployments; setting `PERSONAL_TEAM_PREFIX=personal` (or any value) now produces email-derived slugs (e.g. `personal-alice-example-com`) as originally intended ([#3494](https://github.com/IBM/mcp-context-forge/issues/3494))

#### **🖥️ Admin UI**
* **Tools search filters entire dataset** — search on the tools tab now queries the server instead of filtering only the current page ([#2159](https://github.com/IBM/mcp-context-forge/issues/2159))
* **Custom headers populated in edit forms** — edit Tools and edit MCP Servers forms now correctly display existing custom headers ([#3439](https://github.com/IBM/mcp-context-forge/issues/3439), [#3241](https://github.com/IBM/mcp-context-forge/issues/3241))
* **Team selector dropdown loads and is clickable** — fixed innerHTML sanitizer stripping onclick handlers from dropdown items ([#3426](https://github.com/IBM/mcp-context-forge/issues/3426), [#3372](https://github.com/IBM/mcp-context-forge/issues/3372))
* **Pagination controls visible with UI hide sections** — pagination no longer hidden when header/section hiding is enabled ([#3244](https://github.com/IBM/mcp-context-forge/issues/3244))
* **Pagination survives search** — table pagination no longer breaks after performing a search ([#3394](https://github.com/IBM/mcp-context-forge/issues/3394))
* **Alpine.js pagination double-quote fix** — pagination no longer breaks when query params contain double quotes ([#3261](https://github.com/IBM/mcp-context-forge/issues/3261))
* **Virtual Server edit modal fixes** — selected tools now shown/checked during edit, cancel button works, search preserves selections, select-all respects off-screen items ([#3358](https://github.com/IBM/mcp-context-forge/issues/3358), [#3259](https://github.com/IBM/mcp-context-forge/issues/3259), [#3260](https://github.com/IBM/mcp-context-forge/issues/3260), [#3257](https://github.com/IBM/mcp-context-forge/issues/3257), [#3042](https://github.com/IBM/mcp-context-forge/issues/3042))
* **Virtual Server edit state accuracy** — edit mode now shows correct enabled/disabled state and retains visibility selection ([#3359](https://github.com/IBM/mcp-context-forge/issues/3359), [#3391](https://github.com/IBM/mcp-context-forge/issues/3391))
* **Virtual Server tool leakage** — adding a new server no longer shows tools from a previously edited server ([#3361](https://github.com/IBM/mcp-context-forge/issues/3361))
* **Virtual Server deactivate endpoint** — deactivate action now calls the correct API endpoint ([#3360](https://github.com/IBM/mcp-context-forge/issues/3360))
* **MCP Server enabled state on creation** — disabling "Enable gateway immediately" now correctly creates the server as disabled ([#3363](https://github.com/IBM/mcp-context-forge/issues/3363))
* **Connection string copy** — Virtual Server preview copy button now works ([#3356](https://github.com/IBM/mcp-context-forge/issues/3356))
* **Failed metrics in red** — tool execution metrics now display failed data in red ([#3355](https://github.com/IBM/mcp-context-forge/issues/3355))
* **readOnlyHint annotation displayed** — tools table now correctly shows the readOnlyHint annotation ([#2986](https://github.com/IBM/mcp-context-forge/issues/2986))
* **FOUC eliminated** — tab panels no longer flash on page load; `.hidden` CSS rule restored ([#2933](https://github.com/IBM/mcp-context-forge/issues/2933))
* **Iframe/proxy navigation fixes** — add/edit/delete actions now refresh correctly and preserve team scope when admin UI is embedded in an iframe ([#3324](https://github.com/IBM/mcp-context-forge/issues/3324), [#3321](https://github.com/IBM/mcp-context-forge/issues/3321), [#3351](https://github.com/IBM/mcp-context-forge/issues/3351))
* **Delete/toggle team scope preservation** — delete and toggle operations no longer lose team scope or redirect to unscoped page ([#3267](https://github.com/IBM/mcp-context-forge/issues/3267), [#3275](https://github.com/IBM/mcp-context-forge/issues/3275))
* **Teams page scoping** — admin teams page now scopes to user membership instead of showing all teams ([#3376](https://github.com/IBM/mcp-context-forge/issues/3376))
* **Edit Server tools selector team filter** — edit server modal now passes team_id to the tools API ([#3276](https://github.com/IBM/mcp-context-forge/issues/3276))
* **Plugins page filters** — plugins page search and filters now work correctly ([#3271](https://github.com/IBM/mcp-context-forge/issues/3271))
* **Empty search results** — virtual server selectors no longer show an empty styled box when search returns zero results ([#3314](https://github.com/IBM/mcp-context-forge/issues/3314))
* **LLM Chat server selection** — innerHTML sanitizer no longer strips onclick handlers in LLM Chat ([#3303](https://github.com/IBM/mcp-context-forge/issues/3303))
* **OAuth callback URL hint** — edit server form now shows the correct dynamic OAuth callback URL instead of hardcoded localhost ([#3285](https://github.com/IBM/mcp-context-forge/issues/3285))
* **Server edit OAuth restoration** — server edit form now restores OAuth settings ([#3405](https://github.com/IBM/mcp-context-forge/issues/3405))
* **User list lockout resilience** — user list no longer fails to load when another user is locked out ([#3401](https://github.com/IBM/mcp-context-forge/issues/3401))
* **Virtual gateway team assignment** — fixed virtual gateways being created without a team ([#3224](https://github.com/IBM/mcp-context-forge/issues/3224))
* **Race condition in team deletion** — `deleteTeamSafe` no longer causes stale team list ([#2864](https://github.com/IBM/mcp-context-forge/issues/2864))
* **Prompts display current values** — prompts now show submitted values instead of current values ([#2727](https://github.com/IBM/mcp-context-forge/issues/2727))
* **Plugin details loading** — opening/enabling plugins in admin panel no longer shows "Not Found" ([#2674](https://github.com/IBM/mcp-context-forge/issues/2674))

#### **🔌 API**
* **admin_test_gateway crash on masked auth_value** — `decode_auth` no longer crashes on already-masked `auth_value` fields ([#3539](https://github.com/IBM/mcp-context-forge/issues/3539))
* **authheaders gateway null auth_value** — `authheaders` type gateways no longer store `auth_value` as JSON null, fixing health check failures and broken auto-refresh ([#3480](https://github.com/IBM/mcp-context-forge/issues/3480))
* **Tool update visibility preservation** — tool update no longer resets visibility to `public` when the field is not provided ([#3468](https://github.com/IBM/mcp-context-forge/issues/3468))
* **CSRF multi-pod fix** — CSRF origin validation no longer blocks server deletion in multi-pod deployments ([#3431](https://github.com/IBM/mcp-context-forge/issues/3431))
* **Roots submission fix** — creating a new root no longer fails with a submission error ([#3428](https://github.com/IBM/mcp-context-forge/issues/3428))
* **Stream consumed error** — `admin_add_server` no longer fails because the request logging middleware consumed the request body ([#3313](https://github.com/IBM/mcp-context-forge/issues/3313))
* **Metrics key consistency** — `/metrics` endpoint now returns consistent snake_case keys ([#3311](https://github.com/IBM/mcp-context-forge/issues/3311))
* **Multiple metrics and logging fixes** — service metrics, resource filtering, duplicate metrics, and LOG_LEVEL issues resolved ([#3237](https://github.com/IBM/mcp-context-forge/issues/3237))
* **Auth type mismatch** — `headers` and `authheaders` auth_type values now align between documentation and acceptance ([#3240](https://github.com/IBM/mcp-context-forge/issues/3240))
* **Admin token creation conflicts** — token creation now has consistent conflict semantics and no longer freezes ([#3229](https://github.com/IBM/mcp-context-forge/issues/3229))
* **Gateway visibility propagation** — gateway visibility updates now propagate to linked tools, prompts, and resources when gateway is unreachable ([#3475](https://github.com/IBM/mcp-context-forge/issues/3475))
* **ServerCapabilities flexibility** — `ServerCapabilities.tools` type relaxed to accept MCP servers with extra capability fields ([#3063](https://github.com/IBM/mcp-context-forge/issues/3063))
* **Prompt original_name constraint** — NOT NULL constraint on `prompts.original_name` during gateway federation resolved ([#3087](https://github.com/IBM/mcp-context-forge/issues/3087))
* **Selective export fix** — selective export no longer fails with `'Server' object has no attribute 'is_active'` ([#2606](https://github.com/IBM/mcp-context-forge/issues/2606))
* **current_user_ctx NoneType fix** — endpoints using `current_user_ctx["db"]` no longer fail with NoneType error ([#2641](https://github.com/IBM/mcp-context-forge/issues/2641))
* **Tools not exposed via API** — tools visible in Admin UI are now correctly exposed via `/tools` API for RPC calls ([#2790](https://github.com/IBM/mcp-context-forge/issues/2790))
* **team_id parameter honored** — `team_id` query parameter is now respected for team-scoped JWT tokens on GET `/gateways`, `/servers`, and `/tools` ([#3002](https://github.com/IBM/mcp-context-forge/issues/3002))
* **Root path fallback** — root path resolution now has a settings fallback outside admin.py ([#3296](https://github.com/IBM/mcp-context-forge/issues/3296))
* **A2A request validation** — MCP Agent no longer rejects valid A2A requests as malformed ([#2672](https://github.com/IBM/mcp-context-forge/issues/2672))
* **Boundary condition handling** — fixed edge cases for empty states, zero timeout, and special characters ([#3028](https://github.com/IBM/mcp-context-forge/issues/3028))

#### **🔑 Auth**
* **Session tokens with team-scoped roles** — session tokens with team-scoped roles are no longer denied `tools.execute` on `/rpc` and `/mcp` transports ([#3515](https://github.com/IBM/mcp-context-forge/issues/3515))
* **Scoped API tokens on /rpc and /mcp** — scoped API tokens with explicit permissions no longer denied on POST `/rpc` and `/mcp` ([#3409](https://github.com/IBM/mcp-context-forge/issues/3409))
* **Public virtual server access** — connecting to a public virtual server via MCP Inspector no longer requires `admin.system_config` ([#3408](https://github.com/IBM/mcp-context-forge/issues/3408))
* **servers.use auto-injection for legacy tokens** — API tokens generated before `servers.use` auto-injection no longer get 403 on `/rpc`, `/mcp`, `/sse` ([#3451](https://github.com/IBM/mcp-context-forge/issues/3451))
* **Team-scoped token servers.use** — team-scoped API tokens from non-admin team owners/members now include `servers.use` permission ([#3415](https://github.com/IBM/mcp-context-forge/issues/3415))
* **AdminAuthMiddleware team-scoped permissions** — middleware now correctly handles team-scoped permissions for team-scoped requests ([#3380](https://github.com/IBM/mcp-context-forge/issues/3380))
* **View Public scope filtering** — "View Public" checkbox no longer shows team-scoped and private MCP servers from other teams ([#3411](https://github.com/IBM/mcp-context-forge/issues/3411))
* **Team-scoped tokens see public servers** — team-scoped tokens can now see public servers in `/servers` list ([#3332](https://github.com/IBM/mcp-context-forge/issues/3332))
* **Cookie auth on OAuth callback** — fetching tools from OAuth MCP servers no longer fails due to cookie auth rejection on callback page ([#3242](https://github.com/IBM/mcp-context-forge/issues/3242))
* **OAuth success page fetch-tools** — RBAC no longer rejects fetch-tools on the OAuth success page as non-browser request ([#3059](https://github.com/IBM/mcp-context-forge/issues/3059), [#3060](https://github.com/IBM/mcp-context-forge/issues/3060))
* **OAuth-enabled server empty tools** — OAuth-enabled virtual servers no longer return empty tools when client omits Bearer token ([#3304](https://github.com/IBM/mcp-context-forge/issues/3304))
* **API token lifecycle fixes** — chaining, inheritance, and usage tracking for API tokens corrected ([#3291](https://github.com/IBM/mcp-context-forge/issues/3291))
* **Log injection prevention** — control characters in unauthenticated query parameters are now rejected to prevent log injection ([#3000](https://github.com/IBM/mcp-context-forge/issues/3000))
* **Fallback auth token precedence** — fallback auth token precedence now matches middleware behavior in stateful sessions ([#3019](https://github.com/IBM/mcp-context-forge/issues/3019))
* **CSRF token rotation on re-login** — CSRF token is now rotated on re-login to prevent session isolation failures ([#3395](https://github.com/IBM/mcp-context-forge/issues/3395))
* **401 after cold restart** — privileged actions no longer return 401 after cold restart despite valid login ([#842](https://github.com/IBM/mcp-context-forge/issues/842))
* **RFC 8414 well-known URL** — well-known URL construction now handles issuers with path components during DCR ([#3088](https://github.com/IBM/mcp-context-forge/issues/3088))

#### **🚀 Transport**
* **SSE resource reads** — `sse_client` 3-value unpack corrected to 2-value, fixing SSE resource reads ([#3378](https://github.com/IBM/mcp-context-forge/issues/3378))
* **SSE loopback for internal RPC** — SSE `generate_response` now uses loopback address for self-referencing RPC calls, fixing failures behind proxy/mesh ([#3049](https://github.com/IBM/mcp-context-forge/issues/3049))
* **Streamable HTTP server_id injection** — `server_id` is now correctly injected for internally-forwarded Streamable HTTP requests ([#3018](https://github.com/IBM/mcp-context-forge/issues/3018))

#### **🗄️ Database**
* **OAuth token column size** — OAuth token storage column enlarged to accommodate real-world token sizes ([#3417](https://github.com/IBM/mcp-context-forge/issues/3417))
* **Alembic migration idempotency (SQLite)** — migration `d9e0f1a2b3c4` no longer fails on retry with `_alembic_tmp_email_api_tokens already exists` ([#3420](https://github.com/IBM/mcp-context-forge/issues/3420))
* **MySQL 8 initial migration** — fixed errors on initial migration for MySQL 8 ([#3366](https://github.com/IBM/mcp-context-forge/issues/3366))
* **bootstrap_resource_assignments UniqueViolation** — resource bootstrap no longer causes migration rollback on duplicate orphaned resources ([#3491](https://github.com/IBM/mcp-context-forge/issues/3491))
* **Migration exception handling** — silent exception handling in migrations improved to avoid masking schema failures ([#2522](https://github.com/IBM/mcp-context-forge/issues/2522))

#### **🔧 Plugins**
* **PLUGIN_CONFIG_FILE env var** — legacy `PLUGIN_CONFIG_FILE` env var is no longer silently ignored after settings refactor ([#3384](https://github.com/IBM/mcp-context-forge/issues/3384))
* **External plugin Containerfiles** — external plugin Containerfiles updated to use current `mcp-contextforge-gateway` install ([#3046](https://github.com/IBM/mcp-context-forge/issues/3046))
* **Plugin framework decoupling** — plugin framework decoupled from mcpgateway core dependencies ([#2575](https://github.com/IBM/mcp-context-forge/issues/2575), [#2859](https://github.com/IBM/mcp-context-forge/issues/2859), [#2828](https://github.com/IBM/mcp-context-forge/issues/2828), [#2831](https://github.com/IBM/mcp-context-forge/issues/2831))

#### **⚡ Performance**
* **Admin UI latency** — `/admin/` endpoint latency reduced under load ([#1907](https://github.com/IBM/mcp-context-forge/issues/1907))

### Hardening

* **S-01**: SSRF defaults tightened — block private/localhost by default with explicit CIDR allowlist
* **O-01**: OIDC `id_token` signature verification added to SSO callback flow
* **O-05**: OAuth DCR management endpoints restricted to admin users
* **U-05**: MCP transport now validates token revocation status and user active state
* **C-03**: Bearer scheme parsing normalized to case-insensitive matching
* **EXTRA-01**: WebSocket relay and reverse proxy endpoints gated with proper authorization
* **C-14**: WebSocket bearer auth now requires `Authorization` headers (query token auth removed)
* **C-10**: Cancellation endpoints gated with proper authorization
* **C-04**: Message ingress endpoints now enforce session ownership
* **C-11**: JSON-RPC initialize now enforces session ownership for capability writes
* **C-07**: Roots listing endpoints now enforce admin authorization across REST and JSON-RPC
* **C-28**: Resource event subscriptions now enforce per-subscriber visibility scoping
* **C-29**: MCP resource subscription creation now enforces visibility checks
* **C-15**: Token scoping defaults to deny for unmapped API paths
* **A-02 / O-10 / O-17**: OAuth config sensitive keys are now encrypted at service-layer persistence boundaries for gateway/server/A2A, including DCR credential writes
* **A-05**: Server read/list responses now apply OAuth secret masking parity with gateway/A2A
* **A-06**: Email auth failed-login paths now include dummy Argon2 verification and a configurable response-time floor
* **S-02 / S-03**: Admin gateway test and LLM chat connect now validate outbound target URLs before network calls
* **C-05**: JSON-RPC tool execution now requires `tools.execute` for both `tools/call` and backward-compatible direct tool method invocation
* **C-18**: Get-by-ID handlers, including `GET /resources/{resource_id}/info`, now enforce scoped ownership checks in addition to middleware controls
* **C-19**: All root management endpoints now require `admin.system_config`
* **C-20**: Gateway sync endpoints now enforce explicit RBAC and scoped ownership checks with normalized token-team semantics
* **C-35**: Server usage SSE now validates server existence and fails closed for missing IDs in scoped checks
* **C-39**: Import flow strips untrusted ownership/team/visibility fields for scoped entities
* **A-04**: Request logging masking now covers normalized key variants (snake/camel/kebab/case changes) while preserving non-sensitive metadata fields
* **C-06 / C-26**: Token scoping now applies consistently for cookie and header auth paths, and normalizes `APP_ROOT_PATH` prefixes before route permission matching
* **C-31 / C-40 / C-41**: LLM chat config, provider config secrets, and sensitive tool headers now use at-rest protection with response-time masking and backward-compatible read handling
* **C-34 / L-13**: Permission fallback paths now rely on explicit constants and canonical permission mappings across decorators, validation, and role checks, with default non-admin roles receiving explicit `teams.read` and token self-management permissions
* **C-36 / C-37**: Server team reassignment now validates target-team ownership membership, and import defaults prefer scoped visibility for safer tenant defaults
* **O-08 / O-12 / O-13**: SSO/OAuth flows now require `email_verified: true` claims for login acceptance (including existing users), enforce trusted-domain policy consistently, and use opaque server-side OAuth state mapping
* **U-02 / U-03 / U-04**: Admin UI now enforces CSRF tokens/origin checks for state-changing flows, sanitizes dynamic DOM insertions, and uses pinned integrity-checked external assets
* **Token helpers**: Rich-token generation now distinguishes omitted teams from explicit `teams: null` to preserve intended scope semantics
* Health diagnostics endpoint now follows standard bearer-token validation.
* JSON-RPC and REST logging controls now use aligned permission checks.
* Utility SSE/message endpoints now use canonical execution permission naming.
* Shared auth dependencies now enforce consistent token/account validity checks.

### Additional Hardening (Low Batch)

* **L-01 / L-07**: Trusted-proxy auth now requires explicit dangerous-mode acknowledgement, and docs auth now enforces revocation plus active-user checks for consistency with other auth paths.
* **L-02**: `AUTH_REQUIRED=false` now defaults to anonymous request context unless `ALLOW_UNAUTHENTICATED_ADMIN=true` is explicitly enabled.
* **L-03 / L-05**: OAuth callback state handling now uses strict opaque-state resolution with uniform invalid-state responses, reducing callback error-shape drift.
* **L-08 / L-09 / L-12**: SSO provider controls now enforce issuer allowlists, apply configured team mappings during login provisioning, and restrict local password auth to admins when preserve-admin mode is enabled.
* **L-10**: Security architecture docs now align with current token and secret encryption implementation details.
* **L-15 / L-16**: Tool lookup cache payloads now exclude auth/OAuth secret material, and token usage limits (`requests_per_hour` / `requests_per_day`) are now enforced during request scoping.
* **L-17**: Admin UI debug logging is now gated behind an explicit local debug toggle (`MCPGATEWAY_ADMIN_DEBUG=1`) for quieter production browser consoles.
* **MCP transport auth default alignment**: `MCP_REQUIRE_AUTH` now defaults by inheriting `AUTH_REQUIRED` when unset, with an explicit warning when `AUTH_REQUIRED=true` is combined with `MCP_REQUIRE_AUTH=false`. <!-- pragma: allowlist secret -->
* **MCP bearer fail-closed in permissive mode**: Streamable HTTP MCP auth now rejects malformed/invalid `Authorization: Bearer ...` tokens with `401` instead of silently downgrading to anonymous public-only access.

### Removed

* `PLUGIN_CONFIG_FILE` (legacy plugin config path key). Use `PLUGINS_CONFIG_FILE` instead.

### Chores

* Updated `.env.example` with strict SSRF defaults, local dev overrides section, and transport feature flags
* Updated `.env.example` and `docker-compose.yml` to make MCP auth posture explicit (`MCP_REQUIRE_AUTH=true` in compose; inheritance behavior documented in env example comments). <!-- pragma: allowlist secret -->
* Updated `docker-compose.yml` with transport feature flags and local SSRF overrides
* Updated Helm chart `values.yaml`, `values.schema.json`, and `README.md` with new SSRF and transport settings
* Updated `docs/config.schema.json` with new settings, defaults, and `sso_generic_jwks_uri`
* Added Alembic backfill migration to protect existing plaintext OAuth config secrets in gateway/server/A2A rows
* Protocol version bumped to `2025-11-25` in configuration schema
* Added Makefile targets for nginx cache management ([#3438](https://github.com/IBM/mcp-context-forge/issues/3438))
* Docker image now includes OpenTelemetry OTLP exporter dependencies ([#3419](https://github.com/IBM/mcp-context-forge/issues/3419))
* Helm chart PostgreSQL probes now correctly expand `$(POSTGRES_USER)` ([#3364](https://github.com/IBM/mcp-context-forge/issues/3364))
* Dead code cleanup — identical if/else branches removed in admin.py ([#2369](https://github.com/IBM/mcp-context-forge/issues/2369))
* Consistent "ContextForge" naming and branding across project ([#2714](https://github.com/IBM/mcp-context-forge/issues/2714), [#2715](https://github.com/IBM/mcp-context-forge/issues/2715))
* Subresource Integrity (SRI) for external CDN resources ([#2558](https://github.com/IBM/mcp-context-forge/issues/2558))

### Testing

* Comprehensive Playwright test automation for entire admin UI with Makefile targets and GitHub Actions integration ([#255](https://github.com/IBM/mcp-context-forge/issues/255))
* Playwright test suite performance optimization — reduced 35-65 min runtime ([#3336](https://github.com/IBM/mcp-context-forge/issues/3336))
* Fixed Playwright UI test flakiness from shared login state and HTMX sync races ([#3105](https://github.com/IBM/mcp-context-forge/issues/3105))
* Fixed Playwright admin URL context tests failing due to SSE blocking and invalid team_id param ([#3340](https://github.com/IBM/mcp-context-forge/issues/3340))
* MCP protocol end-to-end testing via mcp-cli ([#3315](https://github.com/IBM/mcp-context-forge/issues/3315))
* 100% REST API coverage in Locust load tests ([#2609](https://github.com/IBM/mcp-context-forge/issues/2609))
* QA plans for shortlisted plugins ([#1419](https://github.com/IBM/mcp-context-forge/issues/1419))
* Manual test plans completed: token lifecycle ([#2392](https://github.com/IBM/mcp-context-forge/issues/2392)), input validation ([#2398](https://github.com/IBM/mcp-context-forge/issues/2398)), CSRF protection ([#2409](https://github.com/IBM/mcp-context-forge/issues/2409)), gateway registration ([#2422](https://github.com/IBM/mcp-context-forge/issues/2422)), admin API ([#2429](https://github.com/IBM/mcp-context-forge/issues/2429)), A2A agents ([#2431](https://github.com/IBM/mcp-context-forge/issues/2431)), token catalog ([#2442](https://github.com/IBM/mcp-context-forge/issues/2442)), A2A agent types ([#2491](https://github.com/IBM/mcp-context-forge/issues/2491)), Top 100 MCP servers ([#2493](https://github.com/IBM/mcp-context-forge/issues/2493)), registry items ([#2495](https://github.com/IBM/mcp-context-forge/issues/2495)), APP_ROOT_PATH ([#2497](https://github.com/IBM/mcp-context-forge/issues/2497)), feature flags ([#2498](https://github.com/IBM/mcp-context-forge/issues/2498))

### Documentation

* `docs/docs/manage/configuration.md` - SSRF section rewritten for strict defaults, CIDR allowlist, local dev note; transport feature flags documented
* `docs/docs/manage/securing.md` - Token revocation availability trade-off documented
* `docs/docs/architecture/security-features.md` - Revocation fail-open behavior noted
* `docs/docs/manage/proxy.md` - Feature flag requirement noted for `/ws` relay
* `docs/docs/using/reverse-proxy.md` - `MCPGATEWAY_REVERSE_PROXY_ENABLED=true` requirement documented and WebSocket auth clarified as `Authorization`-header only
* `docs/docs/manage/rbac.md` - Method-level RBAC examples updated for `/rpc` logging and utility SSE/message permissions
* Langflow MCP server integration guide ([#890](https://github.com/IBM/mcp-context-forge/issues/890))

---

## [1.0.0-RC1] - 2026-02-17 - Security Hardening, Enterprise Controls & Quality

### Overview

This release delivers **enterprise security hardening**, **comprehensive RBAC improvements**, and **production-quality enforcement** with **189 issues resolved** (31 features/epics, 106 bugs, 9 performance, 4 security, 22 chores, 14 testing, 3 docs):

- **🔐 31 Features** - Enterprise security controls, unified policy decision point (Cedar/OPA), tool circuit breakers, session affinity, zero-config TLS, elicitation support, unified search, self-service password reset, license compliance, encoded exfiltration detector, flexible UI sections
- **🔧 106 Bug Fixes** - Authentication flows, RBAC, Admin UI, MCP protocol, team management, multi-tenancy, pre-commit hooks, pagination, token handling, migration compatibility, SSO/OAuth, session affinity
- **🛡️ 4 Security Fixes** - ReDoS vulnerabilities in validators and plugins, WebSocket token validation, encryption and secrets testing
- **⚡ 9 Performance** - Plugin regex precompilation, crypto threadpool offload, Cedar async, llm-guard optimization
- **🧪 14 Testing** - 80%+ code coverage gate, JMeter baseline, Playwright improvements, manual test plans, local load testing, edge-case boundary conditions, iFrame mode
- **🔧 22 Chores** - SonarQube cleanup, dependency updates, Helm improvements, linting fixes, CI/CD migration validation, template scaffolding
- **📝 3 Documentation** - Password reset guide, contributing guide fixes

> **Security Highlights**: This release overhauls authentication defaults to be secure by default. JWT tokens now require JTI and expiration claims, basic auth is disabled for API endpoints, public registration is off by default, and admin lockout protection is enforced. Enterprise security controls add credential protection, SSRF prevention, and granular RBAC.

### ⚠️ Breaking Changes

#### **🔐 Streamlined Authentication Model & Secure Defaults** ([#2555](https://github.com/IBM/mcp-context-forge/issues/2555))

**Action Required**: Multiple authentication defaults have changed to secure-by-default values.

##### Token Validation Defaults
* **REQUIRE_JTI** now defaults to `true` - JWT tokens must include a JTI claim for revocation support
* **REQUIRE_TOKEN_EXPIRATION** now defaults to `true` - JWT tokens must include an expiration claim
* **PUBLIC_REGISTRATION_ENABLED** now defaults to `false` - Self-registration disabled by default

> **Migration**: Existing tokens without JTI or expiration claims will be rejected. Generate new tokens with `python -m mcpgateway.utils.create_jwt_token` which includes these claims by default.

##### AdminAuthMiddleware
* Added API token authentication support for `/admin/*` routes
* Added platform admin bootstrap support for initial setup scenarios
* Unified authentication methods with main API authentication
* Admin UI uses session-based email/password login

##### Basic Auth Configuration
* **API_ALLOW_BASIC_AUTH** now defaults to `false` - Basic auth disabled for API endpoints by default
* **DOCS_ALLOW_BASIC_AUTH** remains `false` by default
* Gateway credentials scoped to local authentication only

> **Migration**: If you use Basic auth for API access, either:
> 1. **(Recommended)** Migrate to JWT tokens: `export MCPGATEWAY_BEARER_TOKEN=$(python -m mcpgateway.utils.create_jwt_token ...)`
> 2. Set `API_ALLOW_BASIC_AUTH=true` to restore previous behavior <!-- pragma: allowlist secret -->

> **Note**: Gateways without configured `auth_value` will send unauthenticated requests to remote servers. Configure per-gateway authentication for servers that require it.

##### Cookie Authentication Rejected for API Requests
* API endpoints now reject cookie-only authentication with HTTP 401
* All API requests must use `Authorization` header (Bearer token, API key, or Basic auth if enabled)
* Admin UI session cookies continue to work for `/admin/*` routes

##### SSO Redirect Validation
* Redirect URI validation uses server-side allowlist
* Validates against `ALLOWED_ORIGINS` and `APP_DOMAIN` settings

#### **🔑 JWT Session Token Format Change** ([#2757](https://github.com/IBM/mcp-context-forge/issues/2757))

**Action Required**: Session JWT tokens (login/SSO) no longer embed `teams` or `namespaces` claims.

* Session tokens now use a `token_use: "session"` claim to signal server-side team resolution
* Teams are resolved from the database/cache on each request instead of being embedded in the token
* Reduces JWT cookie size to stay within browser 4KB limit for users with many team memberships

> **Migration**: If your clients parse JWT session tokens to extract team membership, switch to the `/auth/email/me` endpoint or server-side team resolution. API tokens still embed `teams` claims as before.

#### **📋 Strict JSON Schema Validation** ([#2348](https://github.com/IBM/mcp-context-forge/issues/2348))

**Action Required**: Invalid JSON schemas are now rejected at registration time.

* **JSON_SCHEMA_VALIDATION_STRICT** now defaults to `true` - Invalid JSON schemas rejected with HTTP 400
* All schemas default to Draft 2020-12 validator if `$schema` field is missing
* Affects `POST`/`PUT` on `/tools`, `/prompts`, `/resources` endpoints

> **Migration**: Validate existing tool/prompt/resource schemas before upgrading. Set `JSON_SCHEMA_VALIDATION_STRICT=false` to temporarily restore permissive behavior while fixing schemas.

#### **🛡️ SSRF Protection Enabled by Default** ([#2663](https://github.com/IBM/mcp-context-forge/issues/2663))

**Action Required**: Gateway and tool URLs pointing to private/internal networks are now blocked.

* **SSRF_PROTECTION_ENABLED** now defaults to `true`
* Default blocklist includes cloud metadata endpoints (`169.254.169.254`), Kubernetes service IPs, and link-local addresses
* Configurable via `SSRF_BLOCKED_NETWORKS` and `SSRF_BLOCKED_HOSTS`

> **Migration**: If your gateways or tools connect to internal services, add them to the allowlist or set `SSRF_PROTECTION_ENABLED=false`. Review `SSRF_BLOCKED_NETWORKS` for your environment.

#### **🔒 Admin Demotion Protection** ([#2763](https://github.com/IBM/mcp-context-forge/issues/2763))

* **PROTECT_ALL_ADMINS** now defaults to `true` - Prevents any admin from being demoted, deactivated, or locked out via API/UI
* Set `PROTECT_ALL_ADMINS=false` to allow demoting all-but-last-admin (previous behavior)

#### **👥 Mandatory Default Role Assignment** ([#2694](https://github.com/IBM/mcp-context-forge/issues/2694), [#2741](https://github.com/IBM/mcp-context-forge/issues/2741))

* All users now receive default RBAC roles upon creation or migration
* Admin users: `platform_admin` (global) + `team_admin` (team scope)
* Non-admin users: `platform_viewer` (global) + `team_admin` (team scope)
* Database migration automatically assigns roles to existing users

> **Migration**: Run `alembic upgrade head` to apply the role assignment migration. Review assigned roles in Admin UI after upgrade.

#### **🌐 RFC 9728 OAuth Protected Resource Metadata** ([#2706](https://github.com/IBM/mcp-context-forge/issues/2706))

**Action Required**: OAuth Protected Resource Metadata endpoint URLs have changed for RFC 9728 compliance.

* `GET /.well-known/oauth-protected-resource?server_id={id}` now returns **HTTP 404** (previously returned metadata)
* `GET /servers/{id}/.well-known/oauth-protected-resource` now returns **HTTP 301** redirect to the new path
* New canonical endpoint: `GET /.well-known/oauth-protected-resource/servers/{UUID}/mcp`
* Response field `authorization_servers` is now a **JSON array** (was a string)

> **Migration**: Update MCP clients and integrations to use the new path-based endpoint. Ensure clients handle the `authorization_servers` field as an array.

#### **🔑 Token Expiration Enforced at Creation** ([#2898](https://github.com/IBM/mcp-context-forge/issues/2898))

**Action Required**: Token creation now rejects tokens without expiration when `REQUIRE_TOKEN_EXPIRATION=true` (the default).

* `POST /tokens` returns **HTTP 400** if `expires_in_days` is not provided
* Previously, `REQUIRE_TOKEN_EXPIRATION` only validated incoming tokens at authentication time

> **Migration**: Update any automation or scripts that create tokens via the API to include `expires_in_days`. Set `REQUIRE_TOKEN_EXPIRATION=false` to restore previous behavior.

#### **🔒 Account Lockout Defaults Changed** ([#2628](https://github.com/IBM/mcp-context-forge/issues/2628))

* `MAX_FAILED_LOGIN_ATTEMPTS` default changed from `5` to `10`
* `ACCOUNT_LOCKOUT_DURATION_MINUTES` default changed from `30` to `1`

> **Migration**: If your deployment relies on specific lockout thresholds for compliance, set `MAX_FAILED_LOGIN_ATTEMPTS` and `ACCOUNT_LOCKOUT_DURATION_MINUTES` explicitly in your `.env`.

#### **🖼️ X-Frame-Options Empty String Behavior** ([#2958](https://github.com/IBM/mcp-context-forge/issues/2958))

* Setting `X_FRAME_OPTIONS=""` (empty string) previously fell through to `DENY` (blocking iframe embedding)
* Empty string is now normalized to `None`, which **omits the header entirely** and allows iframe embedding from any origin

> **Migration**: If you intend to block iframe embedding, set `X_FRAME_OPTIONS=DENY` explicitly. Use `X_FRAME_OPTIONS=SAMEORIGIN` to allow same-origin iframes only.

#### **🔐 Encryption Service v2 Format** ([#2724](https://github.com/IBM/mcp-context-forge/issues/2724))

* New secret encryptions use `v2:{json}` format with Argon2id-derived keys (old PBKDF2HMAC format still readable)
* `encrypt_secret()` now raises `AlreadyEncryptedError` if called on already-encrypted data
* `decrypt_secret()` now raises `NotEncryptedError` if called on plaintext data

> **Migration**: Custom plugins or extensions calling `EncryptionService.encrypt_secret()` or `decrypt_secret()` directly must handle the new exceptions. Use `decrypt_secret_or_plaintext()` for idempotent decryption behavior.

#### **📊 Admin UI Behavior Changes**
* Non-admin users no longer see admin-only menu entries ([#2675](https://github.com/IBM/mcp-context-forge/issues/2675))
* Delete and Update buttons hidden for public MCP servers created by other users/teams ([#2760](https://github.com/IBM/mcp-context-forge/issues/2760))
* Token-scoped filtering enforced on list endpoints - results filtered by token's team scope ([#2663](https://github.com/IBM/mcp-context-forge/issues/2663))

### Added

#### **🔐 Security & Policy**
* **Enterprise Security Controls** ([#2663](https://github.com/IBM/mcp-context-forge/issues/2663)) - Credential protection, SSRF prevention, multi-tenant isolation, and granular RBAC
* **Unified Policy Decision Point** ([#2223](https://github.com/IBM/mcp-context-forge/issues/2223)) - Cedar/OPA/native policy abstraction for authorization decisions
* **Extensible Default Roles** ([#2187](https://github.com/IBM/mcp-context-forge/issues/2187)) - Add additional roles during bootstrap via configuration
* **Admin Lockout Protection** ([#2763](https://github.com/IBM/mcp-context-forge/issues/2763)) - Admin accounts protected from lockout via failed login attempts
* **Self-Service Password Reset Workflow** ([#2542](https://github.com/IBM/mcp-context-forge/issues/2542)) - Forgot password flow for self-service password recovery
* **Encoded Exfiltration Detector Plugin** ([#2953](https://github.com/IBM/mcp-context-forge/issues/2953)) - Suspicious encoded payload leak prevention plugin

#### **🔌 Plugins & Extensibility**
* **External Plugin STDIO Launch Options** ([#2535](https://github.com/IBM/mcp-context-forge/issues/2535)) - Configure cmd, env, and cwd for external plugin processes
* **Tool Invocation Timeouts & Circuit Breaker** ([#2078](https://github.com/IBM/mcp-context-forge/issues/2078)) - Configurable timeouts with circuit breaker pattern for tool invocations
* **Improved MCP Server Catalog Registration** ([#2644](https://github.com/IBM/mcp-context-forge/issues/2644)) - Broader catalog server compatibility
* **JWT Claims and Metadata Extraction Plugin** ([#1439](https://github.com/IBM/mcp-context-forge/issues/1439)) - Plugin for extracting JWT claims and metadata
* **Rust Secrets Detection Plugin** ([#2729](https://github.com/IBM/mcp-context-forge/issues/2729)) - Rust implementation for secrets detection plugin

#### **🏗️ Infrastructure & Deployment**
* **Zero-Config TLS for Nginx** ([#2571](https://github.com/IBM/mcp-context-forge/issues/2571)) - Docker Compose profile for automatic TLS setup
* **MCP Client (MCP Inspector)** ([#2198](https://github.com/IBM/mcp-context-forge/issues/2198)) - Integrated MCP Inspector in docker-compose for debugging
* **Helm Persistence Support** ([#1308](https://github.com/IBM/mcp-context-forge/issues/1308)) - Optional PVC persistence for PostgreSQL and Redis in Helm charts
* **Rocky Linux Setup Script** ([#2193](https://github.com/IBM/mcp-context-forge/issues/2193)) - Setup script variant for Rocky Linux deployments
* **Rust Filesystem Server** ([#266](https://github.com/IBM/mcp-context-forge/issues/266)) - Sample MCP server in Rust
* **Keycloak SSO for Development** ([#2875](https://github.com/IBM/mcp-context-forge/issues/2875)) - Keycloak added to docker-compose with SSO enabled by default for development testing
* **Automated License Compliance Checker** ([#2939](https://github.com/IBM/mcp-context-forge/issues/2939)) - CI/CD validation with full SBOM scanning across all sub-projects

#### **🎛️ Features**
* **Session Affinity** ([#1986](https://github.com/IBM/mcp-context-forge/issues/1986)) - Sticky sessions for stateful MCP workflows
* **Keyboard Handlers** ([#2167](https://github.com/IBM/mcp-context-forge/issues/2167)) - Keyboard navigation for interactive UI elements
* **Configuration Section** in `.env.example` with documented settings
* **Elicitation Support (MCP 2025-06-18)** ([#234](https://github.com/IBM/mcp-context-forge/issues/234)) - Elicitation support per MCP 2025-06-18 specification
* **Admin UI Search for Tools** ([#2076](https://github.com/IBM/mcp-context-forge/issues/2076)) - Search capabilities for tools in admin UI
* **Unified Search Experience** ([#2109](https://github.com/IBM/mcp-context-forge/issues/2109)) - Unified search experience across ContextForge admin UI
* **Dynamic Tools/Resources** ([#2171](https://github.com/IBM/mcp-context-forge/issues/2171)) - Dynamic tools and resources based on user context and server-side signals
* **Slow Time Server** ([#2783](https://github.com/IBM/mcp-context-forge/issues/2783)) - Configurable-latency MCP server for timeout, resilience, and load testing
* **Custom Tool Descriptions** ([#2893](https://github.com/IBM/mcp-context-forge/issues/2893)) - Maintain custom and original description for tools
* **Team Member Backend API** ([#2905](https://github.com/IBM/mcp-context-forge/issues/2905)) - New backend API to add a team member
* **Flexible UI Sections** ([#2075](https://github.com/IBM/mcp-context-forge/issues/2075)) - Flexible UI sections for embedded contexts

#### **🧪 Testing & Quality**
* **80%+ Code Coverage Gate** ([#2625](https://github.com/IBM/mcp-context-forge/issues/2625)) - CI/CD enforcement of code coverage thresholds
* **90% Coverage Quality Gate** ([#261](https://github.com/IBM/mcp-context-forge/issues/261)) - Automatic badge and coverage report publication
* **REST API Data Population Framework** ([#2759](https://github.com/IBM/mcp-context-forge/issues/2759)) - `tests/populate` framework for seeding test data
* **JMeter Performance Baseline** ([#2541](https://github.com/IBM/mcp-context-forge/issues/2541)) - JMeter load testing configuration and baselines
* **Jest/Vitest Infrastructure** ([#2788](https://github.com/IBM/mcp-context-forge/issues/2788), [#2789](https://github.com/IBM/mcp-context-forge/issues/2789)) - JavaScript test runner setup for frontend tests
* **Playwright Resilience** ([#2632](https://github.com/IBM/mcp-context-forge/issues/2632)) - Improved E2E test stability and developer experience
* **Gateway Namespacing Regression Tests** ([#2520](https://github.com/IBM/mcp-context-forge/issues/2520)) - Regression tests for namespace constraints
* **Manual Test Plans** ([#2396](https://github.com/IBM/mcp-context-forge/issues/2396), [#2404](https://github.com/IBM/mcp-context-forge/issues/2404), [#2443](https://github.com/IBM/mcp-context-forge/issues/2443), [#2499](https://github.com/IBM/mcp-context-forge/issues/2499)) - Security headers, security logger, tags, and documentation site test plans
* **RBAC Automated Regression Suite** ([#2387](https://github.com/IBM/mcp-context-forge/issues/2387)) - Automated regression tests for visibility, teams, and token scope
* **MCP 2025-11-25 Protocol Compliance Test Suite** ([#2525](https://github.com/IBM/mcp-context-forge/issues/2525)) - Protocol compliance test suite for MCP 2025-11-25
* **Lightweight Local Load Testing** ([#2815](https://github.com/IBM/mcp-context-forge/issues/2815)) - Lightweight local load testing and monitoring setup
* **Edge-Case Boundary Testing** ([#2487](https://github.com/IBM/mcp-context-forge/issues/2487)) - Boundary conditions, empty states, maximum limits, and null handling test plan
* **iFrame Mode Testing** ([#2492](https://github.com/IBM/mcp-context-forge/issues/2492)) - iFrame mode (X-Frame-Options) test plan

### Fixed

#### **🔐 Authentication & Authorization**
* **Admin Login Redirect Loop** ([#2806](https://github.com/IBM/mcp-context-forge/issues/2806)) - Fixed redirect loop behind reverse proxy without path rewriting
* **SECURE_COOKIES Login Loop** ([#2539](https://github.com/IBM/mcp-context-forge/issues/2539)) - Fixed login loop when SECURE_COOKIES=true with HTTP access
* **Non-Admin Login Blocked** ([#2590](https://github.com/IBM/mcp-context-forge/issues/2590)) - Users without admin privileges can now login via UI and API
* **Missing Default Role Assignment** ([#2694](https://github.com/IBM/mcp-context-forge/issues/2694), [#2741](https://github.com/IBM/mcp-context-forge/issues/2741)) - Users assigned correct RBAC roles to access Admin UI (see Breaking Changes: Mandatory Default Role Assignment)
* **RBAC Token Creation Crash** ([#2821](https://github.com/IBM/mcp-context-forge/issues/2821)) - RBAC middleware no longer crashes during token creation
* **API Tokens Cannot Manage Tokens** ([#2870](https://github.com/IBM/mcp-context-forge/issues/2870)) - Removed overly restrictive interactive session guard that blocked API tokens from creating, updating, or revoking tokens
* **SSO AttributeError on app_domain** ([#2873](https://github.com/IBM/mcp-context-forge/issues/2873)) - Fixed `AttributeError` crash in SSO redirect validation where `app_domain` (an `HttpUrl` object) was incorrectly treated as a string, blocking Azure Entra ID and all SSO providers; also fixed production CORS origins construction producing malformed URLs
* **JWT CLI/API Divergence** ([#2261](https://github.com/IBM/mcp-context-forge/issues/2261)) - Token creation consistent between CLI and API
* **SSO Admin Role Revocation** ([#2331](https://github.com/IBM/mcp-context-forge/issues/2331)) - Admin role revoked when user removed from IdP admin group
* **SSO Admin Token Bypass** ([#2386](https://github.com/IBM/mcp-context-forge/issues/2386)) - SSO admin tokens no longer include teams key that prevented admin bypass
* **Proxy Auth Ignored** ([#1528](https://github.com/IBM/mcp-context-forge/issues/1528)) - Proxy-based authentication configuration now respected
* **Non-Admin Gateway Listing** ([#2185](https://github.com/IBM/mcp-context-forge/issues/2185)) - Non-admin users can list public gateways
* **Token Scoping** ([#2192](https://github.com/IBM/mcp-context-forge/issues/2192)) - Fixed token scoping behavior
* **Multi-Team Access Denied** ([#2189](https://github.com/IBM/mcp-context-forge/issues/2189)) - Multi-team users no longer denied access to non-primary teams and can see public resources from other teams
* **Account Lockout Issues** ([#2628](https://github.com/IBM/mcp-context-forge/issues/2628)) - Fixed lockout counter persistence after expiry, added user notification and admin unlock capability
* **Virtual Server Permission** ([#2697](https://github.com/IBM/mcp-context-forge/issues/2697)) - Virtual MCP Server no longer incorrectly requires servers.create permission
* **OAuth Protected Resource RFC 9728** ([#2706](https://github.com/IBM/mcp-context-forge/issues/2706)) - OAuth Protected Resource Metadata endpoint now RFC 9728 compliant
* **Admin Self-Demotion** ([#2794](https://github.com/IBM/mcp-context-forge/issues/2794)) - Admin users can no longer remove their own administration privileges
* **New Admin Missing Permissions** ([#2803](https://github.com/IBM/mcp-context-forge/issues/2803)) - New admin users now receive admin.dashboard permission correctly
* **Token No Expiration 401** ([#2836](https://github.com/IBM/mcp-context-forge/issues/2836)) - Token created with no expiration no longer returns 401
* **Login Page Inside Active Tab** ([#2874](https://github.com/IBM/mcp-context-forge/issues/2874)) - Login page no longer appears inside active module tab despite valid session
* **Team Token Creation API** ([#2882](https://github.com/IBM/mcp-context-forge/issues/2882)) - Fixed inability to create team token using APIs
* **Team Server 403 Error** ([#2883](https://github.com/IBM/mcp-context-forge/issues/2883)) - Fixed 403 error when adding MCP server or virtual server from team
* **Platform Admin Gateway Delete** ([#2891](https://github.com/IBM/mcp-context-forge/issues/2891)) - Platform admin no longer blocked by RBAC on gateway delete when allow_admin_bypass=False
* **Team Default Role** ([#2908](https://github.com/IBM/mcp-context-forge/issues/2908)) - Teams can deploy gateways with developer as default role for team members
* **RBAC Role DELETE 500** ([#2917](https://github.com/IBM/mcp-context-forge/issues/2917)) - RBAC role DELETE no longer returns 500 due to incorrect SQLAlchemy query
* **Error Creating API Token** ([#2725](https://github.com/IBM/mcp-context-forge/issues/2725)) - Fixed error when creating API token
* **OAuth2 Entra v2 Scope Conflict** ([#2881](https://github.com/IBM/mcp-context-forge/issues/2881)) - Fixed OAuth2 with Microsoft Entra v2 failing with resource+scope conflict (AADSTS9010010)
* **SSO Bootstrap jwks_uri** ([#3010](https://github.com/IBM/mcp-context-forge/issues/3010)) - Fixed SSO provider bootstrap failure due to `jwks_uri` being an invalid keyword argument for SSOProvider
* **Session Affinity server_id** ([#2973](https://github.com/IBM/mcp-context-forge/issues/2973)) - Fixed server ID context being dropped during stateful session/session affinity processing

#### **👥 Multi-Tenancy & Teams**
* **list_teams Null DB** ([#2608](https://github.com/IBM/mcp-context-forge/issues/2608)) - Fixed `current_user_ctx["db"]` always being None in list_teams
* **Admin Team Visibility** ([#2673](https://github.com/IBM/mcp-context-forge/issues/2673)) - Admins can see all teams again
* **JWT Cookie Size** ([#2757](https://github.com/IBM/mcp-context-forge/issues/2757)) - JWT cookie no longer exceeds browser 4KB limit with many team memberships (see Breaking Changes: JWT Session Token Format Change)
* **Team Member Add** ([#2676](https://github.com/IBM/mcp-context-forge/issues/2676)) - Add Member button works for user role
* **Team Member Role Switch** ([#2677](https://github.com/IBM/mcp-context-forge/issues/2677)) - Team owners can switch members between owner and member roles
* **New Team Display** ([#2690](https://github.com/IBM/mcp-context-forge/issues/2690)) - Newly created teams display immediately without page refresh
* **Teams List Pagination** ([#2799](https://github.com/IBM/mcp-context-forge/issues/2799)) - Teams list no longer resets to page 1 after CRUD actions
* **Team Creation Error Handling** ([#2800](https://github.com/IBM/mcp-context-forge/issues/2800)) - Removed redundant HX-Retarget headers in team creation error handlers
* **Team Member Updates Require Refresh** ([#2811](https://github.com/IBM/mcp-context-forge/issues/2811)) - Team add/remove member updates now display without page refresh
* **Team Manage Members Modal** ([#2930](https://github.com/IBM/mcp-context-forge/issues/2930)) - Fixed height auto-expanding modal in Team Manage Members blocking save changes
* **Team Filter Lost During Pagination** ([#2932](https://github.com/IBM/mcp-context-forge/issues/2932)) - Team filter no longer lost during pagination

#### **📊 Admin UI**
* **Virtual Server Save** ([#2273](https://github.com/IBM/mcp-context-forge/issues/2273)) - Virtual server configuration saves correctly after edit
* **Observability Dark Mode** ([#2324](https://github.com/IBM/mcp-context-forge/issues/2324)) - Fixed dark mode for observability pages
* **User Update Overwrites** ([#2658](https://github.com/IBM/mcp-context-forge/issues/2658)) - Admin user update endpoint no longer overwrites fields with None
* **User Update via UI** ([#2545](https://github.com/IBM/mcp-context-forge/issues/2545), [#2693](https://github.com/IBM/mcp-context-forge/issues/2693)) - Edit user works correctly, mandatory fields no longer cause full name loss
* **User Creation** ([#2523](https://github.com/IBM/mcp-context-forge/issues/2523), [#2524](https://github.com/IBM/mcp-context-forge/issues/2524)) - Can create inactive users and users with `password_change_required`
* **API Token CRUD** ([#2573](https://github.com/IBM/mcp-context-forge/issues/2573)) - Token create/update now saves correct data
* **User Update Error Display** ([#2805](https://github.com/IBM/mcp-context-forge/issues/2805)) - API error messages displayed when updating a user
* **Auth Email Endpoint** ([#2700](https://github.com/IBM/mcp-context-forge/issues/2700)) - Fixed 422 error on `/auth/email/me`
* **Password Checker** ([#2702](https://github.com/IBM/mcp-context-forge/issues/2702)) - Password requirements checker works on user edit
* **Prompt ID Visibility** ([#2656](https://github.com/IBM/mcp-context-forge/issues/2656)) - `prompt_id` now visible in UI
* **Tool Description Encoding** ([#2710](https://github.com/IBM/mcp-context-forge/issues/2710)) - Tool descriptions display correctly without special character artifacts
* **Button Text Overlap** ([#2681](https://github.com/IBM/mcp-context-forge/issues/2681)) - Authorize and Fetch tool texts no longer overlap on MCP Servers page
* **MCP Server Add Parse Error** ([#2562](https://github.com/IBM/mcp-context-forge/issues/2562)) - Fixed JSON parse error with response validation in admin.js
* **iFrame Embedding** ([#2777](https://github.com/IBM/mcp-context-forge/issues/2777)) - Admin UI works when embedded in an iframe
* **Browser Autocomplete Credentials** ([#2626](https://github.com/IBM/mcp-context-forge/issues/2626)) - Browser autocomplete no longer incorrectly fills fields with saved credentials
* **API Tokens Pagination** ([#2764](https://github.com/IBM/mcp-context-forge/issues/2764)) - API Tokens page now has pagination and team filter updates correctly
* **Agents Double Spinner** ([#2887](https://github.com/IBM/mcp-context-forge/issues/2887)) - Agents page no longer shows double loading spinner on refresh
* **Select Team Visibility Default** ([#2920](https://github.com/IBM/mcp-context-forge/issues/2920)) - Team visibility selected as default when creating resources in team scope
* **HTML Tags in Server Listing** ([#2923](https://github.com/IBM/mcp-context-forge/issues/2923)) - HTML new line tags no longer appearing in server listing team column
* **Inconsistent Loading Messages** ([#2946](https://github.com/IBM/mcp-context-forge/issues/2946)) - Loading messages now consistent across all pages while waiting for API response
* **Pagination Behind Reverse Proxies** ([#2845](https://github.com/IBM/mcp-context-forge/issues/2845)) - Admin UI pagination no longer breaks behind reverse proxies and shows correct counts
* **Raw JSON Error on Deleted User** ([#2965](https://github.com/IBM/mcp-context-forge/issues/2965)) - Admin UI redirects to login instead of showing raw JSON error when user is deleted
* **API Tokens Usage Stats** ([#2572](https://github.com/IBM/mcp-context-forge/issues/2572)) - API Tokens Last Used and Usage Stats now show data correctly

#### **🔧 MCP Protocol & Tools**
* **Tool Schema Breakage** ([#1430](https://github.com/IBM/mcp-context-forge/issues/1430)) - REST API tools with incorrect input schema no longer break GET tools
* **Schema Validation Strictness** ([#2348](https://github.com/IBM/mcp-context-forge/issues/2348)) - Schema validation now rejects invalid schemas at registration time (see Breaking Changes: Strict JSON Schema Validation)
* **SSE Transport** ([#1595](https://github.com/IBM/mcp-context-forge/issues/1595)) - Fixed incorrect endpoint and data parsing in SSE transport
* **OAuth Gateway Tool Loss** ([#2272](https://github.com/IBM/mcp-context-forge/issues/2272)) - Virtual servers using OAuth-authenticated gateways no longer lose tools
* **Tag Filter 500** ([#2329](https://github.com/IBM/mcp-context-forge/issues/2329)) - Tag filter on tools list no longer returns 500
* **Root Actions** ([#2346](https://github.com/IBM/mcp-context-forge/issues/2346)) - Fixed broken root actions
* **Pydantic Validation** ([#2512](https://github.com/IBM/mcp-context-forge/issues/2512)) - Tool invocation no longer fails with Pydantic validation errors
* **Underscore Tool Names** ([#2528](https://github.com/IBM/mcp-context-forge/issues/2528)) - MCP servers with tool names starting with `_` can be added to gateway
* **Gateway Tags Empty** ([#2563](https://github.com/IBM/mcp-context-forge/issues/2563)) - Fixed type mismatch between schema and validation layer
* **MCP Error Propagation** ([#2570](https://github.com/IBM/mcp-context-forge/issues/2570)) - Error messages now propagated in `/mcp` endpoint responses
* **Backtick Validation** ([#2576](https://github.com/IBM/mcp-context-forge/issues/2576)) - Loki query tools no longer rejected due to backtick validation
* **stdio LimitOverrunError** ([#2591](https://github.com/IBM/mcp-context-forge/issues/2591)) - Fixed LimitOverrunError with `translate` for stdio servers
* **PostgreSQL Tag Queries** ([#2607](https://github.com/IBM/mcp-context-forge/issues/2607)) - `get_entities_by_tag` no longer uses SQLite-specific `json_extract` on PostgreSQL
* **Resource Plugin Ordering** ([#2648](https://github.com/IBM/mcp-context-forge/issues/2648)) - RESOURCE_POST_FETCH plugins execute after `invoke_resource()` resolves templates
* **A2A Agent Test** ([#2544](https://github.com/IBM/mcp-context-forge/issues/2544)) - A2A Agent "Test Agent" no longer returns HTTP 500
* **MultipleResultsFound on Tool Invoke** ([#2863](https://github.com/IBM/mcp-context-forge/issues/2863)) - Fixed MultipleResultsFound when invoking MCP tools due to name-only lookup in DbTool
* **Selective Export AttributeError** ([#2916](https://github.com/IBM/mcp-context-forge/issues/2916)) - Selective export no longer crashes with AttributeError on Tool.rate_limit
* **Toolkit Import Blocks Retry** ([#2987](https://github.com/IBM/mcp-context-forge/issues/2987)) - When a toolkit import fails, subsequent attempts with the same tool name are no longer blocked
* **MCP Toolkit Invocation Error** ([#2781](https://github.com/IBM/mcp-context-forge/issues/2781)) - Fixed MCP toolkit tool invocation returning an error

#### **🗄️ Database & Sessions**
* **RBAC Session Duration** ([#2340](https://github.com/IBM/mcp-context-forge/issues/2340)) - RBAC middleware no longer holds database sessions for entire request duration
* **Permission Query Redundancy** ([#2695](https://github.com/IBM/mcp-context-forge/issues/2695)) - Eliminated redundant database queries in `PermissionService.check_permission()`
* **DCR Expiration** ([#2378](https://github.com/IBM/mcp-context-forge/issues/2378)) - Fixed missing `expires_at` calculation in DCR client registration
* **Migration Compatibility** ([#2955](https://github.com/IBM/mcp-context-forge/issues/2955)) - Fixed migration compatibility issues in a31c6ffc2239 and ba202ac1665f

#### **⚡ Stability**
* **CPU Spin Loop** ([#2360](https://github.com/IBM/mcp-context-forge/issues/2360)) - Fixed anyio cancel scope spin loop causing 100% CPU after load test stops
* **Granian CPU Spike** ([#2357](https://github.com/IBM/mcp-context-forge/issues/2357)) - Fixed Granian CPU spikes to 800% after load stops
* **DB Session Pool Exhaustion** ([#2518](https://github.com/IBM/mcp-context-forge/issues/2518)) - DB sessions released during external HTTP calls to prevent connection pool exhaustion
* **asyncio.CancelledError Re-raise** ([#2163](https://github.com/IBM/mcp-context-forge/issues/2163)) - Re-raise asyncio.CancelledError after cleanup (S7497)

#### **🐳 Deployment & Infrastructure**
* **SSL Container Stuck** ([#2526](https://github.com/IBM/mcp-context-forge/issues/2526)) - Gateway container no longer stuck at "Waiting" with SSL enabled
* **TLS Passphrase Support** ([#2679](https://github.com/IBM/mcp-context-forge/issues/2679)) - TLS profile supports passphrase-protected certificates
* **Playwright Login Credentials** ([#2136](https://github.com/IBM/mcp-context-forge/issues/2136)) - Playwright tests updated for admin email/password login
* **Gunicorn macOS SIGSEGV** ([#2837](https://github.com/IBM/mcp-context-forge/issues/2837)) - Fixed gunicorn workers crashing with SIGSEGV on macOS when running `make serve`
* **Gunicorn macOS Fork Safety** ([#2926](https://github.com/IBM/mcp-context-forge/issues/2926)) - Fixed gunicorn worker crashes on macOS due to Objective-C fork safety

#### **🔨 Linting & Pre-commit**
* **Executable Shebangs** ([#2731](https://github.com/IBM/mcp-context-forge/issues/2731), [#2732](https://github.com/IBM/mcp-context-forge/issues/2732)) - Fixed check-executables-have-shebangs and check-shebang-scripts-are-executable hooks
* **Private Key Detection** ([#2733](https://github.com/IBM/mcp-context-forge/issues/2733)) - detect-private-key hook excludes test fixtures
* **Multi-Document YAML** ([#2734](https://github.com/IBM/mcp-context-forge/issues/2734)) - check-yaml hook supports multi-document YAML files
* **Test Name Patterns** ([#2735](https://github.com/IBM/mcp-context-forge/issues/2735)) - name-tests-test hook excludes test utility files
* **Flaky Tests** ([#2521](https://github.com/IBM/mcp-context-forge/issues/2521)) - Fixed TTL expiration and tool listing error handling test flakiness
* **Locust False Failures** ([#2566](https://github.com/IBM/mcp-context-forge/issues/2566)) - Load tests no longer report false failures for 409 Conflict on state change endpoints

### Security

* **ReDoS in SSTI Validation** ([#2366](https://github.com/IBM/mcp-context-forge/issues/2366)) - Fixed ReDoS vulnerability in SSTI validation patterns in validators.py
* **ReDoS in Plugin Regex** ([#2370](https://github.com/IBM/mcp-context-forge/issues/2370)) - Fixed ReDoS vulnerability in plugin regex patterns
* **WebSocket Token Validation** ([#2375](https://github.com/IBM/mcp-context-forge/issues/2375)) - Added missing token validation in reverse_proxy WebSocket endpoint
* **Encryption and Secrets Test Plan** ([#2405](https://github.com/IBM/mcp-context-forge/issues/2405)) - Manual test plan for Argon2, Fernet, and key derivation encryption and secrets

### Performance

#### **🔌 Plugin Optimization**
* **Plugin Regex Precompilation** ([#1834](https://github.com/IBM/mcp-context-forge/issues/1834)) - Precompiled regex patterns across all plugins
* **Response Cache Optimization** ([#1835](https://github.com/IBM/mcp-context-forge/issues/1835)) - Algorithmic optimization for response-cache-by-prompt
* **Crypto Threadpool Offload** ([#1836](https://github.com/IBM/mcp-context-forge/issues/1836)) - CPU-bound Argon2/Fernet operations moved to threadpool
* **Cedar Plugin Async** ([#2082](https://github.com/IBM/mcp-context-forge/issues/2082)) - Replaced synchronous requests with async in Cedar policy plugin
* **LLM Guard Optimization** ([#1959](https://github.com/IBM/mcp-context-forge/issues/1959), [#1960](https://github.com/IBM/mcp-context-forge/issues/1960)) - Fixed critical and high-impact performance issues in llm-guard plugin

#### **🗄️ Database & Infrastructure**
* **Metrics Rollup Window** ([#1938](https://github.com/IBM/mcp-context-forge/issues/1938)) - Admin metrics rollups no longer empty during benchmark window
* **PgBouncer File Descriptors** ([#1999](https://github.com/IBM/mcp-context-forge/issues/1999)) - Added ulimits to PgBouncer container to prevent file descriptor exhaustion

### Chores

* **Helm Chart Build** ([#222](https://github.com/IBM/mcp-context-forge/issues/222)) - Makefile with lint and values.schema.json validation, CODEOWNERS, CHANGELOG.md, .helmignore
* **Helm Volume Conflicts** ([#377](https://github.com/IBM/mcp-context-forge/issues/377)) - Fixed PostgreSQL volume name conflicts in Helm chart
* **SSO Teams Format** ([#2233](https://github.com/IBM/mcp-context-forge/issues/2233)) - Aligned SSO service teams claim format with `/tokens` and `/auth/login`
* **GatewayService Init** ([#2256](https://github.com/IBM/mcp-context-forge/issues/2256)) - Fixed uninitialized service instances in GatewayService
* **EntraID Admin Groups** ([#2265](https://github.com/IBM/mcp-context-forge/issues/2265)) - Added `sso_entra_admin_groups` to `_parse_list_from_env` validator
* **CI/CD Workflow Fix** ([#2207](https://github.com/IBM/mcp-context-forge/issues/2207)) - Removed unused `workflow_dispatch` platforms input
* **Dependency Cleanup** ([#2651](https://github.com/IBM/mcp-context-forge/issues/2651)) - Removed unused runtime dependencies from pyproject.toml
* **MCP Server Dependencies** ([#2630](https://github.com/IBM/mcp-context-forge/issues/2630)) - Updated dependencies across Python, Go, and Rust MCP servers
* **Rust CI/CD** ([#2776](https://github.com/IBM/mcp-context-forge/issues/2776)) - Fixed Rust Plugins CI/CD workflow disallowed actions
* **Verbose Test Output** ([#2665](https://github.com/IBM/mcp-context-forge/issues/2665)) - Added verbose pytest output option for real-time test name visibility
* **.gitignore Cleanup** ([#2337](https://github.com/IBM/mcp-context-forge/issues/2337)) - Cleaned up redundant patterns and improved organization
* **README Rationalization** ([#2365](https://github.com/IBM/mcp-context-forge/issues/2365)) - Streamlined and reorganized project README
* **SonarQube Cleanup** ([#2367](https://github.com/IBM/mcp-context-forge/issues/2367), [#2371](https://github.com/IBM/mcp-context-forge/issues/2371), [#2372](https://github.com/IBM/mcp-context-forge/issues/2372), [#2377](https://github.com/IBM/mcp-context-forge/issues/2377), [#2382](https://github.com/IBM/mcp-context-forge/issues/2382)) - Fixed redundant ternary, removed dead code, replaced deprecated `datetime.utcnow()`, cleaned up unused imports
* **Alembic Migration CI/CD Validation** ([#2154](https://github.com/IBM/mcp-context-forge/issues/2154)) - Added CI/CD validation for Alembic migration status
* **Replace Copier with Cookiecutter** ([#2361](https://github.com/IBM/mcp-context-forge/issues/2361)) - Replaced copier with cookiecutter for template scaffolding
* **Dead Code in oauth_manager.py** ([#2368](https://github.com/IBM/mcp-context-forge/issues/2368)) - Removed dead code with identical if/else branches in oauth_manager.py
* **SonarQube Must-Fix Findings** ([#2981](https://github.com/IBM/mcp-context-forge/issues/2981)) - Fixed all must-fix SonarQube findings for type safety, async tasks, and dead code

### Documentation

* **Password Reset & Recovery Guide** ([#2543](https://github.com/IBM/mcp-context-forge/issues/2543)) - Administrator password reset and recovery guide
* **CONTRIBUTING.md Link Fix** ([#2817](https://github.com/IBM/mcp-context-forge/issues/2817)) - Fixed broken CONTRIBUTING.md link for file header management

---

## [1.0.0-BETA-2] - 2026-01-20 - Performance, Scale & Reliability

### Overview

This release delivers **massive performance improvements**, **enterprise-scale reliability**, and **production-hardening** with **222 issues resolved** (103 features, 97 bugs, 22 tasks):

- **⚡ 103 Features** - N+1 query elimination, connection pooling (PgBouncer), caching (L1/L2), Granian HTTP server, orjson serialization
- **🔧 97 Bug Fixes** - RBAC, pagination, OAuth, Admin UI, multi-tenancy, and MCP protocol compliance
- **🔐 Security Enhancements** - JWT lifecycle management, environment isolation, team membership validation
- **🏗️ Platform Expansion** - ppc64le (IBM POWER) architecture, external PostgreSQL support, Helm improvements
- **📊 Observability** - Prometheus/Grafana monitoring profile, metrics rollup optimization, detailed request logging

> **Performance Highlights**: Under sustained load testing (4000+ concurrent users), this release achieves **10x+ latency reduction** through N+1 query elimination, **50%+ connection reduction** via PgBouncer pooling, and **3x+ throughput improvement** with Granian HTTP server.

### ⚠️ Breaking Changes

#### **🐘 PostgreSQL Driver Migration: psycopg2 → psycopg3** ([#1740](https://github.com/IBM/mcp-context-forge/issues/1740), [#2142](https://github.com/IBM/mcp-context-forge/issues/2142))

**Action Required**: Update your `DATABASE_URL` connection string format.

```bash
# OLD (psycopg2) - No longer supported
DATABASE_URL=postgresql://postgres:password@localhost:5432/mcp # pragma: allowlist secret

# NEW (psycopg3) - Required format
DATABASE_URL=postgresql+psycopg://postgres:password@localhost:5432/mcp # pragma: allowlist secret
```

**Why this change?**
- **psycopg3** provides native async support, better performance, and improved connection handling
- Eliminates `psycopg2-binary` dependency issues on ARM64 and Alpine Linux
- Required for PgBouncer transaction pooling compatibility

**Migration steps:**
1. Update `DATABASE_URL` to use `postgresql+psycopg://` prefix
2. Restart the gateway - no data migration required
3. For Docker Compose users: Update your `.env` file or `docker-compose.yml`

### Added

#### **🛑 Gateway-Orchestrated Cancellation of Tool Runs** ([#1983](https://github.com/IBM/mcp-context-forge/issues/1983))
* **Configurable feature** - Control via `MCPGATEWAY_TOOL_CANCELLATION_ENABLED` (default: `true`)
  - Set to `false` to disable cancellation tracking and endpoints
  - Zero overhead when disabled - no registration, no callbacks, no endpoints
* **New `CancellationService`** - Tracks active tool executions with in-memory registry and Redis pubsub for multi-worker coordination
  - `register_run()`, `unregister_run()`, `cancel_run()`, `get_status()`, `is_registered()` methods
  - Automatic lifecycle management with `initialize()` and `shutdown()` hooks
  - Redis pubsub on `cancellation:cancel` channel for cluster-wide cancellation propagation
* **New REST API endpoints** - Gateway-authoritative cancellation control
  - `POST /cancellation/cancel` - Request cancellation with reason, broadcasts to all sessions
  - `GET /cancellation/status/{request_id}` - Query run status including cancellation state
  - RBAC protected with `admin.system_config` permission
* **Real task interruption** - Actual asyncio task cancellation, not just status marking
  - Tool executions wrapped in `asyncio.Task` with cancel callbacks
  - Handles `asyncio.CancelledError` with proper JSON-RPC error responses
  - Immediate interruption of long-running operations
* **JSON-RPC integration** - All `tools/call` requests automatically registered for cancellation
  - Pre-execution cancellation check to avoid starting cancelled tasks
  - Automatic unregistration on completion or error
  - Compatible with new authorization context (`user_email`, `token_teams`, `server_id`)
* **Session broadcasting** - `notifications/cancelled` sent to all connected MCP sessions
  - Best-effort delivery with per-session error logging
  - Allows external MCP servers to handle cancellation
* **Multi-worker support** - Production-ready for distributed deployments
  - Cancellations propagate across all workers via Redis pubsub
  - Graceful degradation if Redis unavailable (local-only cancellation)

#### **🏗️ Platform & Architecture**
* **Default Plugins in Docker Compose** ([#2364](https://github.com/IBM/mcp-context-forge/pull/2364)) - Pre-configured plugin setup in docker-compose deployments
* **ppc64le (IBM POWER) Architecture Support** ([#2205](https://github.com/IBM/mcp-context-forge/issues/2205)) - Container images now available for IBM POWER systems
* **External PostgreSQL Support** ([#1722](https://github.com/IBM/mcp-context-forge/issues/1722), [#2052](https://github.com/IBM/mcp-context-forge/issues/2052)) - CloudNativePG compatible external database hosting
* **Helm extraEnvFrom Support** ([#2047](https://github.com/IBM/mcp-context-forge/issues/2047)) - Mount secrets and configmaps as environment variables
* **Full Stack CI/CD** ([#1148](https://github.com/IBM/mcp-context-forge/issues/1148)) - Single configuration build and deployment pipeline

#### **🔐 Authentication & Security**
* **OAuth 2.0 Browser-Based SSO** ([#2022](https://github.com/IBM/mcp-context-forge/issues/2022)) - RFC 9728 compliant OAuth authentication for MCP clients
* **Microsoft EntraID Integration** ([#2054](https://github.com/IBM/mcp-context-forge/issues/2054)) - Role and group claim mapping for enterprise SSO
* **Query Parameter Authentication** ([#2195](https://github.com/IBM/mcp-context-forge/issues/2195), [#1580](https://github.com/IBM/mcp-context-forge/issues/1580)) - API key auth support via query parameters for A2A agents
* **RFC 8707 OAuth Resource Indicators** ([#2149](https://github.com/IBM/mcp-context-forge/issues/2149)) - Enables OAuth providers to return JWT tokens instead of opaque tokens
* **Configurable Password Enforcement** ([#1843](https://github.com/IBM/mcp-context-forge/issues/1843)) - Control password change requirements on login

#### **🎛️ Admin UI & Developer Experience**
* **Architecture Overview Tab** ([#1978](https://github.com/IBM/mcp-context-forge/issues/1978)) - Visual architecture diagram in Admin UI
* **Optimized Table Layouts** ([#1977](https://github.com/IBM/mcp-context-forge/issues/1977)) - Reduced horizontal scrolling for tools, prompts, and resources
* **Tool List/Spec Refresh** ([#1984](https://github.com/IBM/mcp-context-forge/issues/1984)) - Polling, API, and list_changed support for tool discovery
* **Gateway Re-discovery** ([#1910](https://github.com/IBM/mcp-context-forge/issues/1910)) - Refresh tools for already registered MCP gateways
* **Client CLI** ([#1414](https://github.com/IBM/mcp-context-forge/issues/1414)) - Command-line interface for gateway operations
* **Virtual Server Tool Naming** ([#1318](https://github.com/IBM/mcp-context-forge/issues/1318)) - Tool list in `<server_name>_<tool_name>` format
* **Form Field Validation** ([#1933](https://github.com/IBM/mcp-context-forge/issues/1933)) - Focus-out validation for improved UX

#### **📊 Observability & Metrics**
* **Execution Metrics Recording Switch** ([#1804](https://github.com/IBM/mcp-context-forge/issues/1804)) - `DB_METRICS_RECORDING_ENABLED` to disable per-operation metrics
* **Monitoring Profile** ([#1844](https://github.com/IBM/mcp-context-forge/issues/1844)) - Optional Prometheus + Grafana + exporters for load testing
* **Audit Trail Toggle** ([#1743](https://github.com/IBM/mcp-context-forge/issues/1743)) - `AUDIT_TRAIL_ENABLED` flag to disable audit logging
* **Observability Path Exclusions** ([#2068](https://github.com/IBM/mcp-context-forge/issues/2068)) - Restrict tracing to MCP/A2A endpoints

#### **⚡ Resilience & Reliability**
* **Database Startup Resilience** ([#2025](https://github.com/IBM/mcp-context-forge/issues/2025)) - Exponential backoff with jitter for database and Redis connections
* **Resilient Session Handling** ([#1766](https://github.com/IBM/mcp-context-forge/issues/1766)) - Connection pool exhaustion recovery
* **Session Persistence & Pooling** ([#975](https://github.com/IBM/mcp-context-forge/issues/975), [#1918](https://github.com/IBM/mcp-context-forge/issues/1918)) - MCP client session pooling for reduced per-request overhead
* **Session Isolation Tests** ([#1925](https://github.com/IBM/mcp-context-forge/issues/1925)) - Verification tests for MCP session pool isolation
* **MCP `_meta` Field Propagation** ([#2094](https://github.com/IBM/mcp-context-forge/issues/2094)) - Support for metadata in tool calls
* **Forced Password Change** ([#974](https://github.com/IBM/mcp-context-forge/issues/974)) - Require default password changes for production deployments

#### **🧪 Testing & Performance**
* **Rust MCP Test Server** ([#1908](https://github.com/IBM/mcp-context-forge/issues/1908)) - High-performance test server for load testing
* **Performance Test Profiling** ([#2061](https://github.com/IBM/mcp-context-forge/issues/2061)) - Guidelines and profiling for plugin performance
* **Locust Load Test Improvements** ([#1806](https://github.com/IBM/mcp-context-forge/issues/1806)) - Enhanced client performance for 4000+ concurrent users

### Changed

#### **🚀 Server Infrastructure**
* **Granian HTTP Server** ([#1695](https://github.com/IBM/mcp-context-forge/issues/1695)) - Migrated from Gunicorn to Granian for improved async performance
* **Granian Backpressure** ([#1859](https://github.com/IBM/mcp-context-forge/issues/1859)) - Overload protection for high-concurrency scenarios
* **uvicorn[standard]** ([#1699](https://github.com/IBM/mcp-context-forge/issues/1699)) - Enhanced server performance with uvloop and httptools
* **Nginx Optimization** ([#1768](https://github.com/IBM/mcp-context-forge/issues/1768), [#1719](https://github.com/IBM/mcp-context-forge/issues/1719)) - High-concurrency reverse proxy with UBI 10.x base

#### **📦 JSON Serialization**
* **orjson Migration** ([#2113](https://github.com/IBM/mcp-context-forge/issues/2113), [#1696](https://github.com/IBM/mcp-context-forge/issues/1696), [#2030](https://github.com/IBM/mcp-context-forge/issues/2030)) - Replaced stdlib json with orjson throughout codebase
* **ORJSONResponse** ([#1692](https://github.com/IBM/mcp-context-forge/issues/1692)) - Default response class for all endpoints

#### **⚡ Metrics Performance Defaults** ([#1799](https://github.com/IBM/mcp-context-forge/issues/1799))
* **Changed default behavior** - Raw metrics now deleted after hourly rollups exist (1 hour retention)
  - `METRICS_DELETE_RAW_AFTER_ROLLUP`: `false` → `true`
  - `METRICS_DELETE_RAW_AFTER_ROLLUP_DAYS` → `METRICS_DELETE_RAW_AFTER_ROLLUP_HOURS` (units now hours)
  - `METRICS_DELETE_RAW_AFTER_ROLLUP_HOURS`: `168` → `1`
  - `METRICS_ROLLUP_LATE_DATA_HOURS`: `4` → `1`
  - `METRICS_CLEANUP_INTERVAL_HOURS`: `24` → `1`
  - `METRICS_RETENTION_DAYS`: `30` → `7`
* **Rationale**: Prevents unbounded table growth under sustained load while preserving analytics in hourly rollups
* **Opt-out**: Set `METRICS_DELETE_RAW_AFTER_ROLLUP=false` to preserve previous behavior

#### **🔄 Redis & Caching**
* **Hiredis Parser** ([#1702](https://github.com/IBM/mcp-context-forge/issues/1702)) - Default Redis parser with fallback option for improved performance
* **Async Redis Client** ([#1661](https://github.com/IBM/mcp-context-forge/issues/1661)) - Shared async Redis client factory with atomic lock release
* **Distributed Cache** ([#1680](https://github.com/IBM/mcp-context-forge/issues/1680)) - Registry and admin cache with L1 (memory) + L2 (Redis) layers

#### **📝 Logging & Observability**
* **Logging Consistency** ([#1657](https://github.com/IBM/mcp-context-forge/issues/1657), [#1850](https://github.com/IBM/mcp-context-forge/issues/1850)) - Consistent component names in structured logs
* **Reduced Logging Overhead** ([#2084](https://github.com/IBM/mcp-context-forge/issues/2084), [#1837](https://github.com/IBM/mcp-context-forge/issues/1837)) - Avoid eager f-string evaluation in hot paths
* **Request Logging CPU** ([#1808](https://github.com/IBM/mcp-context-forge/issues/1808)) - Reduced CPU cost of detailed request logging

### Deprecated

#### **🔌 Federation Auto-Discovery & Forwarding Services** ([#1912](https://github.com/IBM/mcp-context-forge/issues/1912))
* **Removed `DiscoveryService`** - mDNS/Zeroconf auto-discovery is no longer supported
* **Removed `ForwardingService`** - Functionality consolidated into `ToolService` with improved OAuth, plugin, and SSE support
* **Deprecated environment variables:**
  - `FEDERATION_ENABLED` - No longer used
  - `FEDERATION_DISCOVERY` - No longer used
  - `FEDERATION_PEERS` - No longer used
  - `FEDERATION_SYNC_INTERVAL` - No longer used
* **Retained:** `FEDERATION_TIMEOUT` for gateway request timeouts
* **Unaffected:** Gateway peer management via `/gateways` REST API remains fully functional

### Fixed

#### **🔐 Authentication & Authorization**
* **CORS Preflight on /mcp** ([#2152](https://github.com/IBM/mcp-context-forge/issues/2152)) - OPTIONS requests no longer return 401
* **OAuth Opaque Tokens** ([#2149](https://github.com/IBM/mcp-context-forge/issues/2149)) - Fixed JWT verification failures with opaque tokens
* **JWT Audience Validation** ([#1792](https://github.com/IBM/mcp-context-forge/issues/1792)) - `JWT_AUDIENCE_VERIFICATION=false` now properly disables issuer validation
* **Basic Auth & API Key A2A** ([#2002](https://github.com/IBM/mcp-context-forge/issues/2002)) - Fixed authentication for A2A agents
* **Non-admin API Tokens** ([#1501](https://github.com/IBM/mcp-context-forge/issues/1501)) - Non-admin users can now create API tokens
* **Password Change Flag** ([#1842](https://github.com/IBM/mcp-context-forge/issues/1842), [#1914](https://github.com/IBM/mcp-context-forge/issues/1914)) - API password change now clears `password_change_required`
* **Login 500 on Password Change** ([#1653](https://github.com/IBM/mcp-context-forge/issues/1653)) - Fixed 500 error when password change is required
* **email_auth HTTPException** ([#1841](https://github.com/IBM/mcp-context-forge/issues/1841)) - Router no longer swallows exceptions returning 500

#### **👥 Multi-Tenancy & RBAC**
* **team_id in RBAC** ([#2183](https://github.com/IBM/mcp-context-forge/issues/2183)) - Fixed `team_id` being None for non-admin gateway list calls
* **HTMX Team Filters** ([#1966](https://github.com/IBM/mcp-context-forge/issues/1966)) - Partial endpoints now respect team_id filters
* **A2A Agent Team ID** ([#1956](https://github.com/IBM/mcp-context-forge/issues/1956)) - New A2A agent tools include team ID
* **Tool Visibility** ([#1582](https://github.com/IBM/mcp-context-forge/issues/1582), [#1915](https://github.com/IBM/mcp-context-forge/issues/1915)) - Tools now honor gateway visibility settings
* **Resource Visibility** ([#1497](https://github.com/IBM/mcp-context-forge/issues/1497)) - Toggling resource visibility no longer hides it
* **Team Add Member** ([#1644](https://github.com/IBM/mcp-context-forge/issues/1644)) - Team owners can add members without `teams.write` permission
* **User Creation is_admin** ([#1643](https://github.com/IBM/mcp-context-forge/issues/1643)) - POST /admin/users now respects `is_admin` flag
* **team_id Dict Parsing** ([#1486](https://github.com/IBM/mcp-context-forge/issues/1486)) - Handle team_id as dict in token claims

#### **📊 Admin UI**
* **Pagination** ([#2108](https://github.com/IBM/mcp-context-forge/issues/2108)) - Fixed broken pagination on Admin UI tables
* **Show Inactive Toggle** ([#2080](https://github.com/IBM/mcp-context-forge/issues/2080), [#2111](https://github.com/IBM/mcp-context-forge/issues/2111)) - Toggle now updates tables correctly
* **Action Buttons Scroll** ([#2077](https://github.com/IBM/mcp-context-forge/issues/2077)) - Buttons no longer hidden by horizontal scroll
* **Button Clutter** ([#2073](https://github.com/IBM/mcp-context-forge/issues/2073)) - Cleaned up MCP Servers table action column
* **Add Server Button** ([#2072](https://github.com/IBM/mcp-context-forge/issues/2072)) - Consistent "Add Server" behavior in MCP Registry
* **Metrics Tables Readability** ([#2058](https://github.com/IBM/mcp-context-forge/issues/2058)) - Improved advanced metrics table display
* **Token Usage Stats** ([#2031](https://github.com/IBM/mcp-context-forge/issues/2031)) - Fixed always null/zero token usage statistics
* **LLM Chat Server Status** ([#1707](https://github.com/IBM/mcp-context-forge/issues/1707)) - Servers no longer incorrectly tagged as inactive
* **SSE Stream Timeout** ([#1948](https://github.com/IBM/mcp-context-forge/issues/1948)) - Admin events stream no longer times out when idle
* **Form Field Focus** ([#1916](https://github.com/IBM/mcp-context-forge/issues/1916)) - Required fields no longer trap focus
* **Input Cursors** ([#1463](https://github.com/IBM/mcp-context-forge/issues/1463)) - Cursors now display in text fields
* **Token Validity** ([#1742](https://github.com/IBM/mcp-context-forge/issues/1742)) - Token creation respects selected validity period
* **Chart.js Canvas Reuse** ([#1788](https://github.com/IBM/mcp-context-forge/issues/1788)) - Fixed graphs disappearing with canvas error
* **Resource Fullscreen** ([#1787](https://github.com/IBM/mcp-context-forge/issues/1787)) - Fullscreen mode in resource test no longer vanishes
* **initializeSearchInputs** ([#2121](https://github.com/IBM/mcp-context-forge/issues/2121)) - Fixed recurrent initialization calls
* **Export Config Button** ([#2362](https://github.com/IBM/mcp-context-forge/issues/2362), [#2363](https://github.com/IBM/mcp-context-forge/pull/2363)) - Restored missing Export Config button in Virtual Servers table
* **Pagination URL Parameters** ([#2213](https://github.com/IBM/mcp-context-forge/issues/2213), [#2214](https://github.com/IBM/mcp-context-forge/pull/2214)) - Fixed query parameter mixing across different tables

#### **🔧 MCP Protocol & Tools**
* **tools/list Limit** ([#1937](https://github.com/IBM/mcp-context-forge/issues/1937), [#1664](https://github.com/IBM/mcp-context-forge/issues/1664)) - Returns all registered tools, not just ~50
* **REST Stale Visibility** ([#2018](https://github.com/IBM/mcp-context-forge/issues/2018)) - Tool visibility updates reflected immediately
* **Prompt Namespacing** ([#1762](https://github.com/IBM/mcp-context-forge/issues/1762)) - Proper name/ID resolution matching tool behavior
* **LLM Settings** ([#1725](https://github.com/IBM/mcp-context-forge/issues/1725)) - Support for provider-specific configuration parameters
* **Virtual Server LangChain** ([#1508](https://github.com/IBM/mcp-context-forge/issues/1508)) - Fixed tool invocation with LangChain clients
* **Claude Desktop Types** ([#1357](https://github.com/IBM/mcp-context-forge/issues/1357)) - Fixed invalid type responses for Claude Desktop
* **Deeply Nested Schemas** ([#1875](https://github.com/IBM/mcp-context-forge/issues/1875)) - Tool import works with deep JSON schemas
* **Text Response REST** ([#1576](https://github.com/IBM/mcp-context-forge/issues/1576)) - REST API with text-based responses now works
* **ExceptionGroup Unwrap** ([#1902](https://github.com/IBM/mcp-context-forge/issues/1902)) - Tool invocation errors show root cause
* **A2A Agent Test** ([#840](https://github.com/IBM/mcp-context-forge/issues/840)) - Fixed A2A agent test functionality
* **Tool Schema Validation** ([#2322](https://github.com/IBM/mcp-context-forge/issues/2322), [#2341](https://github.com/IBM/mcp-context-forge/issues/2341), [#2342](https://github.com/IBM/mcp-context-forge/pull/2342)) - Improved schema validation for broader MCP server compatibility

#### **🗄️ Database & Sessions**
* **Session State Leakage** ([#2055](https://github.com/IBM/mcp-context-forge/issues/2055)) - MCP session pool now isolates state between users
* **Entity Parsing Failure** ([#2172](https://github.com/IBM/mcp-context-forge/issues/2172)) - Single entity parsing failure no longer stops listing
* **Inactive Transaction Cleanup** ([#2352](https://github.com/IBM/mcp-context-forge/issues/2352), [#2351](https://github.com/IBM/mcp-context-forge/pull/2351)) - Guard against inactive transaction during async cleanup
* **Idle-in-Transaction** ([#1885](https://github.com/IBM/mcp-context-forge/issues/1885), [#1934](https://github.com/IBM/mcp-context-forge/issues/1934)) - Fixed connections stuck in transaction under load
* **PgBouncer Timeout** ([#1877](https://github.com/IBM/mcp-context-forge/issues/1877)) - Client idle timeout errors recognized as disconnects
* **User Deletion FK** ([#1663](https://github.com/IBM/mcp-context-forge/issues/1663)) - Fixed foreign key constraint on `email_team_member_history`
* **Transaction Rollbacks** ([#1108](https://github.com/IBM/mcp-context-forge/issues/1108)) - Fixed high rollback rate with PostgreSQL
* **Existing Postgres DB** ([#1465](https://github.com/IBM/mcp-context-forge/issues/1465)) - Gateway now builds with existing databases
* **Alembic Migrations** ([#2096](https://github.com/IBM/mcp-context-forge/issues/2096)) - Fixed incorrect migration placement and history

#### **🐳 Deployment & Infrastructure**
* **ARM64 Support** ([#1913](https://github.com/IBM/mcp-context-forge/issues/1913), [#1581](https://github.com/IBM/mcp-context-forge/issues/1581)) - Fixed broken ARM64 and Apple Silicon compatibility
* **Docker nginx Volume** ([#2134](https://github.com/IBM/mcp-context-forge/issues/2134)) - Fixed volume mount conflicts with Dockerfile COPY
* **Helm Pod Restart** ([#1423](https://github.com/IBM/mcp-context-forge/issues/1423)) - Fixed deployment causing pod restarts
* **Docker Start Error** ([#1526](https://github.com/IBM/mcp-context-forge/issues/1526)) - Fixed startup errors in Docker
* **External Plugin Start** ([#1633](https://github.com/IBM/mcp-context-forge/issues/1633)) - External plugins now start automatically
* **DATABASE_URL Encoding** ([#1533](https://github.com/IBM/mcp-context-forge/issues/1533)) - Fixed configparser interpolation error with encoded URLs
* **PassThrough Headers** ([#1530](https://github.com/IBM/mcp-context-forge/issues/1530)) - Environment variable configuration now works
* **Settings Parsing** ([#1415](https://github.com/IBM/mcp-context-forge/issues/1415)) - Fixed `observability_exclude_paths` Pydantic parsing
* **Native Plugin Issues** ([#2103](https://github.com/IBM/mcp-context-forge/issues/2103)) - Fixed issues in several native plugins

#### **🌐 Gateway & Federation**
* **Gateway Registration** ([#1047](https://github.com/IBM/mcp-context-forge/issues/1047), [#1440](https://github.com/IBM/mcp-context-forge/issues/1440)) - Fixed MCP Server and remote gateway registration
* **Self-Signed HTTPS** ([#1539](https://github.com/IBM/mcp-context-forge/issues/1539)) - HTTPS MCP servers with self-signed certificates now work
* **Spring MCP OOM** ([#1549](https://github.com/IBM/mcp-context-forge/issues/1549)) - Fixed JVM OutOfMemoryError with Spring MCP Server

### Security

* **LLM Guard: Safe Expression Evaluator** ([#2156](https://github.com/IBM/mcp-context-forge/issues/2156), [#2180](https://github.com/IBM/mcp-context-forge/pull/2180)) - Replaced unsafe code execution with a safe AST-based evaluator in LLM Guard plugin
* **LLM Guard: Safe Serialization** ([#2156](https://github.com/IBM/mcp-context-forge/issues/2156), [#2179](https://github.com/IBM/mcp-context-forge/pull/2179)) - Switched to orjson for secure cache serialization in LLM Guard plugin
* **Environment Isolation Warnings** ([#2141](https://github.com/IBM/mcp-context-forge/issues/2141)) - Optional environment claim validation with warnings
* **REQUIRE_USER_IN_DB** ([#2128](https://github.com/IBM/mcp-context-forge/issues/2128)) - Configuration option to require users exist in database
* **JWT Lifecycle Management** ([#2127](https://github.com/IBM/mcp-context-forge/issues/2127)) - Enhanced token lifecycle with revocation and refresh
* **MCP Team Validation** ([#2125](https://github.com/IBM/mcp-context-forge/issues/2125)) - Authentication controls and team membership validation

### Performance

#### **🗄️ Database Query Optimization**
* **N+1 Query Elimination** ([#1609](https://github.com/IBM/mcp-context-forge/issues/1609), [#1879](https://github.com/IBM/mcp-context-forge/issues/1879), [#1880](https://github.com/IBM/mcp-context-forge/issues/1880), [#1883](https://github.com/IBM/mcp-context-forge/issues/1883), [#1962](https://github.com/IBM/mcp-context-forge/issues/1962), [#1964](https://github.com/IBM/mcp-context-forge/issues/1964), [#1994](https://github.com/IBM/mcp-context-forge/issues/1994)) - Fixed N+1 queries in list_tools, list_prompts, list_servers, list_agents, gateway sync, and single-entity retrieval
* **Database Indexing** ([#1353](https://github.com/IBM/mcp-context-forge/issues/1353), [#1893](https://github.com/IBM/mcp-context-forge/issues/1893)) - Optimized indexes including partial index for team member counts
* **Duplicate COUNT Queries** ([#1684](https://github.com/IBM/mcp-context-forge/issues/1684)) - Eliminated redundant count queries
* **Batch Operations** ([#1674](https://github.com/IBM/mcp-context-forge/issues/1674), [#1686](https://github.com/IBM/mcp-context-forge/issues/1686), [#1727](https://github.com/IBM/mcp-context-forge/issues/1727)) - Bulk insert for imports, batch team membership queries, batch exports
* **SQL Aggregations** ([#1756](https://github.com/IBM/mcp-context-forge/issues/1756), [#1764](https://github.com/IBM/mcp-context-forge/issues/1764), [#1810](https://github.com/IBM/mcp-context-forge/issues/1810), [#1817](https://github.com/IBM/mcp-context-forge/issues/1817)) - Moved percentile calculations to SQL for log aggregation, observability, metrics rollup, and admin views
* **SELECT FOR UPDATE** ([#1641](https://github.com/IBM/mcp-context-forge/issues/1641)) - Prevent race conditions under high concurrency
* **FOR UPDATE Lock Contention** ([#2355](https://github.com/IBM/mcp-context-forge/issues/2355), [#2359](https://github.com/IBM/mcp-context-forge/pull/2359)) - Fixed high-load performance degradation and CPU spin loops caused by lock contention
* **Bulk UPDATE** ([#1760](https://github.com/IBM/mcp-context-forge/issues/1760)) - Token cleanup uses bulk operations

#### **🔗 Connection Pooling**
* **PgBouncer Integration** ([#1750](https://github.com/IBM/mcp-context-forge/issues/1750), [#1753](https://github.com/IBM/mcp-context-forge/issues/1753)) - Connection pooling for Docker Compose and Helm deployments
* **PostgreSQL Read Replicas** ([#1861](https://github.com/IBM/mcp-context-forge/issues/1861)) - Support for horizontal scaling with read replicas
* **HTTP Client Pool** ([#1676](https://github.com/IBM/mcp-context-forge/issues/1676), [#1897](https://github.com/IBM/mcp-context-forge/issues/1897)) - Configurable httpx connection limits preventing exhaustion
* **DB Connection Exhaustion** ([#1706](https://github.com/IBM/mcp-context-forge/issues/1706)) - Sessions released during upstream HTTP calls
* **Session Handling** ([#1732](https://github.com/IBM/mcp-context-forge/issues/1732), [#1770](https://github.com/IBM/mcp-context-forge/issues/1770)) - Fixed rollback rate and unnecessary close without commit
* **Health Check Commits** ([#1996](https://github.com/IBM/mcp-context-forge/issues/1996)) - Explicit commits release PgBouncer connections

#### **💾 Caching**
* **L1/L2 Auth Cache** ([#1881](https://github.com/IBM/mcp-context-forge/issues/1881)) - Check in-memory cache before Redis
* **JWT Verification Cache** ([#1677](https://github.com/IBM/mcp-context-forge/issues/1677)) - Cache token verification results
* **Tool Lookup Cache** ([#1940](https://github.com/IBM/mcp-context-forge/issues/1940)) - L1 memory + L2 Redis for tool lookups by name
* **Team Membership Cache** ([#1773](https://github.com/IBM/mcp-context-forge/issues/1773), [#1888](https://github.com/IBM/mcp-context-forge/issues/1888)) - Cached `get_user_teams()` and token scoping validation
* **GlobalConfig Cache** ([#1715](https://github.com/IBM/mcp-context-forge/issues/1715)) - In-memory cache for configuration lookups
* **Top Metrics Cache** ([#1737](https://github.com/IBM/mcp-context-forge/issues/1737)) - Prevent full table scans for `get_top_*` methods
* **Jinja Template Cache** ([#1814](https://github.com/IBM/mcp-context-forge/issues/1814)) - Compiled templates for prompt rendering
* **jq Filter Cache** ([#1813](https://github.com/IBM/mcp-context-forge/issues/1813)) - Cached filter compilation in `extract_using_jq`
* **JSONPath Cache** ([#1812](https://github.com/IBM/mcp-context-forge/issues/1812)) - Cached parsing for jsonpath_modifier and mappings
* **Resource URI Cache** ([#1811](https://github.com/IBM/mcp-context-forge/issues/1811)) - Cached regex/parse for URI templates
* **JSON Schema Cache** ([#1809](https://github.com/IBM/mcp-context-forge/issues/1809)) - Cached validators for tool output validation
* **Crypto Key Cache** ([#1831](https://github.com/IBM/mcp-context-forge/issues/1831)) - Cached auth/crypto key material and derived objects
* **Admin Page Cache** ([#1946](https://github.com/IBM/mcp-context-forge/issues/1946)) - Nginx caching with multi-tenant isolation
* **Template Auto-Reload** ([#1944](https://github.com/IBM/mcp-context-forge/issues/1944)) - `TEMPLATES_AUTO_RELOAD` setting for production

#### **⚡ Transport & Protocol**
* **Async I/O** ([#2164](https://github.com/IBM/mcp-context-forge/issues/2164)) - Replaced blocking calls with async in async functions
* **SSE Serialization** ([#1838](https://github.com/IBM/mcp-context-forge/issues/1838)) - Avoid bytes→str decode overhead
* **Transport Micro-Optimizations** ([#1832](https://github.com/IBM/mcp-context-forge/issues/1832)) - Streamable regex and stdio send improvements
* **SSE Keepalives** ([#1828](https://github.com/IBM/mcp-context-forge/issues/1828)) - Avoid TimeoutError control flow
* **HTTP Replay** ([#1827](https://github.com/IBM/mcp-context-forge/issues/1827)) - Optimize streamable HTTP replay without full deque scans
* **MCP Health Check** ([#2033](https://github.com/IBM/mcp-context-forge/issues/2033), [#1691](https://github.com/IBM/mcp-context-forge/issues/1691)) - Lightweight ping replaces blocking session health check

#### **🔌 Plugin Framework**
* **Plugin Manager Init** ([#2010](https://github.com/IBM/mcp-context-forge/issues/2010)) - Initialize once per worker, not per request
* **Plugin Logging** ([#2084](https://github.com/IBM/mcp-context-forge/issues/2084), [#2064](https://github.com/IBM/mcp-context-forge/issues/2064)) - Removed logging overhead and exc_info from critical path
* **Hook Execution** ([#1678](https://github.com/IBM/mcp-context-forge/issues/1678)) - Optimized plugin hook execution path
* **has_hooks_for** ([#1777](https://github.com/IBM/mcp-context-forge/issues/1777), [#1778](https://github.com/IBM/mcp-context-forge/issues/1778)) - Skip hook invocation when no hooks registered
* **Memory Optimization** ([#1608](https://github.com/IBM/mcp-context-forge/issues/1608)) - Copy-on-write for context state
* **OPA Plugin Async** ([#1931](https://github.com/IBM/mcp-context-forge/issues/1931)) - Replaced synchronous requests with async httpx
* **aiohttp Singleton** ([#1929](https://github.com/IBM/mcp-context-forge/issues/1929)) - Shared ClientSession for DCR and OAuth services
* **OAuth/DCR Pooling** ([#1987](https://github.com/IBM/mcp-context-forge/issues/1987)) - Connection pooling effective across requests

#### **📊 Metrics & Observability**
* **Metrics Table Growth** ([#1799](https://github.com/IBM/mcp-context-forge/issues/1799)) - Fixed unbounded growth under sustained load
* **Metrics Cleanup/Rollup** ([#1735](https://github.com/IBM/mcp-context-forge/issues/1735)) - Long-term performance with hourly rollups
* **Metrics Aggregation** ([#1734](https://github.com/IBM/mcp-context-forge/issues/1734)) - Optimized aggregation to prevent degradation
* **Buffered Metrics Writes** ([#1714](https://github.com/IBM/mcp-context-forge/issues/1714)) - Skip metrics on list endpoints
* **Double Token Scoping** ([#2160](https://github.com/IBM/mcp-context-forge/issues/2160)) - Fixed duplicate scoping for /mcp requests with email_auth
* **execution_count N+1** ([#1891](https://github.com/IBM/mcp-context-forge/issues/1891)) - Property no longer loads all metrics into memory
* **psutil Throttling** ([#1820](https://github.com/IBM/mcp-context-forge/issues/1820)) - Throttled net_connections in system metrics

#### **🔧 Middleware & Auth**
* **Middleware Chain** ([#1683](https://github.com/IBM/mcp-context-forge/issues/1683)) - Optimized execution path
* **Double JWT Decode** ([#1815](https://github.com/IBM/mcp-context-forge/issues/1815)) - Avoid duplicate decode and per-request config validation
* **Token Scoping Regex** ([#1816](https://github.com/IBM/mcp-context-forge/issues/1816)) - Precompiled patterns and permission maps
* **Auth Decoding Skip** ([#1758](https://github.com/IBM/mcp-context-forge/issues/1758)) - Skip on tool list endpoints
* **Header Mapping** ([#1829](https://github.com/IBM/mcp-context-forge/issues/1829)) - Optimized extraction avoiding nested scans
* **Session Middleware** ([#1887](https://github.com/IBM/mcp-context-forge/issues/1887)) - Combined double DB sessions in token_scoping

#### **⚙️ Core Optimizations**
* **Precompiled Regex** ([#1819](https://github.com/IBM/mcp-context-forge/issues/1819), [#1830](https://github.com/IBM/mcp-context-forge/issues/1830)) - DB query logging normalization and validation paths
* **LRU Cache Eviction** ([#1614](https://github.com/IBM/mcp-context-forge/issues/1614)) - O(n) → O(1) optimization
* **Stream Parser Buffer** ([#1613](https://github.com/IBM/mcp-context-forge/issues/1613)) - O(n²) → O(n) buffer management
* **Performance Tracker** ([#1610](https://github.com/IBM/mcp-context-forge/issues/1610), [#1757](https://github.com/IBM/mcp-context-forge/issues/1757)) - O(n) → O(1) buffer management and percentile calculation
* **ResourceCache Cleanup** ([#1818](https://github.com/IBM/mcp-context-forge/issues/1818)) - Avoid full scan in cleanup loop
* **Log Search Windows** ([#1826](https://github.com/IBM/mcp-context-forge/issues/1826)) - Avoid per-window recomputation
* **Startup Slug Refresh** ([#1611](https://github.com/IBM/mcp-context-forge/issues/1611)) - Batch processing optimization
* **JSON Encoding** ([#1615](https://github.com/IBM/mcp-context-forge/issues/1615)) - Eliminated redundant encoding in session registry
* **Session Cleanup** ([#1616](https://github.com/IBM/mcp-context-forge/issues/1616)) - Parallelized with asyncio.gather()
* **Session Registry Polling** ([#1675](https://github.com/IBM/mcp-context-forge/issues/1675)) - Reduced database polling overhead
* **httpx Client Churn** ([#1731](https://github.com/IBM/mcp-context-forge/issues/1731)) - Fixed memory pressure under load
* **Admin Dashboard Queries** ([#1687](https://github.com/IBM/mcp-context-forge/issues/1687)) - Optimized Admin UI dashboard
* **Logging CPU Optimization** ([#1865](https://github.com/IBM/mcp-context-forge/issues/1865), [#2170](https://github.com/IBM/mcp-context-forge/pull/2170)) - Reduced CPU overhead in logging hot paths

### Chores

* **Multi-Arch CI** ([#2209](https://github.com/IBM/mcp-context-forge/issues/2209)) - Build non-amd64 architectures only on main branch
* **Containerfile User** ([#2190](https://github.com/IBM/mcp-context-forge/issues/2190)) - Replace echo /etc/passwd with useradd
* **Code Quality** ([#2166](https://github.com/IBM/mcp-context-forge/issues/2166)) - Fix regex empty match and clean up docstring examples
* **Plugin Template** ([#1606](https://github.com/IBM/mcp-context-forge/issues/1606)) - Updated MCP runtime in plugins template

## [1.0.0-BETA-1] - 2025-12-16 - Multi-Architecture Containers, gRPC Translation, Performance & Security Enhancements

### Overview

This release marks the first beta milestone toward 1.0.0 GA, delivering **multi-architecture container support**, **gRPC-to-MCP protocol translation**, **air-gapped deployment capabilities**, and **significant performance improvements** with **84 issues resolved**:

- **🏗️ Multi-Architecture Containers** - ARM64 and s390x architecture support for broader deployment options
- **🔌 gRPC-to-MCP Translation** - Experimental gRPC service interface for MCP protocol operations
- **🌐 Air-Gapped Deployment** - Bundled frontend assets for fully offline/disconnected environments
- **⚡ Performance Improvements** - Concurrent health checks and N+1 query optimizations reducing gateway operations latency by 10x+
- **🔐 Security Enhancements** - Password expiration policies, one-time authentication, and input validation
- **🛠️ Developer Experience** - Performance benchmarking framework, test resource buttons, and improved bulk import feedback
- **🗄️ Database Support** - Enhanced MariaDB documentation and testing

### 🎉 Announcements

#### **🖥️ ContextForge Desktop App**
We're excited to announce the **ContextForge Desktop** application - a native desktop client for managing MCP servers and gateways:
- **Repository:** [contextforge-org/contextforge-desktop](https://github.com/contextforge-org/contextforge-desktop)
- Cross-platform support (Windows, macOS, Linux)
- Visual MCP server management and monitoring
- Integrated gateway configuration

#### **⌨️ ContextForge CLI**
A new command-line interface for ContextForge operations:
- **Repository:** [contextforge-org/contextforge-cli](https://github.com/contextforge-org/contextforge-cli)
- Scriptable MCP server and gateway management
- CI/CD integration support
- Configuration export/import utilities

#### **🏢 New ContextForge Organization**
We've established the [contextforge-org](https://github.com/contextforge-org) GitHub organization to host the growing ContextForge ecosystem. In upcoming releases, several components will migrate to this organization:
- Plugins
- MCP Servers
- Agent runtimes
- Desktop and CLI tools

> **Note:** The main gateway repository remains at [IBM/mcp-context-forge](https://github.com/IBM/mcp-context-forge).

### Added

#### **🏗️ Multi-Architecture Container Support** ([#80](https://github.com/IBM/mcp-context-forge/issues/80), [#1138](https://github.com/IBM/mcp-context-forge/issues/1138))
* **ARM64 Support** - Container images now available for ARM64 architecture (Apple Silicon, AWS Graviton)
* **s390x Support** - IBM Z/LinuxONE architecture support for enterprise mainframe deployments
* **Multi-Platform Builds** - Automated CI/CD pipeline produces `linux/amd64`, `linux/arm64`, and `linux/s390x` images

#### **🔌 gRPC-to-MCP Protocol Translation** ([#1171](https://github.com/IBM/mcp-context-forge/issues/1171))
* **Experimental gRPC Service** - New gRPC interface for MCP protocol operations
  - Tool listing, discovery, and invocation via gRPC
  - Resource and prompt management endpoints
  - Server health and capability queries
* **Protocol Buffers** - Well-defined `.proto` schemas for type-safe client generation
* **Optional Dependency** - Install with `pip install mcp-contextforge-gateway[grpc]`

#### **🌐 Air-Gapped Environment Support** ([#932](https://github.com/IBM/mcp-context-forge/issues/932))
* **Bundled Frontend Assets** - Admin UI assets are packaged for offline/container use
* **Offline Deployment** - No external network requests required for Admin UI

#### **🔐 Password Expiration & Security** ([#1282](https://github.com/IBM/mcp-context-forge/issues/1282), [#1387](https://github.com/IBM/mcp-context-forge/issues/1387))
* **Configurable Password Expiration** - Set password validity periods via `PASSWORD_EXPIRY_DAYS`
* **Forced Password Change** - Users prompted to change expired passwords on login
* **One-Time Authentication Mode** - Support for WXO integration with single-use auth tokens
* **Multiple Gateway Registrations** - Allow same gateway URL with different authentication contexts ([#1392](https://github.com/IBM/mcp-context-forge/issues/1392))

#### **🧪 Performance Testing Framework** ([#1203](https://github.com/IBM/mcp-context-forge/issues/1203), [#1219](https://github.com/IBM/mcp-context-forge/issues/1219))
* **Benchmarking Framework** - Comprehensive performance testing infrastructure
* **Benchmark MCP Server** - Dedicated server for load testing and performance analysis
* **N+1 Query Detection** - Automated tests to catch database query performance regressions

#### **📦 Sample MCP Servers**
* **Go System Monitor Server** ([#898](https://github.com/IBM/mcp-context-forge/issues/898)) - Reference implementation in Go for system monitoring

#### **🛠️ Developer Experience Improvements**
* **Test Button for Resources** ([#1560](https://github.com/IBM/mcp-context-forge/issues/1560)) - Quick resource testing from Admin UI
* **Tool Tag Structure** ([#1442](https://github.com/IBM/mcp-context-forge/issues/1442)) - Enhanced tag structure with metadata support (objects instead of strings)
* **Authentication Plugin Architecture** ([#1019](https://github.com/IBM/mcp-context-forge/issues/1019)) - Extensible authentication through plugin system
* **Bulk Import Feedback** ([#806](https://github.com/IBM/mcp-context-forge/issues/806)) - Improved error messages and registration feedback in UI

### Fixed

#### **⚡ Performance Fixes**
* **Concurrent Health Checks** ([#1522](https://github.com/IBM/mcp-context-forge/issues/1522)) - Gateway health checks now run in parallel instead of sequentially, reducing latency from O(n) to O(1)
* **N+1 Query Elimination** ([#1523](https://github.com/IBM/mcp-context-forge/issues/1523)) - Major performance fix for gateway/tool/server services, reducing database queries by 90%+ in multi-gateway scenarios

#### **🐛 Bug Fixes**
* **Gateway Status Updates** ([#464](https://github.com/IBM/mcp-context-forge/issues/464)) - MCP Server "Active" status now properly updates when servers shutdown
* **Resource Listing** ([#1259](https://github.com/IBM/mcp-context-forge/issues/1259)) - Fixed MCP resources not appearing in listings
* **StreamableHTTP Redirects** ([#1280](https://github.com/IBM/mcp-context-forge/issues/1280)) - Proper redirect handling in gateway URL validation
* **Tool Schema team_id** ([#1395](https://github.com/IBM/mcp-context-forge/issues/1395)) - Team ID now correctly applied in tool schemas
* **Virtual Server Structured Content** ([#1406](https://github.com/IBM/mcp-context-forge/issues/1406)) - Fixed missing structured content in Streamable HTTP responses
* **One-Time Auth Gateway Registration** ([#1448](https://github.com/IBM/mcp-context-forge/issues/1448)) - Multiple gateways with same URL now supported with one-time auth
* **SSL Key Passphrase** ([#1577](https://github.com/IBM/mcp-context-forge/issues/1577)) - Support for passphrase-protected SSL keys in HTTPS configuration

### Security

* **Input Validation & Output Sanitization** ([#221](https://github.com/IBM/mcp-context-forge/issues/221)) - Gateway-level input validation to prevent path traversal and injection attacks

### Changed

#### **🗄️ Database Support**
* **MariaDB Documentation** ([#288](https://github.com/IBM/mcp-context-forge/issues/288)) - Comprehensive MariaDB testing, documentation, and CI/CD integration

---

## [0.9.0] - 2025-11-09 - REST Passthrough, Ed25519 Certificate Signing, Multi-Tenancy Fixes & Platform Enhancements

### Overview

This release delivers **Ed25519 Certificate Signing**, **REST API Passthrough Capabilities**, **API & UI Pagination**, **Multi-Tenancy Bug Fixes**, and **Platform Enhancements** with **60+ issues resolved** and **50+ PRs merged**, bringing significant improvements across security, observability, and developer experience:

- **📄 REST API & UI Pagination** - Comprehensive pagination support for all admin endpoints with HTMX-based UI and performance testing up to 10K records
- **🔌 REST Passthrough API Fields** - Comprehensive REST tool configuration with query/header mapping, timeouts, and plugin chains
- **🔐 Multi-Tenancy & RBAC Fixes** - Critical bug fixes for team management, API tokens, and resource access control
- **🛠️ Developer Experience** - Support bundle generation, LLM chat interface, system metrics, and performance testing
- **🔒 Security Enhancements** - Plugin mTLS support, CSP headers, cookie scope fixes, and RBAC vulnerability patches
- **🌐 Platform Support** - s390x architecture support, multiple StreamableHTTP content, and MCP tool output schema
- **🧪 Quality & Testing** - Complete build pipeline verification, enhanced linting, mutation testing, and fuzzing
- **⚡ Performance Optimizations** - Response compression middleware (Brotli, Zstd, GZip) reducing bandwidth by 30-70% + orjson JSON serialization providing 5-6x faster JSON encoding
- **🦀 Rust Plugin Framework** - Optional Rust-accelerated plugins with 5-100x performance improvements
- **💻 Admin UI** - Quality of life improvements for admins when managing MCP servers
- **🗄️ Enhanced Database Support** - Complete MariaDB/MySQL documentation, migration guides, and observability metrics

### ⚠️ BREAKING CHANGES

#### **🗄️ PostgreSQL 17 → 18 Upgrade Required**

**Docker Compose users must run the upgrade utility before starting the stack.**

The default PostgreSQL image has been upgraded from version 17 to 18. This is a **major version upgrade** that requires a one-time data migration using `pg_upgrade`.

**Migration Steps:**

1. **Stop your existing stack:**
   ```bash
   docker compose down
   ```

2. **Run the automated upgrade utility:**
   ```bash
   make compose-upgrade-pg18
   ```

   This will:
   - Prompt for confirmation (⚠️ **backup recommended**)
   - Run `pg_upgrade` to migrate data from Postgres 17 → 18
   - Automatically copy `pg_hba.conf` to preserve network access settings
   - Create a new `pgdata18` volume with upgraded data

3. **Start the upgraded stack:**
   ```bash
   make compose-up
   ```

4. **(Optional) Run maintenance commands** to update statistics:
   ```bash
   docker compose exec postgres /usr/lib/postgresql/18/bin/vacuumdb --all --analyze-in-stages --missing-stats-only -U postgres
   docker compose exec postgres /usr/lib/postgresql/18/bin/vacuumdb --all --analyze-only -U postgres
   ```

5. **Verify the upgrade:**
   ```bash
   docker compose exec postgres psql -U postgres -c 'SELECT version();'
   # Should show: PostgreSQL 18.x
   ```

6. **(Optional) Clean up old volume** after confirming everything works:
   ```bash
   docker volume rm mcp-context-forge_pgdata
   ```

**Manual Upgrade (without Make):**

If you prefer not to use the Makefile:

```bash
# Stop stack
docker compose down

# Run upgrade
docker compose -f docker-compose.yml -f compose.upgrade.yml run --rm pg-upgrade

# Copy pg_hba.conf
docker compose -f docker-compose.yml -f compose.upgrade.yml run --rm pg-upgrade \
  sh -c "cp /var/lib/postgresql/OLD/pg_hba.conf /var/lib/postgresql/18/docker/pg_hba.conf"

# Start upgraded stack
docker compose up -d
```

**Why This Change:**

- Postgres 18 introduces a new directory structure (`/var/lib/postgresql/18/docker`) for better compatibility with `pg_ctlcluster`
- Enables future upgrades using `pg_upgrade --link` without mount point boundary issues
- Aligns with official PostgreSQL Docker image best practices (see [postgres#1259](https://github.com/docker-library/postgres/pull/1259))

**What Changed:**

- `docker-compose.yml`: Updated from `postgres:17` → `postgres:18`
- Volume mount: Changed from `pgdata:/var/lib/postgresql/data` → `pgdata18:/var/lib/postgresql`
- Added `compose.upgrade.yml` for automated upgrade process
- Added `make compose-upgrade-pg18` target for one-command upgrades

**Troubleshooting:**

- **Error: "data checksums mismatch"** - Fixed automatically in upgrade script (disables checksums to match old cluster)
- **Error: "no pg_hba.conf entry"** - Fixed automatically by copying old `pg_hba.conf` during upgrade
- **Error: "Invalid cross-device link"** - Upgrade uses copy mode (not `--link`) to work across different Docker volumes

### Added

#### **🗄️ Enhanced Database Support & Documentation**
* **Complete MariaDB/MySQL Documentation** - Comprehensive documentation for MariaDB and MySQL support
  - New "Supported Databases" page with sample connection URLs and limitations
  - Detailed MariaDB/MySQL configuration examples with version requirements
  - Known limitations documentation (JSONPath indexes, foreign key constraints)
  - Performance optimization guidelines for MariaDB/MySQL deployments
* **Simplified Database Migration** - MariaDB compatibility with existing PostgreSQL schemas
  - No complex migration required - simply change the `DATABASE_URL`
  - Automatic schema creation and migration handling
  - Full compatibility between PostgreSQL and MariaDB deployments
* **Enhanced Observability Metrics** - Database engine detection in Prometheus metrics
  - Automatic `engine="mariadb"` labels in metrics for MariaDB deployments
  - `database_info` gauge with engine and URL scheme labels
  - Support for monitoring MariaDB-specific performance characteristics
* **Quick Start Documentation Updates** - Docker Compose and Helm examples
  - Docker Compose quick-start with MariaDB as the recommended database
  - Helm chart deployment examples with MariaDB configuration
  - Production-ready stack examples with Redis and admin tools

#### **📄 REST API and UI Pagination** (#1224, #1277)
* **Paginated REST API Endpoints** - All admin API endpoints now support pagination with configurable page size
  - `/admin/tools` endpoint returns paginated response with `data`, `pagination`, and `links` keys
  - Maintains backward compatibility with legacy list format
  - Configurable page size (1-500 items per page, default: 50)
  - Total count and page metadata included in responses
* **Database Indexes for Pagination** - New composite indexes for efficient paginated queries
  - Indexes on `created_at` + `id` for tools, servers, resources, prompts, gateways
  - Team-scoped indexes for multi-tenant pagination performance
  - Auth events and API tokens indexed for audit log pagination
* **UI Pagination with HTMX** - Seamless client-side pagination for admin UI
  - New `/admin/tools/partial` endpoint for HTMX-based pagination
  - Pagination controls with keyboard navigation support
  - Tested with up to 10,000 tools for performance validation
  - Tag filtering works within paginated results
* **Pagination Configuration** - 11 new environment variables for fine-tuning pagination behavior
  - `PAGINATION_DEFAULT_PAGE_SIZE` - Default items per page (default: 50)
  - `PAGINATION_MAX_PAGE_SIZE` - Maximum allowed page size (default: 500)
  - `PAGINATION_CURSOR_THRESHOLD` - Threshold for cursor-based pagination (default: 10000)
  - `PAGINATION_CURSOR_ENABLED` - Enable cursor-based pagination (default: true)
  - `PAGINATION_INCLUDE_LINKS` - Include navigation links in responses (default: true)
  - Additional settings for sort order, caching, and offset limits
* **Pagination Utilities** - New `mcpgateway/utils/pagination.py` module with reusable pagination helpers
  - Offset-based pagination for simple use cases (<10K records)
  - Cursor-based pagination for large datasets (>10K records)
  - Automatic strategy selection based on result set size
  - Navigation link generation with query parameter support
* **Comprehensive Test Coverage** - 1,089+ lines of pagination tests
  - Integration tests for paginated endpoints
  - Unit tests for pagination utilities
  - Performance validation with large datasets

#### **🔌 REST Passthrough Configuration** (#746, #1273)
* **Query & Header Mapping** - Configure dynamic query parameter and header mappings for REST tools
* **Path Templates** - Support for URL path templates with variable substitution
* **Timeout Configuration** - Per-tool timeout settings (default: 20000ms for REST passthrough)
* **Endpoint Exposure Control** - Toggle passthrough endpoint visibility with `expose_passthrough` flag
* **Host Allowlists** - Configure allowed upstream hosts/schemes for enhanced security
* **Plugin Chain Support** - Pre and post-request plugin chains for REST tools
* **Base URL Extraction** - Automatic extraction of base URL and path template from tool URLs
* **Admin UI Integration** - "Advanced: Add Passthrough" button in tool creation form with dynamic field generation

#### **🛡️ REST Tool Validation** (#1273)
* **URL Structure Validation** - Ensures base URLs have valid scheme and netloc
* **Path Template Validation** - Enforces leading slash in path templates
* **Timeout Validation** - Validates timeout values are positive integers
* **Allowlist Validation** - Regex-based validation for allowed hosts/schemes
* **Plugin Chain Validation** - Restricts plugins to known safe plugins (deny_filter, rate_limit, pii_filter, response_shape, regex_filter, resource_filter)
* **Integration Type Enforcement** - REST-specific fields only allowed for `integration_type='REST'`

#### **🛠️ Developer & Operations Tools** (#1197, #1202, #1228, #1204)
* **Support Bundle Generation** (#1197) - Automated diagnostics collection with sanitized logs, configuration, and system information
  - Command-line tool: `mcpgateway --support-bundle --output-dir /tmp --log-lines 1000`
  - API endpoint: `GET /admin/support-bundle/generate?log_lines=1000`
  - Admin UI: "Download Support Bundle" button in Diagnostics tab
  - Automatic sanitization of secrets (passwords, tokens, API keys)
* **LLM Chat Interface** (#1202, #1200, #1236) - Built-in MCP client with LLM chat service for virtual servers
  - Agent-enabled tool orchestration with MCP protocol integration
  - **Redis-based session consistency** (#1236) for multi-worker distributed environments
  - Concurrent user management with worker coordination and session isolation
  - Prevents race conditions via Redis locks and TTLs
  - Direct testing of virtual servers and tools from the Admin UI
* **System Statistics in Metrics** (#1228, #1232) - Comprehensive system monitoring in metrics page
  - CPU, memory, disk usage, and network statistics
  - Process information and resource consumption
  - System health indicators for production monitoring
* **Performance Testing Framework** (#1203, #1204, #1226) - Load testing and benchmarking capabilities
  - Production-scale load data generator for multi-tenant testing (#1225, #1226)
  - Benchmark MCP server for performance analysis (#1219, #1220, #1221)
  - Fixed TokenUsageLog SQLite bug in load testing framework
* **Metrics Export Enhancement** (#1218) - Export all metrics data for external analysis and integration

#### **🔐 SSO & Authentication Enhancements** (#1212, #1213, #1216, #1217)
* **Microsoft Entra ID Support** (#1212, #1211) - Complete Entra ID integration with environment variable configuration
* **Generic OIDC Provider Support** (#1213) - Flexible OIDC integration for any compliant provider
* **Keycloak Integration** (#1217, #1216, #1109) - Full Keycloak support with application/x-www-form-urlencoded
* **OAuth Timeout Configuration** (#1201) - Configurable `OAUTH_DEFAULT_TIMEOUT` for OAuth providers

#### **� Ed25519 Certificate Signing** - Enhanced certificate validation and integrity verification
* **Digital Certificate Signing** - Sign and verify certificates using Ed25519 cryptographic signatures
  - Ensures certificate authenticity and prevents tampering
  - Built on proven Ed25519 algorithm (RFC 8032) for high security and performance
  - Zero-dependency Python implementation using `cryptography` library
* **Key Generation Utility** - Built-in key generation tool at `mcpgateway/utils/generate_keys.py`
  - Generates secure Ed25519 private keys in base64 format
  - Simple command-line interface for development and production use
* **Key Rotation Support** - Graceful key rotation with zero downtime
  - Configure both current (`ED25519_PRIVATE_KEY`) and previous (`PREV_ED25519_PRIVATE_KEY`) keys
  - Automatic fallback to previous key for verification during rotation period
  - Supports rolling updates in distributed deployments
* **Environment Variable Configuration** - Three new environment variables for certificate signing
  - `ENABLE_ED25519_SIGNING` - Enable/disable signing (default: "false")
  - `ED25519_PRIVATE_KEY` - Current signing key (base64-encoded)
  - `PREV_ED25519_PRIVATE_KEY` - Previous key for rotation support (base64-encoded)
* **Kubernetes & Helm Support** - Full integration with Helm chart deployment
  - Secret management via `values.yaml` configuration
  - JSON Schema validation in `values.schema.json`
  - External Secrets Operator integration examples
* **Production Ready** - Comprehensive documentation and security best practices
  - Complete documentation in main README.md
  - Helm chart documentation with Kubernetes examples
  - Security guidelines for key storage and rotation

#### **�🔌 Plugin Framework Enhancements** (#1196, #1198, #1137, #1240, #1289)
* **🦀 Rust Plugin Framework** (#1289, #1249) - Optional Rust-accelerated plugins with automatic Python fallback
  - Complete PyO3-based framework for building high-performance plugins
  - **PII Filter (Rust)**: 5-100x faster than Python implementation with identical functionality
    - Bulk detection: ~100x faster (Python: 2287ms → Rust: 22ms)
    - Single pattern: ~5-10x faster across all PII types
    - Memory efficient with Rust's ownership model
  - **Auto-Detection**: Automatically selects Rust or Python implementation at runtime
  - **UI Integration**: Plugin catalog displays implementation type (🦀 Rust / 🐍 Python)
  - **Comprehensive Testing**: Unit tests, integration tests, differential tests, and benchmarks
  - **CI/CD Pipeline**: Automated builds, tests, and publishing for Rust plugins
  - **Multi-Platform Builds**: Linux (x86_64, aarch64), macOS (universal2), Windows (x86_64)
  - **Zero Breaking Changes**: Pure Python fallback when Rust not available
  - Optional installation: `pip install mcp-contextforge-gateway[rust]`
* **Plugin Client-Server mTLS Support** (#1196) - Mutual TLS authentication for external plugins
* **Complete OPA Plugin Hooks** (#1198, #1137) - All missing hooks implemented in OPA plugin
* **Plugin Linters & Quality** (#1240) - Comprehensive linting for all plugins with automated fixes
* **Plugin Compose Configuration** (#1174) - Enhanced plugin and catalog configuration in docker-compose

#### **🌐 Protocol & Platform Enhancements**
* **MCP Tool Output Schema Support** (#1258, #1263, #1269) - Full support for MCP tool `outputSchema` field
  - Database and service layer implementation (#1263)
  - Admin UI support for viewing and editing output schemas (#1269)
  - Preserves output schema during tool discovery and invocation
* **Multiple StreamableHTTP Content** (#1188, #1189) - Support for multiple content blocks in StreamableHTTP responses
* **s390x Architecture Support** (#1138, #1206) - Container builds for IBM Z platform (s390x)
* **System Monitor MCP Server** (#977) - Go-based MCP server for system monitoring and metrics

#### **📚 Documentation Enhancements**
* **Langflow MCP Server Integration** (#1205) - Documentation for Langflow integration
* **SSO Tutorial Updates** (#277) - Comprehensive GitHub SSO integration tutorial
* **Environment Variable Documentation** (#1215) - Updated and clarified environment variable settings
* **Documentation Formatting Fixes** (#1214) - Fixed newlines and formatting across documentation

#### **⚡ Performance Optimizations** (#1298, #1292, #1294)
* **Response Compression Middleware** (#1298, #1292) - Automatic compression reducing bandwidth by 30-70%
  - **Multi-Algorithm Support**: Brotli, Zstd, and GZip compression with automatic negotiation
  - **Bandwidth Reduction**: 30-70% smaller responses for text-based content (JSON, HTML, CSS, JS)
  - **Algorithm Priority**: Brotli (best compression) > Zstd (fastest) > GZip (universal fallback)
  - **Smart Compression**: Only compresses responses >500 bytes to avoid overhead
  - **Optimal Settings**: Balanced compression levels for CPU/bandwidth trade-off
    - Brotli quality 4 (0-11 scale) for best compression ratio
    - Zstd level 3 (1-22 scale) for fastest compression
    - GZip level 6 (1-9 scale) for balanced performance
  - **Cache-Friendly**: Adds `Vary: Accept-Encoding` header for proper cache behavior
  - **Zero Client Changes**: Transparent to API clients, browsers handle decompression automatically
  - **Browser Support**: Brotli supported by 96%+ of browsers, GZip universal fallback
  - **Configurable**: Environment variables for enabling/disabling and tuning compression levels
    - `COMPRESSION_ENABLED` - Enable/disable compression (default: true)
    - `COMPRESSION_MINIMUM_SIZE` - Minimum response size to compress (default: 500 bytes)
    - `COMPRESSION_GZIP_LEVEL` - GZip compression level (default: 6)
    - `COMPRESSION_BROTLI_QUALITY` - Brotli quality level (default: 4)
    - `COMPRESSION_ZSTD_LEVEL` - Zstd compression level (default: 3)

* **orjson JSON Serialization** (#1294) - High-performance JSON encoding/decoding with 5-6x performance improvement
  - **Performance Gains**: 5-6x faster serialization, 1.5-2x faster deserialization vs stdlib json
  - **Compact Output**: 7% smaller JSON payloads for reduced bandwidth usage
  - **Rust Implementation**: Fast, correct JSON library implemented in Rust (RFC 8259 compliant)
  - **Native Type Support**: datetime, UUID, numpy arrays, Pydantic models handled natively
  - **Zero Configuration**: Drop-in replacement for stdlib json, fully transparent to clients
  - **Production Ready**: Used by major companies (Reddit, Stripe) for high-throughput APIs
  - **Benchmark Script**: `scripts/benchmark_json_serialization.py` for performance validation
  - **API Benefits**: 15-30% higher throughput, 10-20% lower CPU usage, 20-40% faster response times
  - **Options**: OPT_NON_STR_KEYS (integer dict keys), OPT_SERIALIZE_NUMPY (numpy arrays)
  - **Implementation**: `mcpgateway/utils/orjson_response.py` configured as default FastAPI response class
  - **Test Coverage**: 29 comprehensive unit tests with 100% code coverage

#### **💻 Admin UI enhancements** (#1336)
* **Inspectable auth passwords, tokens and headers** (#1336) - Admins can now view and verify passwords, tokens and custom headers they set when creating or editing MCP servers.


### Fixed

#### **🐛 Critical Multi-Tenancy & RBAC Bugs**
* **RBAC Vulnerability Patch** (#1248, #1250) - Fixed unauthorized access to resource status toggling
  - Ownership checks now enforced for all resource operations
  - Toggle permissions restricted to resource owners only
* **Backend Multi-Tenancy Issues** (#969) - Comprehensive fixes for team-based resource scoping
* **Team Member Re-addition** (#959) - Fixed unique constraint preventing re-adding team members
* **Public Resource Ownership** (#1209, #1210) - Implemented ownership checks for public resources
  - Users can only edit/delete their own public resources
  - Prevents unauthorized modification of team-shared resources
* **Incomplete Visibility Implementation** (#958) - Fixed visibility enforcement across all resource types

#### **🔒 Security & Authentication Fixes**
* **JWT Token Fixes** (#1254, #1255, #1262, #1261)
  - Fixed JWT jti mismatch between token and database record (#1254, #1255)
  - Fixed JWT token following default expiry instead of UI configuration (#1262)
  - Fixed API token expiry override by environment variables (#1261)
* **Cookie Scope & RBAC Redirects** (#1252, #448) - Aligned cookie scope with app root path
  - Fixed custom base path support (e.g., `/api` instead of `/mcp`)
  - Proper RBAC redirects for custom app paths
* **OAuth & Login Issues** (#1048, #1101, #1117, #1181, #1190)
  - Fixed HTTP login requiring `SECURE_COOKIES=false` warning (#1048, #1181)
  - Fixed login failures in v0.7.0 (#1101, #1117)
  - Fixed virtual MCP server access with JWT instead of OAuth (#1190)
* **CSP & Iframe Embedding** (#922, #1241) - Fixed iframe embedding with consistent CSP and X-Frame-Options headers

#### **🔧 UI/UX & Display Fixes**
* **UI Margins & Layout** (#1272, #1276, #1275) - Fixed UI margin issues and catalog display
* **Request Payload Visibility** (#1098, #1242) - Fixed request payload not visible in UI
* **Tool Annotations** (#835) - Added custom annotation support for tools
* **Header-Modal Overlap** (#1178, #1179) - Fixed header overlapping with modals
* **Passthrough Headers** (#861, #1024) - Fixed passthrough header parameters not persisted to database
  - Plugin `tool_prefetch` hook can now access PASSTHROUGH_HEADERS and tags

#### **🛠️ Infrastructure & Build Fixes**
* **CI/CD Pipeline Verification** (#1257) - Complete build pipeline verification with all stages
* **Makefile Clean Target** (#1238) - Fixed Makefile clean target for proper cleanup
* **UV Lock Conflicts** (#1230, #1234, #1243) - Resolved conflicting dependencies with semgrep
* **Deprecated Config Parameters** (#1237) - Removed deprecated 'env=...' parameters in config.py
* **Bandit Security Scan** (#1244) - Fixed all bandit security warnings
* **Test Warnings & Mypy Issues** (#1268) - Fixed test warnings and mypy type issues

#### **🧪 Test Reliability & Quality Improvements** (#1281, #1283, #1284, #1291)
* **Gateway Test Stability** (#1281) - Fixed gateway test failures and eliminated warnings
  - Integrated pytest-httpx for cleaner HTTP mocking (eliminated manual mock complexity)
  - Eliminated RuntimeWarnings from improper async context manager mocking
  - Added url-normalize library for consistent URL normalization
  - Reduced test file complexity by 388 lines (942 → 554 lines)
  - Consolidated validation tests into parameterized test cases
* **Logger Test Reliability** (#1283, #1284) - Resolved intermittent logger capture failures
  - Scoped logger configuration to specific loggers to prevent inter-test conflicts (#1283)
  - Fixed email verification logic error in auth.py (email_verified_at vs is_email_verified) (#1283)
  - Fixed caplog logger name specification for reliable debug message capture (#1284)
  - Added proper type hints and improved type safety across test suite
* **Prompt Test Fixes** (#1291) - Fixed test failures and prompt-related test issues

#### **🐳 Container & Deployment Fixes**
* **Gateway Registration on MacOS** (#625) - Fixed gateway registration and tool invocation on MacOS
* **Non-root Container Users** (#1231) - Added non-root user to scratch Go containers
* **Container Runtime Detection** - Improved Docker/Podman detection in Makefile

#### **💻 Admin UI Fixes** (#1370)
* **Saved custom headers not visible** (#1370) - Fixed custom headers not visible to Admins when editing a MCP server using custom headers for auth.

### Changed

#### **🗄️ Database Schema & Multi-Tenancy Enhancements** (#1246, #1273)

**Scoped Uniqueness for Multi-Tenant Resources** (#1246):
* **Enforced team-scoped uniqueness constraints** for improved multi-tenancy isolation
  - Prompts: unique within `(team_id, owner_email, name)` - prevents naming conflicts across teams
  - Resources: unique within `(team_id, owner_email, uri)` - ensures URI uniqueness per team/owner
  - A2A Agents: unique within `(team_id, owner_email, slug)` - team-scoped agent identifiers
  - Dropped legacy single-column unique constraints (name, uri) for multi-tenant compatibility
* **ID-Based Resource Endpoints** (#1184) - All prompt and resource endpoints now use unique IDs for lookup
  - Prevents naming conflicts across teams and owners
  - Enhanced API security and consistency
  - Migration compatible with SQLite, MySQL, and PostgreSQL
* **Enhanced Prompt Editing** (#1180) - Prompt edit form now correctly includes team_id in form data
* **Plugin Hook Updates** - PromptPrehookPayload and PromptPosthookPayload now use prompt_id instead of name
* **Resource Content Schema** - ResourceContent now includes id field for unique identification

**REST Passthrough Configuration** (#1273):
* **New Tool Columns** - Added 9 new columns to tools table via Alembic migration `8a2934be50c0`:
  - `base_url` - Base URL for REST passthrough
  - `path_template` - Path template for URL construction
  - `query_mapping` - JSON mapping for query parameters
  - `header_mapping` - JSON mapping for headers
  - `timeout_ms` - Request timeout in milliseconds
  - `expose_passthrough` - Boolean flag to enable/disable passthrough
  - `allowlist` - JSON array of allowed hosts/schemes
  - `plugin_chain_pre` - Pre-request plugin chain
  - `plugin_chain_post` - Post-request plugin chain

#### **🔧 API Schemas** (#1273)
* **ToolCreate Schema** - Enhanced with passthrough field validation and auto-extraction logic
* **ToolUpdate Schema** - Updated with same validation logic for modifications
* **ToolRead Schema** - Extended to expose passthrough configuration in API responses

#### **⚙️ Configuration & Defaults** (#1194)
* **APP_DOMAIN Default** - Updated default URL to be compatible with Pydantic v2
* **OAUTH_DEFAULT_TIMEOUT** - New configuration for OAuth provider timeouts
* **Environment Variables** - Comprehensive cleanup and documentation updates

#### **🧹 Code Quality & Developer Experience Improvements** (#1271, #1233)
* **Consolidated Linting Configuration** (#1271) - Single source of truth for all Python linting tools
  - Migrated ruff and interrogate configs from separate files into pyproject.toml
  - Enhanced ruff with import sorting checks (I) and docstring presence checks (D1)
  - Unified pre-commit hooks to match CI/CD pipeline enforcement
  - Reduced configuration sprawl: removed `.ruff.toml` and `.interrogaterc`
  - Better IDE integration with comprehensive real-time linting
* **CONTRIBUTING.md Cleanup** (#1233) - Simplified contribution guidelines
* **Lint-smart Makefile Fix** (#1233) - Fixed syntax error in lint-smart target
* **Plugin Linting** (#1240) - Comprehensive linting across all plugins with automated fixes
* **Deprecation Removal** - Removed all deprecated Pydantic v1 patterns

### Security

* **RBAC Vulnerability Patch** - Fixed unauthorized resource access (#1248)
* **Plugin mTLS Support** - Mutual TLS for external plugin communication (#1196)
* **CSP Headers** - Proper Content-Security-Policy for iframe embedding (#1241)
* **Cookie Scope Security** - Aligned cookie scope with app root path (#1252)
* **Support Bundle Sanitization** - Automatic secret redaction in diagnostic bundles (#1197)
* **Ownership Enforcement** - Strict ownership checks for public resources (#1209)

### Infrastructure

* **Multi-Architecture Support** - s390x platform builds for IBM Z (#1206)
* **Complete Build Verification** - End-to-end CI/CD pipeline testing (#1257)
* **Performance Testing Framework** - Production-scale load testing capabilities (#1204)
* **System Monitoring** - Comprehensive system statistics and health indicators (#1228)

### Documentation

* **REST Passthrough Configuration** - Complete REST API passthrough guide
* **SSO Integration Tutorials** - GitHub, Entra ID, Keycloak, and generic OIDC
* **Support Bundle Usage** - CLI, API, and Admin UI documentation
* **Performance Testing Guide** - Load testing and benchmarking documentation
* **LLM Chat Interface** - MCP-enabled tool orchestration guide

### Issues Closed

**REST Integration:**
- Closes #746 - REST Passthrough API configuration fields

**Multi-Tenancy & RBAC:**
- Closes #969 - Backend Multi-Tenancy Issues - Critical bugs and missing features
- Closes #967 - UI Gaps in Multi-Tenancy Support - Visibility fields missing for most resource types
- Closes #959 - Unable to Re-add Team Member Due to Unique Constraint
- Closes #958 - Incomplete Visibility Implementation
- Closes #946 - Alembic migrations fails in docker compose setup
- Closes #945 - Scoped uniqueness for prompts, resources, and A2A agents
- Closes #926 - Bootstrap fails to assign platform_admin role due to foreign key constraint violation
- Closes #1180 - Prompt editing to include team_id in form data
- Closes #1184 - Prompt and resource endpoints to use unique IDs instead of name/URI
- Closes #1222 - Already addressed as part of #945
- Closes #1248 - RBAC Vulnerability: Unauthorized Access to Resource Status Toggling
- Closes #1209 - Finalize RBAC/ABAC implementation for Ownership Checks on Public Resources

**Security & Authentication:**
- Closes #1254 - JWT jti mismatch between token and database record
- Closes #1262 - JWT token follows default variable payload expiry instead of UI
- Closes #1261 - API Token Expiry Issue: UI Configuration overridden by default env Variable
- Closes #1111 - Support application/x-www-form-urlencoded Requests in ContextForge UI for OAuth2 / Keycloak Integration
- Closes #1094 - Creating an MCP OAUTH2 server fails if using API
- Closes #1092 - After issue 1078 change, how to add X-Upstream-Authorization header when clicking Authorize in admin UI
- Closes #1048 - Login issue - Serving over HTTP requires SECURE_COOKIES=false
- Closes #1101 - Login issue with v0.7.0
- Closes #1117 - Login not working with 0.7.0 version
- Closes #1181 - Secure cookie warnings for HTTP development
- Closes #1190 - Virtual MCP server requiring OAUTH instead of JWT in 0.7.0
- Closes #1109 - ContextForge UI OAuth2 Integration Fails with Keycloak

**SSO Integration:**
- Closes #1211 - Microsoft Entra ID Integration Support and Tutorial
- Closes #1213 - Generic OIDC Provider Support via Environment Variables
- Closes #1216 - Keycloak Integration Support with Environment Variables
- Closes #277 - GitHub SSO Integration Tutorial

**Developer Tools & Operations:**
- Closes #1197 - Support Bundle Generation - Automated Diagnostics Collection
- Closes #1200 - In built MCP client - LLM Chat service for virtual servers
- Closes #1239 - LLMChat Multi-Worker: Add Documentation and Integration Tests
- Closes #1202 - LLM Chat Interface with MCP Enabled Tool Orchestration
- Closes #1228 - Show system statistics in metrics page
- Closes #1225 - Production-Scale Load Data Generator for Multi-Tenant Testing
- Closes #1219 - Benchmark MCP Server for Load Testing and Performance Analysis
- Closes #1203 - Performance Testing & Benchmarking Framework

**Code Quality & Developer Experience:**
- Closes #1271 - Consolidated linting configuration in pyproject.toml

**Plugin Framework:**
- Closes #1249 - Rust-Powered PII Filter Plugin - 5-10x Performance Improvement
- Closes #1196 - Plugin client server mTLS support
- Closes #1137 - Add missing hooks to OPA plugin
- Closes #1198 - Complete OPA plugin hook implementation

**Platform & Protocol:**
- Closes #1381 - Resource view error - mime type handling for resource added via mcp server
- Closes #1348 - Add support for IBM Watsonx.ai LLM provider
- Closes #1258 - MCP Tool outputSchema Field is Stripped During Discovery
- Closes #1188 - Allow multiple StreamableHTTP content
- Closes #1138 - Support for container builds for s390x

**Performance Optimizations:**
- Closes #1294 - orjson JSON Serialization for 5-6x faster JSON encoding/decoding
- Closes #1292 - Brotli/Zstd/GZip Response Compression reducing bandwidth by 30-70%

**Bug Fixes:**
- Closes #1336 - Add toggles to password/sensitive textboxes to mask/unmask the input value
- Closes #1098 - Unable to see request payload being sent
- Closes #1024 - plugin tool_prefetch hook cannot access PASSTHROUGH_HEADERS, tags
- Closes #1020 - Edit Button Functionality - A2A
- Closes #861 - Passthrough header parameters not persisted to database
- Closes #1178 - Header overlaps with modals in UI
- Closes #922 - IFraming the admin UI is not working
- Closes #625 - Gateway unable to register gateway or call tools on MacOS
- Closes #1230 - pyproject.toml conflicting dependencies with uv
- Closes #448 - MCP server with custom base path "/api" not working
- Closes #835 - Adding Custom annotation for tools
- Closes #409 - Add configurable limits for data cleaning / XSS prevention in .env.example and helm

**Documentation:**
- Closes #1159 - Several minor quirks in main README.md
- Closes #1093 - RBAC - support generic OAuth provider or ldap provider (documentation)
- Closes #869 - 0.7.0 Release timeline

---

## [0.8.0] - 2025-10-07 - Advanced OAuth, Plugin Ecosystem, MCP Registry & gRPC Protocol Translation

### Overview

This release focuses on **Advanced OAuth Integration, Plugin Ecosystem, MCP Registry & gRPC Protocol Translation** with **110 issues resolved** and **47+ PRs merged**, bringing significant improvements across authentication, plugin framework, gRPC integration, and developer experience:

- **🔌 gRPC-to-MCP Protocol Translation** - Zero-configuration gRPC service discovery, automatic protocol translation, TLS/mTLS support
- **🔐 Advanced OAuth Features** - Password Grant Flow, Dynamic Client Registration (DCR), PKCE support, token refresh
- **🔌 Plugin Ecosystem Expansion** - 15+ new plugins, plugin management UI/API, comprehensive plugin documentation
- **📦 MCP Server Registry** - Local catalog of MCP servers, improved server discovery and registration
- **🏢 Enhanced Multi-Tenancy** - Team-level API token scoping, team columns in admin UI
- **🔒 Policy & Security** - OPA policy engine enhancements, content moderation, secure cookie warnings
- **🛠️ Developer Experience** - Dynamic environment variables for STDIO servers, improved OAuth2 gateway editing

### Added

#### **🔌 gRPC-to-MCP Protocol Translation** (#1171, #1172) [EXPERIMENTAL - OPT-IN]

!!! warning "Experimental Feature - Disabled by Default"
    gRPC support is an experimental opt-in feature that requires:

    1. **Installation**: `pip install mcp-contextforge-gateway[grpc]`
    2. **Enablement**: `MCPGATEWAY_GRPC_ENABLED=true` in environment

    The feature is disabled by default and requires explicit activation. All gRPC dependencies are optional and not installed with the base package.

* **Automatic Service Discovery** - Zero-configuration gRPC service integration via Server Reflection Protocol
  - Discovers all services and methods automatically from gRPC servers
  - Parses FileDescriptorProto for complete method signatures and message types
  - Stores discovered schemas in database for fast lookups
  - Handles partial discovery failures gracefully

* **Protocol Translation Layer** - Bidirectional conversion between Protobuf and JSON
  - **GrpcEndpoint Class** (`translate_grpc.py`, 214 lines) - Core protocol translation
  - Dynamic JSON ↔ Protobuf message conversion using descriptor pool
  - 18 Protobuf type mappings to JSON Schema for MCP tool definitions
  - Support for nested messages, repeated fields, and complex types
  - Message factory for dynamic Protobuf message creation

* **Method Invocation Support**
  - **Unary RPCs** - Request-response method invocation with full JSON/Protobuf conversion
  - **Server-Streaming RPCs** - Incremental JSON responses via async generators
  - Dynamic gRPC channel creation (insecure and TLS)
  - Proper error handling and gRPC status code propagation

* **Security & TLS/mTLS Support**
  - Secure gRPC connections with custom client certificates
  - Certificate-based mutual authentication (mTLS)
  - Fallback to system CA certificates when custom certs not provided
  - TLS validation before marking services as reachable

* **Service Management Layer** - Complete CRUD operations for gRPC services
  - **GrpcService Class** (`services/grpc_service.py`, 222 lines)
  - Service registration with automatic reflection
  - Team-based access control and visibility settings
  - Enable/disable services without deletion
  - Re-trigger service discovery on demand

* **Database Schema** - New `grpc_services` table with 30+ columns
  - Cross-database compatible (SQLite, MySQL, PostgreSQL)
  - Service metadata, discovered schemas, and configuration
  - Team scoping with foreign key to `email_teams`
  - Audit metadata (created_by, modified_by, IP tracking)
  - Alembic migration `3c89a45f32e5_add_grpc_services_table.py`

* **REST API Endpoints** - 8 new endpoints in `admin.py`
  - `POST /grpc` - Register new gRPC service
  - `GET /grpc` - List all gRPC services with team filtering
  - `GET /grpc/{id}` - Get service details
  - `PUT /grpc/{id}` - Update service configuration
  - `POST /grpc/{id}/state` - Enable/disable service
  - `POST /grpc/{id}/delete` - Delete service
  - `POST /grpc/{id}/reflect` - Re-trigger service discovery
  - `GET /grpc/{id}/methods` - List discovered methods

* **Admin UI Integration** - New "gRPC Services" tab
  - Visual service registration form with TLS configuration
  - Service list with status indicators (enabled, reachable)
  - Service details modal showing discovered methods
  - Inline actions (enable/disable, delete, reflect, view methods)
  - Real-time connection status and metadata display

* **CLI Integration** - Standalone gRPC-to-SSE server mode
  - `python3 -m mcpgateway.translate --grpc <target> --port 9000`
  - TLS arguments: `--tls-cert`, `--tls-key`
  - Custom metadata headers: `--grpc-metadata "key=value"`
  - Graceful shutdown handling

* **Comprehensive Testing** - 40 unit tests with edge case coverage
  - `test_translate_grpc.py` (360+ lines, 23 tests)
  - `test_grpc_service.py` (370+ lines, 17 tests)
  - Protocol translation tests, service discovery tests, method invocation tests
  - Error scenario tests
  - Coverage: 49% translate_grpc, 65% grpc_service

* **Complete Documentation**
  - `docs/docs/using/grpc-services.md` (500+ lines) - Complete user guide
  - Updated `docs/docs/overview/features.md` - gRPC feature section
  - Updated `docs/docs/using/mcpgateway-translate.md` - CLI examples
  - Updated `.env.example` - gRPC configuration variables

* **Configuration** - Feature flag and environment variables
  - `MCPGATEWAY_GRPC_ENABLED=false` (default) - Feature disabled by default
  - `MCPGATEWAY_GRPC_ENABLED=true` - Enable gRPC features (requires `[grpc]` extras)
  - Optional dependency group: `mcp-contextforge-gateway[grpc]`
  - Backward compatible - opt-in feature, no breaking changes
  - Conditional imports - gracefully handles missing grpcio packages
  - UI tab and API endpoints hidden/disabled when feature is off

* **Performance Benefits**
  - **1.25-1.6x faster** method invocation compared to REST (Protobuf binary vs JSON)
  - **3-10x smaller** payloads with Protobuf binary encoding
  - **20-100x faster** serialization compared to JSON
  - **Type safety** - Strong typing prevents runtime schema mismatches
  - **Zero configuration** - Automatic service discovery eliminates manual schema definition

#### **🔐 Advanced OAuth & Authentication** (#1168, #1158)
* **OAuth Password Grant Flow** - Complete implementation of OAuth 2.0 Password Grant Flow for programmatic authentication
* **OAuth Dynamic Client Registration (DCR)** - Support for OAuth DCR with PKCE (Proof Key for Code Exchange)
* **Token Refresh Support** (#1023, #1078) - Multi-tenancy support with user-specific token handling and refresh mechanisms
* **Secure Cookie Warnings** (#1181, #1048) - Clear warnings for HTTP development environments requiring `SECURE_COOKIES=false`
* **OAuth Token Management** (#1097, #1119, #1112) - Fixed OAuth state signatures, tool refresh, and server test/ping functionality

#### **🔌 Plugin Framework & Ecosystem** (#1130, #1147, #1139, #1118)
* **Plugin Management API & UI** (#1129, #1130) - Complete plugin management interface in Admin Dashboard
* **Plugin Framework Specification** (#1118) - Comprehensive specification document for plugin development
* **Enhanced Plugin Documentation** (#1147) - Updated plugin usage guides and built-in plugin documentation
* **Plugin Design Consolidation** (#1139) - Revised and consolidated plugin specification and design docs

#### **🔌 New Built-in Plugins**
* **Content Moderation Plugin** (#1114) - IBM-supported content moderation with AI-powered filtering
* **Webhook Notification Plugin** (#1113) - Event-driven webhook notifications for gateway events
* **Circuit Breaker Plugin** (#1070, #1150) - Fault tolerance with automatic circuit breaking
* **Response Cache by Prompt** (#1071) - Intelligent caching based on prompt patterns
* **License Header Injector** (#1072) - Automated license header management
* **Privacy Notice Injector** (#1073) - Privacy notice injection for compliance
* **Citation Validator** (#1069) - Validate and track citations in responses
* **Robots License Guard** (#1066) - License compliance enforcement
* **AI Artifacts Normalizer** (#1067) - Standardize AI-generated artifacts
* **Code Formatter** (#1068) - Automatic code formatting in responses
* **Safe HTML Sanitizer** (#1063) - XSS prevention and HTML sanitization
* **Harmful Content Detector** (#1064) - Detect and filter harmful content
* **SQL Sanitizer** (#1065) - SQL injection prevention
* **Summarizer Plugin** (#1076) - Automatic response summarization
* **ClamAV External Plugin** (#1077) - Virus scanning integration
* **Timezone Translator** (#1074) - Automatic timezone conversion
* **Watchdog Plugin** (#1075) - System monitoring and health checks

#### **📦 MCP Server Registry & Catalog** (#1132, #1170, #295)
* **Local MCP Server Catalog** (#1132) - Local catalog of MCP servers for registry and marketplace
* **MCP Server Catalog Improvements** (#1170) - Enhanced server discovery and registration
* **Catalog Search** (#1144) - Improved search functionality for MCP server catalog
* **Catalog UX Updates** (#1153, #1152) - Enhanced user experience for catalog browsing

#### **🏢 Multi-Tenancy Enhancements** (#1177, #1107)
* **Team-Level API Token Scoping** (#1176, #1177) - Public-only token support with team-level scoping
* **Team Columns in Admin UI** (#1035, #1107) - Team visibility across all admin tables (Tools, Gateway Server, Virtual Servers, Prompts, Resources)

#### **🔒 Policy & Security Features** (#1145, #1102, #1106)
* **Customizable OPA Policy Path** (#1145) - Enable customization of OPA policy file path
* **OPA Policy Input Mapping** (#1102) - Enhanced OPA policy input data mapping support
* **Multi-arch OPA Support** (#1106) - Multi-architecture support for OPA policy server

#### **🛠️ Developer Experience** (#1162, #1155, #1154, #1165)
* **Dynamic Environment Variables for STDIO** (#1162, #1081) - Dynamic environment variable injection for STDIO MCP servers
* **Configuration Tab** (#1155, #1154) - New configuration management tab in Admin UI
* **Scale Documentation** (#1165) - Comprehensive scaling and performance documentation

### Fixed

#### **🐛 Critical Bug Fixes**
* **Gateway Addition from UI** (#1173) - Fixed gateway addition failures from Admin UI
* **Role Assignment Failure** (#1175) - Fixed role assignment during bootstrap due to FK constraint
* **A2A Tool Call** (#1163) - Fixed A2A agent tool invocation issues
* **Global Tools for A2A Agents** (#1123, #841) - Fixed Global Tools not being listed for A2A Agents
* **Login Issues** (#1101, #1117, #1048) - Resolved login problems in 0.7.0 with HTTP/HTTPS configurations

#### **🔧 OAuth & Authentication Fixes**
* **OAuth2 Gateway Editing** (#1146, #1025) - Preserve tools/resources/prompts when editing OAuth2 gateways without URL change
* **OAuth Client Auth** (#1096) - Fixed MCP_CLIENT_AUTH_ENABLED not taking effect in v0.7.0
* **Header Propagation** (#1134, #1046, #1115, #1104, #1142) - Fixed pass-through headers, X-Upstream-Authorization, and X-Vault-Headers handling
* **Gateway Update** (#1039, #1120) - Fixed gateway update failures and auth value DB constraints

#### **🖥️ UI/UX Fixes**
* **Header-Modal Overlap** (#1179, #1178) - Fixed header overlapping with modals in UI
* **Resource Filter** (#1131) - Fixed resource filtering issues
* **README Updates** (#1169, #1159) - Corrected minor quirks in main README.md
* **Project Name Normalization** (#1157) - Normalized project name across documentation

#### **📊 Metrics & Monitoring**
* **Metrics Recording** (#1127, #1103) - Added metrics recording for prompts, resources, and servers; fixed metrics collection
* **A2A Endpoint Error** (#1128, #1125) - Fixed GET /a2a/ returning 500 due to datatype mismatch

#### **🔌 Plugin Fixes**
* **Plugin Linting** (#1151) - Fixed lint issues across all plugins
* **Circuit Breaker Plugin** (#1150) - Removed unused variables in circuit breaker plugin
* **PII Filter Dead Code** (#1149) - Removed dead code from PII filter plugin

#### **🔐 Security & Encoding Fixes**
* **SecretStr Encoding** (#1133) - Fixed encode method in SecretStr implementation
* **Tool Limit Removal** (#1141) - Temporarily removed limit for tools until pagination is properly implemented
* **Team Request UI** (#1022) - Fixed "Join Request" button showing no pending requests

#### **🔌 gRPC Improvements & Fixes**
* **Made gRPC Opt-In** (#1172) - Feature-flagged gRPC support for stability
  - Moved grpcio packages to optional `[grpc]` dependency group
  - Default `MCPGATEWAY_GRPC_ENABLED=false` (must be explicitly enabled)
  - Conditional imports - no errors if grpcio packages not installed
  - Tests automatically skipped when packages unavailable
  - UI tab and API endpoints hidden when feature disabled
  - Install with: `pip install mcp-contextforge-gateway[grpc]`
* **Database Migration Compatibility** - Cross-database integer defaults
  - Fixed `server_default` values in Alembic migration to use `sa.text()`
  - Ensures compatibility across SQLite, MySQL, and PostgreSQL
  - Prevents potential migration failures with string literals

### Changed

#### **📦 Configuration & Validation** (#1110)
* **Pydantic v2 Config Validation** (#285, #1110) - Complete migration to Pydantic v2 configuration validation
* **Plugin Configuration** - Enhanced plugin configuration with enable/disable flags and better validation

#### **🔄 Infrastructure Updates**
* **Multi-Arch Support** - Expanded multi-architecture support for OPA and other components
* **Helm Chart Improvements** (#1105) - Fixed "Too many redirects" issue in Helm deployments

#### **🔌 gRPC Dependency Updates**
* **Dependency Updates** - Resolved version conflicts for gRPC compatibility
  - **Made optional**: Moved all grpcio packages to `[grpc]` extras group
  - Constrained `grpcio>=1.62.0,<1.68.0` for protobuf 4.x compatibility
  - Constrained `grpcio-reflection>=1.62.0,<1.68.0`
  - Constrained `grpcio-tools>=1.62.0,<1.68.0`
  - Updated `protobuf>=4.25.0` (removed `<5.0` constraint)
  - Updated `semgrep>=1.99.0` (was `>=1.139.0`) for jsonschema compatibility
  - Binary wheels preferred automatically (no manual flags needed)
  - All dependencies resolve without conflicts

* **Code Quality Improvements**
  - Fixed Bandit security issue (try/except/pass with proper logging)
  - Achieved Pylint 10.00/10 rating with appropriate suppressions
  - Fixed JavaScript linting in admin.js (quote style, formatting)
  - Increased async test timeout for CI environment stability (150ms → 200ms)

### Security

* OAuth DCR with PKCE support for enhanced authentication security
* Content moderation plugin with AI-powered threat detection
* Enhanced policy enforcement with customizable OPA integration
* Secure cookie warnings for development environments
* SQL and HTML sanitization plugins for injection prevention
* Multi-layer security with circuit breaker and watchdog plugins
* gRPC TLS/mTLS support for secure microservice communication

### Infrastructure

* Multi-architecture support for OPA policy server
* Enhanced plugin framework with management API/UI
* Local MCP server catalog for better registry management
* Dynamic environment variable support for STDIO servers
* gRPC-to-MCP protocol translation layer for enterprise microservices

### Documentation

* Comprehensive plugin framework specification
* Updated plugin usage and development guides
* Scale and performance documentation
* OAuth integration tutorials (Password Grant, DCR, PKCE)
* MCP server catalog documentation
* Complete gRPC integration guide with examples

### Issues Closed

**gRPC Integration:**
- Closes #1171 - [EPIC]: Complete gRPC-to-MCP Protocol Translation

**OAuth & Authentication:**
- Closes #1048 - Login issue with HTTP requiring SECURE_COOKIES=false
- Closes #1101, #1117 - Login not working with 0.7.0 version
- Closes #1109 - OAuth2 Integration fails with Keycloak
- Closes #1023 - MCP gateway ping fails due to missing refresh token
- Closes #1078 - OAuth Token Multi-Tenancy Support
- Closes #1096 - MCP_CLIENT_AUTH_ENABLED not effective in v0.7.0

**Multi-Tenancy & Teams:**
- Closes #1176 - Team-Level Scoping for API Tokens
- Closes #1035 - Add "Team" Column to All Admin UI Tables
- Closes #1022 - "Join Request" button shows no pending request

**A2A (Agent-to-Agent) Integration:**
- Closes #298 - A2A Initial Support - Add A2A Servers as Tools
- Closes #841 - Global Tools not listed for A2A Agents
- Closes #1125 - GET /a2a/ returns 500 due to datatype mismatch

**Plugins & Framework:**
- Closes #1129 - Plugin Management API and UI to Admin Dashboard
- Closes #1076 - Summarizer Plugin
- Closes #1077 - ClamAV External Plugin
- Closes #1074 - Timezone Translator Plugin
- Closes #1075 - Watchdog Plugin
- Closes #1071 - Response Cache by Prompt Plugin
- Closes #1072 - License Header Injector Plugin
- Closes #1073 - Privacy Notice Injector Plugin
- Closes #1069 - Citation Validator Plugin
- Closes #1070 - Circuit Breaker Plugin
- Closes #1066 - Robots License Guard Plugin
- Closes #1067 - AI Artifacts Normalizer Plugin
- Closes #1068 - Code Formatter Plugin
- Closes #1063 - Safe HTML Sanitizer Plugin
- Closes #1064 - Harmful Content Detector Plugin
- Closes #1065 - SQL Sanitizer Plugin

**MCP Server Catalog:**
- Closes #295 - Local Catalog of MCP servers
- Closes #1143 - Adding any server in MCP Registry fails
- Closes #1061, #1062, #1058, #1059, #1060 - Python MCP Server Samples
- Closes #1055, #1056, #1057, #1053, #1054, #1045, #1052 - Additional Python MCP Server Samples
- Closes #1043 - Pandoc MCP server in Go

**Bug Fixes:**
- Closes #1178 - Header overlaps with modals
- Closes #1025 - OAuth2 gateway edit requires tool fetch
- Closes #1046 - Pass-through headers not functioning
- Closes #1039 - Update Gateway fails
- Closes #1104 - X-Upstream-Authorization Header not working
- Closes #1105 - Too many redirects in Helm deployment
- Closes #1081 - STDIO transport support

**Documentation & Infrastructure:**
- Closes #1159 - Minor quirks in main README.md
- Closes #1037 - Fix Mend Configuration File

---

## [0.7.0] - 2025-09-16 - Enterprise Multi-Tenancy, RBAC, Teams, SSO

### Overview

**This major release implements [EPIC #860]: Complete Enterprise Multi-Tenancy System with Team-Based Resource Scoping**, transforming ContextForge from a single-tenant system into a **production-ready enterprise multi-tenant platform** with team-based resource scoping, comprehensive authentication, and enterprise SSO integration. **38 issues resolved**.

**Impact:** Complete architectural transformation enabling secure team collaboration, enterprise SSO integration, and scalable multi-tenant deployments.

### 🚀 **Migration Guide**

**⚠️ IMPORTANT**: This is a **major architectural change** requiring database migration.

**📖 Complete migration instructions**: See **[MIGRATION-0.7.0.md](./MIGRATION-0.7.0.md)** for detailed upgrade guidance from v0.6.0 to v0.7.0.

**📋 Migration includes**:
- Automated database schema upgrade
- Team assignment for existing servers/resources
- Platform admin user creation
- Configuration export/import tools
- Comprehensive verification and troubleshooting

**🔑 Password Management**: After migration, platform admin password must be changed using the API endpoint `/auth/email/change-password`. The `PLATFORM_ADMIN_PASSWORD` environment variable is only used during initial setup.

### Added

#### **🔐 Authentication & Authorization System**
* **Email-based Authentication** (#544) - Complete user authentication system with Argon2id password hashing replacing basic auth
* **Complete RBAC System** (#283) - Platform Admin, Team Owner, Team Member roles with full multi-tenancy support
* **Enhanced JWT Tokens** (#87) - JWT tokens with team context, scoped permissions, and per-user expiry
* **Asymmetric JWT Algorithm Support** - Complete support for RSA (RS256/384/512) and ECDSA (ES256/384/512) algorithms alongside existing HMAC support
  - **Multiple Algorithm Support**: HS256/384/512 (HMAC), RS256/384/512 (RSA), ES256/384/512 (ECDSA)
  - **Enterprise Security**: Public/private key separation for distributed architectures
  - **Configuration Validation**: Runtime validation ensures proper keys exist for chosen algorithm
  - **Backward Compatibility**: Existing HMAC JWT configurations continue working unchanged
  - **Key Management Integration**: `make certs-jwt` and `make certs-jwt-ecdsa` for secure key generation
  - **Container Support**: `make container-run-ssl-jwt` for full TLS + JWT asymmetric deployment
  - **Dynamic Client Registration**: Configurable audience verification for DCR scenarios
* **Password Policy Engine** (#426) - Configurable security requirements with password complexity rules
* **Password Change API** - Secure `/auth/email/change-password` endpoint for changing user passwords with old password verification
* **Multi-Provider SSO Framework** (#220, #278, #859) - GitHub, Google, and IBM Security Verify integration
* **Per-Virtual-Server API Keys** (#282) - Scoped access tokens for individual virtual servers

#### **👥 Team Management System**
* **Personal Teams Auto-Creation** - Every user automatically gets a personal team on registration
* **Multi-Team Membership** - Users can belong to multiple teams with different roles (owner/member)
* **Team Invitation System** - Email-based invitations with secure tokens and expiration
* **Team Visibility Controls** - Private/Public team discovery and cross-team collaboration
* **Team Administration** - Complete team lifecycle management via API and Admin UI

#### **🔒 Resource Scoping & Visibility**
* **Three-Tier Resource Visibility System**:
  - **Private**: Owner-only access
  - **Team**: Team member access
  - **Public**: Cross-team access for collaboration
* **Applied to All Resource Types**: Tools, Servers, Resources, Prompts, A2A Agents
* **Team-Scoped API Endpoints** with proper access validation and filtering
* **Cross-Team Resource Discovery** for public resources

#### **🏗️ Platform Administration**
* **Platform Admin Role** separate from team roles for system-wide management
* **Domain-Based Auto-Assignment** via SSO (SSO_AUTO_ADMIN_DOMAINS)
* **Enterprise Domain Trust** (SSO_TRUSTED_DOMAINS) for controlled access
* **System-Wide Team Management** for administrators

#### **🗄️ Database & Infrastructure**
* **Complete Multi-Tenant Database Schema** with proper indexing and performance optimization
* **Team-Based Query Filtering** for performance and security
* **Automated Migration Strategy** from single-tenant to multi-tenant with rollback support
* **All APIs Redesigned** to be team-aware with backward compatibility

#### **🔧 Configuration & Security**
* **Database Connection Pool Configuration** - Optimized settings for multi-tenant workloads:
  ```bash
  # New .env.example settings for performance:
  DB_POOL_SIZE=50              # Maximum persistent connections (default: 200, SQLite capped at 50)
  DB_MAX_OVERFLOW=20           # Additional connections beyond pool_size (default: 10, SQLite capped at 20)
  DB_POOL_TIMEOUT=30           # Seconds to wait for connection before timeout (default: 30)
  DB_POOL_RECYCLE=3600         # Seconds before recreating connection (default: 3600)
  ```
* **Complete MariaDB & MySQL Database Support** (#925) - Full production support for MariaDB and MySQL backends:
  ```bash
  # MariaDB (recommended MySQL-compatible option):
  DATABASE_URL=mysql+pymysql://mysql:changeme@localhost:3306/mcp # pragma: allowlist secret

  # Docker deployment with MariaDB:
  DATABASE_URL=mysql+pymysql://mysql:changeme@mariadb:3306/mcp # pragma: allowlist secret
  ```
  - **36+ database tables** fully compatible with MariaDB 10.6+ and MySQL 8.0+
  - All **VARCHAR length issues** resolved for MySQL compatibility
  - **Container support**: MariaDB and MySQL drivers included in all container images
  - **Complete feature parity** with SQLite and PostgreSQL backends
  - **Production ready**: Supports all ContextForge features including federation, caching, and A2A agents

* **Enhanced JWT Configuration** - Audience, issuer claims, and improved token validation:
  ```bash
  # New JWT configuration options:
  JWT_AUDIENCE=mcpgateway-api      # JWT audience claim for token validation
  JWT_ISSUER=mcpgateway           # JWT issuer claim for token validation
  ```
* **Account Security Configuration** - Lockout policies and failed login attempt limits:
  ```bash
  # New security policy settings:
  MAX_FAILED_LOGIN_ATTEMPTS=5              # Maximum failed attempts before lockout
  ACCOUNT_LOCKOUT_DURATION_MINUTES=30      # Account lockout duration in minutes
  ```

### Changed

#### **🔄 Authentication Migration**
* **Username to Email Migration** - All authentication now uses email addresses instead of usernames
  ```bash
  # OLD (v0.6.0 and earlier):
  python3 -m mcpgateway.utils.create_jwt_token --username admin --exp 10080 --secret my-test-key

  # NEW (v0.7.0+):
  python3 -m mcpgateway.utils.create_jwt_token --username admin@example.com --exp 10080 --secret my-test-key
  ```
* **JWT Token Format Enhanced** - Tokens now include team context and scoped permissions
* **API Authentication Updated** - All examples and documentation updated to use email-based authentication

#### **📊 Database Schema Evolution**
* **New Multi-Tenant Tables**: email_users, email_teams, email_team_members, email_team_invitations, **token_usage_logs**
* **Token Management Tables**: email_api_tokens, token_usage_logs, token_revocations - Complete API token lifecycle tracking
* **Extended Resource Tables** - All resource tables now include team_id, owner_email, visibility columns
* **Performance Indexing** - Strategic indexes on team_id, owner_email, visibility for optimal query performance

#### **🚀 API Enhancements**
* **New Authentication Endpoints** - Email registration/login and SSO provider integration
* **New Team Management Endpoints** - Complete CRUD operations for teams and memberships
* **Enhanced Resource Endpoints** - All resource endpoints support team-scoping parameters
* **Backward Compatibility** - Existing API endpoints remain functional with feature flags

### Security

* **Data Isolation** - Team-scoped queries prevent cross-tenant data access
* **Resource Ownership** - Every resource has owner_email and team_id validation
* **Visibility Enforcement** - Private/Team/Public visibility strictly enforced
* **Secure Tokens** - Invitation tokens with expiration and single-use validation
* **Domain Restrictions** - Corporate domain enforcement via SSO_TRUSTED_DOMAINS
* **MFA Support** - Automatic enforcement of SSO provider MFA policies

### Documentation

* **Architecture Documentation** - `docs/docs/architecture/multitenancy.md` - Complete multi-tenancy architecture guide
* **SSO Integration Tutorials**:
  - `docs/docs/manage/sso.md` - General SSO configuration guide
  - `docs/docs/manage/sso-github-tutorial.md` - GitHub SSO integration tutorial
  - `docs/docs/manage/sso-google-tutorial.md` - Google SSO integration tutorial
  - `docs/docs/manage/sso-ibm-tutorial.md` - IBM Security Verify integration tutorial
  - `docs/docs/manage/sso-okta-tutorial.md` - Okta SSO integration tutorial
* **Configuration Reference** - Complete environment variable documentation with examples
* **Migration Guide** - Single-tenant to multi-tenant upgrade path with troubleshooting
* **API Reference** - Team-scoped endpoint documentation with usage examples

### Infrastructure

* **Team-Based Indexing** - Optimized database queries for multi-tenant workloads
* **Connection Pooling** - Enhanced configuration for enterprise scale
* **Migration Scripts** - Automated Alembic migrations with rollback support
* **Performance Monitoring** - Team-scoped metrics and observability

### Migration Guide

#### **Environment Configuration Updates**
Update your `.env` file with the new multi-tenancy settings:

```bash
#####################################
# Email-Based Authentication
#####################################

# Enable email-based authentication system
EMAIL_AUTH_ENABLED=true

# Platform admin user (bootstrap from environment)
PLATFORM_ADMIN_EMAIL=admin@example.com
PLATFORM_ADMIN_PASSWORD=changeme # pragma: allowlist secret
PLATFORM_ADMIN_FULL_NAME=Platform Administrator

# Argon2id Password Hashing Configuration
ARGON2ID_TIME_COST=3
ARGON2ID_MEMORY_COST=65536
ARGON2ID_PARALLELISM=1

# Password Policy Configuration
PASSWORD_MIN_LENGTH=8
PASSWORD_REQUIRE_UPPERCASE=false
PASSWORD_REQUIRE_LOWERCASE=false
PASSWORD_REQUIRE_NUMBERS=false
PASSWORD_REQUIRE_SPECIAL=false

#####################################
# Personal Teams Configuration
#####################################

# Enable automatic personal team creation for new users
AUTO_CREATE_PERSONAL_TEAMS=true

# Personal team naming prefix
PERSONAL_TEAM_PREFIX=personal

# Team Limits
MAX_TEAMS_PER_USER=50
MAX_MEMBERS_PER_TEAM=100

# Team Invitation Settings
INVITATION_EXPIRY_DAYS=7
REQUIRE_EMAIL_VERIFICATION_FOR_INVITES=true

#####################################
# SSO Configuration (Optional)
#####################################

# Master SSO switch - enable Single Sign-On authentication
SSO_ENABLED=false

# GitHub OAuth Configuration
SSO_GITHUB_ENABLED=false
# SSO_GITHUB_CLIENT_ID=your-github-client-id
# SSO_GITHUB_CLIENT_SECRET=your-github-client-secret # pragma: allowlist secret

# Google OAuth Configuration
SSO_GOOGLE_ENABLED=false
# SSO_GOOGLE_CLIENT_ID=your-google-client-id.googleusercontent.com
# SSO_GOOGLE_CLIENT_SECRET=your-google-client-secret # pragma: allowlist secret

# IBM Security Verify OIDC Configuration
SSO_IBM_VERIFY_ENABLED=false
# SSO_IBM_VERIFY_CLIENT_ID=your-ibm-verify-client-id
# SSO_IBM_VERIFY_CLIENT_SECRET=your-ibm-verify-client-secret # pragma: allowlist secret
# SSO_IBM_VERIFY_ISSUER=https://your-tenant.verify.ibm.com/oidc/endpoint/default
```

#### **Database Migration**
Database migrations run automatically on startup:
```bash
# Backup your database AND .env file first
cp mcp.db mcp.db.backup.$(date +%Y%m%d_%H%M%S)
cp .env .env.bak

# Update .env with new multi-tenancy settings
cp .env.example .env  # then configure PLATFORM_ADMIN_EMAIL and other settings

# Migrations run automatically when you start the server
make dev  # Migrations execute automatically, then server starts

# Or for production
make serve  # Migrations execute automatically, then production server starts
```

#### **JWT Token Generation Updates**
All JWT token generation now uses email addresses:
```bash
# Generate development tokens
export MCPGATEWAY_BEARER_TOKEN=$(python3 -m mcpgateway.utils.create_jwt_token \
    --username admin@example.com --exp 10080 --secret my-test-key)

# For API testing
curl -s -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
     http://127.0.0.1:4444/version | jq
```

### Breaking Changes

* **Database Schema** - New tables and extended resource tables (backward compatible with feature flags)
* **Authentication System** - Migration from username to email-based authentication
  - **Action Required**: Update JWT token generation to use email addresses instead of usernames
  - **Action Required**: Update `.env` with new authentication configuration
* **API Changes** - New endpoints added, existing endpoints enhanced with team parameters
  - **Backward Compatible**: Existing endpoints work with new team-scoping parameters
* **Configuration** - New required environment variables for multi-tenancy features
  - **Action Required**: Copy updated `.env.example` to `.env` and configure multi-tenancy settings

### Issues Closed

**Primary Epic:**
- Closes #860 - [EPIC]: Complete Enterprise Multi-Tenancy System with Team-Based Resource Scoping

**Core Security & Authentication:**
- Closes #544 - Database-Backed User Authentication with Argon2id (replace BASIC auth)
- Closes #283 - Role-Based Access Control (RBAC) - User/Team/Global Scopes for full multi-tenancy support
- Closes #426 - Configurable Password and Secret Policy Engine
- Closes #87 - Epic: Secure JWT Token Catalog with Per-User Expiry and Revocation
- Closes #282 - Per-Virtual-Server API Keys with Scoped Access

**SSO Integration:**
- Closes #220 - Authentication & Authorization - SSO + Identity-Provider Integration
- Closes #278 - Authentication & Authorization - Google SSO Integration Tutorial
- Closes #859 - Authentication & Authorization - IBM Security Verify Enterprise SSO Integration

**Future Foundation:**
- Provides foundation for #706 - ABAC Virtual Server Support (RBAC foundation implemented)

---

## [0.6.0] - 2025-08-22 - Security, Scale & Smart Automation

### Overview

This major release focuses on **Security, Scale & Smart Automation** with **118 commits** and **93 issues resolved**, bringing significant improvements across multiple domains:

- **🔌 Plugin Framework** - Comprehensive plugin system with pre/post hooks for extensible gateway capabilities
- **🤖 A2A (Agent-to-Agent) Support** - Full integration for external AI agents (OpenAI, Anthropic, custom agents)
- **📊 OpenTelemetry Observability** - Vendor-agnostic observability with Phoenix integration and comprehensive metrics
- **🔄 Bulk Import System** - Enterprise-grade bulk tool import with 200-tool capacity and rate limiting
- **🔐 Enhanced Security** - OAuth 2.0 support, improved headers, well-known URI handlers, and security validation
- **⚡ Performance & Scale** - Streamable HTTP improvements, better caching, connection optimizations
- **🛠️ Developer Experience** - Enhanced UI/UX, better error handling, tool annotations, mutation testing

### Added

#### **🔌 Plugin Framework & Extensibility** (#319, #313)
* **Comprehensive Plugin System** - Full plugin framework with manifest-based configuration
* **Pre/Post Request Hooks** - Plugin hooks for request/response interception and modification
* **Tool Invocation Hooks** (#682) - `tool_pre_invoke` and `tool_post_invoke` plugin hooks
* **Plugin CLI Tools** (#720) - Command-line interface for authoring and packaging plugins
* **Phoenix Observability Plugin** (#727) - Built-in Phoenix integration for observability
* **External Plugin Support** (#773) - Support for loading external plugins with configuration management

#### **🤖 A2A (Agent-to-Agent) Integration** (#298, #792)
* **Multi-Agent Support** - Integration for OpenAI, Anthropic, and custom AI agents
* **Agent as Tools** - A2A agents automatically exposed as tools within virtual servers
* **Protocol Versioning** - A2A protocol version support for compatibility
* **Authentication Support** - Flexible auth types (API key, OAuth, bearer tokens) for agents
* **Metrics & Monitoring** - Comprehensive metrics collection for agent interactions
* **Admin UI Integration** - Dedicated A2A management tab in admin interface

#### **📊 OpenTelemetry Observability** (#735)
* **Vendor-Agnostic Observability** - Full OpenTelemetry instrumentation across the gateway
* **Phoenix Integration** (#727) - Built-in Phoenix observability plugin for ML monitoring
* **Distributed Tracing** - Request tracing across federated gateways and MCP servers
* **Metrics Export** - Comprehensive metrics export to OTLP-compatible backends
* **Performance Monitoring** - Detailed performance metrics for tools, resources, and agents

#### **🔄 Bulk Operations & Scale**
* **Bulk Tool Import** (#737, #798) - Enterprise-grade bulk import with 200-tool capacity
* **Rate Limiting** - Built-in rate limiting for bulk operations (10 requests/minute)
* **Batch Processing** - Efficient batch processing with progress tracking
* **Import Validation** - Comprehensive validation during bulk import operations
* **Export Capabilities** (#186, #185) - Granular configuration export/import via UI & API

#### **🔐 Security Enhancements**
* **OAuth 2.0 Support** (#799) - OAuth authentication support in gateway edit functionality
* **Well-Known URI Handler** (#540) - Configurable handlers for security.txt, robots.txt
* **Enhanced Security Headers** (#533, #344) - Additional configurable security headers for Admin UI
* **Header Passthrough Security** (#685) - Improved security for HTTP header passthrough
* **Bearer Token Removal Option** (#705) - Option to completely disable bearer token authentication

#### **💾 Admin UI Log Viewer** (#138, #364)
* **Real-time Log Monitoring** - Built-in log viewer with live streaming via Server-Sent Events
* **Advanced Filtering** - Filter by log level, entity type, time range, and full-text search
* **Export Capabilities** - Export filtered logs to JSON or CSV format
* **In-memory Buffer** - Configurable circular buffer (1MB default) with size-based eviction
* **Color-coded Severity** - Visual indicators for debug, info, warning, error, critical levels
* **Request Tracing** - Track logs by request ID for debugging distributed operations

#### **🏷️ Tagging & Metadata System** (#586)
* **Comprehensive Tag Support** - Tags for tools, resources, prompts, gateways, and A2A agents
* **Tag-based Filtering** - Filter and search by tags across all entities
* **Tag Validation** - Input validation and editing support for tags
* **Metadata Tracking** (#137) - Creator and timestamp metadata for servers, tools, resources

#### **🔄 MCP Protocol Enhancements**
* **MCP Elicitation Support** (#708) - Implementation of MCP elicitation protocol (v2025-06-18)
* **Streamable HTTP Virtual Server Support** (#320) - Full virtual server support for Streamable HTTP
* **SSE Keepalive Configuration** (#690) - Configurable keepalive events for SSE transport
* **Enhanced Tool Annotations** (#774) - Fixed and improved tool annotation system

#### **🚀 Performance & Infrastructure**
* **Mutation Testing** (#280, #256) - Comprehensive mutation testing with mutmut for test quality
* **Async Performance Testing** (#254) - Async code testing and performance profiling
* **Database Caching Improvements** (#794) - Enhanced caching with database as cache type
* **Connection Optimizations** (#787) - Improved connection handling and authentication decoding

### Fixed

#### **🐛 Critical Bug Fixes**
* **Virtual Server Functionality** (#704) - Fixed virtual servers not working as advertised in v0.5.0
* **Tool Invocation Errors** (#753, #696) - Fixed tool invocation returning 'Invalid method' errors
* **Streamable HTTP Issues** (#728, #560) - Fixed translation feature connection and tool listing issues
* **Database Migration** (#661, #478, #479) - Fixed database migration issues during doctest execution
* **Resource & Prompt Loading** (#716, #393) - Fixed resources and prompts not displaying in Admin Dashboard

#### **🔧 Tool & Gateway Management**
* **Tool Edit Screen Issues** (#715, #786) - Fixed field mismatch and MCP tool validation errors
* **Duplicate Gateway Registration** (#649) - Fixed bypassing of uniqueness check for equivalent URLs
* **Gateway Registration Failures** (#646) - Fixed MCP Server/Federated Gateway registration issues
* **Tool Description Display** (#557) - Fixed cleanup of tool descriptions (newline removal, text truncation)

#### **🚦 Connection & Transport Issues**
* **DNS Resolution Issues** (#744) - Fixed gateway failures with CDNs/load balancers
* **Docker Container Issues** (#560) - Fixed tool listing when running inside Docker
* **Connection Authentication** - Fixed auth header issues and connection reliability
* **Session Management** (#518) - Fixed Redis runtime errors with multiple sessions

#### **🖥️ UI/UX Improvements**
* **Tool Annotations Display** (#774) - Fixed annotations not working with improved specificity
* **Escape Key Handler** (#802) - Added event handler for escape key functionality
* **Content Validation** (#436) - Fixed content length verification when headers absent
* **Resource MIME Types** (#520) - Fixed resource mime-type always storing as text/plain

### Changed

#### **🔄 Architecture & Protocol Updates**
* **Wrapper Functionality** (#779, #780) - Major redesign of wrapper functionality for performance
* **Integration Type Migration** (#452) - Removed "Integration Type: MCP", now supports only REST
* **Transport Protocol Updates** - Enhanced Streamable HTTP support with virtual servers
* **Plugin Configuration** - New plugin configuration system with enabled/disabled flags (#679)

#### **📊 Metrics & Monitoring Enhancements** (#368)
* **Enhanced Metrics Tab UI** - Virtual servers and top 5 performance tables
* **Comprehensive Metrics Collection** - Improved metrics for A2A agents, plugins, and tools
* **Performance Monitoring** - Better performance tracking across all system components

#### **🔧 Developer Experience Improvements**
* **Enhanced Error Messages** (#666, #672) - Improved error handling throughout main.py and frontend
* **Better Validation** (#694) - Enhanced validation for gateway creation and all endpoints
* **Documentation Updates** - Improved plugin development workflow and architecture documentation

#### **⚙️ Configuration & Environment**
* **Plugin Configuration** - New `plugins/config.yaml` system with enable/disable flags
* **A2A Configuration** - Comprehensive A2A configuration options with feature flags
* **Security Configuration** - Enhanced security configuration validation and startup checks

### Security

* **OAuth 2.0 Integration** - Secure OAuth authentication flow support
* **Enhanced Header Security** - Improved HTTP header passthrough with security validation
* **Well-Known URI Security** - Secure implementation of security.txt and robots.txt handlers
* **Plugin Security Model** - Secure plugin loading with manifest validation
* **A2A Security** - Encrypted credential storage for A2A agent authentication

### Infrastructure & DevOps

* **Comprehensive Testing** - Mutation testing, fuzz testing, async performance testing
* **Enhanced CI/CD** - Improved build processes with better error handling
* **Plugin Development Tools** - CLI tools for plugin authoring and packaging
* **Observability Integration** - Full OpenTelemetry and Phoenix integration

### Performance

* **Bulk Import Optimization** - Efficient batch processing for large-scale tool imports
* **Database Caching** - Enhanced caching strategies with database-backed cache
* **Connection Pool Management** - Optimized connection handling for better performance
* **Async Processing** - Improved async handling throughout the system

---

### 🌟 Release Contributors

This release represents a major milestone in ContextForge's evolution toward enterprise-grade security, scale, and intelligent automation. With contributions from developers worldwide, 0.6.0 delivers groundbreaking features including a comprehensive plugin framework, A2A agent integration, and advanced observability.

#### 🏆 Top Contributors in 0.6.0
- **Mihai Criveti** (@crivetimihai) - Release coordination, A2A architecture, plugin framework, OpenTelemetry integration, and comprehensive testing infrastructure
- **Manav Gupta** (@manavg) - Transport-translation enhancements, MCP eval server, reverse proxy implementation, and protocol optimizations
- **Madhav Kandukuri** (@madhav165) - Tool service refactoring, database optimizations, UI improvements, and performance enhancements
- **Keval Mahajan** (@kevalmahajan) - Plugin architecture, A2A catalog implementation, authentication improvements, and security enhancements

#### 🎉 New Contributors
Welcome to our first-time contributors who joined us in 0.6.0:

- **Multiple Contributors** - Multiple contributors helped with OAuth implementation, bulk import features, UI enhancements, and bug fixes across the codebase
- **Community Contributors** - Various developers contributed to plugin development, testing improvements, and documentation updates

#### 💪 Returning Contributors
Thank you to our dedicated contributors who continue to strengthen ContextForge:

- **Core Team Members** - Continued contributions to architecture, testing, documentation, and feature development
- **Community Members** - Ongoing support with bug reports, feature requests, and code improvements

This release showcases the power of open-source collaboration, bringing together expertise in AI/ML, distributed systems, security, and developer experience to create a truly enterprise-ready MCP gateway solution.

---

## [0.5.0] - 2025-08-06 - Enterprise Operability, Auth, Configuration & Observability

### Overview

This release focuses on enterprise-grade operability with **45 issues resolved**, bringing major improvements to authentication, configuration management, error handling, and developer experience. Key achievements include:

- **Enhanced JWT token security** with mandatory expiration when configured
- **Improved UI/UX** with better error messages, validation, and test tool enhancements
- **Stronger input validation** across all endpoints with XSS prevention
- **Developer productivity** improvements including file-specific linting and enhanced Makefile
- **Better observability** with masked sensitive data and improved status reporting

### Added

#### **Security & Authentication**
* **JWT Token Expiration Enforcement** (#425) - Made JWT token expiration mandatory when `REQUIRE_TOKEN_EXPIRATION=true`
* **Masked Authentication Values** (#601, #602) - Auth credentials now properly masked in API responses for gateways
* **API Docs Basic Auth Support** (#663) - Added basic authentication support for API documentation endpoints with `DOCS_BASIC_AUTH_ENABLED` flag
* **Enhanced XSS Prevention** (#576) - Added validation for RPC methods to prevent XSS attacks
* **SPDX License Headers** (#315, #317, #656) - Added script to verify and fix file headers with SPDX compliance

#### **Developer Experience**
* **File-Specific Linting** (#410, #660) - Added `make lint filename|dirname` target for targeted linting
* **MCP Server Name Column** (#506, #624) - New "MCP Server Name" column in Global tools/resources for better visibility
* **Export Connection Strings** (#154) - Enhanced connection string export for various clients from UI and API
* **Time Server Integration** (#403, #637) - Added time server to docker-compose.yaml for testing
* **Enhanced Makefile** (#365, #397, #507, #597, #608, #611, #612) - Major Makefile improvements:
  - Fixed database migration commands
  - Added comprehensive file-specific linting support
  - Improved formatting and readability
  - Consolidated run-gunicorn scripts
  - Added `.PHONY` declarations where missing
  - Fixed multiple server startup prevention (#430)

#### **UI/UX Improvements**
* **Test Tool Enhancements**:
  - Display default values from input_schema (#623, #644)
  - Fixed boolean inputs passing as on/off instead of true/false (#622)
  - Fixed array inputs being passed as strings (#620, #641)
  - Support for multiline text input (#650)
  - Improved parameter type conversion logic (#628)
* **Checkbox Selection** (#392, #619) - Added checkbox selection for servers, tools, and resources in UI
* **Improved Error Messages** (#357, #363, #569, #607, #629, #633, #648) - Comprehensive error message improvements:
  - More user-friendly error messages throughout
  - Better validation feedback for gateways, tools, prompts
  - Fixed "Unexpected error when registering gateway with same name" (#603)
  - Enhanced error handling for add/edit operations

#### **Code Quality & Testing**
* **Security Scanners**:
  - Added Snyk security scanning (#638, #639)
  - Integrated DevSkim static analysis tool (#590, #592)
  - Added nodejsscan for JavaScript security (#499)
* **Web Linting** (#390, #614) - Added lint-web to CI/CD with additional linters (jshint, jscpd, markuplint)
* **Package Linters** (#615, #616) - Added pypi package linters: check-manifest and pyroma

### Fixed

#### **Critical Bugs**
* **Gateway Issues**:
  - Fixed gateway ID returned as null by Create API (#521)
  - Fixed duplicate gateway registration bypassing uniqueness check (#603, #649)
  - Gateway update no longer fails silently in UI (#630)
  - Fixed validation for invalid gateway URLs (#578)
  - Improved STREAMABLEHTTP transport validation (#662)
  - Fixed unexpected error when registering gateway with same name (#603)
* **Tool & Resource Handling**:
  - Fixed edit tool update failures with integration_type="REST" (#579)
  - Fixed inconsistent acceptable length of tool names (#631, #651)
  - Fixed long input names being reflected in error messages (#598)
  - Fixed edit tool sending invalid "STREAMABLE" value (#610)
  - Fixed GitHub MCP Server registration flow (#584)
* **Authentication & Security**:
  - Fixed auth_username and auth_password not being set correctly (#472)
  - Fixed _populate_auth functionality (#471)
  - Properly masked auth values in gateway APIs (#601)

#### **UI/UX Fixes**
* **Edit Functionality**:
  - Fixed edit prompt failing when template field is empty (#591)
  - Fixed edit screens for servers and resources (#633, #648)
  - Improved consistency in displaying error messages (#357)
* **Version Panel & Status**:
  - Clarified difference between "Reachable" and "Available" status (#373, #621)
  - Fixed service status display in version panel
* **Input Validation**:
  - Fixed array input parsing in test tool UI (#620, #641)
  - Fixed boolean input handling (#622)
  - Added support for multiline text input (#650)

#### **Infrastructure & Build**
* **Docker & Deployment**:
  - Fixed database migration commands in Makefile (#365)
  - Resolved Docker container issues (#560)
  - Fixed internal server errors during CRUD operations (#85)
* **Documentation & API**:
  - Fixed OpenAPI title to "ContextForge" (#522)
  - Added mcp-cli documentation (#46)
  - Fixed invalid HTTP request logs (#434)
* **Code Quality**:
  - Fixed redundant conditional expressions (#423, #653)
  - Fixed lint-web issues in admin.js (#613)
  - Updated default .env examples to enable UI (#498)

### Changed

#### **Configuration & Defaults**
* **UI Enabled by Default** - Updated .env.example to set `MCPGATEWAY_UI_ENABLED=true` and `MCPGATEWAY_ADMIN_API_ENABLED=true`
* **Enhanced Validation** - Stricter validation rules for gateway URLs, tool names, and input parameters
* **Improved Error Handling** - More descriptive and actionable error messages across all operations

#### **Performance & Reliability**
* **Connection Handling** - Better retry mechanisms and timeout configurations
* **Session Management** - Improved stateful session handling for Streamable HTTP
* **Resource Management** - Enhanced cleanup and resource disposal

#### **Developer Workflow**
* **Simplified Scripts** - Consolidated run-gunicorn scripts into single improved version
* **Better Testing** - Enhanced test coverage with additional security and validation tests
* **Improved Tooling** - Comprehensive linting and security scanning integration

### Security

* Mandatory JWT token expiration when configured
* Masked sensitive authentication data in API responses
* Enhanced XSS prevention in RPC methods
* Comprehensive security scanning with Snyk, DevSkim, and nodejsscan
* SPDX-compliant file headers for license compliance

### Infrastructure

* Improved Makefile with better target organization and documentation
* Enhanced Docker compose with integrated time server
* Better CI/CD with comprehensive linting and security checks
* Simplified deployment with consolidated scripts

---

### 🌟 Release Contributors

This release represents a major step forward in enterprise readiness with contributions from developers worldwide focusing on security, usability, and operational excellence.

#### 🏆 Top Contributors in 0.5.0
- **Mihai Criveti** (@crivetimihai) - Release coordinator, infrastructure improvements, security enhancements
- **Madhav Kandukuri** (@madhav165) - XSS prevention, validation improvements, security fixes
- **Keval Mahajan** (@kevalmahajan) - UI enhancements, test tool improvements, checkbox implementation
- **Manav Gupta** - File-specific linting support and Makefile improvements
- **Rakhi Dutta** (@rakdutta) - Comprehensive error message improvements across add/edit operations
- **Shoumi Mukherjee** (@shoummu1) - Array input parsing, tool creation fixes, UI improvements

#### 🎉 New Contributors
Welcome to our first-time contributors who joined us in 0.5.0:

- **JimmyLiao** (@jimmyliao) - Fixed STREAMABLEHTTP transport validation
- **Arnav Bhattacharya** (@arnav264) - Added file header verification script
- **Guoqiang Ding** (@dgq8211) - Fixed tool parameter type conversion and API docs auth
- **Pascal Roessner** (@roessner) - Added ContextForge Name to tools overview
- **Kumar Tiger** (@kumar-tiger) - Fixed duplicate gateway name registration
- **Shamsul Arefin** (@shams) - Improved JavaScript validation patterns and UUID support
- **Emmanuel Ferdman** (@emmanuelferdman) - Fixed prompt service test cases
- **Tomas Pilar** (@thomas7pilar) - Fixed missing ID in gateway response and auth flag issues

#### 💪 Returning Contributors
Thank you to our dedicated contributors who continue to strengthen ContextForge:

- **Nayana R Gowda** - Fixed redundant conditional expressions and Makefile formatting
- **Mohan Lakshmaiah** - Improved tool name consistency validation
- **Abdul Samad** - Continued UI polish and improvements
- **Satya** (@TS0713) - Gateway URL validation improvements
- **ChrisPC-39** - Updated default .env to enable UI and added tool search functionality

---

## [0.4.0] - 2025-07-22 - Security, Bugfixes, Resilience & Code Quality

### Security Notice

> **This is a security-focused release. Upgrading is highly recommended.**
>
> This release continues our security-first approach with the Admin UI and Admin API **disabled by default**. To enable these features for local development, update your `.env` file:
> ```bash
> # Enable the visual Admin UI (true/false)
> MCPGATEWAY_UI_ENABLED=true
>
> # Enable the Admin API endpoints (true/false)
> MCPGATEWAY_ADMIN_API_ENABLED=true
> ```

### Overview

This release represents a major milestone in code quality, security, and reliability. With [59 issues resolved](https://github.com/IBM/mcp-context-forge/issues?q=is%3Aissue%20state%3Aclosed%20milestone%3A%22Release%200.4.0%22), we've achieved:
- **100% security scanner compliance** (Bandit, container review tooling, nodejsscan)
- **60% docstring coverage** with enhanced documentation
- **82% pytest coverage** including end-to-end testing and security tests
- **10/10 Pylint score** across the entire codebase (along existing 100% pass for ruff, pre-commit)
- **Comprehensive input validation** security test suite, checking for security issues and input validation
- **Smart retry mechanisms** with exponential backoff for resilient connections

### Added

* **Resilience & Reliability**:
  * **HTTPX Client with Smart Retry** (#456) - Automatic retry with exponential backoff and jitter for failed requests
  * **Docker HEALTHCHECK** (#362) - Container health monitoring for production deployments
  * **Enhanced Error Handling** - Replaced assert statements with proper exceptions throughout codebase

* **Developer Experience**:
  * **Test MCP Server Connectivity Tool** (#181) - Debug and validate gateway connections directly from Admin UI
  * **Persistent Admin UI Filter State** (#177) - Filters and preferences persist across page refreshes
  * **Contextual Hover-Help Tooltips** (#233) - Inline help throughout the UI for better user guidance
  * **mcp-cli Documentation** (#46) - Comprehensive guide for using ContextForge with the official CLI
  * **JSON-RPC Developer Guide** (#19) - Complete curl command examples for API integration

* **Security Enhancements**:
  * **Comprehensive Input Validation Test Suite** (#552) - Extensive security tests for all input scenarios
  * **Additional Security Scanners** (#415) - Added nodejsscan (#499) for JavaScript security analysis
  * **Enhanced Validation Rules** (#339, #340) - Stricter input validation across all API endpoints
  * **Output Escaping in UI** (#336) - Proper HTML escaping for all user-controlled content

* **Code Quality Tools**:
  * **Dead Code Detection** (#305) - Vulture and unimport integration for cleaner codebase
  * **Security Vulnerability Scanning** (#279) - container review integration in the CI/CD pipeline
  * **60% Doctest Coverage** (#249) - Executable documentation examples with automated testing

### Fixed

* **Critical Bugs**:
  * **STREAMABLEHTTP Transport** (#213) - Fixed critical issues preventing use of Streamable HTTP
  * **Authentication Handling** (#232) - Resolved "Auth to None" failures
  * **Gateway Authentication** (#471, #472) - Fixed auth_username and auth_password not being set correctly
  * **XSS Prevention** (#361) - Prompt and RPC endpoints now properly validate content
  * **Transport Validation** (#359) - Gateway validation now correctly rejects invalid transport types

* **UI/UX Improvements**:
  * **Dark Theme Visibility** (#366) - Fixed contrast and readability issues in dark mode
  * **Test Server Connectivity** (#367) - Repaired broken connectivity testing feature
  * **Duplicate Server Names** (#476) - UI now properly shows errors for duplicate names
  * **Edit Screen Population** (#354) - Fixed fields not populating when editing entities
  * **Annotations Editor** (#356) - Annotations are now properly editable
  * **Resource Data Handling** (#352) - Fixed incorrect data mapping in resources
  * **UI Element Spacing** (#355) - Removed large empty spaces in text editors
  * **Metrics Loading Warning** (#374) - Eliminated console warnings for missing elements

* **API & Backend**:
  * **Federation HTTPS Detection** (#424) - Gateway now respects X-Forwarded-Proto headers
  * **Version Endpoint** (#369, #382) - API now returns proper semantic version
  * **Test Server URL** (#396) - Fixed incorrect URL construction for test connections
  * **Gateway Tool Separator** (#387) - Now respects GATEWAY_TOOL_NAME_SEPARATOR configuration
  * **UI-Disabled Mode** (#378) - Unit tests now properly handle disabled UI scenarios

* **Infrastructure & CI/CD**:
  * **Makefile Improvements** (#371, #433) - Fixed Docker/Podman detection and venv handling
  * **GHCR Push Logic** (#384) - Container images no longer incorrectly pushed on PRs
  * **OpenAPI Documentation** (#522) - Fixed title formatting in API specification
  * **Test Isolation** (#495) - Fixed test_admin_tool_name_conflict affecting actual database
  * **Unused Config Removal** (#419) - Removed deprecated lock_file_path from configuration

### Changed

* **Code Quality Achievements**:
  * **60% Docstring Coverage** (#467) - Every function and class now fully documented, complementing 82% pytest coverage
  * **Zero Bandit Issues** (#421) - All security linting issues resolved
  * **10/10 Pylint Score** (#210) - Perfect code quality score maintained
  * **Zero Web Stack Lint Issues** (#338) - Clean JavaScript and HTML throughout

* **Security Improvements**:
  * **Enhanced Input Validation** - Stricter backend validation rules with configurable limits, with additional UI validation rules
  * **Removed Git Commands** (#416) - Version detection no longer uses subprocess calls
  * **Secure Error Handling** (#412) - Better exception handling without information leakage

* **Developer Workflow**:
  * **E2E Acceptance Test Documentation** (#399) - Comprehensive testing guide
  * **Security Policy Documentation** (#376) - Clear security guidelines on GitHub Pages
  * **Pre-commit Configuration** (#375) - yamllint now correctly ignores node_modules
  * **PATCH Method Support** (#508) - REST API integration now properly supports PATCH

### Security

* All security scanners now pass with zero issues: Bandit, container review tooling, nodejsscan
* Comprehensive input validation prevents XSS, SQL injection, and other attacks
* Secure defaults with UI and Admin API disabled unless explicitly enabled
* Enhanced error handling prevents information disclosure
* Regular security scanning integrated into CI/CD pipeline

### Infrastructure

* Docker health checks for production readiness
* Improved Makefile with OS detection and better error handling
* Enhanced CI/CD with security scanning and code quality gates
* Better test isolation and coverage reporting

---

### 🌟 Release Contributors

**This release represents our commitment to enterprise-grade security and code quality. Thanks to our amazing contributors who made this security-focused release possible!**

#### 🏆 Top Contributors in 0.4.0
- **Mihai Criveti** (@crivetimihai) - Release coordinator, security improvements, and extensive testing infrastructure
- **Madhav Kandukuri** (@madhav165) - Major input validation framework, security fixes, and test coverage improvements
- **Keval Mahajan** (@kevalmahajan) - HTTPX retry mechanism implementation and UI improvements
- **Manav Gupta** (@manavgup) - Comprehensive doctest coverage and Playwright test suite

#### 🎉 New Contributors
Welcome to our first-time contributors who joined us in 0.4.0:

- **Satya** (@TS0713) - Fixed duplicate server name handling and invalid transport type validation
- **Guoqiang Ding** (@dgq8211) - Improved tool description display with proper line wrapping
- **Rakhi Dutta** (@rakdutta) - Enhanced error messages for better user experience
- **Nayana R Gowda** - Fixed CodeMirror layout spacing issues
- **Mohan Lakshmaiah** - Contributed UI/UX improvements and test case updates
- **Shoumi Mukherjee** - Fixed resource data handling in the UI
- **Reeve Barreto** (@reevebarreto) - Implemented the Test MCP Server Connectivity feature
- **ChrisPC-39/Sebastian** - Achieved 10/10 Pylint score and added security scanners
- **Jason Frey** (@fryguy9) - Improved GitHub Actions with official IBM Cloud CLI action

#### 💪 Returning Contributors
Thank you to our dedicated contributors who continue to strengthen ContextForge:

- **Thong Bui** - REST API enhancements including PATCH support and path parameters
- **Abdul Samad** - Dark mode improvements and UI polish

This release represents a true community effort with contributions from developers around the world. Your dedication to security, code quality, and user experience has made ContextForge more robust and enterprise-ready than ever!

---

## [0.3.1] - 2025-07-11 - Security and Data Validation (Pydantic, UI)

### Security Improvements

> This release adds enhanced validation rules in the Pydantic data models to help prevent XSS injection when data from untrusted MCP servers is displayed in downstream UIs. You should still ensure any downstream agents and applications perform data sanitization coming from untrusted MCP servers (apply defense in depth).

> Data validation has been strengthened across all API endpoints (/admin and main), with additional input and output validation in the UI to improve overall security.

> The Admin UI continues to follow security best practices with localhost-only access by default and feature flag controls - now set to disabled by default, as shown in `.env.example` file (`MCPGATEWAY_UI_ENABLED=false` and `MCPGATEWAY_ADMIN_API_ENABLED=false`).

* **Comprehensive Input Validation Framework** (#339, #340):
  * Enhanced data validation for all `/admin` endpoints - tools, resources, prompts, gateways, and servers
  * Extended validation framework to all non-admin API endpoints for consistent data integrity
  * Implemented configurable validation rules with sensible defaults:
    - Character restrictions: names `^[a-zA-Z0-9_\-\s]+$`, tool names `^[a-zA-Z][a-zA-Z0-9_]*$`
    - URL scheme validation for approved protocols (`http://`, `https://`, `ws://`, `wss://`)
    - JSON nesting depth limits (default: 10 levels) to prevent resource exhaustion
    - Field-specific length limits (names: 255, descriptions: 4KB, content: 1MB)
    - MIME type validation for resources
  * Clear, helpful error messages guide users to correct input formats

* **Enhanced Output Handling in Admin UI** (#336):
  * Improved data display safety - all user-controlled content now properly HTML-escaped
  * Protected fields include prompt templates, tool names/annotations, resource content, gateway configs
  * Ensures user data displays as intended without unexpected behavior

### Added

* **Test MCP Server Connectivity Tool** (#181) - new debugging feature in Admin UI to validate gateway connections
* **Persistent Admin UI Filter State** (#177) - filters and view preferences now persist across page refreshes
* **Revamped UI Components** - metrics and version tabs rewritten from scratch for consistency with overall UI layout

### Changed

* **Code Quality - Zero Lint Status** (#338):
  * Resolved all 312 code quality issues across the web stack
  * Updated 14 JavaScript patterns to follow best practices
  * Corrected 2 HTML structure improvements
  * Standardized JavaScript naming conventions
  * Removed unused code for cleaner maintenance

* **Validation Configuration** - new environment variables for customization. Update your `.env`:
  ```bash
  VALIDATION_MAX_NAME_LENGTH=255
  VALIDATION_MAX_DESCRIPTION_LENGTH=4096
  VALIDATION_MAX_JSON_DEPTH=30
  VALIDATION_ALLOWED_URL_SCHEMES=["http://", "https://", "ws://", "wss://"]
  ```

* **Performance** - validation overhead kept under 10ms per request with efficient patterns

---

## [0.3.0] - 2025-07-08

### Added

* **Transport-Translation Bridge (`mcpgateway.translate`)** - bridges local JSON-RPC/stdio servers to HTTP/SSE and vice versa:
  * Expose local stdio MCP servers over SSE endpoints with session management
  * Bridge remote SSE endpoints to local stdio for seamless integration
  * Built-in keepalive mechanisms and unique session identifiers
  * Full CLI support: `python3 -m mcpgateway.translate --stdio "uvx mcp-server-git" --port 9000`

* **Tool Annotations & Metadata** - comprehensive tool annotation system:
  * New `annotations` JSON column in tools table for storing rich metadata
  * UI support for viewing and managing tool annotations
  * Alembic migration scripts for smooth database upgrades (`e4fc04d1a442`)

* **Multi-server Tool Federations** - resolved tool name conflicts across gateways (#116):
  * **Composite Key & UUIDs for Tool Identity** - tools now uniquely identified by `(gateway_id, name)` instead of global name uniqueness
  * Generated `qualified_name` field (`gateway.tool`) for human-readable tool references
  * UUID primary keys for Gateways, Tools, and Servers for future-proof references
  * Enables adding multiple gateways with same-named tools (e.g., multiple `google` tools)

* **Auto-healing & Visibility** - enhanced gateway and tool status management (#159):
  * **Separated `is_active` into `enabled` and `reachable` fields** for better status granularity (#303)
  * Auto-activation of MCP servers when they come back online after being marked unreachable
  * Improved status visibility in Admin UI with proper enabled/reachable indicators

* **Export Connection Strings** - one-click client integration (#154):
  * Generate ready-made configs for LangChain, Claude Desktop, and other MCP clients
  * `/servers/{id}/connect` API endpoint for programmatic access
  * Download connection strings directly from Admin UI

* **Configurable Connection Retries** - resilient startup behavior (#179):
  * `DB_MAX_RETRIES` and `DB_RETRY_INTERVAL_MS` for database connections
  * `REDIS_MAX_RETRIES` and `REDIS_RETRY_INTERVAL_MS` for Redis connections
  * Prevents gateway crashes during slow service startup in containerized environments
  * Sensible defaults (3 retries × 2000ms) with full configurability

* **Dynamic UI Picker** - enhanced tool/resource/prompt association (#135):
  * Searchable multi-select dropdowns replace raw CSV input fields
  * Preview tool metadata (description, request type, integration type) in picker
  * Maintains API compatibility with CSV backend format

* **Developer Experience Improvements**:
  * **Developer Workstation Setup Guide** for Mac (Intel/ARM), Linux, and Windows (#18)
  * Comprehensive environment setup instructions including Docker/Podman, WSL2, and common gotchas
  * Signing commits guide with proper gitconfig examples

* **Infrastructure & DevOps**:
  * **Enhanced Helm charts** with health probes, HPA support, and migration jobs
  * **Fast Go MCP server example** (`mcp-fast-time-server`) for high-performance demos (#265)
  * Database migration management with proper Alembic integration
  * Init containers for database readiness checks

### Changed

* **Database Schema Evolution**:
  * `tools.name` no longer globally unique - now uses composite key `(gateway_id, name)`
  * Migration from single `is_active` field to separate `enabled` and `reachable` boolean fields
  * Added UUID primary keys for better federation support and URL-safe references
  * Moved Alembic configuration inside `mcpgateway` package for proper wheel packaging

* **Enhanced Federation Manager**:
  * Updated to use new `enabled` and `reachable` fields instead of deprecated `is_active`
  * Improved gateway synchronization and health check logic
  * Better error handling for offline tools and gateways

* **Improved Code Quality**:
  * **Fixed Pydantic v2 compatibility** - replaced deprecated patterns:
    * `Field(..., env=...)` → `model_config` with BaseSettings
    * `class Config` → `model_config = ConfigDict(...)`
    * `@validator` → `@field_validator`
    * `.dict()` → `.model_dump()`, `.parse_obj()` → `.model_validate()`
  * **Replaced deprecated stdlib functions** - `datetime.utcnow()` → `datetime.now(timezone.utc)`
  * **Pylint improvements** across codebase with better configuration and reduced warnings

* **File System & Deployment**:
  * **Fixed file lock path** - now correctly uses `/tmp/gateway_service_leader.lock` instead of current directory (#316)
  * Improved Docker and Helm deployment with proper health checks and resource limits
  * Better CI/CD integration with updated linting and testing workflows

### Fixed

* **UI/UX Fixes**:
  * **Close button for parameter input** in Global Tools tab now works correctly (#189)
  * **Gateway modal status display** - fixed `isActive` → `enabled && reachable` logic (#303)
  * Dark mode improvements and consistent theme application (#26)

* **API & Backend Fixes**:
  * **Gateway reactivation warnings** - fixed 'dict' object Pydantic model errors (#28)
  * **GitHub Remote Server addition** - resolved server registration flow issues (#152)
  * **REST path parameter substitution** - improved payload handling for REST APIs (#100)
  * **Missing await on coroutine** - fixed async response handling in tool service

* **Build & Packaging**:
  * **Alembic configuration packaging** - migration scripts now properly included in pip wheels (#302)
  * **SBOM generation failure** - fixed documentation build issues (#132)
  * **Makefile image target** - resolved Docker build and documentation generation (#131)

* **Testing & Quality**:
  * **Improved test coverage** - especially in `test_tool_service.py` reaching 90%+ coverage
  * **Redis connection handling** - better error handling and lazy imports
  * **Fixed flaky tests** and improved stability across test suite
  * **Pydantic v2 compatibility warnings** - resolved deprecated patterns and stdlib functions (#197)

### Security

* **Enhanced connection validation** with configurable retry mechanisms
* **Improved credential handling** in Basic Auth and JWT implementations
* **Better error handling** to prevent information leakage in federation scenarios

---

### 🙌 New contributors in 0.3.0

Thanks to the **first-time contributors** who delivered features in 0.3.0:

| Contributor              | Contributions                                                               |
| ------------------------ | --------------------------------------------------------------------------- |
| **Irusha Basukala**      | Comprehensive Developer Workstation Setup Guide for Mac, Linux, and Windows |
| **Michael Moyles**       | Fixed close button functionality for parameter input scheme in UI           |
| **Reeve Barreto**        | Configurable connection retries for DB and Redis with extensive testing     |
| **Chris PC-39**          | Major pylint improvements and code quality enhancements                     |
| **Ruslan Magana**        | Watsonx.ai Agent documentation and integration guides                       |
| **Shaikh Quader**        | macOS-specific setup documentation                                          |
| **Mohan Lakshmaiah**     | Test case updates and coverage improvements                                 |

### 🙏 Returning contributors who delivered in 0.3.0

| Contributor          | Key contributions                                                                                                                                                                                                                   |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Mihai Criveti**    | **Release coordination**, code reviews, mcpgateway.translate stdio ↔ SSE, overall architecture, Issue Creation, Helm chart enhancements, HPA support, pylint configuration, documentation updates, isort cleanup, and infrastructure improvements                                                                         |
| **Manav Gupta**      | **Transport-Translation Bridge** mcpgateway.translate Reverse SSE ↔ stdio bridging,                                                                                                                |
| **Madhav Kandukuri** | **Composite Key & UUIDs migration**, Alembic integration, extensive test coverage improvements, database schema evolution, and tool service enhancements                                                                            |
| **Keval Mahajan**    | **Auto-healing capabilities**, enabled/reachable status migration, federation UI improvements, file lock path fixes, and wrapper functionality                                                                                      |

## [0.2.0] - 2025-06-24

### Added

* **Streamable HTTP transport** - full first-class support for MCP's new default transport (deprecated SSE):

  * gateway accepts Streamable HTTP client connections (stateful & stateless). SSE support retained.
  * UI & API allow registering Streamable HTTP MCP servers with health checks, auth & time-outs
  * UI now shows a *transport* column for each gateway/tool;
* **Authentication & stateful sessions** for Streamable HTTP clients/servers (Basic/Bearer headers, session persistence).
* **Gateway hardening** - connection-level time-outs and smarter health-check retries to avoid UI hangs
* **Fast Go MCP server example** - high-performance reference server for benchmarking/demos.
* **Exportable connection strings** - one-click download & `/servers/{id}/connect` API that generates ready-made configs for LangChain, Claude Desktop, etc. (closed #154).
* **Infrastructure as Code** - initial Terraform & Ansible scripts for cloud installs.
* **Developer tooling & UX**

  * `tox`, GH Actions *pytest + coverage* workflow
  * pre-commit linters (ruff, flake8, yamllint) & security scans
  * dark-mode theme and compact version-info panel in Admin UI
  * developer onboarding checklist in docs.
* **Deployment assets** - Helm charts now accept external secrets/Redis; Fly.io guide; Docker-compose local-image switch; Helm deployment walkthrough.

### Changed

* **Minimum supported Python is now 3.11**; CI upgraded to Ubuntu 24.04 / Python 3.12.
* Added detailed **context-merging algorithm** notes to docs.
* Refreshed Helm charts, Makefile targets, JWT helper CLI and SBOM generation; tightened typing & linting.
* 333 unit-tests now pass; major refactors in federation, tool, resource & gateway services improve reliability.

### Fixed

* SBOM generation failure in `make docs` (#132) and Makefile `images` target (#131).
* GitHub Remote MCP server addition flow (#152).
* REST path-parameter & payload substitution issues (#100).
* Numerous flaky tests, missing dependencies and mypy/flake8 violations across the code-base .

### Security

* Dependency bumps and security-policy updates; CVE scans added to pre-commit & CI (commit ed972a8).

### 🙌 New contributors in 0.2.0

Thanks to the new **first-time contributors** who jumped in between 0.1.1 → 0.2.0:

| Contributor              | First delivered in 0.2.0                                                          |
| ------------------------ | --------------------------------------------------------------------------------- |
| **Abdul Samad**          | Dark-mode styling across the Admin UI and a more compact version-info panel       |
| **Arun Babu Neelicattu** | Bumped the minimum supported Python to 3.11 in pyproject.toml                     |
| **Manoj Jahgirdar**      | Polished the Docs home page / index                                               |
| **Shoumi Mukherjee**     | General documentation clean-ups and quick-start clarifications                    |
| **Thong Bui**            | REST adapter: path-parameter (`{id}`) support, `PATCH` handling and 204 responses |

Welcome aboard-your PRs made 0.2.0 measurably better! 🎉

---

### 🙏 Returning contributors who went the extra mile in 0.2.0

| Contributor          | Highlights this release                                                                                                                                                                                                                                                                                                                                   |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Mihai Criveti**    | Release management & 0.2.0 version bump, Helm-chart refactor + deployment guide, full CI revamp (pytest + coverage, pre-commit linters, tox), **333 green unit tests**, security updates, build updates, fully automated deployment to Code Engine, improved helm stack, doc & GIF refresh                                                                                                                                                    |
| **Keval Mahajan**    | Implemented **Streamable HTTP** transport (client + server) with auth & stateful sessions, transport column in UI, gateway time-outs, extensive test fixes and linting                                                                                                                                                                                    |
| **Madhav Kandukuri** |- Wrote **ADRs for tool-federation & dropdown UX** <br>- Polished the new **dark-mode** theme<br>- Authored **Issue #154** that specified the connection-string export feature<br>- Plus multiple stability fixes (async DB, gateway add/del, UV sync, Basic-Auth headers) |
| **Manav Gupta**      | Fixed SBOM generation & license verification, repaired Makefile image/doc targets, improved Docker quick-start and Fly.io deployment docs                                                                                                                                                                                                                 |

*Huge thanks for keeping the momentum going! 🚀*


## [0.1.1] - 2025-06-14

### Added

* Added mcpgateway/translate.py (initial version) to convert stdio -> SSE
* Moved mcpgateway-wrapper to mcpgateway/wrapper.py so it can run as a Python module (python3 -m mcpgateway.wrapper)
* Integrated version into UI. API and separate /version endpoint also available.
* Added /ready endpoint
* Multiple new Makefile and packaging targets for maintaing the release
* New helm charts and associated documentation

### Fixed

* Fixed errors related to deleting gateways when metrics are associated with their tools
* Fixed gateway addition errors when tools overlap. We add the missing tools when tool names overlap.
* Improved logging by capturing ExceptionGroups correctly and showing specific errors
* Fixed headers for basic authorization in tools and gateways

## [0.1.0] - 2025-06-01

### Added

Initial public release of ContextForge - a FastAPI-based gateway and federation layer for the Model Context Protocol (MCP). This preview brings a fully-featured core, production-grade deployment assets and an opinionated developer experience.

Setting up GitHub repo, CI/CD with GitHub Actions, templates, `good first issue`, etc.

#### 🚪 Core protocol & gateway
* 📡 **MCP protocol implementation** - initialise, ping, completion, sampling, JSON-RPC fallback
* 🌐 **Gateway layer** in front of multiple MCP servers with peer discovery & federation

#### 🔄 Adaptation & transport
* 🧩 **Virtual-server wrapper & REST-to-MCP adapter** with JSON-Schema validation, retry & rate-limit policies
* 🔌 **Multi-transport support** - HTTP/JSON-RPC, WebSocket, Server-Sent Events and stdio

#### 🖥️ User interface & security
* 📊 **Web-based Admin UI** (HTMX + Alpine.js + Tailwind) with live metrics
* 🛡️ **JWT & HTTP-Basic authentication**, AES-encrypted credential storage, per-tool rate limits

#### 📦 Packaging & deployment recipes
* 🐳 **Container images** on GHCR, self-signed TLS recipe, health-check endpoint
* 🚀 **Deployment recipes** - Gunicorn config, Docker/Podman/Compose, Kubernetes, Helm, IBM Cloud Code Engine, AWS, Azure, Google Cloud Run

#### 🛠️ Developer & CI tooling
* 📝 **Comprehensive Makefile** (80 + targets), linting, > 400 tests, CI pipelines & badges
* ⚙️ **Dev & CI helpers** - hot-reload dev server, Ruff/Black/Mypy/Bandit, container image scanning, SBOM generation, SonarQube helpers

#### 🗄️ Persistence & performance
* 🐘 **SQLAlchemy ORM** with pluggable back-ends (SQLite default; PostgreSQL, MySQL, etc.)
* 🚦 **Fine-tuned connection pooling** (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_RECYCLE`) for high-concurrency deployments

### 📈 Observability & metrics
* 📜 **Structured JSON logs** and **/metrics endpoint** with per-tool / per-gateway counters

### 📚 Documentation
* 🔗 **Comprehensive MkDocs site** - [https://ibm.github.io/mcp-context-forge/deployment/](https://ibm.github.io/mcp-context-forge/deployment/)


### Changed

* *Nothing - first tagged version.*

### Fixed

* *N/A*

---

### Release links

* **Source diff:** [`v0.1.0`](https://github.com/IBM/mcp-context-forge/releases/tag/v0.1.0)
