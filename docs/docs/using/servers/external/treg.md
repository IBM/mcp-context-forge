# Treg MCP Server Setup Guide

This guide shows how to connect ContextForge to [Treg](https://treg.to/integrate.md) and expose **catalog-only** access to a virtual server: an agent can search the catalog and inspect an endpoint's parameters and price without being able to execute provider calls.

## Overview

Treg's MCP server is a Streamable HTTP endpoint at `https://treg.to/mcp/`, authenticated with an org-scoped token as `Authorization: Bearer <TREG_TOKEN>`. It exposes five tools:

| Tool | Purpose |
|------|---------|
| `catalog_search` | Search the catalog of external API endpoints and prices |
| `catalog_get` | Read one endpoint's method, parameters, example and price |
| `call` | Execute a catalog endpoint through Treg (metered) |
| `balance` | Read the team's prepaid balance |
| `my_tools` | List the team's own registered tools |

For a catalog-only virtual server, expose only `catalog_search` and `catalog_get`; keep `call` out of the virtual server and disable it at the gateway with a strict tool validation policy.

## Keep the two tokens separate

Two different credentials are involved and must not be mixed:

- **Upstream Treg token** — an org-scoped token (`treg org agent-new <name>`). It is stored on the **gateway** registration and sent to `https://treg.to/mcp/` as `Authorization: Bearer <TREG_TOKEN>`. Clients never see it.
- **Client token** — a ContextForge token (or virtual-server token) issued to the MCP client. The client presents it to ContextForge, never to Treg.

Do not reuse the Treg token as the client's ContextForge token.

## 1. Register Treg as an upstream gateway

```bash
curl -s -X POST "$BASE_URL/gateways" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "treg",
    "url": "https://treg.to/mcp/",
    "transport": "STREAMABLEHTTP",
    "description": "Treg catalog (catalog-only virtual server source)",
    "auth_type": "authheaders",
    "auth_headers": [
      {"key": "Authorization", "value": "Bearer '"$TREG_TOKEN"'"}
    ]
  }'
```

## 2. Restrict the gateway to the two catalog tools

Set a strict tool validation policy on the gateway so only `catalog_search` and `catalog_get` can be enabled. Other discovered tools (`call`, `balance`, `my_tools`) are stored disabled with a `validation_refusal` reason and cannot be invoked.

```bash
curl -s -X PUT "$BASE_URL/gateways/$TREG_GATEWAY_ID" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "tool_validation_policy": "tool_name == \"catalog_search\" || tool_name == \"catalog_get\""
  }'
```

The policy uses the upstream tool name without the gateway prefix. See [Tool Description Content Validation](../../../best-practices/input-validation.md) for the expression variables and refusal behaviour.

## 3. Create the catalog-only virtual server

Associate only the two catalog tools with the virtual server:

```bash
TOOLS=$(curl -s -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" "$BASE_URL/tools")
CATALOG_SEARCH_ID=$(echo "$TOOLS" | jq -r '.[] | select(.name == "treg-catalog_search" or (.originalName // .name) == "catalog_search") | .id' | head -n1)
CATALOG_GET_ID=$(echo "$TOOLS" | jq -r '.[] | select(.name == "treg-catalog_get" or (.originalName // .name) == "catalog_get") | .id' | head -n1)

curl -s -X POST "$BASE_URL/servers" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "server": {
      "name": "treg-catalog",
      "description": "Treg catalog lookup only (no provider execution)",
      "associated_tools": ["'"$CATALOG_SEARCH_ID"'", "'"$CATALOG_GET_ID"'"]
    }
  }'
```

## 4. Connect a client

Point the MCP client at the virtual server endpoint and authenticate it with the **client** token:

```json
{
  "mcpServers": {
    "treg-catalog": {
      "url": "https://your-contextforge-host/servers/treg-catalog/mcp",
      "headers": {
        "Authorization": "Bearer <CONTEXTFORGE_CLIENT_TOKEN>"
      }
    }
  }
}
```

## Verify

- `catalog_search` and `catalog_get` appear in the virtual server's tool list and respond to a metadata query.
- `call`, `balance` and `my_tools` are not exposed by the virtual server, and appear disabled on the gateway with a validation refusal.
- The Treg token is not present in any client configuration; rotating it only requires updating the gateway's `auth_headers`.

## Notes

- Catalog reads (`catalog_search`, `catalog_get`) do not submit a provider search; the catalog's `~/call` price is an estimate at the default page size.
- The `call` tool is metered against the team's prepaid balance when invoked. Excluding it from the virtual server prevents an agent from spending balance or executing provider calls.
