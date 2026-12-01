# Configurable JWT Authentication Header

ContextForge supports configurable HTTP headers for JWT authentication, allowing you to free up the standard `Authorization` header for downstream MCP servers.

## Overview

By default, ContextForge uses the standard `Authorization` header for JWT authentication. When a client wants to send a *different* token to a downstream MCP server (for example, the user's own bearer token), the gateway-bound `Authorization` value collides with the downstream-bound one.

The `AUTH_HEADER_NAME` configuration option lets ContextForge read its own JWT from a different header (for example `X-MCP-Gateway-Auth`), so the standard `Authorization` header is left untouched on the inbound request and remains available for downstream forwarding.

!!! note "Upstream authorization"
    ContextForge excludes its inbound authentication header from passthrough. This includes default `Authorization`, even with an allowlist,
    sensitive passthrough, or base-header overwrite enabled.

    For eligible calls through the shared merge, send upstream authorization as `X-Upstream-Authorization`.
    See [Header Passthrough](#header-passthrough) for precedence and transport rules.

## Configuration

### Environment Variable

Set the `AUTH_HEADER_NAME` environment variable to specify which HTTP header ContextForge should use for JWT authentication:

```bash
# Default behavior (uses Authorization header)
AUTH_HEADER_NAME=Authorization

# Alternative header to avoid collision
AUTH_HEADER_NAME=X-MCP-Gateway-Auth
```

### Common Alternative Headers

While you can use any header name, these are commonly used alternatives:

- `X-MCP-Gateway-Auth` - Recommended for MCP-specific deployments
- `X-Gateway-Authorization` - Generic gateway authentication
- `X-CF-Auth` - Short form for ContextForge authentication
- `X-API-Gateway-Auth` - For API gateway deployments

## Use Cases

### Scenario 1: JWT Passthrough to Downstream Servers

**Problem**: Your client has its own JWT for a downstream MCP server, but ContextForge's authentication uses the same `Authorization` header.

**Solution**: Configure ContextForge to read its JWT from a different header. Pair it with the appropriate forwarding mechanism for your registered gateway:

```bash
# .env configuration
AUTH_HEADER_NAME=X-MCP-Gateway-Auth
```

**Client request for an eligible MCP gateway using the shared merge**
```http
POST /mcp HTTP/1.1
Host: contextforge.example.com
X-MCP-Gateway-Auth: Bearer <contextforge-jwt>
X-Upstream-Authorization: Bearer <downstream-server-jwt>
Content-Type: application/json
```

**Client request for a distinct, allowlisted downstream `Authorization` header**
```http
POST /mcp HTTP/1.1
Host: contextforge.example.com
X-MCP-Gateway-Auth: Bearer <contextforge-jwt>
Authorization: Bearer <downstream-server-jwt>
Content-Type: application/json
```

**Result**:
- ContextForge authenticates using `X-MCP-Gateway-Auth`.
- With `X-Upstream-Authorization`: the gateway renames it to `Authorization` when no stored upstream credential takes precedence.
- A distinct, allowlisted `Authorization` can pass through when your gateway has no base or managed upstream authorization.
  Existing REST tools stored with `auth_type=none` can also forward that distinct value without general passthrough.
  New tool writes normalize `none` to no auth. Use the explicit alias on paths that support it.

### Scenario 2: Multi-Tenant Deployments

**Problem**: Different tenants have different authentication requirements, and some need to preserve the `Authorization` header for their backend services.

**Solution**: Use a custom authentication header for ContextForge while allowing tenants to use standard `Authorization` for their services:

```bash
AUTH_HEADER_NAME=X-Tenant-Gateway-Auth
```

### Scenario 3: Legacy System Integration

**Problem**: Integrating with legacy systems that expect specific authentication headers.

**Solution**: Configure ContextForge to use a non-conflicting header:

```bash
AUTH_HEADER_NAME=X-Modern-Auth
```

## Implementation Details

### Header Lookup

The authentication header lookup is **case-insensitive**:

```http
# All of these work when AUTH_HEADER_NAME=X-MCP-Gateway-Auth
X-MCP-Gateway-Auth: Bearer token
x-mcp-gateway-auth: Bearer token
X-Mcp-Gateway-Auth: Bearer token
```

### Header Passthrough

`AUTH_HEADER_NAME` only changes how the gateway reads its own JWT on the inbound request. Downstream forwarding is governed by the gateway registration and the existing passthrough machinery:

1. **Custom Auth Header (inbound)**: ContextForge extracts its JWT from `AUTH_HEADER_NAME`. The configured header and the standard `Authorization` header are both protected from plugin overrides on the inbound request.
2. The shared merge reserves base `Authorization` and the slot for managed authentication. This includes basic, bearer, authheaders,
   OAuth, token exchange, and [SigV4](../using/sigv4-gateway-auth.md).
3. If authorization is available for caller use, the shared merge consumes `X-Upstream-Authorization` and sends it as `Authorization`.
   The alias works without general passthrough and requires a different name for `AUTH_HEADER_NAME`.
4. The loopback passthrough bundle omits raw `Authorization`. Send the explicit alias to carry a separate upstream value on supported paths.
   The gateway provides internal authentication separately.
5. Standalone A2A supports a distinct `Authorization` through the agent allowlist with sensitive passthrough enabled.
   See [A2A sensitive header handling](../architecture/a2a-agents.md#sensitive-header-handling).

### Security Considerations

#### Protected Headers

When `PLUGINS_CAN_OVERRIDE_AUTH_HEADERS=false` (the default), ContextForge prevents plugin pre-request hooks from replacing client-supplied auth-sensitive headers. Both the gateway-bound and the downstream-bound auth headers are protected, so a plugin cannot silently swap a client's downstream token:

**With `AUTH_HEADER_NAME=Authorization` (default)**:
- Protected from override: `Authorization`, `Cookie`, `X-API-Key`, `Proxy-Authorization`

**With `AUTH_HEADER_NAME=X-MCP-Gateway-Auth`**:
- Protected from override: `X-MCP-Gateway-Auth`, `Authorization`, `Cookie`, `X-API-Key`, `Proxy-Authorization`

In both modes, plugins **may still create** `Authorization` (or the configured custom header) when the client did not send one — only existing client-supplied values are protected.

#### Plugin Override Control

The `PLUGINS_CAN_OVERRIDE_AUTH_HEADERS` setting controls whether plugins can modify authentication headers:

```bash
# Default: plugins cannot override auth headers (secure)
PLUGINS_CAN_OVERRIDE_AUTH_HEADERS=false

# Allow plugins to transform auth headers (use with caution)
PLUGINS_CAN_OVERRIDE_AUTH_HEADERS=true
```

## API Examples

### Python Client

```python
import requests

# ContextForge authentication token
gateway_token = "eyJhbGc..."

# Downstream server authentication token
downstream_token = "eyJhbGc..."

response = requests.post(
    "https://contextforge.example.com/mcp",
    headers={
        "X-MCP-Gateway-Auth": f"Bearer {gateway_token}",
        "Authorization": f"Bearer {downstream_token}",
        "Content-Type": "application/json"
    },
    json={
        "jsonrpc": "2.0",
        "method": "tools/list",
        "id": 1
    }
)
```

### JavaScript/TypeScript Client

```typescript
const response = await fetch('https://contextforge.example.com/mcp', {
  method: 'POST',
  headers: {
    'X-MCP-Gateway-Auth': `Bearer ${gatewayToken}`,
    'Authorization': `Bearer ${downstreamToken}`,
    'Content-Type': 'application/json'
  },
  body: JSON.stringify({
    jsonrpc: '2.0',
    method: 'tools/list',
    id: 1
  })
});
```

### cURL

```bash
curl -X POST https://contextforge.example.com/mcp \
  -H "X-MCP-Gateway-Auth: Bearer ${GATEWAY_TOKEN}" \
  -H "Authorization: Bearer ${DOWNSTREAM_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "method": "tools/list",
    "id": 1
  }'
```

## WebSocket Support

The configurable authentication header also works with WebSocket connections:

```javascript
const ws = new WebSocket('wss://contextforge.example.com/mcp', {
  headers: {
    'X-MCP-Gateway-Auth': `Bearer ${gatewayToken}`,
    'Authorization': `Bearer ${downstreamToken}`
  }
});
```

## Backward Compatibility

The feature is fully backward compatible:

- **Default Value**: `Authorization` (standard behavior)
- **Existing Deployments**: No changes required unless you want to use the feature
- **Existing Clients**: Continue to work without modification

## Troubleshooting

### Authentication Fails with Custom Header

**Symptom**: 401 Unauthorized when using custom header

**Solution**: Verify the header name matches your configuration:

```bash
# Check your configuration
echo $AUTH_HEADER_NAME

# Ensure client sends matching header (case-insensitive)
curl -v -H "X-MCP-Gateway-Auth: Bearer token" ...
```

### Authorization Header Not Passed Through

**Symptom**: Downstream servers don't receive the `Authorization` header even though `AUTH_HEADER_NAME` is set.

Check whether a base header or managed authentication reserves upstream `Authorization`.
Check whether the request goes through a loopback passthrough bundle, which omits raw `Authorization`.

**Solutions** (pick the one that matches your deployment):

```http
# Send the downstream-bound token via X-Upstream-Authorization when no stored credential is configured
X-MCP-Gateway-Auth: Bearer <gateway-jwt>
X-Upstream-Authorization: Bearer <downstream-jwt>
```

```text
# Existing REST tools stored with auth_type=none can forward distinct Authorization.
# New tool writes normalize none to no auth. Use the alias on supported paths.
```

Internal loopback filters gateway authentication headers to prevent loops.

### Plugin Conflicts

**Symptom**: Plugins modify authentication headers unexpectedly

**Solution**: Check plugin override settings:

```bash
# Disable plugin auth header override (recommended)
PLUGINS_CAN_OVERRIDE_AUTH_HEADERS=false
```

## Related Configuration

- [`AUTH_REQUIRED`](./rbac.md#authentication-methods) - Enable/disable authentication
- [`JWT_SECRET_KEY`](./rbac.md#authentication-methods) - JWT signing key
- [`PLUGINS_CAN_OVERRIDE_AUTH_HEADERS`](../using/plugins/index.md) - Plugin header modification

## See Also

- [RBAC Documentation](./rbac.md)
- [Multi-tenancy Architecture](../architecture/multitenancy.md)
- [OAuth Token Delegation](../architecture/oauth-design.md)
- [Plugin Framework](../using/plugins/index.md)
