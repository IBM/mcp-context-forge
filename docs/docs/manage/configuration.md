# Configuration Reference

This guide describes configuration options for ContextForge, including database setup, environment variables, and deployment settings.

---

## Environment configuration resolution

Application consumers use validated settings, including standalone CLI and readiness commands.
Process environment variables override values in the working directory's `.env` file.
Built-in defaults apply when neither source supplies a value.
Explicit CLI options take precedence over these settings.

The gateway CLI uses `HOST` and `PORT`.
Legacy `MCG_HOST` and `MCG_PORT` remain supported aliases.
For each listener setting, resolution follows this order:

1. Explicit CLI option.
2. Canonical process environment variable (`HOST` or `PORT`).
3. Legacy process environment variable (`MCG_HOST` or `MCG_PORT`).
4. Canonical `.env` value.
5. Legacy `.env` value.
6. Built-in default (`127.0.0.1` or `4444`).

The CLI now honors `.env` listener values.
Copying `.env.example` therefore selects its development bind address, `0.0.0.0`, unless overridden.
Unix socket and file descriptor listeners do not require TCP settings.
Explicit `--port 0` requests an ephemeral Uvicorn port.
Only omitted listener options load defaults from settings; invalid unused defaults do not block explicit options.
Configured `HOST` and `MCG_HOST` values must contain at least one character.
An empty process or `.env` value causes a validation error when that host default is required.
Remove the variable to use the loopback default, or configure `0.0.0.0` or `::` explicitly for a wildcard listener.

Gateway and installed database readiness logging default to `ERROR`; Redis readiness logging defaults to `INFO`.
A configured `LOG_LEVEL` overrides these defaults, with case-insensitive level validation.
Readiness `--log-level` overrides the configured value.
The copied SQLAlchemy-only database probe retains its process-environment configuration and `INFO` fallback default.

OAuth timeout/retry settings and metrics custom labels support both process variables and `.env` files.
CLI bearer tokens and ToolOps credentials use secret-typed settings and remain excluded from support bundle settings.
ToolOps retains the legacy `OPENAI_MAX_TOEKNS` and `AZURE_OPENAI_MAX_TOEKNS` variable spellings.
Passthrough headers support JSON arrays and comma-separated names through either source.
Explicit constructor values take precedence when settings are constructed programmatically.

Deployment launcher variables, SDK-owned environment variables, and secret bootstrap operations retain their existing contracts.
These rules do not change database-backed SSO provider metadata precedence.

### Upgrade notes

`DEFAULT_PASSTHROUGH_HEADERS` values present only in `.env` now take effect.
Check file-only allowlists before enabling header passthrough.
Explicit constructor values override process and file values.

ToolOps reads provider configuration through its own settings model when its provider is constructed.
Disabled ToolOps does not validate provider configuration during gateway settings initialization.
Standalone client, builder, reverse-proxy, transport, and SSL-cache sections also retain their own settings models.
These utility fields are absent from the gateway settings schema and support-bundle settings export.

ToolOps no longer copies arbitrary `.env` values into `os.environ` during import.
Export SDK-owned variables into the process explicitly, including proxy variables and AWS profile selection.
Subprocesses inherit exported process values; they do not automatically inherit gateway `.env` values.
Dynamic SIEM `${ENV_VAR}` substitutions also read exported process values.
The modeled ToolOps provider credentials and options continue to support `.env` directly.

`SQLALCHEMY_ECHO` preserves its previous string mapping.
Case-insensitive `true`, `1`, and `yes` enable SQL logging; other strings, including empty values and `on`, disable it.

## 🔐 Required: Change Before Use

These variables have insecure built-in placeholders. Set each credential before enabling its authentication feature. The gateway rejects empty, placeholder, and known-weak password values at startup.

| Variable | Description | Default | Action Required |
|----------|-------------|---------|-----------------|
| `JWT_SECRET_KEY` | Secret key for signing JWT tokens | *(must be set — no default)* | Generate with `make init-secrets-patch-env` or `openssl rand -hex 32` |
| `AUTH_ENCRYPTION_SECRET` | Passphrase for encrypting stored credentials | *(must be set — no default)* | Generate with `make init-secrets-patch-env` or `openssl rand -hex 32` |
| `BASIC_AUTH_USER` | Username for HTTP Basic auth | `admin` | Change for production |
| `BASIC_AUTH_PASSWORD` | Password for HTTP Basic auth | `changeme` (rejected when Basic Auth is enabled) | Set a strong password |
| `PLATFORM_ADMIN_EMAIL` | Email for bootstrap admin user | `admin@example.com` | Use real admin email |
| `PLATFORM_ADMIN_PASSWORD` | Password for bootstrap admin user | `changeme` (rejected when email auth is enabled) | Set a strong password |
| `DEFAULT_USER_PASSWORD` | Default password for new users | `changeme` (rejected when email auth is enabled) | Set a strong password |

Copy [.env.example](https://github.com/IBM/mcp-context-forge/blob/main/.env.example) to `.env`, then run `make setup` or `make init-secrets-patch-env`.

!!! warning "Startup Validation"
    If an enabled authentication feature has a missing, placeholder, or known-weak password, the gateway fails fast at startup with a Pydantic validation error.

### Migrating Existing Deployments

Before upgrading, set strong values for every enabled authentication path:

1. Run `make init-secrets-patch-env` against the existing `.env`, or set the values manually.
2. Set `BASIC_AUTH_PASSWORD` when `API_ALLOW_BASIC_AUTH=true` or `DOCS_ALLOW_BASIC_AUTH=true`. <!-- pragma: allowlist secret -->
3. Set `PLATFORM_ADMIN_PASSWORD` and `DEFAULT_USER_PASSWORD` when `EMAIL_AUTH_ENABLED=true`.
4. For Helm or Kubernetes, update the corresponding Secret values before restarting the gateway.

Deployments that previously relied on `changeme`, an empty value, or a `__REPLACE_ME__` placeholder will not start until the affected credential is replaced. See the [full migration guide](../operations/default-password-fail-closed-migration.md) for verification steps and rollback notes.

### 🔒 Security Defaults (Secure by Default)

These settings are enabled by default for security—only disable for backward compatibility:

| Variable | Description | Default |
|----------|-------------|---------|
| `REQUIRE_JTI` | Require JTI claim in tokens for revocation support | `true` |
| `REQUIRE_TOKEN_EXPIRATION` | Require exp claim in tokens | `true` |
| `PUBLIC_REGISTRATION_ENABLED` | Allow public user self-registration | `false` |
| `PROTECT_ALL_ADMINS` | Allow active admin accounts to bypass login lockout | `true` |
|`REQUIRE_STRONG_SECRETS`|Enforces strong secret validation. Automatically defaults to true in production to ensure fail-safe deployments.|`true` (prod) / `false` (dev)|

### ⚙️ Project Defaults (Dev Setup)

These values in `.env.example` differ from code defaults to provide a working local/dev setup:

| Variable | Description | Default |
|----------|-------------|---------|
| `HOST` | Bind address | `0.0.0.0` |
| `MCPGATEWAY_UI_ENABLED` | Enable Admin UI dashboard | `true` |
| `MCPGATEWAY_ADMIN_API_ENABLED` | Enable Admin API endpoints | `true` |
| `DATABASE_URL` | SQLAlchemy connection URL | `sqlite:///./mcp.db` |

---

## 🗄️ Database Configuration

ContextForge supports multiple database backends with full feature parity across all supported systems.

### Supported Databases

| Database    | Support Level | Connection String Example                                    | Notes                          |
|-------------|---------------|--------------------------------------------------------------|--------------------------------|
| SQLite      | ✅ Full       | `sqlite:///./mcp.db`                                        | Default, file-based            |
| PostgreSQL  | ✅ Full       | `postgresql+psycopg://postgres:changeme@localhost:5432/mcp` | Recommended for production     | <!-- pragma: allowlist secret -->

### PostgreSQL System Dependencies

!!! warning "Required: libpq Development Headers"
    The PostgreSQL adapter (`psycopg[c]`) requires the `libpq` development headers to compile. Install them before running `pip install .[postgres]`:

    === "Debian/Ubuntu"
        ```bash
        sudo apt-get install libpq-dev
        ```

    === "RHEL/CentOS/Fedora"
        ```bash
        sudo dnf install postgresql-devel
        ```

    === "macOS (Homebrew)"
        ```bash
        brew install libpq
        ```

    After installing the system dependencies, install the Python package:
    ```bash
    pip install .[postgres]
    ```

---

## 🔧 Environment Variables Reference

### Basic Settings

| Setting            | Description                              | Default                | Options                |
|--------------------|------------------------------------------|------------------------|------------------------|
| `APP_NAME`         | Gateway / OpenAPI title                  | `ContextForge`         | string                 |
| `HOST`             | Bind address for the app                 | `127.0.0.1`            | IPv4/IPv6              |
| `PORT`             | Port the server listens on               | `4444`                 | 1-65535                |
| `CLIENT_MODE`      | Client-only mode for gateway-as-client   | `false`                | bool                   |
| `DATABASE_URL`     | SQLAlchemy connection URL                | `sqlite:///./mcp.db`   | any SQLAlchemy dialect |
| `APP_ROOT_PATH`    | Subpath prefix for app (e.g. `/gateway`) | (empty)                | string                 |
| `UI_BASE_URL`      | Trusted base URL for browser-facing links in invitation and password emails | (unset) | HTTP/HTTPS URL |
| `TEMPLATES_DIR`    | Path to Jinja2 templates                 | `mcpgateway/templates` | path                   |
| `STATIC_DIR`       | Path to static files                     | `mcpgateway/static`    | path                   |
| `PROTOCOL_VERSION` | MCP protocol version supported           | `2025-06-18`           | string                 |
| `FORGE_CONTENT_TYPE` | Content-Type for outgoing requests to Forge | `application/json`  | `application/json`, `application/x-www-form-urlencoded` |

!!! tip "Subpath Deployment"
    Use `APP_ROOT_PATH=/foo` if reverse-proxying under a subpath like `https://host.com/foo/`.

### Browser-facing email links

Set `UI_BASE_URL` when the React client is deployed at a different origin or path from the gateway:

```bash
UI_BASE_URL=https://ui.example.com/contextforge
```

ContextForge uses this trusted base to generate these browser-facing email links:

- `https://ui.example.com/contextforge/app/accept-invitation/{token}`
- `https://ui.example.com/contextforge/app/reset-password/{token}`
- `https://ui.example.com/contextforge/app/forgot-password`

The gateway treats values ending with `/app` as full frontend roots, including a trailing slash.
Normalization removes only that final mount segment and keeps earlier path segments.
The gateway treats other values as deployment bases and appends `/app` when generating links.
For a deployment prefix of `/contextforge/app`, configure the full frontend root:

```bash
UI_BASE_URL=https://ui.example.com/contextforge/app/app
```

This produces links such as `https://ui.example.com/contextforge/app/app/reset-password/{token}`.

When `UI_BASE_URL` is unset, links use `APP_DOMAIN + APP_ROOT_PATH` as their base.
When `MCPGATEWAY_ADMIN_API_ENABLED=true`, password-recovery emails use Admin UI routes:
`/admin/reset-password/{token}` and `/admin/forgot-password`.
When the Admin API is disabled, these emails use `/app/reset-password/{token}` and `/app/forgot-password`.
Invitation emails always use `/app/accept-invitation/{token}`. The fallback host must serve those frontend routes.
For a separately deployed React client, configure `UI_BASE_URL` using the rules above.
ContextForge never derives these links from the inbound `Host` header. Tokens are URL-encoded as individual path segments.

`UI_BASE_URL` controls generated links only. It does not configure browser access to gateway APIs. For a React client on a
different origin, add that exact origin to `ALLOWED_ORIGINS`. Deployments using cross-origin cookies must also set
appropriate secure-cookie, SameSite, credential, and CSRF configuration.

### Authentication

| Setting                     | Description                                                                  | Default             | Options     |
|-----------------------------|------------------------------------------------------------------------------|---------------------|-------------|
| `BASIC_AUTH_USER`           | Username for HTTP Basic authentication (when enabled)                        | `admin`             | string      |
| `BASIC_AUTH_PASSWORD`       | Password for HTTP Basic authentication (when enabled)                        | `changeme` (rejected when enabled) | string      |
| `API_ALLOW_BASIC_AUTH`      | Enable Basic auth for API endpoints (disabled by default for security)       | `false`             | bool        |
| `DOCS_ALLOW_BASIC_AUTH`     | Enable Basic auth for docs endpoints (disabled by default)                   | `false`             | bool        |
| `PLATFORM_ADMIN_EMAIL`      | Email for bootstrap platform admin user. Default identity for OAuth health-check token lookups on `authorization_code` gateways. | `admin@example.com` | string      |
| `AUTH_REQUIRED`             | Require authentication for all API routes                                    | `true`              | bool        |
| `JWT_ALGORITHM`             | Algorithm used to sign the JWTs (`HS256` is default, HMAC-based)             | `HS256`             | PyJWT algs  |
| `JWT_SECRET_KEY`            | Secret key used to **sign JWT tokens** for API access                        | `my-test-key-but-now-longer-than-32-bytes`       | string      |
| `JWT_PUBLIC_KEY_PATH`       | If an asymmetric algorithm is used, a public key is required                 | (empty)             | path to pem |
| `JWT_PRIVATE_KEY_PATH`      | If an asymmetric algorithm is used, a private key is required                | (empty)             | path to pem |
| `JWT_AUDIENCE`              | JWT audience claim for token validation                                      | `mcpgateway-api`    | string      |
| `JWT_AUDIENCE_VERIFICATION` | Disables jwt audience verification (useful for DCR)                          | `true`              | boolean     |
| `JWT_ISSUER_VERIFICATION`   | Disables jwt issuer verification (useful for custom auth)                    | `true`              | boolean     |
| `JWT_ISSUER`                | JWT issuer claim for token validation                                        | `mcpgateway`        | string      |
| `TOKEN_EXPIRY`              | Expiry of generated JWTs in minutes                                          | `10080`             | int > 0     |
| `REQUIRE_TOKEN_EXPIRATION`  | Require all JWT tokens to have expiration claims                             | `true`              | bool        |
| `REQUIRE_JTI`               | Require JTI (JWT ID) claim in all tokens for revocation support              | `true`              | bool        |
| `REQUIRE_USER_IN_DB`        | Require all authenticated users to exist in the database                     | `false`             | bool        |
| `EMBED_ENVIRONMENT_IN_TOKENS` | Embed environment claim in gateway-issued JWTs                             | `false`             | bool        |
| `VALIDATE_TOKEN_ENVIRONMENT` | Reject tokens with mismatched environment claim                             | `false`             | bool        |
| `AUTH_ENCRYPTION_SECRET`    | Passphrase used to derive AES key for encrypting tool auth headers           | *(must be set)*     | string      |
| `OAUTH_REQUEST_TIMEOUT`     | OAuth request timeout in seconds                                             | `30`                | int > 0     |
| `OAUTH_MAX_RETRIES`         | Maximum retries for OAuth token requests                                     | `3`                 | int > 0     |
| `INSECURE_ALLOW_QUERYPARAM_AUTH` | Enable query parameter authentication for gateways (see security warning) | `false`             | bool        |
| `INSECURE_QUERYPARAM_AUTH_ALLOWED_HOSTS` | JSON array of hosts allowed to use query param auth               | `[]`                | JSON array  |
| `GATEWAY_ASYNC_LIFECYCLE_ENABLED` | Enable `202 Accepted` gateway create, update, and delete with background lifecycle processing | `false` | bool |
| `GATEWAY_ASYNC_LIFECYCLE_POLL_INTERVAL` | Worker polling interval in seconds for pending/deleting gateways when async lifecycle is enabled | `5.0` | float > 0 |
| `GATEWAY_ASYNC_LIFECYCLE_ATTEMPT_TIMEOUT` | Timeout in seconds for one async gateway initialization attempt | `30.0` | float > 0 |
| `GATEWAY_ASYNC_LIFECYCLE_LEASE_SECONDS` | Lease TTL in seconds for DB-backed async lifecycle claims | `90.0` | float > 0 |
| `GATEWAY_ASYNC_LIFECYCLE_SHUTDOWN_TIMEOUT` | Bounded shutdown wait in seconds for async gateway lifecycle task cancellation | `5.0` | float > 0 |

!!! warning "Query Parameter Authentication (INSECURE)"
    The `INSECURE_ALLOW_QUERYPARAM_AUTH` setting enables API key authentication via URL query parameters. This is inherently insecure (CWE-598) as API keys may appear in proxy logs, browser history, and server access logs. Only enable this when the upstream MCP server (e.g., Tavily) requires this authentication method. Always configure `INSECURE_QUERYPARAM_AUTH_ALLOWED_HOSTS` to restrict which hosts can use this feature.

!!! info "Basic Authentication"
    **Basic Authentication is DISABLED by default** for security. `BASIC_AUTH_USER`/`PASSWORD` are only used when Basic auth is explicitly enabled:

    - `API_ALLOW_BASIC_AUTH=true` - Enable for API endpoints (e.g., `/api/metrics/*`) <!-- pragma: allowlist secret -->
    - `DOCS_ALLOW_BASIC_AUTH=true` - Enable for docs endpoints (`/docs`, `/redoc`) <!-- pragma: allowlist secret -->

    **Recommended:** Use JWT tokens instead of Basic auth:
    ```bash
    export MCPGATEWAY_BEARER_TOKEN=$(python3 -m mcpgateway.utils.create_jwt_token ...)
    curl -H "Authorization: Bearer $MCPGATEWAY_BEARER_TOKEN" http://localhost:4444/api/...
    ```

!!! tip "JWT Token Generation"
    `JWT_SECRET_KEY` is used to sign JSON Web Tokens. Generate tokens via:
    ```bash
    export MCPGATEWAY_BEARER_TOKEN=$(python3 -m mcpgateway.utils.create_jwt_token --username admin@example.com --exp 10080 --secret my-test-key-but-now-longer-than-32-bytes)
    ```

### UI Features

For detailed guidance on embedding and section customization, see [Admin UI Customization](admin-ui-customization.md).

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `MCPGATEWAY_UI_ENABLED`        | Enable the interactive Admin dashboard | `false` | bool    |
| `MCPGATEWAY_UI_DEPRECATION_NOTICE_ENABLED` | Show the built-in Admin UI deprecation notice | `true` | bool |
| `MCPGATEWAY_ADMIN_API_ENABLED` | Enable API endpoints for admin ops     | `false` | bool    |
| `MCPGATEWAY_UI_AIRGAPPED`      | Use local CDN assets for airgapped deployments | `false` | bool |
| `MCPGATEWAY_UI_EMBEDDED`       | Embedded UI mode (hides logout + team selector by default) | `false` | bool |
| `MCPGATEWAY_UI_HIDE_SECTIONS`  | CSV or JSON list of UI sections to hide | `[]` | CSV/JSON list |
| `MCPGATEWAY_UI_HIDE_HEADER_ITEMS` | CSV/JSON list of header items to hide (logout, team_selector, user_identity, theme_toggle) | `[]` | CSV/JSON list |
| `MCPGATEWAY_BULK_IMPORT_ENABLED` | Enable bulk import endpoint for tools | `true`  | bool    |
| `MCPGATEWAY_BULK_IMPORT_MAX_TOOLS` | Maximum number of tools per bulk import request | `200` | int |
| `MCPGATEWAY_BULK_IMPORT_RATE_LIMIT` | Rate limit for bulk import endpoint (requests per minute) | `10` | int |
| `MCPGATEWAY_UI_TOOL_TEST_TIMEOUT` | Tool test timeout in milliseconds for the admin UI | `60000` | int |
| `MCPGATEWAY_MCP_APPS_ENABLED` | Enable MCP Apps capability advertising and AppBridge routes | `false` | bool |
| `MCPGATEWAY_MCP_APPS_SESSION_TTL` | AppBridge session lifetime in seconds | `900` | int, 1-86400 |
| `MCPGATEWAY_MCP_APPS_SESSION_CLEANUP_ENABLED` | Enable automatic cleanup of expired AppBridge sessions | `true` | bool |
| `MCPGATEWAY_MCP_APPS_SESSION_CLEANUP_INTERVAL_SECONDS` | Seconds between expired AppBridge session cleanup runs | `300` | int, 60-86400 |
| `MCPGATEWAY_MCP_APPS_SESSION_CLEANUP_BATCH_SIZE` | Maximum expired AppBridge sessions to delete per cleanup batch | `1000` | int, 1-100000 |

The Admin UI deprecation banner announces that support ends on **27 January 2027**.
It appears below the header on authenticated Admin UI pages and links to the
[new UI](https://github.com/contextforge-org/contextforge-web-ui) and
[getting started documentation](https://github.com/IBM/mcp-context-forge#optional-web-ui).
The close button hides the banner until the page refreshes. Dismissal does not persist across page loads.
Set `MCPGATEWAY_UI_DEPRECATION_NOTICE_ENABLED=false` to hide it, then restart the gateway.
The banner remains informational after the notice date. It does not disable the Admin UI or automatically expire.

!!! note "Per-Request UI Hiding"
    For embedded contexts, you can also hide UI sections per-request by adding `?ui_hide=...` to the Admin UI URL.

    Example:
    ```text
    /admin/?ui_hide=prompts,resources,teams
    ```

    The query value is stored in an HttpOnly cookie with a 30-day lifetime. Clear it by visiting:
    ```text
    /admin/?ui_hide=
    ```

!!! tip "Production Settings"
    Set both UI and Admin API to `false` to disable management UI and APIs in production.

!!! note "MCP Apps"
    MCP Apps support is disabled by default. When enabled, `ui://` resources must
    be registered as `text/html` with explicit CSP and sandbox metadata. See
    [MCP Apps](../architecture/mcp-apps.md) for the security model and
    AppBridge flow.

### A2A (Agent-to-Agent) Features

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `MCPGATEWAY_A2A_ENABLED`       | Enable A2A agent features             | `true`  | bool    |
| `MCPGATEWAY_A2A_MAX_AGENTS`    | Maximum number of A2A agents allowed  | `100`   | int     |
| `MCPGATEWAY_A2A_DEFAULT_TIMEOUT` | Default timeout for A2A HTTP requests (seconds) | `30` | int |
| `MCPGATEWAY_A2A_MAX_RETRIES`   | Maximum retry attempts for A2A calls  | `3`     | int     |
| `MCPGATEWAY_A2A_METRICS_ENABLED` | Enable A2A agent metrics collection | `true`  | bool    |

**Configuration Effects:**

- `MCPGATEWAY_A2A_ENABLED=false`: Completely disables A2A features (API endpoints return 404, admin tab hidden). The A2A task cleanup job does not run either. See [A2A Task Retention](#a2a-task-retention).
- `MCPGATEWAY_A2A_METRICS_ENABLED=false`: Disables metrics collection while keeping functionality. `GET /v1/a2a/metrics` returns 404 with `A2A metrics are disabled`, and `GET /v1/metrics` omits the A2A key

### Experimental Dataplane Publisher

| Setting                                  | Description                                           | Default | Options |
| ---------------------------------------- | ----------------------------------------------------- | ------- | ------- |
| `DATAPLANE_PUBLISHER`                    | Publish gateway configuration for the Rust dataplane  | `false` | bool    |
| `DATAPLANE_PUBLISHER_INTERVAL_SECONDS`   | Interval between configuration snapshots, in seconds | `60`    | int ≥ 1 |

User configuration keys expire after twice the snapshot interval plus 10 seconds. Shorter intervals can reduce
convergence time in test environments. Production deployments should retain the default unless their database and Redis
capacity supports more frequent snapshots.

### Direct Proxy Mode

| Setting                              | Description                                    | Default | Options |
| ------------------------------------ | ---------------------------------------------- | ------- | ------- |
| `MCPGATEWAY_DIRECT_PROXY_ENABLED`    | Enable direct_proxy gateway mode               | `false` | bool    |
| `MCPGATEWAY_DIRECT_PROXY_TIMEOUT`    | Timeout for direct proxy operations (seconds)  | `30`    | int     |

**Configuration Effects:**

- `MCPGATEWAY_DIRECT_PROXY_ENABLED=false` (default): Gateways cannot use `gateway_mode=direct_proxy`. Existing gateways fall back to cache mode.
- `MCPGATEWAY_DIRECT_PROXY_ENABLED=true`: Enables pass-through MCP operations bypassing the caching layer.

**Usage:** Register a gateway with `"gateway_mode": "direct_proxy"`, then send requests with the `X-Context-Forge-Gateway-Id` header set to the gateway ID. The gateway proxies all MCP operations directly to the remote server.

### ToolOps

ToolOps enables tool enrichment, automated test case generation, and tool validation.

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `TOOLOPS_ENABLED`             | Enable ToolOps functionality          | `false` | bool    |

### LLM Chat MCP Client

The LLM Chat MCP Client allows you to interact with MCP servers using conversational AI from multiple LLM providers.

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `LLMCHAT_ENABLED`             | Enable LLM Chat functionality          | `true` | bool    |
| `LLM_PROVIDER`                | LLM provider selection                 | `azure_openai` | `azure_openai`, `openai`, `anthropic`, `aws_bedrock`, `ollama` |

**Azure OpenAI Configuration:**

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `AZURE_OPENAI_ENDPOINT`       | Azure OpenAI endpoint URL              | (none)  | string  |
| `AZURE_OPENAI_API_KEY`        | Azure OpenAI API key                   | (none)  | string  |
| `AZURE_OPENAI_DEPLOYMENT`     | Azure OpenAI deployment name           | (none)  | string  |
| `AZURE_OPENAI_API_VERSION`    | Azure OpenAI API version               | `2024-02-15-preview` | string |
| `AZURE_OPENAI_TEMPERATURE`    | Sampling temperature                   | `0.7`   | float (0.0-2.0) |
| `AZURE_OPENAI_MAX_TOKENS`     | Maximum tokens to generate             | (none)  | int     |

**OpenAI Configuration:**

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `OPENAI_API_KEY`              | OpenAI API key                         | (none)  | string  |
| `OPENAI_MODEL`                | OpenAI model name                      | `gpt-4o-mini` | string |
| `OPENAI_BASE_URL`             | Base URL for OpenAI-compatible endpoints | (none) | string  |
| `OPENAI_TEMPERATURE`          | Sampling temperature                   | `0.7`   | float (0.0-2.0) |
| `OPENAI_MAX_RETRIES`          | Maximum number of retries              | `2`     | int     |

**Anthropic Claude Configuration:**

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `ANTHROPIC_API_KEY`           | Anthropic API key                      | (none)  | string  |
| `ANTHROPIC_MODEL`             | Claude model name                      | `claude-3-5-sonnet-20241022` | string |
| `ANTHROPIC_TEMPERATURE`       | Sampling temperature                   | `0.7`   | float (0.0-1.0) |
| `ANTHROPIC_MAX_TOKENS`        | Maximum tokens to generate             | `4096`  | int     |
| `ANTHROPIC_MAX_RETRIES`       | Maximum number of retries              | `2`     | int     |

**AWS Bedrock Configuration:**

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `AWS_BEDROCK_MODEL_ID`        | Bedrock model ID                       | (none)  | string  |
| `AWS_BEDROCK_REGION`          | AWS region name                        | `us-east-1` | string |
| `AWS_BEDROCK_TEMPERATURE`     | Sampling temperature                   | `0.7`   | float (0.0-1.0) |
| `AWS_BEDROCK_MAX_TOKENS`      | Maximum tokens to generate             | `4096`  | int     |
| `AWS_ACCESS_KEY_ID`           | AWS access key ID (optional)           | (none)  | string  |
| `AWS_SECRET_ACCESS_KEY`       | AWS secret access key (optional)       | (none)  | string  |
| `AWS_SESSION_TOKEN`           | AWS session token (optional)           | (none)  | string  |

**IBM WatsonX AI Configuration:**

| Setting                 | Description                     | Default                        | Options         |
| ----------------------- | --------------------------------| ------------------------------ | ----------------|
| `WATSONX_URL`           | watsonx url                     | (none)                         | string          |
| `WATSONX_APIKEY`        | API key                         | (none)                         | string          |
| `WATSONX_PROJECT_ID`    | Project Id for WatsonX          | (none)                         | string          |
| `WATSONX_MODEL_ID`      | Watsonx model id                | `ibm/granite-13b-chat-v2`      | string          |
| `WATSONX_TEMPERATURE`   | temperature (optional)          | `0.7`                          | float (0.0-1.0) |

**Ollama Configuration:**

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `OLLAMA_BASE_URL`             | Ollama base URL                        | `http://localhost:11434` | string |
| `OLLAMA_MODEL`                | Ollama model name                      | `llama3.2` | string |
| `OLLAMA_TEMPERATURE`          | Sampling temperature                   | `0.7`   | float (0.0-2.0) |

**Provider Requirements:**

- **Azure OpenAI**: Requires `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, and `AZURE_OPENAI_DEPLOYMENT`
- **OpenAI**: Requires `OPENAI_API_KEY`
- **Anthropic**: Requires `ANTHROPIC_API_KEY` and `pip install langchain-anthropic`
- **AWS Bedrock**: Requires `AWS_BEDROCK_MODEL_ID` and `pip install langchain-aws boto3`. Uses AWS credential chain if explicit credentials not provided.
- **IBM WatsonX AI**: Requires `WATSONX_URL`, `WATSONX_APIKEY`, `WATSONX_PROJECT_ID`, `WATSONX_MODEL_ID` and `pip install langchain-ibm`
- **Ollama**: Requires local Ollama instance running (default: `http://localhost:11434`)

**Redis Configurations for Chat Sessions:**

| Setting                              | Description                                | Default | Options |
| -------------------------------------| -------------------------------------------| ------- | ------- |
| `LLMCHAT_SESSION_TTL`                | Seconds for active_session key TTL         | `300`   | int     |
| `LLMCHAT_SESSION_LOCK_TTL`           | Seconds for lock expiry                    | `30`    | int     |
| `LLMCHAT_SESSION_LOCK_RETRIES`       | How many times to poll while waiting       | `10`    | int     |
| `LLMCHAT_SESSION_LOCK_WAIT`          | Seconds between polls                      | `0.2`   | float   |
| `LLMCHAT_CHAT_HISTORY_TTL`           | Seconds for chat history expiry            | `3600`  | int     |
| `LLMCHAT_CHAT_HISTORY_MAX_MESSAGES`  | Maximum message history to store per user  | `50`    | int     |

### LLM Settings (Internal API)

The LLM Settings feature enables ContextForge to act as a unified LLM provider with an OpenAI-compatible API.

| Setting                        | Description                            | Default | Options |
| ------------------------------ | -------------------------------------- | ------- | ------- |
| `LLM_API_PREFIX`              | API prefix for internal LLM endpoints  | `/v1`   | string  |
| `LLM_REQUEST_TIMEOUT`         | Request timeout for LLM API calls (seconds) | `120` | int     |
| `LLM_STREAMING_ENABLED`       | Enable streaming responses             | `true`  | bool    |
| `LLM_HEALTH_CHECK_INTERVAL`   | Provider health check interval (seconds) | `300` | int     |

**API Endpoints:**

```bash
# List available models
curl -H "Authorization: Bearer $TOKEN" http://localhost:4444/v1/models

# Chat completion
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]}' \
  http://localhost:4444/v1/chat/completions
```

### Email-Based Authentication & User Management

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `EMAIL_AUTH_ENABLED`          | Enable email-based authentication system         | `true`                | bool    |
| `PLATFORM_ADMIN_EMAIL`        | Email for bootstrap platform admin user          | `admin@example.com`   | string  |
| `PLATFORM_ADMIN_PASSWORD`     | Password for bootstrap platform admin user       | `changeme` (rejected when email auth is enabled) | string  |
| `PLATFORM_ADMIN_FULL_NAME`    | Full name for bootstrap platform admin user      | `Platform Administrator` | string |
| `DEFAULT_USER_PASSWORD`       | Default password for newly created users         | `changeme` (rejected when email auth is enabled) | string  |
| `ARGON2ID_TIME_COST`          | Argon2id time cost (iterations)                  | `3`                   | int > 0 |
| `ARGON2ID_MEMORY_COST`        | Argon2id memory cost in KiB                      | `65536`               | int > 0 |
| `ARGON2ID_PARALLELISM`        | Argon2id parallelism (threads)                   | `1`                   | int > 0 |
| `PASSWORD_MIN_LENGTH`         | Minimum password length                           | `8`                   | int > 0 |
| `PASSWORD_REQUIRE_UPPERCASE`  | Require uppercase letters in passwords           | `true`                | bool    |
| `PASSWORD_REQUIRE_LOWERCASE`  | Require lowercase letters in passwords           | `true`                | bool    |
| `PASSWORD_REQUIRE_NUMBERS`    | Require numbers in passwords                     | `false`               | bool    |
| `PASSWORD_REQUIRE_SPECIAL`    | Require special characters in passwords          | `true`                | bool    |
| `MAX_FAILED_LOGIN_ATTEMPTS`   | Maximum failed login attempts before lockout     | `10`                  | int > 0 |
| `ACCOUNT_LOCKOUT_DURATION_MINUTES` | Account lockout duration in minutes        | `1`                   | int > 0 |
| `ACCOUNT_LOCKOUT_NOTIFICATION_ENABLED` | Send lockout notification emails      | `true`                | bool    |
| `FAILED_LOGIN_MIN_RESPONSE_MS` | Minimum failed-login response duration to reduce timing side channels | `250` | int >= 0 |
| `PASSWORD_RESET_ENABLED`      | Enable self-service forgot-password/reset flow   | `true`                | bool    |
| `PASSWORD_RESET_TOKEN_EXPIRY_MINUTES` | Password reset token expiry window     | `60`                  | int > 0 |
| `PASSWORD_RESET_RATE_LIMIT`   | Max reset requests per email in rate window      | `5`                   | int > 0 |
| `PASSWORD_RESET_RATE_WINDOW_MINUTES` | Password reset rate-limit window        | `15`                  | int > 0 |
| `PASSWORD_RESET_INVALIDATE_SESSIONS` | Reject older sessions, revoke API tokens | `true`                | bool    |
| `PASSWORD_RESET_MIN_RESPONSE_MS` | Minimum forgot-password response duration    | `250`                 | int >= 0 |
| `PROTECT_ALL_ADMINS`         | Allow active admin accounts to bypass login lockout. Admin self-demotion and last-active-admin protection are always enforced independently. | `true` | bool |
| `SMTP_ENABLED`                | Enable SMTP notifications for auth emails        | `false`               | bool    |
| `SMTP_HOST`                   | SMTP host                                         | (none)                | string  |
| `SMTP_PORT`                   | SMTP port                                         | `587`                 | int     |
| `SMTP_USER`                   | SMTP username                                     | (none)                | string  |
| `SMTP_PASSWORD`               | SMTP password                                     | (none)                | string  |
| `SMTP_FROM_EMAIL`             | Sender email address                              | (none)                | string  |
| `SMTP_FROM_NAME`              | Sender display name                               | `ContextForge`         | string  |
| `SMTP_USE_TLS`                | Use STARTTLS                                      | `true`                | bool    |
| `SMTP_USE_SSL`                | Use implicit SSL/TLS                              | `false`               | bool    |
| `SMTP_TIMEOUT_SECONDS`        | SMTP timeout in seconds                           | `15`                  | int > 0 |

Changing `PROTECT_ALL_ADMINS` does not control peer-administrator removal. An administrator with `admin.user_management` can demote or deactivate another administrator while at least one active administrator remains. Protect administrator credentials accordingly. Deployments requiring dual control should enforce that process outside this endpoint.

When `PASSWORD_RESET_ENABLED=false`, self-service forgot/reset endpoints are disabled (`403` on API and disabled/redirected UI flows).
When `SMTP_ENABLED=false`, reset requests are accepted but no email is delivered.

### MCP Protocol & Authentication

ContextForge sits between MCP clients and MCP servers, acting as both a **server** (to inbound clients) and a **client** (to upstream servers):

```
┌────────────┐         ┌──────────────────────────────────────┐         ┌────────────┐
│            │         │           ContextForge               │         │            │
│ MCP Client │ ──────▶ │  (inbound)  Gateway  (outbound)  │ ──────▶ │ MCP Server │
│ (e.g. IDE, │ ◀────── │   /mcp endpoints   MCP client    │ ◀────── │ (upstream)  │
│  Claude)   │         │                                      │         │            │
└────────────┘         └──────────────────────────────────────┘         └────────────┘
     INBOUND side:                                              OUTBOUND side:
     Gateway acts as                                            Gateway acts as
     an MCP server                                              an MCP client
```

- **Inbound** = MCP clients (IDEs, Claude Desktop, agents) connecting **to** the gateway's `/mcp` endpoints. The gateway is the **server**.
- **Outbound** = The gateway connecting **to** upstream MCP servers (registered via `/gateways`). The gateway is the **client**.

#### Inbound Authentication (MCP Clients → Gateway)

These settings control how the gateway authenticates inbound MCP client connections:

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `MCP_CLIENT_AUTH_ENABLED`     | Enable JWT authentication for inbound MCP client operations | `true`            | bool    |
| `MCP_REQUIRE_AUTH`            | Require authentication for inbound `/mcp` endpoints. If false, unauthenticated requests can access public items only (except servers with `oauth_enabled=True`, which always require authentication) | `false` | bool |
| `MCP_LISTEN_MAX_LIFETIME_SECONDS` | Maximum lifetime of a `subscriptions/listen` stream (2026-07-28 clients). A token expiry earlier than this ends the stream sooner | `3600` | int (60-86400) |
| `MCP_LISTEN_MAX_STREAMS_PER_PRINCIPAL` | Maximum concurrent `subscriptions/listen` streams for one authenticated principal on one worker. The gateway refuses further streams with "Subscription limit reached" | `32` | int (1-1024) |
| `MCP_LISTEN_MAX_ANONYMOUS_STREAMS` | Maximum concurrent `subscriptions/listen` streams on one worker, shared by all anonymous callers when `MCP_REQUIRE_AUTH` is false. `0` refuses all anonymous streams | `256` | int (0-1024) |
| `TRUST_PROXY_AUTH`            | Trust proxy authentication headers on inbound requests | `false`               | bool    |
| `FORWARDED_ALLOW_IPS`         | Comma-separated IPs/CIDRs for direct peers that can set `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host`. For HTTP, the gateway accepts one `http` or `https` value and ignores invalid, repeated, or list protocol values. Empty values disable proxy trust. `*` trusts every peer. Use `*` alone. Invalid entries stop startup. CIDRs require a network address, for example `10.0.0.0/24`. | `127.0.0.1,::1` | string |
| `PROXY_USER_HEADER`           | Header containing authenticated username from proxy | `X-Authenticated-User` | string |

!!! warning "MCP Access Control Dependencies"
    Full MCP access control (visibility + team scoping + membership validation) requires `MCP_CLIENT_AUTH_ENABLED=true` with valid JWT tokens containing team claims. When `MCP_CLIENT_AUTH_ENABLED=false`, access control relies on `MCP_REQUIRE_AUTH` plus tool/resource visibility only—team membership validation is skipped since there's no JWT to extract teams from.

#### Inbound MCP Protocol Mode (MCP Clients → Gateway)

`MCP_INBOUND_PROTOCOL_MODE` controls which protocol versions the gateway accepts from **inbound** MCP clients connecting to its `/mcp` server endpoints.

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `MCP_INBOUND_PROTOCOL_MODE`   | Protocol versions accepted from inbound MCP clients | `auto`                | `auto`, `legacy` |

| Value    | Behavior |
| -------- | -------- |
| `auto` (default) | Accepts all supported protocol versions including `2026-07-28`. Dual-era clients may negotiate the modern protocol. |
| `legacy` | Accepts only handshake-era versions (`2024-11-05` through `2025-11-25`). Clients sending `2026-07-28` receive a 400 response with the list of supported versions, steering dual-era clients to retry with the legacy `initialize` handshake. |

The gateway rejects an unserved version with HTTP `400` and a JSON-RPC error body. The error code is `-32022` (`UnsupportedProtocolVersionError`). `data.supported` lists accepted versions. `data.requested` echoes the rejected version. The example below shows default `auto` mode. In `legacy` mode, `supported` omits `2026-07-28`:

```json
{"jsonrpc": "2.0", "id": null, "error": {"code": -32022, "message": "Unsupported protocol version",
  "data": {"supported": ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"], "requested": "2099-01-01"}}}
```

#### Cache Hints for Modern Clients

When a client negotiates the `2026-07-28` protocol, the gateway marks its cacheable results so the client knows how long it may reuse them:

- `server/discover`, `tools/list`, `resources/list`, `resources/templates/list` and `prompts/list` carry `ttlMs` and `cacheScope: "private"`.
- `ttlMs` on a catalog result is the shortest refresh interval among upstream gateways behind the virtual server. The minimum is `HEALTH_CHECK_INTERVAL`. Requests not scoped to a virtual server use `GATEWAY_AUTO_REFRESH_INTERVAL`. If the interval cannot be derived, the gateway returns `ttlMs: 0`.
- `resources/read` relays the `ttlMs` the upstream server provided, or `0` when it provided none, and is always `private` because reads go through the caller's own authorization.

A client honoring these hints does not see catalog changes until its cache expires. The configured refresh interval determines the maximum propagation delay.

#### Structured Content Shapes

The 2025 protocol requires `structuredContent` to be a JSON object. The `2026-07-28` protocol allows any JSON value. The gateway follows the protocol era of the caller:

- A `2026-07-28` client receives any value the tool produced (object, array, string, number, boolean, or null). The gateway validates the value against `outputSchema` when declared. A tool may declare a non-object `outputSchema`, such as `{"type": "array"}`.
- Handshake-era clients and `/rpc` only receive an object. The gateway drops non-object values from `structuredContent` for these callers. The text content block retains the data.
- Handshake-era clients never see a non-object `outputSchema` in `tools/list`. The gateway lists the tool without the schema.
- The gateway validates an explicit `null` against `outputSchema`. The SDK omits null fields on the wire.

#### Outbound MCP Connect Mode (Gateway → MCP Servers)

`MCP_CLIENT_CONNECT_MODE` controls how the gateway, acting as an MCP **client**, opens **outbound** connections to upstream MCP servers. It applies to both upstream connection paths: the pooled session registry and the per-call (ad-hoc) proxy connections.

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `MCP_CLIENT_CONNECT_MODE`     | Protocol negotiation for outbound connections to upstream MCP servers | `auto`                | `auto`, `legacy` |

| Value    | Behavior |
| -------- | -------- |
| `auto` (default) | Outbound connections probe `server/discover` and negotiate modern protocol revisions (currently 2026-07-28, with stateless per-request `_meta`). Servers that answer with `-32022` are re-probed at a mutual protocol version, and legacy servers fall back to the classic `initialize` handshake transparently. |
| `legacy` | Forces the pre-2026 `initialize` handshake only (the pre-2.0 behavior). Use this as the rollback for upstreams that misbehave under modern negotiation. |

!!! note "Upgrading the MCP SDK"
    The upstream transport health check reads SDK-internal dispatcher flags. The compatibility spike tests in `tests/unit/mcpgateway/utils/test_sdk_client_compat.py` fail loudly if a future SDK release changes those internals, so run them before adopting a new SDK pin.

#### Full Legacy Mode (Both Sides)

To force legacy-only protocol on both the inbound and outbound sides:

```bash
MCP_INBOUND_PROTOCOL_MODE=legacy      # inbound: clients must use initialize handshake
MCP_CLIENT_CONNECT_MODE=legacy        # outbound: gateway uses initialize only
```

#### Compatibility Guidance

Choose each mode independently for its direction: `MCP_INBOUND_PROTOCOL_MODE` applies to MCP clients connecting to the gateway, while `MCP_CLIENT_CONNECT_MODE` applies to upstream MCP servers.

| Peer capability | `MCP_INBOUND_PROTOCOL_MODE` | `MCP_CLIENT_CONNECT_MODE` | Guidance |
| ---------------- | --------------------------- | ------------------------- | -------- |
| Legacy-only | `legacy` | `legacy` | Use the pre-2026 `initialize` handshake only. |
| Dual-era | `legacy` | `legacy` | Dual-era clients retry with legacy after the gateway returns `400` for a modern handshake. |
| Modern-only | `auto` | `auto` | `auto` negotiates modern protocol revisions and keeps legacy fallback. |

For dual-era peers, use `auto` instead of `legacy` only when modern protocol negotiation or modern-only features are required. `auto` is not modern-only.

### SSO (Single Sign-On) Configuration

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_ENABLED`                 | Master switch for Single Sign-On authentication  | `false`               | bool    |
| `SSO_AUTO_CREATE_USERS`       | Automatically create users from SSO providers    | `true`                | bool    |
| `SSO_TRUSTED_DOMAINS`         | Trusted email domains (JSON array)               | `[]`                  | JSON array |
| `SSO_PRESERVE_ADMIN_AUTH`     | Preserve local admin authentication when SSO enabled | `true`            | bool    |
| `SSO_ALLOW_PROVIDER_LINKING`  | Let a verified email sign in via a different trusted provider (rebinds). Global switch across all providers. Admin status is checked against the new provider on relink. Relinking requires an explicit verified-email claim from the new provider. | `false`     | bool    |
| `SSO_REQUIRE_ADMIN_APPROVAL`  | Require admin approval for new SSO registrations | `false`               | bool    |
| `SSO_ISSUERS`                 | Optional JSON array of issuer URLs for SSO providers | (none)            | JSON array |
| `SSO_AUTO_ADMIN_DOMAINS`      | Email domains that automatically get admin privileges | `[]`             | JSON array |

**GitHub OAuth:** <!-- pragma: allowlist secret -->

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_GITHUB_ENABLED`          | Enable GitHub OAuth authentication               | `false`               | bool    |
| `SSO_GITHUB_CLIENT_ID`        | GitHub OAuth client ID                           | (none)                | string  |
| `SSO_GITHUB_CLIENT_SECRET`    | GitHub OAuth client secret                       | (none)                | string  |
| `SSO_GITHUB_ADMIN_ORGS`       | GitHub orgs granting admin privileges (JSON)     | `[]`                  | JSON array |

**Google OAuth:** <!-- pragma: allowlist secret -->

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_GOOGLE_ENABLED`          | Enable Google OAuth authentication               | `false`               | bool    |
| `SSO_GOOGLE_CLIENT_ID`        | Google OAuth client ID                           | (none)                | string  |
| `SSO_GOOGLE_CLIENT_SECRET`    | Google OAuth client secret                       | (none)                | string  |
| `SSO_GOOGLE_ADMIN_DOMAINS`    | Google admin domains (JSON)                      | `[]`                  | JSON array |

**IBM Security Verify OIDC:**

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_IBM_VERIFY_ENABLED`      | Enable IBM Security Verify OIDC authentication   | `false`               | bool    |
| `SSO_IBM_VERIFY_CLIENT_ID`    | IBM Security Verify client ID                    | (none)                | string  |
| `SSO_IBM_VERIFY_CLIENT_SECRET` | IBM Security Verify client secret               | (none)                | string  |
| `SSO_IBM_VERIFY_ISSUER`       | IBM Security Verify OIDC issuer URL             | (none)                | string  |

**Keycloak OIDC:**

| Setting                              | Description                                      | Default                    | Options |
| ------------------------------------ | ------------------------------------------------ | -------------------------- | ------- |
| `SSO_KEYCLOAK_ENABLED`              | Enable Keycloak OIDC authentication              | `false`                    | bool    |
| `SSO_KEYCLOAK_BASE_URL`             | Keycloak base URL                                | (none)                     | string  |
| `SSO_KEYCLOAK_REALM`                | Keycloak realm name                              | `master`                   | string  |
| `SSO_KEYCLOAK_CLIENT_ID`            | Keycloak client ID                               | (none)                     | string  |
| `SSO_KEYCLOAK_CLIENT_SECRET`        | Keycloak client secret                           | (none)                     | string  |
| `SSO_KEYCLOAK_MAP_REALM_ROLES`      | Map Keycloak realm roles to gateway teams        | `true`                     | bool    |
| `SSO_KEYCLOAK_MAP_CLIENT_ROLES`     | Map Keycloak client roles to gateway RBAC        | `false`                    | bool    |
| `SSO_KEYCLOAK_USERNAME_CLAIM`       | JWT claim for username                           | `preferred_username`       | string  |
| `SSO_KEYCLOAK_EMAIL_CLAIM`          | JWT claim for email                              | `email`                    | string  |
| `SSO_KEYCLOAK_GROUPS_CLAIM`         | JWT claim for groups/roles                       | `groups`                   | string  |

**Microsoft Entra ID OIDC:**

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_ENTRA_ENABLED`           | Enable Microsoft Entra ID OIDC authentication    | `false`               | bool    |
| `SSO_ENTRA_CLIENT_ID`         | Microsoft Entra ID client ID                     | (none)                | string  |
| `SSO_ENTRA_CLIENT_SECRET`     | Microsoft Entra ID client secret                 | (none)                | string  |
| `SSO_ENTRA_TENANT_ID`         | Microsoft Entra ID tenant ID                     | (none)                | string  |
| `SSO_ENTRA_GROUPS_CLAIM`      | JWT claim for Entra groups/roles                | `groups`              | string  |
| `SSO_ENTRA_ADMIN_GROUPS`      | Groups granting `platform_admin`                | `[]`                  | JSON array |
| `SSO_ENTRA_ROLE_MAPPINGS`     | Map Entra groups to ContextForge roles         | `{}`                  | JSON object |
| `SSO_ENTRA_DEFAULT_ROLE`      | Default role when no mapping matches            | (none)                | string/null |
| `SSO_ENTRA_SYNC_ROLES_ON_LOGIN` | Synchronize mapped roles on every login       | `true`                | bool    |
| `SSO_ENTRA_GRAPH_API_ENABLED` | Enable Graph API fallback for groups overage    | `true`                | bool    |
| `SSO_ENTRA_GRAPH_API_TIMEOUT` | Timeout (seconds) for Graph fallback request    | `10`                  | int     |
| `SSO_ENTRA_GRAPH_API_MAX_GROUPS` | Maximum groups retained from Graph fallback (`0` = unlimited) | `0` | int |

**Generic OIDC Provider (Auth0, Authentik, etc.):**

| Setting                              | Description                                      | Default                    | Options |
| ------------------------------------ | ------------------------------------------------ | -------------------------- | ------- |
| `SSO_GENERIC_ENABLED`               | Enable generic OIDC provider authentication      | `false`                    | bool    |
| `SSO_GENERIC_PROVIDER_ID`           | Provider ID (e.g., keycloak, auth0, authentik)   | (none)                     | string  |
| `SSO_GENERIC_DISPLAY_NAME`          | Display name shown on login page                 | (none)                     | string  |
| `SSO_GENERIC_CLIENT_ID`             | Generic OIDC client ID                           | (none)                     | string  |
| `SSO_GENERIC_CLIENT_SECRET`         | Generic OIDC client secret                       | (none)                     | string  |
| `SSO_GENERIC_AUTHORIZATION_URL`     | Authorization endpoint URL                       | (none)                     | string  |
| `SSO_GENERIC_TOKEN_URL`             | Token endpoint URL                               | (none)                     | string  |
| `SSO_GENERIC_USERINFO_URL`          | Userinfo endpoint URL                            | (none)                     | string  |
| `SSO_GENERIC_ISSUER`                | OIDC issuer URL                                  | (none)                     | string  |
| `SSO_GENERIC_JWKS_URI`             | JWKS endpoint URL for id_token signature verification | (auto-discovered)     | string  |
| `SSO_GENERIC_SCOPE`                 | OAuth scopes (space-separated)                   | `openid profile email`     | string  |

**Okta OIDC:**

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `SSO_OKTA_ENABLED`            | Enable Okta OIDC authentication                  | `false`               | bool    |
| `SSO_OKTA_CLIENT_ID`          | Okta client ID                                   | (none)                | string  |
| `SSO_OKTA_CLIENT_SECRET`      | Okta client secret                               | (none)                | string  |
| `SSO_OKTA_ISSUER`             | Okta issuer URL                                  | (none)                | string  |
| `SSO_OKTA_SCOPE`              | Okta OIDC scopes (space-separated)               | `openid profile email`| string  |
| `OKTA_GROUP_MAPPING`          | JSON mapping of Okta group names to team UUIDs   | (none)                | string  |

### OAuth 2.0 Dynamic Client Registration (DCR) & PKCE

ContextForge implements **OAuth 2.0 Dynamic Client Registration (RFC 7591)** and **PKCE (RFC 7636)** to integrate with OAuth-protected MCP servers.

| Setting                                     | Description                                                    | Default                        | Options       |
|--------------------------------------------|----------------------------------------------------------------|--------------------------------|---------------|
| `DCR_ENABLED`                              | Enable Dynamic Client Registration (RFC 7591)                  | `true`                         | bool          |
| `DCR_AUTO_REGISTER_ON_MISSING_CREDENTIALS` | Auto-register when gateway has issuer but no client_id         | `true`                         | bool          |
| `DCR_DEFAULT_SCOPES`                       | Default OAuth scopes to request during DCR                     | `["mcp:read"]`                 | JSON array    |
| `DCR_ALLOWED_ISSUERS`                      | Allowlist of trusted issuer URLs (empty = allow any)           | `[]`                           | JSON array    |
| `DCR_TOKEN_ENDPOINT_AUTH_METHOD`           | Token endpoint auth method                                     | `client_secret_basic`          | `client_secret_basic`, `client_secret_post`, `none` |
| `DCR_APPLICATION_TYPE`                     | `application_type` sent in DCR requests (MCP 2026-07-28)       | `auto`                         | `auto`, `web`, `native` |
| `DCR_METADATA_CACHE_TTL`                   | AS metadata cache TTL in seconds                               | `3600`                         | int           |
| `DCR_CLIENT_NAME_TEMPLATE`                 | Template for client_name in DCR requests                       | `ContextForge ({gateway_name})` | string        |
| `DCR_REQUEST_REFRESH_TOKEN_WHEN_UNSUPPORTED` | Request refresh_token when AS omits grant_types_supported    | `false`                        | bool          |
| `CIMD_ENABLED`                             | Prefer Client ID Metadata Documents over DCR when the AS supports them. Gateways with an issuer but no `client_id` switch from DCR to CIMD. Set `false` to keep DCR. | `true`                 | bool          |
| `CIMD_CLIENT_NAME`                         | `client_name` in the published Client ID Metadata Document     | `ContextForge`                 | string        |
| `CIMD_CLIENT_METADATA_URL`                 | Optional explicit public URL of the metadata document (overrides auto-derived URL). Must end with `/oauth/client-metadata.json` | `None`                 | string        |
| `CIMD_TOKEN_ENDPOINT_AUTH_METHOD`         | Preferred token endpoint authentication method for CIMD clients | `none`                 | `none`, `private_key_jwt` |
| `CIMD_PRIVATE_KEY_PATH`                   | Dedicated PEM private key for CIMD `private_key_jwt` assertions. Do not use the JWT signing key. | `""`                 | path          |
| `CIMD_KEY_ID`                             | `kid` of the CIMD signing key in assertions and the CIMD JWKS  | `cimd-1`                       | string        |
| `CIMD_SIGNING_ALG`                        | Signing algorithm for CIMD client assertions                   | `RS256`                        | `RS256`, `RS384`, `RS512`, `PS256`, `ES256`, `ES384`, `ES512` |
| `CIMD_PREVIOUS_PUBLIC_KEY_PATH`           | Previous CIMD public key PEM published in the JWKS during rotation | `""`                       | path          |
| `CIMD_PREVIOUS_KEY_ID`                    | `kid` published for the previous CIMD public key. Defaults to `<CIMD_KEY_ID>-previous`. | `""` | string |
| `CIMD_DOCUMENT_CACHE_SECONDS`             | Cache-Control max-age in seconds for the Client ID Metadata Document endpoint | `3600`                 | int           |
| `OAUTH_DISCOVERY_ENABLED`                  | Enable AS metadata discovery (RFC 8414)                        | `true`                         | bool          |
| `OAUTH_PREFERRED_CODE_CHALLENGE_METHOD`    | PKCE code challenge method                                     | `S256`                         | `S256`, `plain` |

### Personal Teams Configuration

| Setting                                  | Description                                      | Default    | Options |
| ---------------------------------------- | ------------------------------------------------ | ---------- | ------- |
| `AUTO_CREATE_PERSONAL_TEAMS`             | Enable automatic personal team creation for new users | `true`   | bool    |
| `PERSONAL_TEAM_PREFIX`                   | Personal team naming prefix (empty = derive from display name) | `""` | string  |
| `MAX_TEAMS_PER_USER`                     | Maximum number of teams a user can belong to    | `50`       | int > 0 |
| `MAX_MEMBERS_PER_TEAM`                   | Default maximum members per team, resolved at check time. Teams without an explicit per-team override use this value. Platform admins are exempt from this limit. | `100`      | int > 0 |
| `MAX_TEAM_MEMBER_SEEDS`                  | Hard ceiling on how many members can be seeded in a single `POST /teams` request (the `members` array), validated at the request boundary before any write. `MAX_MEMBERS_PER_TEAM` still applies underneath. | `500`      | int > 0 |
| `INVITATION_EXPIRY_DAYS`                 | Number of days before team invitations expire   | `7`        | int > 0 |
| `REQUIRE_EMAIL_VERIFICATION_FOR_INVITES` | Require email verification for team invitations | `true`     | bool    |
| `ALLOW_TEAM_CREATION`                    | Allow users to create organizational teams (admins always can) | `true`  | bool    |
| `ALLOW_TEAM_JOIN_REQUESTS`               | Allow users to request to join public teams | `true`  | bool    |
| `ALLOW_TEAM_INVITATIONS`                 | Allow team owners to send invitations       | `true`  | bool    |

### MCP Server Catalog

| Setting                              | Description                                      | Default            | Options |
| ------------------------------------ | ------------------------------------------------ | ------------------ | ------- |
| `MCPGATEWAY_CATALOG_ENABLED`        | Enable MCP server catalog feature                | `true`             | bool    |
| `MCPGATEWAY_CATALOG_FILE`           | Path to catalog configuration file               | `mcp-catalog.yml`  | string  |
| `MCPGATEWAY_CATALOG_AUTO_HEALTH_CHECK` | Automatically health check catalog servers    | `true`             | bool    |
| `MCPGATEWAY_CATALOG_CACHE_TTL`      | Catalog cache TTL in seconds                     | `3600`             | int > 0 |
| `MCPGATEWAY_CATALOG_PAGE_SIZE`      | Number of catalog servers per page               | `12`               | int > 0 |

### Security

| Setting                   | Description                    | Default                                        | Options    |
| ------------------------- | ------------------------------ | ---------------------------------------------- | ---------- |
| `SKIP_SSL_VERIFY`         | Skip upstream TLS verification, including SSO/OIDC and JWKS key fetches | `false`                                        | bool       |
| `ENVIRONMENT`             | Deployment environment (affects security defaults) | `development`                              | `development`/`production` |
| `APP_DOMAIN`              | Domain for production CORS origins | `http://localhost:4444`                     | string     |
| `ALLOWED_ORIGINS`         | CORS allow-list                | Auto-configured by environment                 | JSON array |
| `CORS_ENABLED`            | Enable CORS                    | `true`                                         | bool       |
| `CORS_ALLOW_CREDENTIALS`  | Allow credentials in CORS      | `true`                                         | bool       |
| `SECURE_COOKIES`          | Force secure cookie flags     | `true`                                         | bool       |
| `COOKIE_SAMESITE`         | Cookie SameSite attribute      | `lax`                                          | `strict`/`lax`/`none` |
| `SECURITY_HEADERS_ENABLED` | Enable security headers middleware | `true`                                     | bool       |
| `X_FRAME_OPTIONS`         | X-Frame-Options header value   | `DENY`                                         | `DENY`/`SAMEORIGIN`/`""`/`null` |
| `X_CONTENT_TYPE_OPTIONS_ENABLED` | Enable X-Content-Type-Options: nosniff header | `true`                           | bool       |
| `X_XSS_PROTECTION_ENABLED` | Enable X-XSS-Protection header | `true`                                         | bool       |
| `X_DOWNLOAD_OPTIONS_ENABLED` | Enable X-Download-Options: noopen header | `true`                              | bool       |
| `REGEX_TIMEOUT_SECONDS`   | Time budget for validating against a schema with `pattern` or `patternProperties`. On expiry, validation fails closed. | `1.0` | float > 0 |
| `REGEX_WORKERS`           | Worker processes in the JSON Schema regex sandbox | `2`                                         | int > 0    |
| `REGEX_MAX_SUBJECT_BYTES` | Largest value a regex-bearing schema validates. Larger values fail closed. | `262144`                        | int >= 1024 |
| `HSTS_ENABLED`            | Enable HSTS header             | `true`                                         | bool       |
| `HSTS_MAX_AGE`            | HSTS max age in seconds        | `31536000`                                     | int        |
| `HSTS_INCLUDE_SUBDOMAINS` | Include subdomains in HSTS header | `true`                                      | bool       |
| `REMOVE_SERVER_HEADERS`   | Remove server identification   | `true`                                         | bool       |
| `MIN_SECRET_LENGTH`       | Minimum length for secret keys (JWT, encryption) | `32`                                | int        |
| `MIN_PASSWORD_LENGTH`     | Minimum length for passwords   | `12`                                           | int        |
| `REQUIRE_STRONG_SECRETS`  | Enforce strong secrets (fail startup on weak secrets) | `false`                        | bool       |

!!! info "CORS Configuration"
    When `ENVIRONMENT=development`, CORS origins are automatically configured for common development ports (3000, 8080, gateway port). In production, origins are constructed from `APP_DOMAIN`. Override with `ALLOWED_ORIGINS`.

    In every environment, the gateway allows only origins listed in `ALLOWED_ORIGINS`. An empty `ALLOWED_ORIGINS` blocks all cross-origin requests. Earlier releases allowed any origin in non-production environments when the list was empty.

!!! info "iframe Embedding"
    The gateway controls iframe embedding through both `X-Frame-Options` header and CSP `frame-ancestors` directive:

    - `X_FRAME_OPTIONS=DENY` (default): Blocks all iframe embedding
    - `X_FRAME_OPTIONS=SAMEORIGIN`: Allows embedding from same domain only
    - `X_FRAME_OPTIONS="ALLOW-ALL"`: Allows embedding from all sources
    - `X_FRAME_OPTIONS=null` or `none`: Completely removes iframe restrictions

### CSRF Protection

ContextForge provides Cross-Site Request Forgery (CSRF) protection through three independent implementations optimized for different request paths. Understanding the distinctions is critical for configuration.

| Setting                   | Description                    | Default                                        | Options    |
| ------------------------- | ------------------------------ | ---------------------------------------------- | ---------- |
| `CSRF_ENABLED`            | Enable CSRF protection for state-changing operations | `true`                                   | bool       |
| `CSRF_SECRET_KEY`         | Secret key for CSRF token generation (falls back to `JWT_SECRET_KEY` if empty) | `""`                              | string     |
| `CSRF_TOKEN_NAME`         | HTTP header name for CSRF token | `X-CSRF-Token`                                 | string     |
| `CSRF_COOKIE_NAME`        | Cookie name for CSRF token (middleware path only) | `mcpgateway_csrf_token`            | string     |
| `CSRF_TOKEN_EXPIRY`       | CSRF token expiration time in seconds (middleware path only) | `3600`                            | int        |
| `CSRF_COOKIE_SECURE`      | Set Secure flag on CSRF cookie (middleware path only) | `true`                            | bool       |
| `CSRF_COOKIE_SAMESITE`    | SameSite attribute for CSRF cookie (middleware path only) | `Strict`                          | `Strict`/`Lax`/`None` |
| `CSRF_COOKIE_HTTPONLY`    | Set HttpOnly flag on CSRF cookie (middleware path only) | `false`                           | bool       |
| `CSRF_CHECK_REFERER`      | Validate Referer header for CSRF protection | `true`                                 | bool       |
| `CSRF_ROTATE_ON_LOGIN`    | Rotate CSRF token on user login for enhanced security | `true`                                 | bool       |
| `CSRF_TRUSTED_ORIGINS`    | Additional trusted origins for CSRF validation (code default is `[]`, `.env.example` overrides with localhost) | `[]`                              | JSON array |
| `CSRF_EXEMPT_PATHS`       | Paths exempt from CSRF middleware (admin routes use per-route enforcement instead) | See below | JSON array |

**Three Independent CSRF Implementations:**

ContextForge implements CSRF protection in three distinct paths:

1. **`CSRFMiddleware` (global protection)**: Applies to non-exempt routes (e.g., `/llm/*`, `/v1/mcp/*`) and also to versioned admin routes (`/v1/admin/*`)
2. **`enforce_admin_csrf` (per-route dependency)**: Applies to admin routes at both the legacy (`/admin/*`, `/admin/llm/*`) and versioned (`/v1/admin/*`, `/v1/admin/llm/*`) mounts
3. **`enforce_fetch_tools_csrf` (per-route dependency, `mcpgateway/routers/oauth_router.py`)**: Applies only to `POST /oauth/fetch-tools/{gateway_id}` — the reason that path is in `CSRF_EXEMPT_PATHS` rather than relying on `CSRFMiddleware`. It duplicates its own module-level `ADMIN_CSRF_COOKIE_NAME`/`ADMIN_CSRF_HEADER_NAME` constants (not imported from `admin.py`) and its own Origin/Referer same-origin check, independent of both `CSRFMiddleware`'s and `enforce_admin_csrf`'s origin-check logic.

The five settings marked as middleware path only govern only the first path. The other two dependencies use hardcoded equivalents for cookie and header attributes:

| Attribute | `CSRFMiddleware` (Middleware) | `enforce_admin_csrf` (Admin Routes) |
| --- | --- | --- |
| Cookie name | `CSRF_COOKIE_NAME` setting | hardcoded `mcpgateway_csrf_token` |
| Header name | `CSRF_TOKEN_NAME` setting | hardcoded `x-csrf-token` |
| SameSite | `CSRF_COOKIE_SAMESITE` setting | hardcoded `strict` |
| Secure flag | `CSRF_COOKIE_SECURE` setting | `true` in production, else `SECURE_COOKIES` setting |
| HttpOnly flag | `CSRF_COOKIE_HTTPONLY` setting | hardcoded `false` |
| Max age | `CSRF_TOKEN_EXPIRY` setting | `max(300, TOKEN_EXPIRY * 60)` |
| Token scheme | HMAC over `user_id:session_id:window` | plain double-submit with `secrets.compare_digest()` |
| Origin check | `CSRF_CHECK_REFERER` setting + `CSRF_TRUSTED_ORIGINS` | always via `_request_origin_matches()` |

**Default Exempt Paths** (middleware only):
```json
["/health", "/auth/login", "/auth/logout", "/auth/refresh", "/auth/email/login", "/auth/email/register", "/auth/email/forgot-password", "/auth/email/reset-password", "/admin", "/admin/login", "/admin/forgot-password", "/admin/reset-password", "/oauth/fetch-tools", "/docs", "/redoc", "/openapi.json", "/metrics", "/mcp/", "/sse", "/message", "/rpc", "/api/metrics/", "/toolops/", "/tokens", "/teams/", "/llmchat/", "/api/logs/", "/_internal/mcp/"]
```

!!! warning "CSRF_COOKIE_NAME Synchronization Risk"
    The `CSRF_COOKIE_NAME` setting governs `CSRFMiddleware` only. Other CSRF consumers hardcode `mcpgateway_csrf_token` directly. Changing `CSRF_COOKIE_NAME` desynchronizes the middleware from other components and breaks login, password reset, and admin writes. Verify your `.env` uses `mcpgateway_csrf_token`.

!!! warning "CSRF_COOKIE_HTTPONLY Should Stay False for CSRFMiddleware-Protected Writes"
    `CSRF_COOKIE_HTTPONLY` applies only to `CSRFMiddleware`. Admin-route CSRF always issues its cookie with `httponly=False`. Browser JavaScript for `CSRFMiddleware`-protected writes must read the CSRF cookie to send the `X-CSRF-Token` header. Setting `CSRF_COOKIE_HTTPONLY=true` prevents JavaScript from reading that cookie and breaks those writes.

!!! info "CSRF_TRUSTED_ORIGINS: Code Default vs. Template"
    The code default is an empty list `[]`, meaning no additional origins beyond same-site are trusted. However, `.env.example` overrides this with `["http://localhost:4444","http://localhost:8080"]` for development convenience. Production deployments should verify the code default and explicitly configure `CSRF_TRUSTED_ORIGINS` to match your frontend origin(s).

!!! info "CSRF_EXEMPT_PATHS and Versioned Route Interaction"
    Middleware exemption uses prefix matching on the raw request path. Versioned admin routes at `/v1/admin/*` undergo checks by both the middleware and the per-route `enforce_admin_csrf` dependency. Legacy routes at `/admin/*` use only the per-route dependency. Cross-check paths against both implementations. See [Middleware Ordering and Stacking](../architecture/middleware-ordering.md) for details on CSRF middleware interactions.

#### Admin CSRF token lifecycle

The `mcpgateway_csrf_token` cookie is an HMAC-SHA256 digest bound to user email and session JWT JTI. Handlers that create a session JWT issue the bound cookie in the response:

| Handler | When |
| --- | --- |
| `admin_login_handler` | `POST /admin/login` |
| `change_password_required_handler` | `POST /admin/change-password-required` |
| `admin_ui()` | Every `/admin/` dashboard load |
| `/auth/*` login endpoints | `routers/auth.py` and `routers/email_auth.py` |

The token binds to the session and prevents replay across sessions. Unprefixed `/admin/**` and versioned `/v1/admin/**` mounts accept it immediately after login.

Unauthenticated pages (`GET /admin/login`, forgot-password, reset-password) still receive an opaque, unbound token. That is correct: there is no session to bind to yet, and neither CSRF layer engages without a session cookie. The bound token replaces it on successful login.

!!! warning "Long sessions can outlive their CSRF token"
    The admin CSRF cookie `max_age` is `max(300, TOKEN_EXPIRY * 60)`. The HMAC is accepted for the current and previous `CSRF_TOKEN_EXPIRY` window (1 to 2 hours at the `3600` default). If you raise `TOKEN_EXPIRY` above 120 minutes, the cookie can outlive its HMAC. When this happens, `/v1/admin/**` writes fail with `CSRF_TOKEN_INVALID`. Dashboard loads rotate the cookie for browser sessions. Keep `CSRF_TOKEN_EXPIRY >= TOKEN_EXPIRY * 60`.

### Identity Propagation

MCP Gateway can **propagate end-user identity** to upstream MCP servers when proxying requests. This enables upstream services to make authorization decisions based on the original caller's identity, and supports audit trails that track the full delegation chain.

| Setting                              | Description                                              | Default              | Options                    |
| ------------------------------------ | -------------------------------------------------------- | -------------------- | -------------------------- |
| `IDENTITY_PROPAGATION_ENABLED`       | Enable end-user identity propagation to upstream servers  | `false`              | bool                       |
| `IDENTITY_PROPAGATION_MODE`          | How to propagate identity                                | `both`               | `headers`, `meta`, `both`  |
| `IDENTITY_PROPAGATION_HEADERS_PREFIX`| Prefix for identity HTTP headers                         | `X-Forwarded-User`   | string                     |
| `IDENTITY_SENSITIVE_ATTRIBUTES`      | User attributes to strip before propagating              | `["password_hash","internal_id","ssn"]` | JSON array |
| `IDENTITY_SIGN_CLAIMS`               | Sign propagated user claims as a short-lived JWS         | `false`              | bool                       |
| `IDENTITY_CLAIMS_SECRET`             | Dedicated secret for signing identity claims (required when signing; not `JWT_SECRET_KEY`) | (none) | string |

**Propagation modes:**

- **`headers`**: Sends identity as HTTP headers (`X-Forwarded-User-Id`, `X-Forwarded-User-Email`, `X-Forwarded-User-Groups`, etc.) to upstream servers.
- **`meta`**: Injects identity into the MCP `_meta` field for MCP protocol-level propagation.
- **`both`** (default): Uses both headers and `_meta` propagation.

!!! info "Per-Gateway Override"
    Identity propagation can be configured per-gateway by setting the `identity_propagation` JSON field on individual gateway registrations. Per-gateway settings override the global defaults. See the [Identity Propagation guide](identity-propagation.md) for details.

!!! warning "Claim Signing"
    When `IDENTITY_SIGN_CLAIMS=true`, an HS256 JWS over every identity claim, bound to the target gateway id and valid for 60 seconds, is added to propagated headers/meta so upstream servers can verify the claims were issued by the gateway. `IDENTITY_CLAIMS_SECRET` is required and must differ from `JWT_SECRET_KEY`; the gateway refuses to start otherwise. See the [Identity Propagation guide](identity-propagation.md#claim-signing).

### SSRF Protection

ContextForge includes **Server-Side Request Forgery (SSRF) protection** to prevent the gateway from being used to access internal resources or cloud metadata services.

| Setting                     | Description                                                      | Default | Options |
| --------------------------- | ---------------------------------------------------------------- | ------- | ------- |
| `SSRF_PROTECTION_ENABLED`   | Master switch for SSRF protection                                | `true`  | bool    |
| `SSRF_ALLOW_LOCALHOST`      | Allow localhost/loopback addresses (127.0.0.0/8, ::1)           | `false` | bool    |
| `SSRF_ALLOW_PRIVATE_NETWORKS` | Allow RFC 1918 private IPs (10.x, 172.16.x, 192.168.x)        | `false` | bool    |
| `SSRF_ALLOWED_NETWORKS`     | Optional private CIDR allowlist when private networks are blocked | `[]`  | JSON array |
| `SSRF_DNS_FAIL_CLOSED`      | Reject URLs when DNS resolution fails                           | `true`  | bool    |
| `SSRF_BLOCKED_NETWORKS`     | CIDR ranges always blocked (cloud metadata by default)          | See below | JSON array |
| `SSRF_BLOCKED_HOSTS`        | Hostnames always blocked (case-insensitive)                     | See below | JSON array |

**Default Blocked Networks** (always blocked regardless of other settings):
```json
["169.254.169.254/32", "169.254.169.123/32", "fd00::1/128", "169.254.0.0/16", "fe80::/10"]
```

**Default Blocked Hosts**:
```json
["metadata.google.internal", "metadata.internal"]
```

!!! warning "Cloud Metadata Protection"
    Cloud metadata endpoints (169.254.169.254) are **always blocked by default** to prevent credential exposure in cloud environments (AWS, GCP, Azure). This protects against SSRF attacks that attempt to steal instance credentials.

!!! note "DNS Resolution Behavior"
    The SSRF protection resolves ALL IP addresses for a hostname (both A and AAAA records) and validates each one. If ANY resolved IP is blocked, the request is rejected.

    - **DNS fail-closed** (default): Unresolvable hostnames are rejected
    - **DNS fail-open** (`SSRF_DNS_FAIL_CLOSED=false`): Unresolvable hostnames are allowed (hostname blocklist still applies)

!!! tip "Configuration Modes"
    **Strict Mode (default)**: External endpoints only.
    ```bash
    SSRF_PROTECTION_ENABLED=true
    SSRF_ALLOW_LOCALHOST=false
    SSRF_ALLOW_PRIVATE_NETWORKS=false
    SSRF_DNS_FAIL_CLOSED=true
    ```

    **Controlled Internal Access** (explicit CIDR exceptions):
    ```bash
    SSRF_PROTECTION_ENABLED=true
    SSRF_ALLOW_LOCALHOST=false
    SSRF_ALLOW_PRIVATE_NETWORKS=false
    SSRF_ALLOWED_NETWORKS='["10.20.0.0/16","192.168.50.0/24"]'
    ```

    **Custom Blocked Networks** (add additional ranges):
    ```bash
    SSRF_BLOCKED_NETWORKS='["169.254.169.254/32","169.254.0.0/16","100.64.0.0/10"]'
    ```
    The `100.64.0.0/10` range blocks Carrier-Grade NAT (CGNAT) used by some cloud providers.

#### Helm/Kubernetes registration examples

When deployed with the Helm chart, the Fast Time testing registration job creates
a gateway pointing to the in-cluster Service DNS name:

- Fast-time: `http://<release>-mcp-fast-time-server:80/http`

Under strict defaults (`SSRF_ALLOW_PRIVATE_NETWORKS=false`, `SSRF_ALLOWED_NETWORKS=[]`), these private
destinations are rejected with `422` during `/gateways` creation.

Recommended approach for cluster deployments is to keep private networks blocked globally and allow only
known internal CIDRs:

```yaml
mcpContextForge:
  config:
    SSRF_PROTECTION_ENABLED: "true"
    SSRF_ALLOW_LOCALHOST: "false"
    SSRF_ALLOW_PRIVATE_NETWORKS: "false"
    SSRF_ALLOWED_NETWORKS: '["10.96.0.0/12"]' # example Service CIDR, adjust to your environment
    SSRF_DNS_FAIL_CLOSED: "true"
```

For local benchmark profiles where broad private access is acceptable, use:

```yaml
mcpContextForge:
  config:
    SSRF_ALLOW_PRIVATE_NETWORKS: "true"
```

!!! note "Local Development Defaults"
    The repository's `.env.example` and `docker-compose.yml` intentionally set local-friendly overrides
    (`SSRF_ALLOW_LOCALHOST=true`, `SSRF_ALLOW_PRIVATE_NETWORKS=true`, `SSRF_DNS_FAIL_CLOSED=false`) so bundled test services can register without extra setup.
    Keep production deployments on strict SSRF values unless you explicitly need internal destination access.

### URL Scheme Allowlist

Controls which URL schemes are permitted for gateway, tool, and A2A agent URLs. Applied at registration time and checked against existing records on startup. SIGHUP refreshes runtime validation. A restart is required to re-run the startup database scan.

| Setting | Description | Default | Options |
| --- | --- | --- | --- |
| `VALIDATION_ALLOWED_URL_SCHEMES` | Permitted URL scheme prefixes | `["http://", "https://", "ws://", "wss://"]` | JSON array |
| `STRICT_SCHEME_ENFORCEMENT` | Fail startup when existing records violate the allowlist | `false` | bool |

When `STRICT_SCHEME_ENFORCEMENT` is `false` (default), the startup check logs a warning per non-compliant record. Set to `true` to prevent the gateway from starting until all records use allowed schemes.

### Content Security - Size Limits

Content size limits prevent DoS attacks and resource exhaustion from oversized content submissions. Validation occurs at the service layer before database writes and returns **HTTP 413 Payload Too Large** with structured error details.

| Setting                      | Description                                      | Default   | Range           |
| ---------------------------- | ------------------------------------------------ | --------- | --------------- |
| `CONTENT_MAX_RESOURCE_SIZE`  | Maximum resource content size (bytes)            | `102400` (100KB) | 1KB – 10MB |
| `CONTENT_MAX_PROMPT_SIZE`    | Maximum prompt template size (bytes)             | `10240` (10KB)   | 512B – 1MB |

!!! note "Scope"
    Size limits apply only to new create and update operations. Existing content is not retroactively validated.

!!! example "Error Response"
    Oversized content returns a structured 413 response:
    ```json
    {
      "detail": {
        "error": "Resource content size limit exceeded",
        "message": "Resource content size (195.3 KB) exceeds maximum allowed size (100.0 KB)",
        "actual_size": 200000,
        "max_size": 102400
      }
    }
    ```

### Metadata Size & Depth Limits

Metadata limits prevent resource exhaustion and denial of service attacks (CWE-400) from excessively nested or oversized JSON-RPC request structures.

| Setting | Description | Default | Range / Options |
| --- | --- | --- | --- |
| `META_MAX_KEYS` | Maximum number of keys in user-supplied meta_data | `16` | int > 0 |
| `META_MAX_DEPTH` | Maximum nesting depth for user-supplied meta_data | `2` | int > 0 |
| `META_MAX_BYTES` | Maximum JSON-encoded byte size for user-supplied meta_data | `4096` (4KB) | 1B – 1MB |

!!! warning "Behavior Change"
    Metadata limits (keys, depth, and bytes) apply to all incoming `/mcp` protocol requests. Requests carrying custom `_meta` structures that exceed configured limits fail validation before reaching any service layer. Mandatory envelope keys (`protocolVersion`, `clientInfo`, and `clientCapabilities`) use a fixed depth cap of 4.

### Ed25519 Certificate Signing

ContextForge supports **Ed25519 digital signatures** for certificate validation and integrity verification.

| Setting                     | Description                                      | Default | Options |
| --------------------------- | ------------------------------------------------ | ------- | ------- |
| `ENABLE_ED25519_SIGNING`    | Enable Ed25519 signing for certificates          | `false` | bool    |
| `ED25519_PRIVATE_KEY`       | Ed25519 private key for signing (PEM format)     | (none)  | string  |
| `PREV_ED25519_PRIVATE_KEY`  | Previous Ed25519 private key for key rotation    | (none)  | string  |

**Key Generation:**

```bash
# Generate a new Ed25519 key pair
python mcpgateway/utils/generate_keys.py
```

### Response Compression

ContextForge includes automatic response compression middleware that reduces bandwidth usage by 30-70% for text-based responses.

| Setting                       | Description                                       | Default | Options              |
| ----------------------------- | ------------------------------------------------- | ------- | -------------------- |
| `COMPRESSION_ENABLED`         | Enable response compression                       | `true`  | bool                 |
| `COMPRESSION_MINIMUM_SIZE`    | Minimum response size in bytes to compress        | `500`   | int (0=compress all) |
| `COMPRESSION_GZIP_LEVEL`      | GZip compression level (1=fast, 9=best)          | `6`     | int (1-9)            |
| `COMPRESSION_BROTLI_QUALITY`  | Brotli quality (0-3=fast, 4-9=balanced, 10-11=max) | `4`   | int (0-11)           |
| `COMPRESSION_ZSTD_LEVEL`      | Zstd level (1-3=fast, 4-9=balanced, 10+=slow)    | `3`     | int (1-22)           |

### Logging

| Setting                 | Description                        | Default           | Options                    |
| ----------------------- | ---------------------------------- | ----------------- | -------------------------- |
| `LOG_LEVEL`             | Minimum log level                  | `INFO`            | `DEBUG`...`CRITICAL`       |
| `LOG_FORMAT`            | Console log format                 | `json`            | `json`, `text`             |
| `LOG_REQUESTS`          | Enable detailed request logging    | `false`           | bool                       |
| `LOG_DETAILED_MAX_BODY_SIZE` | Max request body size to log (bytes) | `16384`       | int                        |
| `LOG_DETAILED_SKIP_ENDPOINTS` | Path prefixes to skip from detailed logging | `[]` | Comma-separated list       |
| `LOG_DETAILED_SAMPLE_RATE` | Sampling rate for detailed logging | `1.0`            | float (0.0-1.0)            |
| `LOG_RESOLVE_USER_IDENTITY` | Enable DB lookup for user identity | `false`         | bool                       |
| `LOG_TO_FILE`           | Enable file logging                | `false`           | bool                       |
| `LOG_FILE`              | Log filename (when enabled)        | `null`            | string                     |
| `LOG_FOLDER`            | Directory for log files            | `null`            | path                       |
| `LOG_FILEMODE`          | File write mode                    | `a+`              | `a+` (append), `w` (overwrite)|
| `LOG_ROTATION_ENABLED`  | Enable log file rotation           | `false`           | bool                       |
| `LOG_MAX_SIZE_MB`       | Max file size before rotation (MB) | `1`               | int                        |
| `LOG_BACKUP_COUNT`      | Number of backup files to keep     | `5`               | int                        |
| `LOG_BUFFER_SIZE_MB`    | Size of in-memory log buffer (MB)  | `1.0`             | float > 0                  |
| `PERMISSION_AUDIT_ENABLED` | Enable permission audit logging (writes a row per permission check) | `false` | bool |

### Observability (OpenTelemetry)

ContextForge includes **vendor-agnostic OpenTelemetry support** for distributed tracing. Works with Phoenix, Jaeger, Zipkin, Tempo, DataDog, New Relic, and any OTLP-compatible backend.

| Setting                         | Description                                    | Default               | Options                                    |
| ------------------------------- | ---------------------------------------------- | --------------------- | ------------------------------------------ |
| `OTEL_ENABLE_OBSERVABILITY`     | Master switch for observability               | `false`               | bool                                       |
| `OTEL_SERVICE_NAME`             | Service identifier in traces                   | `mcp-gateway`         | string                                     |
| `DEPLOYMENT_ENV` / `ENVIRONMENT` | Environment tag (dev/staging/prod)           | `development`         | string                                     |
| `OTEL_TRACES_EXPORTER`          | Trace exporter backend                         | `otlp`                | `otlp`, `jaeger`, `zipkin`, `console`, `none` |
| `OTEL_RESOURCE_ATTRIBUTES`      | Custom resource attributes                     | (empty)               | `key=value,key2=value2`                   |

**OTLP Configuration:**

| Setting                         | Description                                    | Default               | Options                                    |
| ------------------------------- | ---------------------------------------------- | --------------------- | ------------------------------------------ |
| `OTEL_EXPORTER_OTLP_ENDPOINT`   | OTLP collector endpoint                        | (none)                | `http://localhost:4317`                   |
| `OTEL_EXPORTER_OTLP_PROTOCOL`   | OTLP protocol                                  | `grpc`                | `grpc`, `http/protobuf`                   |
| `OTEL_EXPORTER_OTLP_HEADERS`    | Authentication headers                         | (empty)               | `api-key=secret,x-auth=token`             | <!-- pragma: allowlist secret -->
| `LANGFUSE_OTEL_ENDPOINT`        | Optional Langfuse OTLP/HTTP endpoint override  | (empty)               | `https://cloud.langfuse.com/api/public/otel/v1/traces` |
| `LANGFUSE_PUBLIC_KEY`           | Langfuse project public key for derived OTLP auth | (empty)            | `pk-lf-...`                               |
| `LANGFUSE_SECRET_KEY`           | Langfuse project secret key for derived OTLP auth | (empty)            | `sk-lf-...`                               |
| `LANGFUSE_OTEL_AUTH`            | Optional base64-encoded `pk:sk` OTLP auth override | (empty)          | base64 string                             |
| `OTEL_EXPORTER_OTLP_INSECURE`   | Skip TLS verification                          | `true`                | bool                                       |

**Performance Tuning:**

| Setting                         | Description                                    | Default               | Options                                    |
| ------------------------------- | ---------------------------------------------- | --------------------- | ------------------------------------------ |
| `OTEL_BSP_MAX_QUEUE_SIZE`       | Max queued spans                              | `2048`                | int > 0                                    |
| `OTEL_BSP_MAX_EXPORT_BATCH_SIZE`| Max batch size for export                     | `512`                 | int > 0                                    |
| `OTEL_BSP_SCHEDULE_DELAY`       | Export interval (ms)                          | `5000`                | int > 0                                    |

### Internal Observability & Tracing

The gateway includes built-in observability features for tracking HTTP requests, spans, and traces independent of OpenTelemetry.

| Setting                              | Description                                           | Default                                              | Options          |
| ------------------------------------ | ----------------------------------------------------- | ---------------------------------------------------- | ---------------- |
| `OBSERVABILITY_ENABLED`              | Enable internal observability tracing and metrics     | `false`                                              | bool             |
| `OBSERVABILITY_TRACE_HTTP_REQUESTS`  | Automatically trace HTTP requests                     | `true`                                               | bool             |
| `OBSERVABILITY_TRACE_RETENTION_DAYS` | Number of days to retain trace data                   | `7`                                                  | int (≥ 1)        |
| `OBSERVABILITY_MAX_TRACES`           | Maximum number of traces to retain                    | `100000`                                             | int (≥ 1000)     |
| `OBSERVABILITY_SAMPLE_RATE`          | Trace sampling rate (0.0-1.0)                        | `1.0`                                                | float            |
| `OBSERVABILITY_INCLUDE_PATHS`        | Regex patterns to include for tracing                | See defaults                                         | JSON array       |
| `OBSERVABILITY_EXCLUDE_PATHS`        | Regex patterns to exclude (after include patterns)   | `["/health","/healthz","/ready","/metrics","/static/.*"]` | JSON array |
| `OBSERVABILITY_METRICS_ENABLED`      | Enable metrics collection                             | `true`                                               | bool             |
| `OBSERVABILITY_EVENTS_ENABLED`       | Enable event logging within spans                     | `true`                                               | bool             |

### Prometheus Metrics

| Setting                      | Description                                              | Default   | Options          |
| ---------------------------- | -------------------------------------------------------- | --------- | ---------------- |
| `ENABLE_METRICS`             | Enable Prometheus metrics endpoint (requires JWT auth)   | `false`   | bool             |
| `METRICS_EXCLUDED_HANDLERS`  | Regex patterns for paths to exclude from metrics         | (empty)   | comma-separated  |
| `METRICS_NAMESPACE`          | Prometheus metrics namespace (prefix)                    | `default` | string           |
| `METRICS_SUBSYSTEM`          | Prometheus metrics subsystem (secondary prefix)          | (empty)   | string           |
| `METRICS_CUSTOM_LABELS`      | Static custom labels for app_info gauge                  | (empty)   | `key=value,...`  |

### Metrics Cleanup & Rollup

| Setting                              | Description                                      | Default  | Options     |
| ------------------------------------ | ------------------------------------------------ | -------- | ----------- |
| `DB_METRICS_RECORDING_ENABLED`       | Enable execution metrics recording               | `true`   | bool        |
| `METRICS_CLEANUP_ENABLED`            | Enable automatic cleanup of old metrics          | `true`   | bool        |
| `METRICS_RETENTION_DAYS`             | Days to retain raw metrics (fallback)            | `7`      | 1-365       |
| `METRICS_CLEANUP_INTERVAL_HOURS`     | Hours between automatic cleanup runs             | `1`      | 1-168       |
| `METRICS_CLEANUP_BATCH_SIZE`         | Batch size for deletion (prevents long locks)    | `10000`  | 100-100000  |
| `METRICS_ROLLUP_ENABLED`             | Enable hourly metrics rollup                     | `true`   | bool        |
| `METRICS_ROLLUP_INTERVAL_HOURS`      | Hours between rollup runs                        | `1`      | 1-24        |
| `METRICS_ROLLUP_RETENTION_DAYS`      | Days to retain hourly rollup data                | `365`    | 30-3650     |
| `METRICS_ROLLUP_LATE_DATA_HOURS`     | Hours to re-process for late-arriving data       | `1`      | 1-48        |
| `METRICS_DELETE_RAW_AFTER_ROLLUP`    | Delete raw metrics after rollup exists           | `true`   | bool        |
| `METRICS_DELETE_RAW_AFTER_ROLLUP_HOURS` | Hours to retain raw when rollup exists        | `1`      | 1-8760      |
| `USE_POSTGRESDB_PERCENTILES`         | Use PostgreSQL-native percentile_cont            | `true`   | bool        |
| `YIELD_BATCH_SIZE`                   | Rows per batch when streaming rollup queries     | `1000`   | 100-10000   |

### A2A Task Retention

A cleanup job on the primary worker deletes old A2A task and event rows. Retention is off by default. Set `A2A_TASK_RETENTION_DAYS` or `A2A_TASK_EVENT_RETENTION_DAYS` above `0` to start the job. A delete cannot be undone. The job runs only when `MCPGATEWAY_A2A_ENABLED` is `true`. With `false`, nothing is cleaned, even when old rows exist. The first pass runs `A2A_TASK_CLEANUP_STARTUP_DELAY_SECONDS` seconds after startup (default 60), then every `A2A_TASK_CLEANUP_INTERVAL_HOURS` hours.

- A task ages from its completion time, or from its last update when it has no completion time.
- A terminal task older than the task window is deleted. Its events go first, in batches, and the task row goes last. No event outlives its task.
- An event of a terminal or missing task is deleted once it is older than the event window. The event window is independent of the task window, so the shorter window wins for the events of a terminal task. An event window longer than the task window has no effect for a terminal task.
- A task that is not terminal is never deleted, and neither are its events, because the task can still wait on the caller. Each DELETE repeats this check, so a task that changes between batches stays. A task that becomes active while one DELETE runs keeps its row. The job can still delete the events of that task in the same statement, as if the change had come just after the statement.
- A window of `0` disables that part of the pass. Each pass logs the number of task and event rows it deleted.
- The job pauses `METRICS_CLEANUP_BATCH_SLEEP_MS` milliseconds between batches.

**Effects on the A2A API and other tables:** `tasks/get`, `tasks/list` and the task event route return not found for a deleted task. A client that polls an old task ID gets a 404 after the window. The job does not delete push notification configs or server task mappings of a deleted task. The state filter is not indexed. On SQLite, a pass that deletes nothing takes about 5 seconds for 200,000 tasks with 600,000 events, and about 25 seconds for 1,000,000 tasks with 3,000,000 events. The time grows in proportion to the table size. On PostgreSQL 18, a first pass that deletes 160,000 expired tasks and 320,000 events takes about 10 seconds, and 320,000 tasks with 640,000 events take about 32 seconds. The time grows a little faster than the row count. An index on `lower(state)` or on the finish time did not shorten the pass in this test. The migration adds an index on the creation time of the events.

**Multi-host deployments:** the primary-worker election picks one worker for each host with the default `filelock` backend. With several hosts on one database, every host runs the job. Set the `redis` election backend to run one job for the whole cluster.

**Upgrading a large PostgreSQL database:** the upgrade adds the index `ix_a2a_task_events_created_at`. The build blocks inserts into `a2a_task_events` until it finishes. To keep inserts running, create the index before you upgrade. The upgrade then skips it.

```sql
CREATE INDEX CONCURRENTLY ix_a2a_task_events_created_at ON a2a_task_events (created_at);
```

A failed concurrent build leaves an invalid index. Drop that index and run the statement again.

| Setting                           | Description                                                              | Default | Options   |
| --------------------------------- | ------------------------------------------------------------------------ | ------- | --------- |
| `A2A_TASK_RETENTION_DAYS`         | Days to keep a terminal task. Its events go with it (`0` disables)       | `0`     | 0-3650    |
| `A2A_TASK_EVENT_RETENTION_DAYS`   | Days to keep an event of a terminal or missing task (`0` disables). The shorter window wins | `0`     | 0-3650    |
| `A2A_TASK_CLEANUP_INTERVAL_HOURS` | Hours between cleanup passes                                             | `6`     | 1-168     |
| `A2A_TASK_CLEANUP_BATCH_SIZE`     | Task rows (task pass) or event rows (event pass) per transaction. The task pass deletes the events of expired tasks in their own batches first | `1000`  | 10-100000 |
| `A2A_TASK_CLEANUP_STARTUP_DELAY_SECONDS` | Seconds between startup and the first cleanup pass                | `60`    | 0-3600    |

### Transport

| Setting                   | Description                        | Default | Options                         |
| ------------------------- | ---------------------------------- | ------- | ------------------------------- |
| `TRANSPORT_TYPE`          | Enabled transports                 | `all`   | `http`,`ws`,`sse`,`stdio`,`all` |
| `MCPGATEWAY_WS_RELAY_ENABLED` | Enable `/ws` JSON-RPC WebSocket relay | `false` | bool                       |
| `MCPGATEWAY_REVERSE_PROXY_ENABLED` | Enable `/reverse-proxy/*` endpoints | `false` | bool                     |
| `WEBSOCKET_PING_INTERVAL` | WebSocket ping (secs)              | `30`    | int > 0                         |
| `SSE_RETRY_TIMEOUT`       | SSE retry timeout (ms)             | `5000`  | int > 0                         |
| `SSE_KEEPALIVE_ENABLED`   | Enable SSE keepalive events        | `true`  | bool                            |
| `SSE_KEEPALIVE_INTERVAL`  | SSE keepalive interval (secs)      | `30`    | int > 0                         |
| `USE_STATEFUL_SESSIONS`   | streamable http config             | `false` | bool                            |
| `JSON_RESPONSE_ENABLED`   | json/sse streams (streamable http) | `true`  | bool                            |

`MCPGATEWAY_WS_RELAY_ENABLED` and `MCPGATEWAY_REVERSE_PROXY_ENABLED` are disabled by default and should be enabled only when those WebSocket transport paths are explicitly required.

With `JSON_RESPONSE_ENABLED=true`, a 2026-07-28 request carrying `_meta.progressToken` may receive a `text/event-stream` response when progress arrives or after 15 seconds. Requests finishing earlier receive JSON. Errors arrive as JSON-RPC errors with HTTP 200. Closing the stream cancels the request. The client `Accept` header must allow `text/event-stream`.

### Federation

| Setting                    | Description            | Default | Options    |
| -------------------------- | ---------------------- | ------- | ---------- |
| `FEDERATION_TIMEOUT`       | Gateway timeout (secs) | `30`    | int > 0    |

Federated (upstream) MCP connections also honor `MCP_CLIENT_CONNECT_MODE`, which selects modern protocol negotiation (2026-07-28 via `server/discover`) or the legacy `initialize` handshake. See [Upstream MCP Connect Mode](#outbound-mcp-connect-mode-gateway-mcp-servers).

### Resources

| Setting               | Description           | Default    | Options    |
| --------------------- | --------------------- | ---------- | ---------- |
| `RESOURCE_CACHE_SIZE` | LRU cache size        | `1000`     | int > 0    |
| `RESOURCE_CACHE_TTL`  | Cache TTL (seconds)   | `3600`     | int > 0    |
| `MAX_RESOURCE_SIZE`   | Max resource bytes    | `10485760` | int > 0    |
| `ALLOWED_MIME_TYPES`  | Acceptable MIME types | see code   | JSON array |

### Tools

| Setting                 | Description                    | Default | Options |
| ----------------------- | ------------------------------ | ------- | ------- |
| `TOOL_TIMEOUT`          | Tool invocation timeout (secs) | `60`    | int > 0 |
| `MAX_TOOL_RETRIES`      | Max retry attempts             | `3`     | int ≥ 0 |
| `TOOL_RATE_LIMIT`       | Tool calls per minute          | `100`   | int > 0 |
| `TOOL_CONCURRENT_LIMIT` | Concurrent tool invocations    | `10`    | int > 0 |
| `GATEWAY_TOOL_NAME_SEPARATOR` | Tool name separator for gateway routing | `-`     | `-`, `--`, `_`, `.` |
| `MCPGATEWAY_TOOL_PREVIEW_ENABLED` | Enable the tool preview (dry-run) endpoint at `POST /tools/preview/{name}` | `true` | bool |

### Prompts

| Setting | Description | Default | Options |
| ------- | ----------- | ------- | ------- |
| `PROMPT_CACHE_SIZE` | Maximum compiled templates per rendering process | `100` | int > 0 |
| `MAX_PROMPT_SIZE` | Maximum rendered output in UTF-8 bytes | `102400` | int > 0 |
| `PROMPT_RENDER_TIMEOUT` | Compilation and rendering deadline, excluding queueing and startup (seconds) | `10` | finite number > 0 |
| `PROMPT_RENDER_WORKERS` | Isolated rendering processes per gateway worker | `1` | int, 1–8 |
| `PROMPT_RENDER_MEMORY_MB` | Additional Linux worker address space above startup mappings (MiB) | `128` | int, 16–1024 |
| `PROMPT_RENDER_MAX_INTERMEDIATE_BYTES` | Maximum guarded intermediate value in UTF-8 bytes | `1048576` | int, 512–16777216 |
| `PROMPT_RENDER_MAX_ARGUMENT_BYTES` | Aggregate argument keys and values in UTF-8 bytes | `262144` | int, 512–16777216 |
| `PROMPT_RENDER_QUEUE_SIZE` | Maximum waiting renders per gateway worker | `16` | int, 0–128 |
| `PROMPT_RENDER_QUEUE_TIMEOUT` | Maximum wait for a rendering slot (seconds) | `1` | number, 0–60 |
| `PROMPT_RENDER_ALLOW_INPROCESS_DEV` | Allow reduced-isolation rendering on unsupported development hosts | `false` | bool; requires `ENVIRONMENT=development` |

`CONTENT_MAX_PROMPT_SIZE` limits template source bytes. `MAX_PROMPT_SIZE` limits rendered output bytes.
Earlier releases described `MAX_PROMPT_SIZE` as a template limit but did not enforce it in this rendering path.
Review stored templates that produce more than the configured output limit before upgrading.

The existing cache, output, and timeout settings retain their positive ranges without new upper bounds.
Timeout values also accept fractional seconds. Zero, negative, and non-finite deadlines are invalid.
Set output, intermediate, argument, and allocation budgets together when increasing limits.

Workers start during application startup. Each configured rendering slot uses a separate killable process.
A timed-out render terminates its own slot; other active slots continue. The next request rebuilds that slot.
Startup and rebuild use a separate warm-up budget of at least ten seconds.
With `ENABLE_METRICS=true`, `/metrics/prometheus` exposes
`prompt_render_worker_restarts_total{reason="timeout"|"failure"}` for successful worker replacements.

Active plus waiting capacity is bounded. A full queue or an expired queue wait returns REST HTTP 503 with
`Retry-After: 1`. An execution timeout returns HTTP 504. Unavailable worker isolation returns HTTP 503.
JSON-RPC returns a server error with `http_status`, `retryable`, and, for HTTP 503 equivalents, `retry_after` data.
Template validation and allocation-limit rejections remain prompt errors.

Protected rendering requires Linux or a Linux container. The address-space ceiling limits allocation growth,
not resident memory. Account for gateway processes, worker startup mappings, caches, and response copies when
setting container memory limits. Native macOS and Windows development can explicitly enable the fallback.
It retains template guards and bounded admission but cannot enforce memory or execution-time limits.
Staging and production reject that flag. Use Linux containers for development with production-equivalent isolation.

### Schema Validation

| Setting | Description | Default | Options |
| :--- | :--- | :--- | :--- |
| `JSON_SCHEMA_VALIDATION_STRICT` | Enforce strict JSON Schema validation for tools and prompts | `true` | bool |
| `TOOL_DESCRIPTION_FORBIDDEN_PATTERNS_ENABLED` | Enable forbidden pattern checks on tool descriptions | `true` | bool |
| `TOOL_DESCRIPTION_FORBIDDEN_PATTERNS` | Substrings blocked in tool descriptions | `["&&", "||", "$(", "> ", "< "]` | JSON array |
| `CEL_EXECUTION` | Where tool validation policies (CEL) are evaluated | `subprocess` | `subprocess`, `inprocess` |
| `CEL_TIMEOUT_SECONDS` | Wall-clock limit for one policy evaluation | `1.0` | 0 < float ≤ 1.0 |
| `CEL_WORKERS` | Policy sandbox worker processes per gateway process | `2` | int > 0 |
| `CEL_FILTER_TIMEOUT_SECONDS` | Wall-clock limit for one tool response filter (`jsonpath_filter`) | `2.0` | 0 < float ≤ 60 |
| `CEL_FILTER_WORKERS` | Response-filter sandbox worker processes per gateway process | `2` | int > 0 |

The forbidden-pattern settings are the global default of the **tool validation policy**. A gateway or a tool can
override them with its own CEL expression. See [Tool Description Content Validation](../best-practices/input-validation.md#tool-description-content-validation).

**Strict Mode Scenarios:**

- **`true` (Default)**: Invalid schemas (e.g., unknown types, malformed JSON Schema) will cause registration to **fail** with a 400 error. This ensures that only valid, spec-compliant tools and prompts are registered, preventing runtime issues later.
- **`false`**: Invalid schemas will be **logged as warnings** but successfully persisted. Use this **only** for backward compatibility if you have legacy tools with broken schemas that cannot be immediately updated. Invalid schemas may still cause runtime errors when used by LLMs or downstream tools.

### Health Checks

| Setting                 | Description                               | Default | Options |
| ----------------------- | ----------------------------------------- | ------- | ------- |
| `HEALTH_CHECK_INTERVAL` | Health poll interval (secs)               | `60`    | int > 0 |
| `HEALTH_CHECK_TIMEOUT`  | Health request timeout (secs)             | `30`    | int > 0 |
| `GATEWAY_HEALTH_CHECK_TIMEOUT` | Per-check timeout for gateway health check (secs) | `30.0` | float > 0 |
| `UNHEALTHY_THRESHOLD`   | Fail-count before peer deactivation (-1 to disable) | `3`     | int     |
| `GATEWAY_VALIDATION_TIMEOUT` | Gateway URL validation timeout (secs) | `5`     | int > 0 |
| `MAX_CONCURRENT_HEALTH_CHECKS` | Max concurrent health checks        | `20`    | int > 0 |
| `AUTO_REFRESH_SERVERS` | Auto refresh tools/prompts/resources. OAuth `authorization_code` servers with no stored user token are skipped and need a manual refresh; the skip is logged once per gateway at `LOG_LEVEL=INFO` | `false` | bool    |
| `GATEWAY_AUTO_REFRESH_INTERVAL` | Default upstream refresh interval (secs) and catalog `ttlMs` sent to modern clients | `300` | int >= 60 |
| `GATEWAY_MODERN_LISTENERS_ENABLED` | Hold standing `subscriptions/listen` streams to modern upstream servers for refresh | `false` | bool |
| `FILELOCK_NAME`         | File lock for leader election             | `gateway_service_leader.lock` | string |
| `PRIMARY_WORKER_LOCK_PATH` | Path for primary-worker election lock file | (none) | string |
| `PRIMARY_WORKER_ELECTION_BACKEND` | Primary-worker election backend (`filelock` or `redis`) | `filelock` | enum |
| `PRIMARY_WORKER_REDIS_KEY` | Redis lease key for cross-instance election | `mcpgw:primary_worker` | string |
| `PRIMARY_WORKER_LEASE_TTL` | Redis lease TTL (secs) | `15` | int > 0 |
| `PRIMARY_WORKER_HEARTBEAT_INTERVAL` | Lease renewal interval in seconds (must be less than `LEASE_TTL / 2`) | `5` | int > 0 |
| `PRIMARY_WORKER_REDIS_UNAVAILABLE_POLICY` | Redis down: `fail_closed` or `filelock_fallback` | `fail_closed` | enum |
| `DEFAULT_ROOTS`         | Default root paths for resources          | `[]`    | JSON array |

!!! note "Primary-worker election notes (redis backend)"
    - **Namespace the key when sharing Redis.** `PRIMARY_WORKER_REDIS_KEY` defaults to `mcpgw:primary_worker`. Two independent gateway deployments pointed at the same Redis instance/DB will collide on this key (electing one primary *across both*). Give each deployment its own key (e.g. suffix the environment name) when sharing Redis.
    - **Keep `HEARTBEAT_INTERVAL < LEASE_TTL / 2`.** Otherwise the lease can expire before renewal and cause re-election.
    - **Boot-time Redis outages do not auto-recover.** If Redis is unreachable at startup, the worker applies `PRIMARY_WORKER_REDIS_UNAVAILABLE_POLICY` for its lifetime. Restart the worker once Redis is healthy to resume cross-instance election.

### Database Connection Pool

| Setting                 | Description                     | Default | Options |
| ----------------------- | ------------------------------- | ------- | ------- |
| `DB_POOL_SIZE`          | SQLAlchemy connection pool size | `200`   | int > 0 |
| `DB_MAX_OVERFLOW`       | Extra connections beyond pool   | `10`    | int ≥ 0 |
| `DB_POOL_TIMEOUT`       | Wait for connection (secs)      | `30`    | int > 0 |
| `DB_POOL_RECYCLE`       | Recycle connections (secs)      | `3600`  | int > 0 |
| `DB_MAX_RETRIES`        | Max retry attempts at startup   | `30`    | int > 0 |
| `DB_RETRY_INTERVAL_MS`  | Base retry interval (ms)        | `2000`  | int > 0 |
| `DB_SQLITE_BUSY_TIMEOUT`| SQLite lock wait timeout (ms)   | `5000`  | 1000-60000 |
| `DB_POOL_CLASS`         | Pool class selection            | `auto`  | `auto`, `null`, `queue` |
| `DB_POOL_PRE_PING`      | Validate connections before use | `auto`  | `auto`, `true`, `false` |

### Cache Backend

| Setting                   | Description                | Default    | Options                  |
| ------------------------- | -------------------------- | ---------- | ------------------------ |
| `CACHE_TYPE`              | Backend type               | `database` | `none`, `memory`, `database`, `redis` |
| `REDIS_URL`               | Redis connection URL       | (none)     | string                   |
| `CACHE_PREFIX`            | Key prefix                 | `mcpgw:`   | string                   |
| `SESSION_TTL`             | Session validity (secs)    | `3600`     | int > 0                  |
| `MESSAGE_TTL`             | Message retention (secs)   | `600`      | int > 0                  |
| `REDIS_MAX_RETRIES`       | Max retry attempts         | `30`       | int > 0                  |
| `REDIS_RETRY_INTERVAL_MS` | Base retry interval (ms)   | `2000`     | int > 0                  |
| `REDIS_MAX_CONNECTIONS`   | Connection pool size       | `50`       | int > 0                  |
| `REDIS_SOCKET_TIMEOUT`    | Socket timeout (secs)      | `2.0`      | float > 0                |
| `REDIS_SOCKET_CONNECT_TIMEOUT` | Connect timeout (secs) | `2.0`     | float > 0                |
| `REDIS_RETRY_ON_TIMEOUT`  | Retry on timeout           | `true`     | bool                     |
| `REDIS_HEALTH_CHECK_INTERVAL` | Health check (secs)    | `30`       | int >= 0                 |
| `REDIS_DECODE_RESPONSES`  | Return strings vs bytes    | `true`     | bool                     |
| `REDIS_CLUSTER_MODE`      | Use the `RedisCluster` client (see [Redis Cluster Mode](scale.md#redis-cluster-mode)) | `false` | bool |
| `REDIS_LEADER_TTL`        | Leader election TTL (secs) | `15`       | int > 0                  |
| `REDIS_LEADER_KEY`        | Leader key name            | `gateway_service_leader` | string |
| `REDIS_LEADER_HEARTBEAT_INTERVAL` | Heartbeat (secs)   | `5`        | int > 0                  |
| `REDIS_SSL`               | Enable TLS for Redis       | `false`    | bool                     |
| `REDIS_SSL_CA_CERTS`      | Path to CA certificate bundle | (none)  | file path                |
| `REDIS_SSL_CERTFILE`      | Path to client certificate (mTLS) | (none) | file path           |
| `REDIS_SSL_KEYFILE`       | Path to client private key (mTLS) | (none) | file path           |
| `REDIS_SSL_CHECK_HOSTNAME`| Verify hostname in TLS cert | `true`   | bool                     |

!!! note "`subscriptions/listen` across workers"
    `subscriptions/listen` events (2026-07-28 clients) reach listeners on other workers only with `CACHE_TYPE=redis`.
    With any other `CACHE_TYPE`, delivery is best effort and limited to listeners on the same worker as the change.

!!! warning "Redis Server Capacity"
    `REDIS_MAX_CONNECTIONS` is the **client-side** pool size per worker. The total connections to Redis must not exceed the server-side `maxclients` limit.

    **Formula:** `replicas × workers × REDIS_MAX_CONNECTIONS < maxclients`

    **Example:** 10 replicas × 24 workers × 50 pool = 12,000 connections (within 15000 maxclients limit)

    If you scale replicas or increase workers, ensure Redis `maxclients` is configured accordingly:
    - docker-compose: Set via `--maxclients` argument
    - Helm: Set `redis.maxclients` in values.yaml

    See [Scaling Guide](scale.md#redis-sizing) for details.

!!! tip "Cache Backend Selection"


#### Rate Limiter Redis

| Variable | Default | Description |
|----------|---------|-------------|
| `RATELIMITER_REDIS_URL` | `None` | Optional Redis URL for rate limiting. Falls back to `REDIS_URL` when unset. Must start with `redis://` or `rediss://`. |
| `RATELIMITER_REDIS_MAX_CONNECTIONS` | `50` | Connection pool size for rate limiter Redis. |
| `RATELIMITER_REDIS_SOCKET_TIMEOUT` | `2.0` | Socket timeout in seconds. |
| `RATELIMITER_REDIS_SOCKET_CONNECT_TIMEOUT` | `2.0` | Connection timeout in seconds. |
| `RATELIMITER_REDIS_SSL`               | Enable TLS for Redis       | `false`    | bool                     |
| `RATELIMITER_REDIS_SSL_CA_CERTS`      | Path to CA certificate bundle | (none)  | file path                |
| `RATELIMITER_REDIS_SSL_CERTFILE`      | Path to client certificate (mTLS) | (none) | file path           |
| `RATELIMITER_REDIS_SSL_KEYFILE`       | Path to client private key (mTLS) | (none) | file path           |
| `RATELIMITER_REDIS_SSL_CHECK_HOSTNAME`| Verify hostname in TLS cert | `true`   | bool                     |

**Migration:** Existing deployments continue using main Redis. Set `RATELIMITER_REDIS_URL` to enable dedicated instance.

!!! note "Rate Limiter Redis Behavior"
    - **Independent of CACHE_TYPE:** Rate limiter Redis operates independently of the `CACHE_TYPE` setting. It does not require `CACHE_TYPE=redis` to function.
    - **Fallback:** When `RATELIMITER_REDIS_URL` is unset, rate limiting uses the main Redis instance via `REDIS_URL` (backward compatible).

#### Rate Limiter Redis Fallback Behavior During Runtime

When `RATELIMITER_REDIS_URL` is configured but the dedicated Redis instance becomes unavailable mid-runtime:

- Each worker process falls back to **independent in-memory rate limiting**
- Rate limits are **no longer enforced globally** across workers
- A client can effectively multiply their rate limit by the number of worker processes
- This is a **degraded service state** that operators must monitor

**Example:** With 4 workers and a 100 req/min limit:

- Normal: 100 req/min enforced globally via Redis
- Degraded: Each worker enforces 100 req/min independently = 400 req/min effective limit

**Monitoring:** Watch for WARNING logs: `"Rate limiter Redis unavailable: ..."`

**Recovery:** The gateway does not automatically reconnect to Redis after initial failure. Restart the gateway to restore shared rate limiting.

#### Connection Pool Sizing

When using a dedicated rate limiter Redis (`RATELIMITER_REDIS_URL`), the gateway maintains **two separate connection pools**:

- **Main Redis pool:** `REDIS_MAX_CONNECTIONS` (default: 50)
- **Rate limiter Redis pool:** `RATELIMITER_REDIS_MAX_CONNECTIONS` (default: 50)

**Total Redis connections:** 100 (with defaults)

**Planning:** Ensure your Redis `maxclients` setting accommodates:

```
maxclients >= (num_gateway_instances × (REDIS_MAX_CONNECTIONS + RATELIMITER_REDIS_MAX_CONNECTIONS))
```

**Example:** 3 gateway instances with defaults = 300 total connections needed

    Use `memory` for dev, `database` for local persistence, or `redis` for distributed caching across multiple instances. `none` disables caching entirely.

!!! note "Redis TLS"
    For TLS, set `REDIS_URL` to use the `rediss://` scheme (note the double `s`) and set `REDIS_SSL=true`. Supply `REDIS_SSL_CA_CERTS` to verify the server certificate. For mutual TLS (mTLS), also set `REDIS_SSL_CERTFILE` and `REDIS_SSL_KEYFILE`. Enable `REDIS_SSL_CHECK_HOSTNAME=true` only when Redis presents a valid CA-signed certificate with a matching hostname.

### Tool Lookup Cache

| Setting                               | Description                                                     | Default | Options          |
| ------------------------------------- | --------------------------------------------------------------- | ------- | ---------------- |
| `TOOL_LOOKUP_CACHE_ENABLED`           | Enable tool lookup cache for `invoke_tool` hot path             | `true`  | bool             |
| `TOOL_LOOKUP_CACHE_TTL_SECONDS`       | Cache TTL (seconds) for tool lookup entries                     | `60`    | int (5-600)      |
| `TOOL_LOOKUP_CACHE_NEGATIVE_TTL_SECONDS` | Cache TTL (seconds) for missing/inactive/offline entries     | `10`    | int (1-60)       |
| `TOOL_LOOKUP_CACHE_L1_MAXSIZE`        | Max entries in in-memory L1 cache                               | `10000` | int              |
| `TOOL_LOOKUP_CACHE_L2_ENABLED`        | Enable Redis-backed L2 cache when `CACHE_TYPE=redis`            | `true`  | bool             |

### Metrics Aggregation Cache

| Setting                     | Description                           | Default | Options    |
| --------------------------- | ------------------------------------- | ------- | ---------- |
| `METRICS_CACHE_ENABLED`     | Enable metrics query caching          | `true`  | bool       |
| `METRICS_CACHE_TTL_SECONDS` | Cache TTL (seconds)                   | `60`    | int (1-300)|

### Development

| Setting    | Description            | Default | Options |
| ---------- | ---------------------- | ------- | ------- |
| `DEV_MODE` | Enable dev mode        | `false` | bool    |
| `RELOAD`   | Auto-reload on changes | `false` | bool    |
| `DEBUG`    | Debug logging          | `false` | bool    |

### Well-Known URI Configuration

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `WELL_KNOWN_ENABLED`          | Enable well-known URI endpoints (/.well-known/*) | `true`                | bool    |
| `WELL_KNOWN_ROBOTS_TXT`       | robots.txt content                               | (blocks crawlers)     | string  |
| `WELL_KNOWN_SECURITY_TXT`     | security.txt content (RFC 9116)                 | (empty)               | string  |
| `WELL_KNOWN_SECURITY_TXT_ENABLED` | Enable security.txt endpoint                 | `false`               | bool    |
| `WELL_KNOWN_CUSTOM_FILES`     | Additional custom well-known files (JSON)       | `{}`                  | JSON object |
| `WELL_KNOWN_CACHE_MAX_AGE`    | Cache control for well-known files (seconds)    | `3600`                | int > 0 |

### Header Passthrough Configuration

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `ENABLE_HEADER_PASSTHROUGH`   | Enable HTTP header passthrough feature           | `false`               | bool    |
| `ENABLE_OVERWRITE_BASE_HEADERS` | Enable overwriting of base headers             | `false`               | bool    |
| `ENABLE_SENSITIVE_HEADER_PASSTHROUGH` | Allow sensitive headers on explicit A2A agent allowlists and on global allowlists inherited by MCP gateway tools. Explicit MCP gateway lists can permit eligible credentials independently. A2A pre-invoke hooks receive only non-sensitive headers. Requires `ENABLE_HEADER_PASSTHROUGH=true`. | `false` | bool |
| `DEFAULT_PASSTHROUGH_HEADERS` | Default headers to pass through for gateways. A2A agents require an explicit `passthrough_headers` allowlist. An unset or empty A2A list blocks request-header forwarding. | `["X-Tenant-Id", "X-Trace-Id"]` | JSON array |
| `GLOBAL_CONFIG_CACHE_TTL`     | In-memory cache TTL for GlobalConfig (seconds)  | `60`                  | int     |

!!! warning "Security Warning"
    Header passthrough is disabled by default for security. Only enable if you understand the implications.

### Plugins Configuration

Plugin settings are documented separately to match the plugin-framework
settings split in code.

- See [Plugin Configuration Reference](configuration-plugins.md) for all
  `PLUGINS_*` settings and aliases.

#### Gateway-Level Plugin Security Overrides

These settings control how much authority plugins have over gateway security
decisions. They are part of the core gateway `Settings` (not the plugin
framework's `PluginsSettings`) and require a **server restart** to take effect.

Both default to `false` (secure by default). Only enable them when all loaded
plugins are fully trusted.

| Setting                              | Description                                                                                                           | Default | Options |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------- | ------- | ------- |
| `PLUGINS_CAN_OVERRIDE_RBAC`         | Allow `HTTP_AUTH_CHECK_PERMISSION` plugin hooks to short-circuit built-in RBAC grants. When disabled, plugin grant decisions are audit-only. | `false` | bool    |
| `PLUGINS_CAN_OVERRIDE_AUTH_HEADERS`  | Allow pre-request plugin hooks to override auth-sensitive headers (`Authorization`, `Cookie`, `X-Api-Key`, `Proxy-Authorization`) that the client already sent. Required for plugin-driven token exchange workflows (e.g. WXO auth). | `false` | bool    |

!!! danger "Security Impact"
    Enabling `PLUGINS_CAN_OVERRIDE_AUTH_HEADERS` allows a plugin to rewrite the
    `Authorization` header, effectively impersonating any user. Only enable when
    all loaded plugins are fully trusted and the deployment specifically requires
    plugin-driven token exchange.

#### Plugin Framework (Standalone) Settings

The plugin framework has its own configuration via `pydantic-settings` with the `PLUGINS_` env var prefix. These settings allow the plugin framework to operate independently of the gateway configuration. When the plugin framework is used standalone (e.g., via the `mcpplugins` CLI or as a library), only these `PLUGINS_`-prefixed variables are needed. When running inside the gateway, **both** the gateway settings (above) and these framework settings are in effect.

`PLUGINS_ENABLED`, `PLUGINS_CLI_COMPLETION`, and `PLUGINS_CLI_MARKUP_MODE` are shared — the same env var is read by both the gateway and the plugin framework. The HTTP client and SSL settings below are scoped specifically to plugin requests.

| Setting                                  | Description                                              | Default               | Options |
| ---------------------------------------- | -------------------------------------------------------- | --------------------- | ------- |
| `PLUGINS_ENABLED`                       | Enable the plugin framework (shared with gateway)        | `false`               | bool    |
| `PLUGINS_CONFIG_FILE`                   | Path to plugin configuration file                        | `plugins/config.yaml` | string  |
| `PLUGINS_PLUGIN_TIMEOUT`               | Plugin execution timeout (seconds)                       | `30`                  | int     |
| `PLUGINS_LOG_LEVEL`                     | Plugin framework log level                               | `INFO`                | string  |
| `PLUGINS_SKIP_SSL_VERIFY`              | Skip TLS verification for plugin HTTP requests           | `false`               | bool    |
| `PLUGINS_HTTPX_MAX_CONNECTIONS`         | Plugin HTTP client max total connections                 | `200`                 | int     |
| `PLUGINS_HTTPX_MAX_KEEPALIVE_CONNECTIONS` | Plugin HTTP client max keepalive connections            | `100`                 | int     |
| `PLUGINS_HTTPX_KEEPALIVE_EXPIRY`        | Plugin HTTP client keepalive expiry (seconds)            | `30.0`                | float   |
| `PLUGINS_HTTPX_CONNECT_TIMEOUT`         | Plugin HTTP client TCP connect timeout (seconds)         | `5.0`                 | float   |
| `PLUGINS_HTTPX_READ_TIMEOUT`            | Plugin HTTP client read timeout (seconds)                | `120.0`               | float   |
| `PLUGINS_HTTPX_WRITE_TIMEOUT`           | Plugin HTTP client write timeout (seconds)               | `30.0`                | float   |
| `PLUGINS_HTTPX_POOL_TIMEOUT`            | Plugin HTTP client pool timeout (seconds)                | `10.0`                | float   |
| `PLUGINS_CLI_COMPLETION`               | Enable CLI auto-completion (shared with gateway)          | `false`               | bool    |
| `PLUGINS_CLI_MARKUP_MODE`              | CLI markup mode (shared with gateway)                     | (none)                | `rich`, `markdown`, `disabled` |

!!! note "Gateway ↔ Plugin Framework Shared Settings"
    `PLUGINS_ENABLED`, `PLUGINS_CLI_COMPLETION`, and `PLUGINS_CLI_MARKUP_MODE` are read by both the gateway
    and the plugin framework from the same env var. The gateway also reads `PLUGIN_CONFIG_FILE` for backwards
    compatibility, while the plugin framework reads `PLUGINS_CONFIG_FILE`. The gateway's `HTTPX_CONNECT_TIMEOUT` /
    `HTTPX_READ_TIMEOUT` / `SKIP_SSL_VERIFY` are independent of the plugin framework's `PLUGINS_HTTPX_CONNECT_TIMEOUT` /
    `PLUGINS_HTTPX_READ_TIMEOUT` / `PLUGINS_SKIP_SSL_VERIFY`.

### HTTP Retry Configuration

| Setting                        | Description                                      | Default               | Options |
| ------------------------------ | ------------------------------------------------ | --------------------- | ------- |
| `RETRY_MAX_ATTEMPTS`          | Maximum retry attempts for HTTP requests         | `3`                   | int > 0 |
| `RETRY_BASE_DELAY`            | Base delay between retries (seconds)             | `1.0`                 | float > 0 |
| `RETRY_MAX_DELAY`             | Maximum delay between retries (seconds)          | `60`                  | int > 0 |
| `RETRY_JITTER_MAX`            | Maximum jitter fraction of base delay            | `0.5`                 | float 0-1 |

### CPU Spin Loop Mitigation

These settings detect and close dead SSE connections before they can trigger CPU
spin loops during connection cleanup. Upstream anyio 4.15.0 fixed the underlying
cancellation delivery spin. Cleanup waits remain bounded internally
to fixed 5-second windows. See the
[CPU Spin Loop Mitigation guide](../operations/cpu-spin-loop-mitigation.md) for details.

**SSE Connection Protection**

| Setting                    | Description                                              | Default | Options     |
| -------------------------- | -------------------------------------------------------- | ------- | ----------- |
| `SSE_SEND_TIMEOUT`         | ASGI send() timeout - protects against hung connections | `30.0`  | float       |
| `SSE_RAPID_YIELD_WINDOW_MS`| Time window for rapid yield detection (milliseconds)    | `1000`  | int > 0     |
| `SSE_RAPID_YIELD_MAX`      | Max yields per window before assuming client dead       | `50`    | int         |

---

### MCP catalog pagination

MCP `tools/list`, `resources/list`, `prompts/list`, and `resources/templates/list` return bounded pages.
Send the returned `nextCursor` as `params.cursor` until the response omits `nextCursor`.
Python handles pagination for global and virtual-server catalogs.
`MCP_LIST_PAGE_SIZE` controls protocol catalog pages. `PAGINATION_DEFAULT_PAGE_SIZE` controls REST and Admin pages.
The separate defaults prevent REST configuration changes from altering MCP traversal behavior.

| Variable | Default | Purpose |
|----------|---------|---------|
| `MCP_LIST_PAGE_SIZE` | `100` | Items per MCP page, from 1 to 1000 |
| `MCP_LIST_CURSOR_TTL_SECONDS` | `900` | Fixed traversal lifetime in seconds |
| `MCP_PROXY_LIST_MAX_SNAPSHOT_BYTES` | `67108864` | Maximum charged snapshot bytes, including page overhead |
| `MCP_PROXY_LIST_MAX_TOTAL_BYTES` | `134217728` | Maximum aggregate retained snapshot bytes |
| `MCP_PROXY_LIST_MAX_COLLECTORS` | `32` | Concurrent collectors across Redis workers (per worker without Redis) |
| `MCP_PROXY_LIST_MAX_SNAPSHOTS` | `64` | Maximum retained snapshots and active reservations |

Database ordering changes from `created_at DESC` to `id ASC`.
Database catalogs check current visibility on every page.
Unrestricted administrators see public rows, team rows, and their own private rows.
Server-scoped lists no longer include other users' private rows for administrators.
Catalog changes can affect later pages. Restart traversal to obtain a current catalog.
Cursors bind the method, virtual server, identity, teams, and MCP session.
Keep the session alive until traversal completes. Reconnecting changes the session and invalidates existing cursors.
Start again without a cursor after a reconnect.
Invalid, expired, or mismatched cursors return JSON-RPC error `-32602`.
All workers must share `AUTH_ENCRYPTION_SECRET`. Rotating it invalidates existing cursors.

Direct proxy collects upstream pages within one session and stores immutable snapshot pages in Redis.
Multi-page proxy catalogs require `CACHE_TYPE=redis` and a reachable `REDIS_URL`.
Single-page proxy catalogs do not require Redis.
Snapshots bind the gateway configuration and upstream authorization headers.
Repeated first-page requests reuse a live snapshot for the same scope without extending its expiration.
Concurrent requests for the same scope wait for the active collector and reuse its result.
Reading the final page preserves the snapshot for overlapping traversals and retries until its fixed expiration.
Completed and abandoned snapshots retain their byte and count reservations until expiration.
Page reads and repeated first-page requests do not extend the snapshot lifetime.
Any gateway update invalidates existing proxy cursors, including description, tags, and state updates.
Restart the traversal after a gateway update.
Repeated upstream cursors, duplicate identifiers, timeouts, and collection limits return errors without partial catalogs.

Immutable snapshots preserve upstream session consistency when catalogs span several upstream pages.
Shared Redis storage lets continuations move between workers without retaining upstream connections.
Redis is a trusted storage boundary: catalog descriptors remain in plaintext and can contain sensitive metadata.
Restrict Redis access to gateway operators. Use authenticated TLS connections and protect Redis backups.
Stored scope fingerprints use HMAC with a key derived separately from the cursor encryption key.

Database catalogs check current visibility on every page.
Restart traversal to get a current catalog after configuration changes.
Invalid, expired, or mismatched cursors return JSON-RPC error `-32602`.

Snapshot admission reserves a collector slot before contacting the upstream server.
Collector slots do not reserve snapshot bytes. Publication atomically enforces the aggregate retained-byte limit.
Publication charges serialized pages, the manifest, and 512 bytes of overhead per page and manifest.
Reservations and pages share one Redis hash, so eviction removes their accounting together.
Expired snapshots are reclaimed on the next snapshot operation or when the hash expires.
When `INFO memory` is available, admission checks usage below 80% of `maxmemory`.
Publication also checks headroom for twice the charged snapshot bytes.
Redis ACLs must permit `EVAL`. Denied `INFO memory` skips headroom checks. Snapshot byte and count limits remain enforced.
Use a dedicated Redis instance or configure sufficient headroom when `INFO memory` is unavailable.
Quota exhaustion returns JSON-RPC error `-32000` before upstream collection.
Internal HTTP handlers map `-32000` to 503, `-32603` to 500, `-32602` to 400, and `-32003` to 403.
Single-page requests release their reservation without retaining a snapshot.
Without Redis, collection concurrency is bounded per worker and multi-page catalogs return an error.
Keep snapshot limits below the memory available after session and cache usage.
Collector memory is bounded separately by collector count and the per-catalog byte limit.
Tune the collector count for worker memory and upstream capacity.
These limits cannot reserve Redis memory against unrelated applications writing to the same instance.

Clients must follow `nextCursor`. Clients that make one list call receive only the first page.
See [#6990](https://github.com/IBM/mcp-context-forge/issues/6990) and the release changelog.
During deployment, keep each traversal on workers running the same version.
Old workers ignore new cursors and can return an unbounded catalog during an overlapping rollout.
Drain old workers before routing new traversals, or use a coordinated deployment.
Restart traversals after encryption-secret rotation or rollback. Never reuse earlier cursors.


## 🐳 Container Configuration

### Docker Environment File

Create a `.env` file for Docker deployments:

```bash
# .env file for Docker
HOST=0.0.0.0
PORT=4444
DATABASE_URL=postgresql+psycopg://postgres:changeme@postgres:5432/mcp # pragma: allowlist secret
REDIS_URL=redis://redis:6379/0
JWT_SECRET_KEY=$(openssl rand -hex 32)
AUTH_ENCRYPTION_SECRET=$(openssl rand -hex 32)
BASIC_AUTH_PASSWORD=$(openssl rand -base64 24 | tr -d '\n')
PLATFORM_ADMIN_PASSWORD=$(openssl rand -base64 24 | tr -d '\n')
DEFAULT_USER_PASSWORD=$(openssl rand -base64 24 | tr -d '\n')
MCPGATEWAY_UI_ENABLED=true
MCPGATEWAY_ADMIN_API_ENABLED=true
# Embedded UI mode (hides logout + team selector by default)
MCPGATEWAY_UI_EMBEDDED=false
# CSV/JSON list of UI sections/header items to hide (optional)
MCPGATEWAY_UI_HIDE_SECTIONS=
MCPGATEWAY_UI_HIDE_HEADER_ITEMS=
```

### Docker Compose with PostgreSQL

```yaml
version: "3.9"

services:
  gateway:
    image: ghcr.io/ibm/mcp-context-forge:latest
    ports:
      - "4444:4444"
    environment:
      - DATABASE_URL=postgresql+psycopg://postgres:changeme@postgres:5432/mcp # pragma: allowlist secret
      - REDIS_URL=redis://redis:6379/0
      - JWT_SECRET_KEY=$(openssl rand -hex 32)
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started

  postgres:
    image: postgres:17
    environment:
      - POSTGRES_USER=postgres
      - POSTGRES_PASSWORD=changeme # pragma: allowlist secret
      - POSTGRES_DB=mcp
    volumes:
      - pg_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
      interval: 30s
      timeout: 10s
      retries: 5

  redis:
    image: redis:7
    volumes:
      - redis_data:/data

volumes:
  pg_data:
  redis_data:
```

---

## ☸️ Kubernetes Configuration

### ConfigMap Example

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: mcpgateway-config
data:
    DATABASE_URL: "postgresql+psycopg://postgres:changeme@postgres-service:5432/mcp" # pragma: allowlist secret
  REDIS_URL: "redis://redis-service:6379/0"
  JWT_SECRET_KEY: "your-secret-key"
  BASIC_AUTH_USER: "admin"
  BASIC_AUTH_PASSWORD: "__REPLACE_ME__run_make_init-secrets-patch-env" # pragma: allowlist secret
  MCPGATEWAY_UI_ENABLED: "true"
  MCPGATEWAY_ADMIN_API_ENABLED: "true"
  LOG_LEVEL: "INFO"
```

`BASIC_AUTH_PASSWORD` is only enforced when `API_ALLOW_BASIC_AUTH` or `DOCS_ALLOW_BASIC_AUTH` is `true`. Replace the `__REPLACE_ME__...` placeholder with a strong value (e.g. `openssl rand -hex 32`) before enabling either — the gateway refuses to start with a placeholder, empty, or known-weak secret.

---

## 📚 Related Documentation

- [Docker Compose Deployment](../deployment/compose.md)
- [Local Development Setup](../deployment/local.md)
- [Kubernetes Deployment](../deployment/kubernetes.md)
- [Backup & Restore](backup.md)
- [Logging Configuration](logging.md)
- [SSO Configuration](sso.md)
- [OAuth Configuration](oauth.md)
- [MCP Server Catalog](catalog.md)
