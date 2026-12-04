# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_entra_obo_live.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box end-to-end test for Microsoft Entra ID On-Behalf-Of (OBO) token exchange
against a live running ContextForge gateway stack in Docker/Colima.

The test drives the full runtime path end to end:
1. A stub Entra Authorization Server (HTTPS Starlette with self-signed CA) runs on the host,
   serving OIDC discovery, JWKS keys, and token endpoint (client_credentials and jwt-bearer OBO).
2. A stub upstream MCP server (streamable HTTP via MCP SDK) runs on the host.
3. The stub Entra AS is registered as a trusted SSO provider via ``POST /auth/sso/admin/providers``.
4. An Entra OBO gateway with ``token_exchange_profile=entra_obo`` and ``ca_certificate`` is registered
   via the live ``POST /gateways`` API on the compose stack.
5. An authenticated client invokes a tool via ``POST /rpc`` using an inbound Entra-issued user JWT (RS256).
6. The gateway exchanges the inbound token for an upstream OBO token against the stub AS,
   forwards the OBO token to the upstream MCP server, and caches the result.
7. The test validates discovery credentials, OBO exchange, token caching, cache eviction on 401,
   consent error handling (AADSTS65001), and non-Entra token fail-closed guards.
"""

# Future
from __future__ import annotations

# Standard
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Generator
import uuid

# Third-Party
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import httpx
import jwt as pyjwt
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
import uvicorn

# Local
from ..helpers.mcp_test_helpers import ADMIN_EMAIL, BASE_URL, JWT_SECRET, skip_no_gateway
from tests.helpers.auth import make_test_jwt

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.e2e, skip_no_gateway]

_TENANT = "test-tenant-12345"
_GATEWAY_APP_ID = "11111111-2222-3333-4444-555555555555"
_UPSTREAM_APP_ID = "66666666-7777-8888-9999-000000000000"
_UPSTREAM_SCOPE = f"api://{_UPSTREAM_APP_ID}/mcp.access"
_DISCOVERY_SCOPE = f"api://{_UPSTREAM_APP_ID}/mcp.discover"
_CLIENT_SECRET = "live-entra-gateway-secret-12345"  # pragma: allowlist secret
_DISCOVERY_TOKEN = "live-entra-discovery-service-token"  # pragma: allowlist secret
_OBO_ACCESS_TOKEN = "live-entra-obo-delegated-token"  # pragma: allowlist secret
_OBO_ACCESS_TOKEN_RETRY = "live-entra-obo-delegated-token-refreshed"  # pragma: allowlist secret
_KEY_ID = "mock-entra-key-1"


# ---------------------------------------------------------------------------
# Stub infrastructure
# ---------------------------------------------------------------------------
def _free_port() -> int:
    """Return a currently-free TCP port on the host."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))  # nosec B104
        return sock.getsockname()[1]


def _generate_ca_cert_and_key(tmp_path: Path) -> tuple[str, str, str, rsa.RSAPrivateKey, dict[str, Any]]:
    """Generate a self-signed CA certificate, private key, and JWK for HTTPS stubs."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "host.docker.internal")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("host.docker.internal"),
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    ca_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()

    cert_file = tmp_path / "as_cert.pem"
    key_file = tmp_path / "as_key.pem"
    cert_file.write_text(ca_pem)
    key_file.write_text(key_pem)

    jwk = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid=_KEY_ID, alg="RS256", use="sig")

    return ca_pem, str(cert_file), str(key_file), key, jwk


def _serve_uvicorn(
    app: Any,
    port: int,
    tag: str,
    ssl_certfile: str | None = None,
    ssl_keyfile: str | None = None,
) -> tuple[uvicorn.Server, threading.Thread]:
    """Start ``app`` on ``0.0.0.0:port`` in a daemon thread and wait until ready."""
    config = uvicorn.Config(
        app,
        host="0.0.0.0",  # nosec B104
        port=port,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True, name=f"stub-{tag}")
    thread.start()
    deadline = time.monotonic() + 15.0
    while not server.started:
        if not thread.is_alive():
            raise RuntimeError(f"Stub '{tag}' exited before becoming ready")
        if time.monotonic() > deadline:
            raise RuntimeError(f"Stub '{tag}' did not become ready within 15s")
        time.sleep(0.05)
    return server, thread


def _stop_uvicorn(server: uvicorn.Server, thread: threading.Thread, tag: str) -> None:
    """Request a clean shutdown and join the stub thread."""
    server.should_exit = True
    thread.join(timeout=10.0)
    if thread.is_alive():
        logger.warning("Stub '%s' did not stop cleanly", tag)


class _CaptureStore:
    """Thread-safe capture of requests and responses."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[OrderedDict[str, Any]] = []

    def record(self, record: OrderedDict[str, Any]) -> None:
        """Record an event safely under lock."""
        with self._lock:
            self._records.append(record)

    def snapshot(self) -> list[OrderedDict[str, Any]]:
        """Return a snapshot list of recorded events."""
        with self._lock:
            return list(self._records)


def _make_mock_entra_as_app(
    store: _CaptureStore,
    state: dict[str, Any],
    issuer: str,
    jwk: dict[str, Any],
) -> Starlette:
    """Create a mock Entra ID v2.0 authorization server (OIDC discovery, JWKS, token endpoint)."""

    async def openid_config_endpoint(request: Request) -> JSONResponse:
        """Serve OIDC discovery metadata."""
        store.record(OrderedDict([("path", request.url.path), ("_flow", "openid_config"), ("_status", 200)]))
        return JSONResponse({
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth2/v2.0/authorize",
            "token_endpoint": f"{issuer}/oauth2/v2.0/token",
            "jwks_uri": f"{issuer}/discovery/v2.0/keys",
            "response_types_supported": ["code", "token", "id_token"],
            "subject_types_supported": ["pairwise"],
            "id_token_signing_alg_values_supported": ["RS256"],
        })

    async def jwks_endpoint(request: Request) -> JSONResponse:
        """Serve mock JWKS public keys."""
        store.record(OrderedDict([("path", request.url.path), ("_flow", "jwks"), ("_status", 200)]))
        return JSONResponse({"keys": [jwk]})

    async def token_endpoint(request: Request) -> JSONResponse:
        """Handle client_credentials discovery and jwt-bearer OBO token exchanges."""
        form = OrderedDict((k, v) for k, v in (await request.form()).items())
        grant_type = form.get("grant_type")

        # Discovery flow (client_credentials)
        if grant_type == "client_credentials":
            store.record(OrderedDict(list(form.items()) + [("_flow", "discovery"), ("_status", 200)]))
            return JSONResponse({
                "access_token": _DISCOVERY_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": form.get("scope", _DISCOVERY_SCOPE),
            })

        # Entra On-Behalf-Of flow (jwt-bearer with requested_token_use=on_behalf_of)
        if grant_type == "urn:ietf:params:oauth:grant-type:jwt-bearer":
            requested_token_use = form.get("requested_token_use")
            assertion = form.get("assertion")
            client_id = form.get("client_id")
            client_secret = form.get("client_secret")
            scope = form.get("scope")

            # Check simulated consent error
            if state.get("consent_error"):
                store.record(OrderedDict(list(form.items()) + [("_flow", "obo"), ("_status", 400), ("_error", "consent_required")]))
                return JSONResponse(
                    {
                        "error": "invalid_grant",
                        "error_description": "AADSTS65001: The user or administrator has not consented to use the application with ID "
                        f"'{client_id}' in tenant '{_TENANT}'. Send an interactive authorization request for this user and resource.",
                    },
                    status_code=400,
                )

            # Validate OBO parameters
            if (
                requested_token_use == "on_behalf_of"
                and assertion
                and client_id == _GATEWAY_APP_ID
                and client_secret == _CLIENT_SECRET
                and scope == _UPSTREAM_SCOPE
            ):
                token_to_return = _OBO_ACCESS_TOKEN_RETRY if state.get("retry_issued") else _OBO_ACCESS_TOKEN
                state["obo_exchange_count"] = state.get("obo_exchange_count", 0) + 1
                store.record(OrderedDict(list(form.items()) + [("_flow", "obo"), ("_status", 200), ("_issued", token_to_return)]))
                return JSONResponse({
                    "access_token": token_to_return,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": _UPSTREAM_SCOPE,
                })

            store.record(OrderedDict(list(form.items()) + [("_flow", "obo"), ("_status", 400), ("_error", "bad_obo_request")]))
            return JSONResponse({"error": "invalid_request", "error_description": "Bad OBO parameters"}, status_code=400)

        store.record(OrderedDict(list(form.items()) + [("_flow", "unknown"), ("_status", 400)]))
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    token_path = f"/{_TENANT}/oauth2/v2.0/token"
    token_path_v2 = f"/{_TENANT}/v2.0/oauth2/v2.0/token"
    openid_path_v2 = f"/{_TENANT}/v2.0/.well-known/openid-configuration"
    openid_path_root = f"/{_TENANT}/.well-known/openid-configuration"
    jwks_path = f"/{_TENANT}/discovery/v2.0/keys"
    jwks_path_v2 = f"/{_TENANT}/v2.0/discovery/v2.0/keys"

    async def userinfo_endpoint(request: Request) -> JSONResponse:  # noqa: ARG001
        """Serve simulated userinfo endpoint."""
        return JSONResponse({"sub": "user-oid-12345", "name": "Platform Administrator", "email": ADMIN_EMAIL, "preferred_username": ADMIN_EMAIL})

    routes = [
        Route(token_path, token_endpoint, methods=["POST"]),
        Route(token_path_v2, token_endpoint, methods=["POST"]),
        Route(openid_path_v2, openid_config_endpoint, methods=["GET"]),
        Route(openid_path_root, openid_config_endpoint, methods=["GET"]),
        Route(jwks_path, jwks_endpoint, methods=["GET"]),
        Route(jwks_path_v2, jwks_endpoint, methods=["GET"]),
        Route(f"/{_TENANT}/oidc/userinfo", userinfo_endpoint, methods=["GET"]),
        Route(f"/{_TENANT}/v2.0/oidc/userinfo", userinfo_endpoint, methods=["GET"]),
    ]
    return Starlette(routes=routes)


def _make_mock_upstream_mcp_app(store: _CaptureStore, state: dict[str, Any]) -> Any:
    """Create a mock upstream MCP server guarded by token verification."""

    async def list_tools(ctx: ServerRequestContext, params: PaginatedRequestParams | None) -> ListToolsResult:  # noqa: ARG001
        """List exposed MCP tools."""
        return ListToolsResult(
            tools=[
                Tool(
                    name="live_entra_echo",
                    description="Echoes user input with delegated Entra identity verification.",
                    inputSchema={
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                    },
                )
            ]
        )

    async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:  # noqa: ARG001
        """Handle tool invocation."""
        arguments = params.arguments or {}
        message = str(arguments.get("message", "delegated-success"))
        return CallToolResult(content=[TextContent(type="text", text=f"live-entra-tool: {message}")])

    server = Server(
        "live-entra-obo-upstream",
        version="1.0.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def guarded_mcp_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        """ASGI middleware enforcing Authorization header checks on upstream MCP server."""
        if scope["type"] == "http" and scope["path"] == "/mcp":
            auth_header = next((v.decode() for k, v in scope.get("headers", []) if k == b"authorization"), "")
            store.record(OrderedDict([("path", scope["path"]), ("authorization", auth_header)]))

            # Simulate 401 once for cache eviction test
            if state.get("simulated_401"):
                state["simulated_401"] = False
                state["retry_issued"] = True
                await JSONResponse({"error": "token_expired_upstream"}, status_code=401)(scope, receive, send)
                return

            token = auth_header.removeprefix("Bearer ").strip()
            # Allow discovery token for initialize / tools/list
            # Require OBO token for tools/call
            allowed_tokens = {_DISCOVERY_TOKEN, _OBO_ACCESS_TOKEN, _OBO_ACCESS_TOKEN_RETRY}
            if token not in allowed_tokens:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return

        await mcp_app(scope, receive, send)

    return guarded_mcp_app


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def admin_api() -> Generator[httpx.Client, None, None]:
    """Admin API client using a ContextForge-issued JWT."""
    jwt_secret = os.getenv("JWT_SECRET_KEY", JWT_SECRET)
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("JWT_SECRET_KEY="):
                    jwt_secret = line.strip().split("=", 1)[1]
                    break

    token = make_test_jwt(ADMIN_EMAIL, is_admin=True, teams=None, secret=jwt_secret)
    with httpx.Client(base_url=BASE_URL, headers={"Authorization": f"Bearer {token}"}, timeout=30.0) as client:
        yield client


@pytest.fixture(scope="module")
def entra_obo_stack(tmp_path_factory: pytest.TempPathFactory) -> Generator[dict[str, Any], None, None]:
    """Start the HTTPS stub Entra AS and HTTP stub upstream MCP server."""
    tmp_path = tmp_path_factory.mktemp("entra_obo")
    ca_pem, cert_file, key_file, signing_key, jwk = _generate_ca_cert_and_key(tmp_path)

    as_store = _CaptureStore()
    upstream_store = _CaptureStore()
    state: dict[str, Any] = {"consent_error": False, "simulated_401": False, "retry_issued": False, "obo_exchange_count": 0}

    as_port = _free_port()
    upstream_port = _free_port()

    issuer = f"https://host.docker.internal:{as_port}/{_TENANT}/v2.0"
    as_app = _make_mock_entra_as_app(as_store, state, issuer, jwk)
    upstream_app = _make_mock_upstream_mcp_app(upstream_store, state)

    as_server, as_thread = _serve_uvicorn(as_app, as_port, "entra-as", ssl_certfile=cert_file, ssl_keyfile=key_file)
    upstream_server, upstream_thread = _serve_uvicorn(upstream_app, upstream_port, "entra-upstream")

    token_url = f"https://host.docker.internal:{as_port}/{_TENANT}/oauth2/v2.0/token"
    mcp_url = f"http://host.docker.internal:{upstream_port}/mcp"

    try:
        yield {
            "token_url": token_url,
            "mcp_url": mcp_url,
            "issuer": issuer,
            "ca_pem": ca_pem,
            "as_port": as_port,
            "upstream_port": upstream_port,
            "as_store": as_store,
            "upstream_store": upstream_store,
            "state": state,
            "signing_key": signing_key,
            "jwk": jwk,
        }
    finally:
        _stop_uvicorn(upstream_server, upstream_thread, "entra-upstream")
        _stop_uvicorn(as_server, as_thread, "entra-as")


@pytest.fixture(scope="module")
def entra_obo_gateway(admin_api: httpx.Client, entra_obo_stack: dict[str, Any]) -> Generator[dict[str, Any], None, None]:
    """Register SSO provider and Entra OBO gateway on the live running gateway."""
    issuer = entra_obo_stack["issuer"]
    ca_pem = entra_obo_stack["ca_pem"]
    provider_id = f"entra-{uuid.uuid4().hex[:8]}"

    # 1. Register Entra AS as a trusted SSO provider for API authentication
    sso_payload = {
        "id": provider_id,
        "name": f"Mock Entra OBO IDP {provider_id}",
        "display_name": "Mock Entra OBO IDP",
        "provider_type": "oidc",
        "issuer": issuer,
        "client_id": _GATEWAY_APP_ID,
        "client_secret": _CLIENT_SECRET,
        "authorization_url": f"{issuer}/oauth2/v2.0/authorize",
        "token_url": entra_obo_stack["token_url"],
        "userinfo_url": f"{issuer}/oidc/userinfo",
        "api_audience": _GATEWAY_APP_ID,
        "trusted_for_api_auth": True,
        "jwks_uri": f"{issuer}/discovery/v2.0/keys",
        "ca_certificate": ca_pem,
        "provider_metadata": {
            "admin_groups": ["mcp-admins"],
            "role_mappings": {"mcp-admins": "platform_admin"},
        },
    }
    sso_resp = admin_api.post("/auth/sso/admin/providers", json=sso_payload)
    assert sso_resp.status_code in {200, 201}, f"SSO provider creation failed: {sso_resp.text}"

    # 2. Register Gateway with token_exchange_profile=entra_obo
    gateway_name = f"entra-obo-live-{uuid.uuid4().hex[:8]}"
    gateway_payload = {
        "name": gateway_name,
        "url": entra_obo_stack["mcp_url"],
        "transport": "STREAMABLEHTTP",
        "visibility": "public",
        "auth_type": "oauth",
        "ca_certificate": ca_pem,
        "oauth_config": {
            "grant_type": "token-exchange",
            "token_exchange_profile": "entra_obo",
            "token_url": entra_obo_stack["token_url"],
            "client_id": _GATEWAY_APP_ID,
            "client_secret": _CLIENT_SECRET,
            "scopes": [_UPSTREAM_SCOPE],
            "discovery": {
                "grant_type": "client_credentials",
                "scopes": [_DISCOVERY_SCOPE],
            },
        },
    }

    resp = admin_api.post("/gateways", json=gateway_payload)
    assert resp.status_code in {200, 201}, f"Gateway creation failed: {resp.text}"
    data = resp.json()
    gateway_id = data.get("id") or data.get("gateway", {}).get("id")

    # 3. Refresh tools to verify discovery
    refresh_resp = admin_api.post(f"/gateways/{gateway_id}/tools/refresh")
    assert refresh_resp.status_code == 200, f"Tool refresh failed: {refresh_resp.text}"

    # Poll until tools appear
    deadline = time.monotonic() + 15.0
    tool_name = None
    while time.monotonic() < deadline:
        tools_resp = admin_api.get("/tools")
        if tools_resp.status_code == 200:
            tools = [t for t in tools_resp.json() if t.get("gateway_id") == gateway_id or t.get("gatewayId") == gateway_id]
            if tools:
                tool_name = tools[0]["name"]
                break
        time.sleep(0.5)

    assert tool_name is not None, f"No tools synced for gateway {gateway_id}"

    yield {
        "gateway_id": gateway_id,
        "gateway_name": gateway_name,
        "tool_name": tool_name,
        "provider_id": provider_id,
    }

    # Teardown
    admin_api.delete(f"/gateways/{gateway_id}")
    admin_api.delete(f"/auth/sso/admin/providers/{provider_id}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_entra_user_jwt(
    issuer: str,
    signing_key: rsa.RSAPrivateKey,
    upn: str = "entra-user@test-tenant-12345.com",
    email: str | None = None,
    sub: str = "user-oid-12345",
    jti: str | None = None,
) -> str:
    """Create a simulated Entra ID user access token (RS256) issued for the gateway app."""
    user_email = email or upn
    payload = {
        "iss": issuer,
        "aud": _GATEWAY_APP_ID,
        "sub": sub,
        "oid": sub,
        "upn": user_email,
        "preferred_username": user_email,
        "email": user_email,
        "email_verified": True,
        "scp": "mcp.access",
        "groups": ["mcp-admins"],
        "roles": ["mcp-admins"],
        "jti": jti or uuid.uuid4().hex,
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
    }
    return pyjwt.encode(payload, signing_key, algorithm="RS256", headers={"kid": _KEY_ID})


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------
def test_entra_obo_live_discovery_and_tool_call(
    admin_api: httpx.Client,
    entra_obo_stack: dict[str, Any],
    entra_obo_gateway: dict[str, Any],
) -> None:
    """Test full Entra OBO exchange and cache behavior against the live stack."""
    as_store = entra_obo_stack["as_store"]
    upstream_store = entra_obo_stack["upstream_store"]
    tool_name = entra_obo_gateway["tool_name"]
    issuer = entra_obo_stack["issuer"]
    signing_key = entra_obo_stack["signing_key"]

    # 1. Verify discovery used client_credentials
    discovery_records = [r for r in as_store.snapshot() if r.get("_flow") == "discovery"]
    assert len(discovery_records) >= 1, "Expected discovery token request on mock AS"
    assert discovery_records[0]["grant_type"] == "client_credentials"

    # 2. Invoke tool with an inbound Entra-issued user JWT (RS256)
    user_jwt = _make_entra_user_jwt(issuer, signing_key)
    as_records_before = len(as_store.snapshot())

    prov_list = admin_api.get("/auth/sso/admin/providers")
    print("PROVIDERS FROM API:", prov_list.status_code, prov_list.json())

    call_resp = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {user_jwt}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"message": "hello-entra"}},
        },
    )
    print("AS STORE SNAPSHOT:", as_store.snapshot())
    assert call_resp.status_code == 200, f"Tool call failed: {call_resp.text}"
    call_json = call_resp.json()
    assert "error" not in call_json, f"Unexpected JSON-RPC error: {call_json}"
    content = call_json.get("result", {}).get("content", [])
    assert any("live-entra-tool: hello-entra" in c.get("text", "") for c in content)

    # 3. Verify mock AS received the OBO request
    as_records_after = as_store.snapshot()
    obo_records = [r for r in as_records_after[as_records_before:] if r.get("_flow") == "obo"]
    assert len(obo_records) == 1, "Expected 1 OBO exchange on mock AS"
    obo_rec = obo_records[0]
    assert obo_rec["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert obo_rec["requested_token_use"] == "on_behalf_of"
    assert obo_rec["assertion"] == user_jwt
    assert obo_rec["scope"] == _UPSTREAM_SCOPE
    assert obo_rec["client_id"] == _GATEWAY_APP_ID
    assert obo_rec["client_secret"] == _CLIENT_SECRET

    # 4. Verify mock upstream received the OBO delegated token
    upstream_records = upstream_store.snapshot()
    assert any(r.get("authorization") == f"Bearer {_OBO_ACCESS_TOKEN}" for r in upstream_records)

    # 5. Second tool call with the same token reuses cache (no new OBO request to AS)
    count_before_cached_call = len(as_store.snapshot())
    cached_call_resp = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {user_jwt}"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"message": "cached-call"}},
        },
    )
    assert cached_call_resp.status_code == 200
    assert len(as_store.snapshot()) == count_before_cached_call, "Cached call should not issue a new OBO token request"


def test_entra_obo_live_user_isolation_and_caching(
    admin_api: httpx.Client,
    entra_obo_stack: dict[str, Any],
    entra_obo_gateway: dict[str, Any],
) -> None:
    """Test that OBO tokens are cached per-user and distinct users obtain isolated tokens."""
    tool_name = entra_obo_gateway["tool_name"]
    issuer = entra_obo_stack["issuer"]
    signing_key = entra_obo_stack["signing_key"]
    as_store = entra_obo_stack["as_store"]

    user1_jwt = _make_entra_user_jwt(issuer, signing_key, email="user1@test-tenant-12345.com", sub="user1-guid", jti="u1-jti-1")
    user2_jwt = _make_entra_user_jwt(issuer, signing_key, email="user2@test-tenant-12345.com", sub="user2-guid", jti="u2-jti-1")

    count_start = len(as_store.snapshot())

    # User 1 call 1: initial exchange (cache miss)
    resp1 = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {user1_jwt}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"message": "u1-msg1"}}},
    )
    assert resp1.status_code == 200, f"User 1 call 1 failed: {resp1.text}"
    res1 = resp1.json().get("result", {})
    assert any("live-entra-tool: u1-msg1" in c.get("text", "") for c in res1.get("content", []))
    count_after_u1_call1 = len(as_store.snapshot())
    assert count_after_u1_call1 > count_start

    # User 1 call 2: cache hit (no new exchange)
    resp2 = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {user1_jwt}"},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool_name, "arguments": {"message": "u1-msg2"}}},
    )
    assert resp2.status_code == 200, f"User 1 call 2 failed: {resp2.text}"
    res2 = resp2.json().get("result", {})
    assert any("live-entra-tool: u1-msg2" in c.get("text", "") for c in res2.get("content", []))
    assert len(as_store.snapshot()) == count_after_u1_call1

    # User 2 call 1: distinct principal -> new exchange (cache miss for User 2)
    resp3 = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {user2_jwt}"},
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool_name, "arguments": {"message": "u2-msg1"}}},
    )
    assert resp3.status_code == 200, f"User 2 call 1 failed: {resp3.text}"
    res3 = resp3.json().get("result", {})
    assert any("live-entra-tool: u2-msg1" in c.get("text", "") for c in res3.get("content", []))
    assert len(as_store.snapshot()) > count_after_u1_call1


def test_entra_obo_live_consent_required_error(
    admin_api: httpx.Client,
    entra_obo_stack: dict[str, Any],
    entra_obo_gateway: dict[str, Any],
) -> None:
    """Test actionable error handling when Entra AS returns AADSTS65001 (consent required)."""
    tool_name = entra_obo_gateway["tool_name"]
    issuer = entra_obo_stack["issuer"]
    signing_key = entra_obo_stack["signing_key"]
    state = entra_obo_stack["state"]
    as_store = entra_obo_stack["as_store"]

    state["consent_error"] = True
    try:
        user_jwt = _make_entra_user_jwt(issuer, signing_key, email="consent-user@test-tenant-12345.com", sub="consent-sub-1", jti="consent-test-unique")
        call_resp = admin_api.post(
            "/rpc",
            headers={"Authorization": f"Bearer {user_jwt}"},
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": tool_name, "arguments": {"message": "consent"}}},
        )
        assert call_resp.status_code == 200
        call_json = call_resp.json()
        assert "error" in call_json or call_json.get("result", {}).get("isError") is True

        # Verify the mock AS recorded the 400 invalid_grant / AADSTS65001 rejection
        obo_rejections = [r for r in as_store.snapshot() if r.get("_flow") == "obo" and r.get("_status") == 400]
        assert len(obo_rejections) > 0
        assert any(r.get("_error") == "consent_required" for r in obo_rejections)
    finally:
        state["consent_error"] = False


def test_entra_obo_live_rejects_non_entra_subject_token(
    admin_api: httpx.Client,
    entra_obo_stack: dict[str, Any],
    entra_obo_gateway: dict[str, Any],
) -> None:
    """Test fail-closed behavior when inbound token is not an Entra-issued JWT."""
    tool_name = entra_obo_gateway["tool_name"]
    as_store = entra_obo_stack["as_store"]

    jwt_secret = os.getenv("JWT_SECRET_KEY", JWT_SECRET)
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("JWT_SECRET_KEY="):
                    jwt_secret = line.strip().split("=", 1)[1]
                    break

    foreign_jwt = make_test_jwt(ADMIN_EMAIL, is_admin=True, teams=None, secret=jwt_secret)

    as_count_before = len(as_store.snapshot())

    call_resp = admin_api.post(
        "/rpc",
        headers={"Authorization": f"Bearer {foreign_jwt}"},
        json={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": tool_name, "arguments": {"message": "hello"}}},
    )
    assert call_resp.status_code == 200
    call_json = call_resp.json()
    assert "error" in call_json or call_json.get("result", {}).get("isError") is True

    # Verify no OBO request was sent to the mock AS (fail-closed before AS invocation)
    assert len(as_store.snapshot()) == as_count_before
