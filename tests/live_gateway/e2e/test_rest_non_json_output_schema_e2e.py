# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_rest_non_json_output_schema_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check for a REST tool that declares an outputSchema against an
isolated gateway with a fixed REST_RESPONSE_TEXT_MAX_LENGTH.

Starts a private gateway subprocess, registers a REST tool pointing at a
local HTTP server, adds the tool to a virtual server, and calls it over the
server's MCP transport or public RPC endpoint. It covers these scenarios:

- An invalid (unterminated) JSON body longer than the configured limit
  reports a parse error truncated to that exact limit, not a generic
  output-validation failure.
- A valid JSON body longer than the configured limit still validates and
  returns structured content: the limit only bounds the echoed error text,
  never a successful parse.
- An allowlist forwards an unrelated header and excludes gateway authentication.
- Public RPC preserves separate upstream authorization under custom gateway authentication.
- Public RPC rejects unauthenticated, wrong-team, and read-only callers before upstream dispatch.
"""

from __future__ import annotations

# Standard
import base64
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import NamedTuple

# Third-Party
import httpx
import pytest

# First-Party
from tests.helpers.auth import make_auth_headers, make_test_jwt, make_test_password
from tests.live_gateway.plugins._helpers import create_virtual_server, initialize_session, mcp_headers, result_text

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]

# The gateway subprocess pins REST_RESPONSE_TEXT_MAX_LENGTH to this value, so
# both bodies below (longer than the limit) exercise the same truncation path.
_MAX_LENGTH = 2000
_CUSTOM_AUTH_HEADER = "X-Test-Gateway-Authorization"
_PROBE_HEADER = "X-Auth-Boundary-Probe"
_UPSTREAM_ALIAS = "X-Upstream-Authorization"
_SYNTHETIC_UPSTREAM_AUTH = "Synthetic loopback-only"

# Invalid, truncated JSON: an unterminated string inside a "results" array.
_TRUNCATED_BODY = ('{"results": ["' + "x" * 6000).encode()

# Valid JSON, also longer than _MAX_LENGTH: proves the limit only bounds the
# echoed error text and never blocks a successful parse of a large body.
_LARGE_VALID_BODY = json.dumps({"results": ["x" * 6000]}).encode()


# Not valid UTF-8, so a lossy text decode would destroy it.
_BINARY_BODY = bytes(range(256))


class _RecordingHandler(BaseHTTPRequestHandler):
    """Serve a fixed body, recording each request before responding.

    Subclasses set ``body`` and override ``content_type`` as needed. Recording
    happens first so a test can rely on ``requests`` the instant its response
    has been read, with no window where the response beat the recording.
    """

    requests: list = []
    body: bytes = b""
    content_type: str = "application/json"

    def do_GET(self):
        """Record the request, then return 200 with the configured body."""
        self.requests.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Type", self.content_type)
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format, *args):
        """Keep the fixture HTTP server quiet."""


class _TruncatedJSONHandler(_RecordingHandler):
    """Serve a truncated JSON body for the schema-tool parse-error probe."""

    requests: list = []
    body = _TRUNCATED_BODY


class _LargeValidJSONHandler(_RecordingHandler):
    """Serve a large but valid JSON body for the schema-tool size-boundary probe."""

    requests: list = []
    body = _LARGE_VALID_BODY


class _AuthObservation(NamedTuple):
    """Record only header presence and whether upstream authorization matches."""

    authorization_present: bool
    custom_auth_present: bool
    upstream_alias_present: bool
    upstream_auth_matches: bool
    probe_present: bool


class _AuthBoundaryHandler(_RecordingHandler):
    """Record header observations at the local upstream."""

    requests: list = []
    observations: list[_AuthObservation] = []
    body = b'{"results": []}'

    def do_GET(self):
        """Record header presence and return a valid response."""
        self.observations.append(
            _AuthObservation(
                authorization_present="Authorization" in self.headers,
                custom_auth_present=_CUSTOM_AUTH_HEADER in self.headers,
                upstream_alias_present=_UPSTREAM_ALIAS in self.headers,
                upstream_auth_matches=self.headers.get("Authorization") == _SYNTHETIC_UPSTREAM_AUTH,
                probe_present=_PROBE_HEADER in self.headers,
            )
        )
        super().do_GET()


class _IsolatedGateway(NamedTuple):
    """Keep API clients and synthetic token creation scoped to one gateway."""

    client: httpx.Client
    token: str
    signing_key: str


@pytest.fixture
def isolated_gateway(tmp_path, request):
    """Start a private, unauthenticated-plugin gateway subprocess for this test.

    Yields:
        The authenticated client, admin bearer token, and test signing key.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    signing_key = secrets.token_urlsafe(48)
    auth_header = getattr(request, "param", "Authorization")
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), *[str(Path(path).resolve()) for path in os.getenv("PYTHONPATH", "").split(os.pathsep) if path]]),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'gateway.db'}",
        "CACHE_TYPE": "memory",
        "REDIS_URL": "",
        "JWT_SECRET_KEY": signing_key,
        "AUTH_ENCRYPTION_SECRET": secrets.token_urlsafe(48),
        "PLATFORM_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "DEFAULT_USER_PASSWORD": secrets.token_urlsafe(32),
        "PLATFORM_ADMIN_EMAIL": "admin@example.com",
        "AUTH_REQUIRED": "true",
        "AUTH_HEADER_NAME": auth_header,
        "ENABLE_HEADER_PASSTHROUGH": "true",
        "ENABLE_OVERWRITE_BASE_HEADERS": "true",
        "DEFAULT_PASSTHROUGH_HEADERS": json.dumps(sorted({auth_header, "Authorization", _UPSTREAM_ALIAS, _PROBE_HEADER})),
        "REQUIRE_USER_IN_DB": "false",
        "MCPGATEWAY_ADMIN_API_ENABLED": "true",
        "MCPGATEWAY_UI_ENABLED": "false",
        "MCPGATEWAY_A2A_ENABLED": "false",
        "SSRF_ALLOW_LOCALHOST": "true",
        "PLUGINS_ENABLED": "false",
        "REST_RESPONSE_TEXT_MAX_LENGTH": str(_MAX_LENGTH),
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
    log_path = tmp_path / "gateway.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={auth_header: f"Bearer {token}"}, timeout=15, trust_env=False) as client:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-5000:]
                    try:
                        if client.get("/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(f"Gateway startup timed out: {log_path.read_text()[-5000:]}")
                yield _IsolatedGateway(client, token, signing_key)
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@contextlib.contextmanager
def _registered_schema_tool(client, handler_cls, *, tool_name, auth_type=None, team_id=None, with_output_schema=True, response_filter=None):
    """Register a REST tool backed by the local HTTP handler.

    Yield the registered tool. Delete the tool and stop the upstream on exit.
    """
    handler_cls.requests.clear()
    if handler_cls is _AuthBoundaryHandler:
        handler_cls.observations.clear()
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    tool_id = None
    try:
        response = client.post(
            "/tools",
            json={
                "tool": {
                    "name": tool_name,
                    "description": "outputSchema size-boundary probe",
                    "integration_type": "REST",
                    "url": f"http://127.0.0.1:{upstream.server_port}/probe",
                    "request_type": "GET",
                    "visibility": "team" if team_id else "public",
                    **({"auth": {"auth_type": auth_type}} if auth_type is not None else {}),
                    **({"jsonpath_filter": response_filter} if response_filter else {}),
                    **(
                        {
                            "outputSchema": {
                                "type": "object",
                                "properties": {"results": {"type": "array"}},
                                "required": ["results"],
                            }
                        }
                        if with_output_schema
                        else {}
                    ),
                },
                "team_id": team_id,
            },
        )
        assert response.status_code == 200, response.text
        tool = response.json()
        tool_id = tool["id"]
        yield tool
    finally:
        try:
            if tool_id:
                client.delete(f"/tools/{tool_id}")
        finally:
            upstream.shutdown()
            upstream.server_close()
            worker.join(timeout=5)


def _tool_call_payload(tool_name):
    """Build a request to invoke the fixture tool."""
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {}}}


@contextlib.contextmanager
def _call_schema_tool(client, token, handler_cls, *, tool_name, auth_type=None, call_headers=None, with_output_schema=True, response_filter=None):
    """Invoke a registered REST tool through a temporary virtual server."""
    with _registered_schema_tool(client, handler_cls, tool_name=tool_name, auth_type=auth_type, with_output_schema=with_output_schema, response_filter=response_filter) as tool:
        server_id = create_virtual_server(client, name=f"{tool_name}_server", tool_ids=[tool["id"]])
        try:
            session_id = initialize_session(client, server_id=server_id, token=token)
            response = client.post(f"/servers/{server_id}/mcp/", headers={**mcp_headers(token, session_id=session_id), **(call_headers or {})}, json=_tool_call_payload(tool["name"]))
            assert response.status_code == 200, response.text
            payload = response.json()
            assert "result" in payload, payload
            assert handler_cls.requests == [("GET", "/probe")], handler_cls.requests
            yield response, payload["result"], tool["id"]
        finally:
            client.delete(f"/servers/{server_id}")


def test_non_json_body_with_output_schema_reports_parse_error(isolated_gateway):
    """An invalid, truncated JSON body on a schema tool reports a bounded parse error."""
    client, token, _ = isolated_gateway
    body_len = len(_TRUNCATED_BODY)
    expected_echo = _TRUNCATED_BODY.decode()[:_MAX_LENGTH]
    with _call_schema_tool(client, token, _TruncatedJSONHandler, tool_name="rest_non_json_output_schema_probe") as (call_response, result, _):
        text = result_text(result)

        assert result["isError"] is True
        assert "Output validation error" not in call_response.text
        assert f"Showing the first {_MAX_LENGTH} of {body_len} characters" in text
        # The echoed body is exactly the configured limit, not the full 6000-x body.
        assert text.endswith(expected_echo)
        assert "x" * 6000 not in text


@pytest.mark.parametrize("content_type", ["image/jpeg", "audio/mpeg", "application/pdf", "application/octet-stream"])
def test_binary_body_without_output_schema_returns_mcp_content(isolated_gateway, content_type):
    """A binary body reaches the caller byte for byte, as a blob with its declared type."""
    client, token, _ = isolated_gateway
    handler_cls = type("_BinaryHandler", (_RecordingHandler,), {"requests": [], "body": _BINARY_BODY, "content_type": content_type})
    tool_name = f"rest_binary_{content_type.replace('/', '_').replace('-', '_')}_probe"
    with _call_schema_tool(client, token, handler_cls, tool_name=tool_name, with_output_schema=False) as (call_response, result, _):
        assert result.get("isError") is not True, call_response.text
        (block,) = result["content"]
        assert block["type"] == "resource"
        assert block["resource"]["mimeType"] == content_type
        assert base64.b64decode(block["resource"]["blob"]) == _BINARY_BODY


def test_binary_body_with_response_filter_returns_error(isolated_gateway):
    """A response filter cannot apply to a binary body, so the call returns an error and no bytes."""
    client, token, _ = isolated_gateway
    handler_cls = type("_BinaryHandler", (_RecordingHandler,), {"requests": [], "body": _BINARY_BODY, "content_type": "image/png"})
    with _call_schema_tool(client, token, handler_cls, tool_name="rest_binary_filter_probe", with_output_schema=False, response_filter="response.id") as (call_response, result, _):
        assert result["isError"] is True, call_response.text
        assert all(block["type"] == "text" for block in result["content"])
        assert "cannot apply to a binary response" in result_text(result)


def test_large_valid_json_with_output_schema_succeeds(isolated_gateway):
    """A valid JSON body longer than the limit still validates and returns structured content."""
    client, token, _ = isolated_gateway
    with _call_schema_tool(client, token, _LargeValidJSONHandler, tool_name="rest_large_valid_output_schema_probe") as (call_response, result, _):
        assert result.get("isError") is not True, call_response.text
        assert result.get("structuredContent") == {"results": ["x" * 6000]}


def test_rest_tool_excludes_gateway_authentication(isolated_gateway, tmp_path):
    """Normalize new tools and exclude gateway authentication from upstream calls."""
    client, token, _ = isolated_gateway
    tool_name = "rest_auth_boundary_probe"
    with _call_schema_tool(client, token, _AuthBoundaryHandler, tool_name=tool_name, auth_type="NoNe", call_headers={_PROBE_HEADER: "present"}) as (_, result, tool_id):
        assert result.get("isError") is not True
        assert _AuthBoundaryHandler.observations == [_AuthObservation(False, False, False, False, True)]
        response = client.get(f"/tools/{tool_id}")
        assert response.status_code == 200
        assert response.json()["auth"] is None
        # The read model hides how the database stores a tool without auth.
        with contextlib.closing(sqlite3.connect(tmp_path / "gateway.db")) as connection:
            assert connection.execute("SELECT auth_type FROM tools WHERE id = ?", (tool_id,)).fetchone() == ("",)


@pytest.mark.parametrize(
    ("isolated_gateway", "legacy_tool", "explicit_upstream_auth"),
    [("Authorization", False, True), (_CUSTOM_AUTH_HEADER, False, True), ("Authorization", True, False)],
    indirect=["isolated_gateway"],
    ids=["default-auth-header", "custom-auth-header", "legacy-default-auth-header"],
)
def test_rpc_rest_tool_excludes_gateway_authentication(isolated_gateway, legacy_tool, explicit_upstream_auth, tmp_path):
    """Keep gateway authentication out of upstream RPC tool requests."""
    client = isolated_gateway.client
    with _registered_schema_tool(client, _AuthBoundaryHandler, tool_name="rpc_rest_auth_boundary", auth_type="NoNe") as tool:
        if legacy_tool:
            # Current API writes normalize this value. Seed an existing row for the runtime check.
            with contextlib.closing(sqlite3.connect(tmp_path / "gateway.db")) as connection, connection:
                cursor = connection.execute("UPDATE tools SET auth_type = ? WHERE id = ?", ("none", tool["id"]))
                assert cursor.rowcount == 1
        headers = {_PROBE_HEADER: "present"}
        if explicit_upstream_auth:
            headers[_UPSTREAM_ALIAS] = _SYNTHETIC_UPSTREAM_AUTH
        response = client.post("/rpc", headers=headers, json=_tool_call_payload(tool["name"]))
        assert response.status_code == 200
        result = response.json()["result"]
        assert result.get("isError") is not True
        assert result.get("structuredContent") == {"results": []}
        assert _AuthBoundaryHandler.requests == [("GET", "/probe")]
        assert _AuthBoundaryHandler.observations == [_AuthObservation(explicit_upstream_auth, False, False, explicit_upstream_auth, True)]


def _post_setup(client, path, body):
    """Create an isolated team, user, or role through the gateway API."""
    response = client.post(path, json=body)
    assert response.status_code in (200, 201), (path, response.status_code)
    return response


def test_rpc_rest_tool_denials_do_not_dispatch(isolated_gateway):
    """Deny unauthenticated, wrong-team, and read-only RPC callers before dispatch."""
    admin = isolated_gateway.client
    owner_team = _post_setup(admin, "/teams/", {"name": "rpc-owner-team", "visibility": "private"}).json()["id"]
    other_team = _post_setup(admin, "/teams/", {"name": "rpc-other-team", "visibility": "private"}).json()["id"]
    caller = "rpc-team-caller@example.com"
    _post_setup(
        admin,
        "/auth/email/admin/users",
        {"email": caller, "password": make_test_password(), "full_name": "RPC Team Caller", "is_admin": False, "is_active": True, "password_change_required": False},
    )
    role_id = _post_setup(admin, "/rbac/roles", {"name": "rpc-tool-caller", "scope": "team", "permissions": ["servers.use", "tools.read", "tools.execute"]}).json()["id"]
    for team_id in (owner_team, other_team):
        _post_setup(admin, f"/teams/{team_id}/members", {"email": caller, "role": "member"})
        _post_setup(admin, f"/rbac/users/{caller}/roles", {"role_id": role_id, "scope": "team", "scope_id": team_id})

    key = isolated_gateway.signing_key
    same_team = make_test_jwt(caller, teams=[owner_team], secret=key, algorithm="HS256")
    wrong_team = make_test_jwt(caller, teams=[other_team], secret=key, algorithm="HS256")
    read_only = make_test_jwt(caller, teams=[owner_team], secret=key, algorithm="HS256", scopes={"permissions": ["servers.use", "tools.read"]})

    with (
        _registered_schema_tool(admin, _AuthBoundaryHandler, tool_name="rpc_team_tool", team_id=owner_team) as tool,
        httpx.Client(base_url=admin.base_url, timeout=15, trust_env=False) as caller_client,
    ):
        payload = _tool_call_payload(tool["name"])
        response = caller_client.post("/rpc", json=payload)
        assert response.status_code == 401
        assert _AuthBoundaryHandler.requests == []

        response = caller_client.post("/rpc", headers=make_auth_headers(wrong_team), json=payload)
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601
        assert _AuthBoundaryHandler.requests == []

        response = caller_client.post("/rpc", headers=make_auth_headers(read_only), json=payload)
        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32003
        assert _AuthBoundaryHandler.requests == []

        response = caller_client.post("/rpc", headers=make_auth_headers(same_team, extra_headers={_PROBE_HEADER: "present"}), json=payload)
        assert response.status_code == 200
        assert response.json()["result"]["structuredContent"] == {"results": []}
        assert _AuthBoundaryHandler.requests == [("GET", "/probe")]
        assert _AuthBoundaryHandler.observations == [_AuthObservation(False, False, False, False, True)]
