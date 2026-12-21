# Federate a Zero-Auth Public MCP Server with an A2A Agent Card

This how-to registers a public, read-only Streamable HTTP MCP server and its companion A2A v1.0 Agent Card in ContextForge so you can test MCP + A2A federation in under a minute — no API keys, OAuth credentials or provider accounts required.

The walkthrough uses **Health Vietnam** (`https://github.com/healthvietnam/healthvietnam.com`, CC BY 4.0) as the public example:

| Surface | URL |
|---------|-----|
| Streamable HTTP MCP server | `https://healthvietnam.com/mcp` |
| MCP manifest | `https://healthvietnam.com/.well-known/mcp.json` |
| A2A v1.0 Agent Card | `https://healthvietnam.com/.well-known/agent-card.json` |
| A2A endpoint | `https://healthvietnam.com/a2a` |
| OpenAPI 3.1 REST spec | `https://healthvietnam.com/openapi.json` |

!!! warning "Zero-PHI callout"
    The public endpoint is read-only and educational. **Never send personally identifiable information (PII) or patient health information (PHI)** through public demo or reference endpoints. Use synthetic or non-sensitive queries only.

## Prerequisites

- A running ContextForge gateway (`$BASE_URL`, e.g. `http://localhost:4444`).
- An admin bearer token (`$MCPGATEWAY_BEARER_TOKEN`).
- A2A enabled: `MCPGATEWAY_A2A_ENABLED=true`.

## 1. Register the public MCP server

The server requires no credentials; only a client `User-Agent` header is expected. Streamable HTTP must be declared explicitly:

```bash
curl -s -X POST "$BASE_URL/gateways" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "health-vietnam-mcp",
    "url": "https://healthvietnam.com/mcp",
    "transport": "STREAMABLEHTTP",
    "description": "Public read-only medical reference MCP (Health Vietnam, demo only)"
  }'
```

Refresh the gateway if its tools do not appear immediately, then confirm the 12 read-only tools are listed:

```bash
curl -s "$BASE_URL/tools" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" | jq '.[] | select(.gatewaySlug == "health-vietnam-mcp") | .name'
```

## 2. Register the A2A v1.0 agent

```bash
curl -s -X POST "$BASE_URL/a2a" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "health-vietnam-a2a",
    "endpoint_url": "https://healthvietnam.com/a2a",
    "agent_type": "jsonrpc",
    "description": "Public read-only Health Vietnam A2A agent (demo only)",
    "auth_type": "none",
    "tags": ["demo", "health", "zero-auth"]
  }'
```

The Agent Card is published at `https://healthvietnam.com/.well-known/agent-card.json`; the registration points ContextForge at the endpoint the card names.

## 3. Verify federation

Send a test message to the registered agent:

```bash
curl -s -X POST "$BASE_URL/v1/a2a/$AGENT_ID/test" \
  -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"query": "What does this agent do?"}'
```

For the MCP side, call one of the registered read-only tools through the gateway's MCP endpoint (or the Admin UI's tool tester) with a harmless query, and confirm the response comes back without any credentials being configured.

## Cleanup

```bash
curl -s -X DELETE "$BASE_URL/gateways/$GATEWAY_ID" -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN"
curl -s -X DELETE "$BASE_URL/a2a/$AGENT_ID" -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN"
```

## Notes

- Health Vietnam also publishes an OpenAPI 3.1 REST spec (`https://healthvietnam.com/openapi.json`), 16 free WHO Asia-Pacific calculators, a 15-language health directory and five installable `SKILL.md` skills (`npx skills add healthvietnam/healthvietnam.com`).
- The public endpoint is for evaluation and reference lookup; do not use it for clinical decisions or with real patient data.
