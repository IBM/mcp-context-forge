# Tool Plugin Bindings API

Per-tool, per-tenant plugin policy configuration for ContextForge.

## Overview

The Tool Plugin Bindings API lets you configure which plugins run on a specific tool for a specific team — and override the plugin's global `config.yaml` settings with team/tool-specific parameters.

A **binding** is a `(team_id, tool_name, plugin_id)` triple with an associated `mode`, `priority`, and plugin-specific `config`. Bindings are resolved at tool-invoke time and merged on top of the global plugin configuration.

### Supported plugins

`plugin_id` is the **plugin class name** as registered in `config.yaml`. Any plugin loaded by the gateway can be used; the table below lists the commonly bound ones.

| `plugin_id`               | Hook phase        | What it does                                                  |
|---------------------------|-------------------|---------------------------------------------------------------|
| `OutputLengthGuardPlugin` | `tool_post_invoke`| Truncates or blocks responses that exceed a character limit   |
| `RateLimiterPlugin`       | `tool_pre_invoke` | Throttles calls per user, tenant, or tool                     |
| `SecretsDetection`        | `tool_post_invoke`| Detects and optionally redacts/blocks secrets in outputs      |
| `SQLSanitizer`            | `tool_pre_invoke` | Blocks dangerous SQL patterns; strips comments                |

---

## Authentication

All endpoints require a **Bearer JWT** token.

```
Authorization: Bearer <token>
```

Generate a token:

```bash
export TOKEN=$(python -m mcpgateway.utils.create_jwt_token \
  --username admin@example.com --exp 10080 --secret "$JWT_SECRET_KEY")
```

### Required permissions

| Operation         | Required permission       |
|-------------------|---------------------------|
| Create / update   | `tools.manage_plugins`    |
| Read (list)       | `tools.read`              |
| Delete            | `tools.manage_plugins`    |

Non-admin callers can create, update, or delete bindings only in teams visible to their token where they hold
`tools.manage_plugins`. Membership alone does not permit these operations. Unauthorized upserts and deletion by ID
return **403**. Deletion by reference skips bindings in teams where the caller cannot manage plugins.

### Binding configuration visibility

Binding configuration is intentionally readable with `tools.read`. A caller does not need `tools.manage_plugins`
to read a binding, including its full `config` JSON. This lets team readers inspect the policies applied to their
calls without permission to change those policies.

Read access also requires visibility of the binding's owning team within the caller's token scope. Team membership
alone does not bypass the `tools.read` permission check. Unrestricted admins can read bindings across all teams.
Public-only API tokens cannot read team bindings.
Out-of-scope team reads return HTTP 403 for tool bindings and an empty list for A2A bindings.

Treat `config` as data visible to team readers. Do not store secrets in binding configuration.

REST binding mutations require `tools.manage_plugins`. Admin UI binding actions retain their separate
`admin.plugins` permission. Both paths apply permission hooks and enforce the target team's visibility.

This policy applies to both tool and A2A agent bindings:

| Binding type | List route | Team route |
|--------------|------------|------------|
| Tool | `GET /v1/tools/plugin_bindings/` | `GET /v1/tools/plugin_bindings/{team_id}` |
| A2A agent | `GET /v1/a2a-agents/plugin-bindings/` | `GET /v1/a2a-agents/plugin-bindings/{team_id}` |

List routes return only bindings within the caller's token scope, including when filtered by `binding_reference_id`.

---

## Endpoints

### `POST /v1/tools/plugin_bindings`

**Upsert** one or more bindings. Each `(team_id, tool_name, plugin_id)` triple is:

- **Updated in place** if a row already exists (the `id`, `created_at`, and `created_by` are preserved).
- **Inserted** if no matching row exists.

**Stale tool pruning**: a policy with a `binding_reference_id` replaces the tool list for that reference and plugin
within the target team. Existing bindings for tools absent from the incoming `tool_names` list are deleted.
Bindings in other teams remain unchanged.

Removing a team from an upsert request does not delete that team's bindings. To remove an external reference across teams,
use `DELETE /v1/tools/plugin_bindings/?binding_reference_id=<reference>` with a token that can see each target team and
holds `tools.manage_plugins` in each team. Deletion skips teams without that permission. Use deletion by ID for selective
cleanup, because deletion by reference removes every matching binding in the authorized teams.

A2A POST requests also accept the optional `binding_reference_id` field. Use the same reference for subsequent updates.
The A2A list and deletion routes support `binding_reference_id` under `/v1/a2a-agents/plugin-bindings/`.

On success, returns **all created/updated** bindings and immediately invalidates the in-process plugin cache so the new config takes effect on the very next tool call.

#### Request body

```json
{
  "teams": {
    "<team_id>": {
      "policies": [
        {
          "tool_names": ["<tool_name_1>", "<tool_name_2>"],
          "plugin_id": "<PLUGIN_ID>",
          "mode": "enforce | permissive | disabled",
          "priority": 10,
          "binding_reference_id": "<EXTERNAL_BINDING_ID>",
          "config": { /* plugin-specific — see below */ }
        }
      ]
    }
  }
}
```

| Field                       | Type            | Required | Default    | Notes                                                              |
|-----------------------------|-----------------|----------|------------|--------------------------------------------------------------------|
| `teams`                     | object          | ✅        | —          | Keys are `team_id` strings                                         |
| `teams.<id>.policies`       | array           | ✅        | —          | At least one item required                                         |
| `policies[].tool_names`     | string[]        | ✅        | —          | Use `["*"]` to match all tools in the team                         |
| `policies[].plugin_id`      | string          | ✅        | —          | Plugin class name as registered in `config.yaml` (e.g. `OutputLengthGuardPlugin`, `SQLSanitizer`, `RateLimiterPlugin`, `SecretsDetection`) |
| `policies[].mode`           | enum string     | ❌        | `enforce`  | `enforce` = fail on violation; `permissive` = log only; `disabled` = skip |
| `policies[].priority`       | int (1–1000)    | ❌        | `50`       | Lower runs first                                                    |
| `policies[].binding_reference_id` | string   | ❌        | `null`     | External reference ID for correlating this binding with an upstream system. Used for stale-tool pruning on update and bulk delete. Max 255 chars; must match `^[a-zA-Z0-9][a-zA-Z0-9_.-]*$`. |
| `policies[].config`         | object          | ✅        | —          | All config fields for the plugin must be present (full replace, no partial patch) |

#### `mode` semantics

| Value        | Behaviour                                                                 |
|--------------|---------------------------------------------------------------------------|
| `enforce`    | Plugin runs; violations raise an error / block the response               |
| `permissive` | Plugin runs; violations are logged but the response is still returned     |
| `disabled`   | Plugin is skipped entirely for this binding                               |

> **Note:** A binding with `mode: "enforce"` **overrides** a global `mode: "disabled"` in `config.yaml`. Use this to selectively enable a plugin for one team without enabling it globally.

---

### `GET /v1/tools/plugin_bindings`

List bindings within the caller's token scope. Unrestricted admins can list bindings across all teams.

| Query param            | Type   | Required | Description                                          |
|------------------------|--------|----------|------------------------------------------------------|
| `binding_reference_id` | string | ❌        | Filter — return only bindings with this reference ID |

```bash
# All bindings
curl -s -H "Authorization: Bearer $TOKEN" \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq

# Filtered by external reference ID
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings?binding_reference_id=<EXTERNAL_REFERENCE_ID>" | jq
```

---

### `GET /v1/tools/plugin_bindings/{team_id}`

List all bindings for a specific team.

| Query param            | Type   | Required | Description                                                                                          |
|------------------------|--------|----------|------------------------------------------------------------------------------------------------------|
| `binding_reference_id` | string | ❌        | If provided, **takes precedence over `team_id`** — returns bindings with this reference ID within the caller's token scope |

```bash
# All bindings for a team
curl -s -H "Authorization: Bearer $TOKEN" \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings/<YOUR_TEAM_ID> | jq

# Filtered by external reference ID (team_id is ignored when binding_reference_id is present)
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings/<YOUR_TEAM_ID>?binding_reference_id=<EXTERNAL_REFERENCE_ID>" | jq
```

---

### `DELETE /v1/tools/plugin_bindings?binding_reference_id={ref}`

Delete **all** bindings tagged with the given external reference ID. Intended for external systems that need to remove all bindings associated with one of their own reference objects without knowing the internal ContextForge UUIDs.

Returns the deleted records. Returns an empty list (not an error) if no bindings matched.

```bash
curl -s -X DELETE \
  -H "Authorization: Bearer $TOKEN" \
  "http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings?binding_reference_id=<EXTERNAL_REFERENCE_ID>" | jq
```

---

### `DELETE /v1/tools/plugin_bindings/{binding_id}`

Delete a single binding by its UUID. Returns the deleted record.

```bash
curl -s -X DELETE \
  -H "Authorization: Bearer $TOKEN" \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings/3f2504e0-4f89-11d3-9a0c-0305e82c3301 | jq
```

---

## Response schema

All write operations (`POST`, `DELETE`) and read operations (`GET`) return the same shape.

### `ToolPluginBindingResponse`

```json
{
  "id": "3f2504e0-4f89-11d3-9a0c-0305e82c3301",
  "team_id": "<YOUR_TEAM_ID>",
  "tool_name": "echo_text",
  "plugin_id": "OutputLengthGuardPlugin",
  "mode": "enforce",
  "priority": 10,
  "config": {
    "min_chars": 0,
    "max_chars": 2000,
    "strategy": "truncate",
    "ellipsis": "..."
  },
  "binding_reference_id": "<EXTERNAL_REFERENCE_ID>",
  "created_at": "2026-04-07T17:00:00Z",
  "created_by": "admin@example.com",
  "updated_at": "2026-04-07T17:05:00Z",
  "updated_by": "admin@example.com"
}
```

### `ToolPluginBindingListResponse`

```json
{
  "bindings": [ /* array of ToolPluginBindingResponse */ ],
  "total": 3
}
```

---

## Plugin config payloads

The `config` object in a policy item **must include all fields** for the plugin. On upsert the config is fully replaced — fields you omit revert to the plugin's built-in defaults.

---

### `OutputLengthGuardPlugin`

Enforces a character or token budget on tool outputs. Responses that exceed the limit are either truncated (with an optional `ellipsis` suffix) or blocked entirely.

**Hooks:** `tool_post_invoke`

```json
{
  "min_chars": 0,
  "max_chars": 2000,
  "min_tokens": 0,
  "max_tokens": null,
  "chars_per_token": 4,
  "limit_mode": "character",
  "strategy": "truncate",
  "ellipsis": "\u2026",
  "word_boundary": false,
  "max_text_length": 1000000,
  "max_structure_size": 10000,
  "max_recursion_depth": 100
}
```

| Field                 | Type                         | Default      | Constraints        | Description                                                                   |
|-----------------------|------------------------------|--------------|--------------------|-------------------------------------------------------------------------------|
| `min_chars`           | integer                      | `0`          | `>= 0`             | Minimum allowed character count (0 = no minimum)                              |
| `max_chars`           | integer \| null              | `null`       | —                  | Maximum allowed character count; `null` or `0` disables the check             |
| `min_tokens`          | integer                      | `0`          | `>= 0`             | Minimum allowed token count (0 = no minimum)                                  |
| `max_tokens`          | integer \| null              | `null`       | —                  | Maximum allowed token count; `null` or `0` disables the check                 |
| `chars_per_token`     | integer                      | `4`          | `1–10`             | Characters-per-token ratio used to estimate token count                       |
| `limit_mode`          | `"character"` \| `"token"`   | `"character"` | —                 | Which limit to enforce — character count or estimated token count             |
| `strategy`            | `"truncate"` \| `"block"`    | `"truncate"` | —                  | `truncate` = cut output at the limit; `block` = return an error               |
| `ellipsis`            | string                       | `"…"`        | max length 20      | Suffix appended when truncating                                               |
| `word_boundary`       | boolean                      | `false`      | —                  | Truncate at word boundaries to avoid mid-word cuts                            |
| `max_text_length`     | integer                      | `1000000`    | `>= 1`             | Maximum raw text size (bytes) to process; prevents memory exhaustion          |
| `max_structure_size`  | integer                      | `10000`      | `>= 1`             | Maximum items in a list or dict; prevents DoS on large structured outputs     |
| `max_recursion_depth` | integer                      | `100`        | `>= 1`             | Maximum nesting depth; prevents stack overflow on deeply nested outputs       |

**Validation:** `min_chars` must be strictly less than `max_chars` when `max_chars` is set. Same applies to `min_tokens` / `max_tokens`.

#### Example — truncate at 500 chars

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "teams": {
      "<YOUR_TEAM_ID>": {
        "policies": [{
          "tool_names": ["echo_text"],
          "plugin_id": "OutputLengthGuardPlugin",
          "mode": "enforce",
          "priority": 10,
          "config": {
            "min_chars": 0,
            "max_chars": 500,
            "min_tokens": 0,
            "max_tokens": null,
            "chars_per_token": 4,
            "limit_mode": "character",
            "strategy": "truncate",
            "ellipsis": "\u2026",
            "word_boundary": false,
            "max_text_length": 1000000,
            "max_structure_size": 10000,
            "max_recursion_depth": 100
          }
        }]
      }
    }
  }' \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq
```

#### Example — block responses over 1000 chars

```json
{
  "min_chars": 0,
  "max_chars": 1000,
  "min_tokens": 0,
  "max_tokens": null,
  "chars_per_token": 4,
  "limit_mode": "character",
  "strategy": "block",
  "ellipsis": "\u2026",
  "word_boundary": false,
  "max_text_length": 1000000,
  "max_structure_size": 10000,
  "max_recursion_depth": 100
}
```

---

### `RateLimiterPlugin`

Throttles tool invocations before they are dispatched. Limits can be set independently for the calling user, the tenant (team), or per individual tool.

**Hooks:** `tool_pre_invoke`

Rate strings use the format `<count>/<period>` where period is `s` (second) or `m` (minute).

```json
{
  "by_user":   "60/m",
  "by_tenant": "600/m",
  "by_tool":   { "fast-time-get-system-time": "10/m", "fast-time-convert-time": "5/s" },
  "algorithm": "fixed_window",
  "backend":   "redis",
  "fail_mode": "open"
}
```

| Field       | Type                                                       | Default          | Format / Constraints           | Description                                                          |
|-------------|------------------------------------------------------------|------------------|--------------------------------|----------------------------------------------------------------------|
| `by_user`   | string \| null                                             | `null`           | `<int>/s` or `<int>/m`         | Rate limit per calling user; `null` disables                         |
| `by_user_per_server` | string \| null | `null` | `<int>/s` or `<int>/m` | Per-user quota shared by tools from one upstream MCP catalog UUID |
| `by_tenant` | string \| null                                             | `null`           | `<int>/s` or `<int>/m`         | Rate limit per tenant (team); `null` disables                        |
| `by_tool`   | object (string → string) \| null                           | `null`           | values: `<int>/s` or `<int>/m` | Per-tool rate limits as a map of `tool_name → rate`; `null` disables |
| `algorithm` | `"fixed_window"` \| `"sliding_window"` \| `"token_bucket"` | `"fixed_window"` | —                              | Counting algorithm to use                                            |
| `backend`   | `"memory"` \| `"redis"`                                    | `"memory"`       | —                              | Storage backend for counters; `"redis"` shares state across replicas, `"memory"` is local to each worker |
| `fail_mode` | `"open"` \| `"closed"`                                     | `"open"`         | —                              | Behaviour when the `"redis"` backend is unreachable: `"open"` allows requests through without counting them (availability-first); `"closed"` blocks requests until Redis recovers (enforcement-first); ignored when `backend` is `"memory"` |

> When `backend` is `"redis"`, the Redis connection URL is configured via `redis_url` in `plugins/config.yaml` — it is **not** a binding payload field. Gateway operators set it once at deployment time; binding-API users should not override it per-tenant.

#### Opt in to per-user MCP server quotas

Install `cpex-rate-limiter>=0.1.12` on every gateway replica before enabling `by_user_per_server`.
The [upstream prompt-hook correction](https://github.com/IBM/cpex-plugins/pull/203) confines this quota to tool
invocations. Prompt retrieval requires no catalog identity and preserves the existing `by_user`, `by_tenant`,
and prompt-name limits in `by_tool`. Global counters remain shared between prompt fetches and tool invocations.
Version `0.1.11` incorrectly rejects ordinary prompt retrieval with `RATE_LIMIT_CONTEXT_MISSING` when this quota
is enabled. Keep a shared Redis backend and the same prefix on all replicas.
Set the plugin mode to `enforce` to enable enforcement; the shipped entry remains `disabled`.

```yaml
config:
  backend: redis
  redis_key_prefix: rl
  algorithm: fixed_window
  by_user: null
  by_user_per_server: "60/m"
  by_tenant: "3000/m"
  by_tool: {}
```

Configure `redis_url` for the shared Redis instance as described above.
`by_user_per_server` counts each user's calls per upstream MCP catalog UUID, within the tenant scope.
All tools from one upstream registration share that user's quota, across sessions and gateway replicas.
The virtual-server ID and upstream display name do not define this quota.
Gateway-less tools use the shared `"unknown"` server scope.

`by_user` remains a global user ceiling across MCP servers. When both options are set, both limits apply.
Leave `by_user_per_server: null` to preserve existing behavior.
`user_scope` is not an implemented configuration option; use `by_user_per_server` instead.

**Validation:** Each non-null rate string must match `^\d+/[sm]$`.

#### Example — 30 calls/min per user, 300/min per tenant

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "teams": {
      "<YOUR_TEAM_ID>": {
        "policies": [{
          "tool_names": ["*"],
          "plugin_id": "RateLimiterPlugin",
          "mode": "enforce",
          "priority": 5,
          "config": {
            "by_user":   "30/m",
            "by_tenant": "300/m",
            "by_tool":   null,
            "algorithm": "fixed_window",
            "backend":   "redis",
            "fail_mode": "open"
          }
        }]
      }
    }
  }' \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq
```

> Using `["*"]` as `tool_names` applies the rate limit to every tool in the team.

---

### `SecretsDetection`

Scans tool outputs for common secret patterns (AWS keys, GCP API keys, Slack tokens, private keys, JWTs, hex secrets, etc.). Can redact findings or block the response.

**Hooks:** `tool_post_invoke`

```json
{
  "enabled": {
    "aws_access_key_id":     true,
    "aws_secret_access_key": true,
    "google_api_key":        true,
    "slack_token":           true,
    "private_key_block":     true,
    "jwt_like":              true,
    "hex_secret_32":         true,
    "base64_24":             false
  },
  "redact":              true,
  "redaction_text":      "[REDACTED]",
  "block_on_detection":  false,
  "min_findings_to_block": 1
}
```

| Field                   | Type              | Default           | Constraints         | Description                                                              |
|-------------------------|-------------------|-------------------|---------------------|--------------------------------------------------------------------------|
| `enabled`               | object            | see below         | —                   | Map of pattern name → boolean; controls which detectors are active       |
| `redact`                | boolean           | `true`            | —                   | Replace detected secrets with `redaction_text`                           |
| `redaction_text`        | string            | `"[REDACTED]"`    | max length 50       | Replacement text for redacted secrets                                    |
| `block_on_detection`    | boolean           | `false`           | —                   | Return an error response instead of (possibly redacted) output           |
| `min_findings_to_block` | integer           | `1`               | `>= 1`              | Number of findings required before blocking triggers                     |

**Pattern names for `enabled` map:**

| Pattern key               | What it matches                                |
|---------------------------|------------------------------------------------|
| `aws_access_key_id`       | AWS access keys (`AKIA…`)                      |
| `aws_secret_access_key`   | AWS secret keys (40-char alphanumeric)         |
| `google_api_key`          | GCP API keys (`AIza…`)                         |
| `slack_token`             | Slack bot / user tokens (`xox[bprs]-…`)        |
| `private_key_block`       | PEM private key blocks                         |
| `jwt_like`                | JWT-shaped tokens (three base64url segments)   |
| `hex_secret_32`           | 32-character hexadecimal strings (shape match only, no authenticity check — false-positives on any legitimate 32-char hex value: session tokens, MD5 hashes, dashless UUIDs; see warning below) |
| `base64_24`               | 24+ char base64 strings (high false-positive rate — keep `false` unless needed) |

#### Example — redact AWS keys and JWTs, block on any finding

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "teams": {
      "<YOUR_TEAM_ID>": {
        "policies": [{
          "tool_names": ["fetch_data", "query_db"],
          "plugin_id": "SecretsDetection",
          "mode": "enforce",
          "priority": 20,
          "config": {
            "enabled": {
              "aws_access_key_id":     true,
              "aws_secret_access_key": true,
              "google_api_key":        false,
              "slack_token":           false,
              "private_key_block":     true,
              "jwt_like":              true,
              "hex_secret_32":         false,
              "base64_24":             false
            },
            "redact":              true,
            "redaction_text":      "[REDACTED]",
            "block_on_detection":  true,
            "min_findings_to_block": 1
          }
        }]
      }
    }
  }' \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq
```

> **⚠️ `hex_secret_32` false-positive warning:** this pattern is a shape
> match only — it cannot tell a forged/malicious 32-character hex string
> from a completely legitimate one. Any tool that legitimately returns a
> 32-char hex value (session tokens, MD5 checksums, git short SHAs,
> dashless UUIDs) will be flagged identically to an attacker-supplied
> one. With `block_on_detection: true`, this silently breaks that tool
> for every caller — not just attackers — while providing no actual
> protection against a forged-but-correctly-shaped credential, since the
> plugin never validates *authenticity*, only *shape*.
>
> Scope `SecretsDetection` away from tools that legitimately emit
> 32-char hex output using `tool_names` on the policy binding, or leave
> `hex_secret_32: false` unless you have verified none of your bound
> tools produce legitimate 32-char hex values:
>
> ```json
> {
>   "policies": [{
>     "tool_names": ["fetch_external_content", "read_document"],
>     "plugin_id": "SecretsDetection",
>     "mode": "enforce",
>     "config": {
>       "enabled": { "hex_secret_32": true },
>       "block_on_detection": true
>     }
>   }]
> }
> ```
>
> `SecretsDetection` is a DLP/secrets-leakage scanner, not a token or
> session *authenticity* validator — it has no way to check whether a
> token was actually issued by your application, only whether it looks
> like one. If you need to reject forged tokens, that requires a
> session-store lookup, signature check, or expiry check, which no
> shipped plugin currently performs.

---

### `SQLSanitizer`

Inspects tool arguments for dangerous SQL patterns before the tool is invoked. Blocks statements such as `DROP`, `TRUNCATE`, `ALTER`, `GRANT`, and `REVOKE`, optionally blocks `DELETE`/`UPDATE` without a `WHERE` clause, and can strip SQL comments from the input.

**Hooks:** `tool_pre_invoke`

```json
{
  "fields": ["sql", "query", "statement"],
  "blocked_statements": ["\\bDROP\\b", "\\bTRUNCATE\\b", "\\bALTER\\b", "\\bGRANT\\b", "\\bREVOKE\\b"],
  "block_delete_without_where": true,
  "block_update_without_where": true,
  "strip_comments": true,
  "require_parameterization": false,
  "block_on_violation": true
}
```

| Field                        | Type       | Default | Description                                                                                          |
|------------------------------|------------|---------|------------------------------------------------------------------------------------------------------|
| `fields`                     | string[]   | —       | Argument key names to inspect (e.g. `sql`, `query`, `statement`)                                     |
| `blocked_statements`         | string[]   | —       | Regex patterns matched case-insensitively; any match blocks the call                                 |
| `block_delete_without_where` | boolean    | `true`  | Block `DELETE` statements that have no `WHERE` clause                                                |
| `block_update_without_where` | boolean    | `true`  | Block `UPDATE` statements that have no `WHERE` clause                                                |
| `strip_comments`             | boolean    | `true`  | Remove `--` line comments and `/* */` block comments before passing the SQL on                       |
| `require_parameterization`   | boolean    | `false` | Block any statement that contains literal string or numeric values instead of `?`/`$N` placeholders  |
| `block_on_violation`         | boolean    | `true`  | Return an error on violation; if `false`, violations are logged but the call proceeds                |

#### Example — protect a database query tool

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "teams": {
      "<YOUR_TEAM_ID>": {
        "policies": [{
          "tool_names": ["query_db"],
          "plugin_id": "SQLSanitizer",
          "mode": "enforce",
          "priority": 45,
          "binding_reference_id": "query-db-sql-sanitizer-v1",
          "config": {
            "fields": ["sql", "query", "statement"],
            "blocked_statements": ["\\bDROP\\b", "\\bTRUNCATE\\b", "\\bALTER\\b", "\\bGRANT\\b", "\\bREVOKE\\b"],
            "block_delete_without_where": true,
            "block_update_without_where": true,
            "strip_comments": true,
            "require_parameterization": false,
            "block_on_violation": true
          }
        }]
      }
    }
  }' \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq
```

---

## Multi-plugin, multi-team example

A single `POST` can configure multiple plugins across multiple teams:

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "teams": {
      "team_id": {
        "policies": [
          {
            "tool_names": ["*"],
            "plugin_id": "RateLimiterPlugin",
            "mode": "enforce",
            "priority": 5,
            "config": {
              "by_user": "60/m",
              "by_tenant": "600/m",
              "by_tool": null,
              "algorithm": "fixed_window",
              "backend": "redis",
              "fail_mode": "open"
            }
          },
          {
            "tool_names": ["summarize_doc", "extract_invoice"],
            "plugin_id": "OutputLengthGuardPlugin",
            "mode": "enforce",
            "priority": 10,
            "config": {
              "min_chars": 0,
              "max_chars": 4000,
              "min_tokens": 0,
              "max_tokens": null,
              "chars_per_token": 4,
              "limit_mode": "character",
              "strategy": "truncate",
              "ellipsis": "\u2026",
              "word_boundary": false,
              "max_text_length": 1000000,
              "max_structure_size": 10000,
              "max_recursion_depth": 100
            }
          }
        ]
      },
      "team_beta": {
        "policies": [
          {
            "tool_names": ["*"],
            "plugin_id": "SecretsDetection",
            "mode": "enforce",
            "priority": 20,
            "config": {
              "enabled": {
                "aws_access_key_id":     true,
                "aws_secret_access_key": true,
                "google_api_key":        true,
                "slack_token":           true,
                "private_key_block":     true,
                "jwt_like":              true,
                "hex_secret_32":         true,
                "base64_24":             false
              },
              "redact":              true,
              "redaction_text":      "[REDACTED]",
              "block_on_detection":  false,
              "min_findings_to_block": 1
            }
          }
        ]
      }
    }
  }' \
  http://<GATEWAY_HOST>:<GATEWAY_PORT>/v1/tools/plugin_bindings | jq
```

---

## Error responses

| HTTP status | When                                                                     |
|-------------|--------------------------------------------------------------------------|
| `400`       | Invalid request payload (missing fields, bad config values)              |
| `401`       | Missing or invalid Bearer token                                          |
| `403`       | Caller lacks `tools.manage_plugins` or configuring bindings for a team they don't belong to |
| `404`       | Binding ID not found (DELETE `/{binding_id}` only)                       |

### Example 400 — bad `OutputLengthGuardPlugin` config

```json
{
  "detail": "Invalid OutputLengthGuardPlugin config: [min_chars must be less than max_chars]"
}
```

### Example 400 — invalid rate string

```json
{
  "detail": "Invalid RateLimiterPlugin config: [by_user: Rate string '5/h' is invalid. Use format '<count>/s' or '<count>/m']"
}
```

---

## How bindings are resolved at runtime

1. When a tool is invoked, `tool_service.py` computes a **context ID**: `"{team_id}::{tool_name}"`.
2. `GatewayTenantPluginManagerFactory.get_config_from_db()` fetches all DB bindings for the `(team_id, tool_name)` pair, including any wildcard `*` bindings.
3. For each binding, the DB `mode` and `config` are merged over the global `config.yaml` values (`_merge_tenant_config`). DB values always win.
4. A **`TenantPluginManager`** is instantiated with the merged config and cached in memory, keyed by context ID.
5. On upsert or delete, the handling worker invalidates its local cache entry and broadcasts a `binding_change` frame on the `plugin:invalidation` Redis pub/sub channel, so peer workers evict within milliseconds. If pub/sub delivery fails, the cache TTL (default 30 seconds) bounds the worst-case drift. For wildcard bindings (`tool_name="*"`), every cached context for the team is evicted on the handling worker.

### Priority execution order

Plugins with lower `priority` values run first. The default is `50`. Example ordering:

```
priority 5  → RateLimiterPlugin        (gate-keep before any work is done)
priority 10 → OutputLengthGuardPlugin
priority 20 → SecretsDetection
```
