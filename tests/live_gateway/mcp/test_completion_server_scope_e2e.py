# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_completion_server_scope_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that ``completion/complete`` honours the caller's virtual server.

The gateway runs as a subprocess with a private SQLite DB. The test registers two
virtual servers over HTTP, each with its own resource template, resource and prompt,
and asks for completions through ``/rpc`` and through ``/servers/{id}/mcp``.
A client on one server must neither list the other server's resource URIs nor
resolve the other server's prompts and templates.
"""

# Standard
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_PROTOCOL_VERSION = "2025-03-26"
OUT_OF_SCOPE_URI = "file:///other-server-secret-plan.txt"
IN_SCOPE_URI = "file:///s1-doc.txt"


def _free_port():
    """Return an ephemeral loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class _Gateway:
    """The running gateway and what the test registered on it."""

    def __init__(self, base_url, signing_key, admin):
        """Keep the connection details and an admin client."""
        self.base_url, self.signing_key, self.admin = base_url, signing_key, admin
        self.server_ids = {}

    def client(self, token):
        """Return a client that sends ``token``."""
        return httpx.Client(base_url=self.base_url, headers=make_auth_headers(token), timeout=15, trust_env=False)


def _create(admin, path, body):
    """POST ``body`` to ``path`` as admin and return the created record."""
    response = admin.post(path, json={**body, "visibility": "public"})
    assert response.status_code in (200, 201), f"{path}: {response.text}"
    return response.json()


def _register_server(admin, label):
    """Register a virtual server that holds one template, one resource and one prompt; return its ID."""
    template = _create(admin, "/resources", {"resource": {"uri": f"docs://{label}/{{name}}", "uri_template": f"docs://{label}/{{name}}", "name": f"{label}-template", "content": "t"}})
    doc_uri = IN_SCOPE_URI if label == "s1" else OUT_OF_SCOPE_URI
    doc = _create(admin, "/resources", {"resource": {"uri": doc_uri, "name": f"{label}-doc", "content": "d"}})
    prompt = _create(admin, "/prompts", {"prompt": {"name": f"{label}-prompt", "template": "{{ arg }}", "arguments": [{"name": "arg", "description": "arg", "required": False}]}})
    server = _create(admin, "/servers", {"server": {"name": f"{label}-server", "associated_resources": [str(template["id"]), str(doc["id"])], "associated_prompts": [str(prompt["id"])]}})
    return server["id"]


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    """Start a gateway with two virtual servers; yield a handle with their IDs."""
    tmp_path = tmp_path_factory.mktemp("completion-scope-gateway")
    port = _free_port()
    signing_key = secrets.token_urlsafe(48)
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
        "REQUIRE_USER_IN_DB": "false",
        "MCPGATEWAY_ADMIN_API_ENABLED": "true",
        "MCPGATEWAY_UI_ENABLED": "false",
        "PLUGINS_ENABLED": "false",
        "OBSERVABILITY_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    admin_token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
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
            base_url = f"http://127.0.0.1:{port}"
            with httpx.Client(base_url=base_url, headers=make_auth_headers(admin_token), timeout=15, trust_env=False) as admin:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-5000:]
                    try:
                        if admin.get("/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail(f"Gateway startup timed out: {log_path.read_text()[-5000:]}")

                handle = _Gateway(base_url, signing_key, admin)
                handle.server_ids = {label: _register_server(admin, label) for label in ("s1", "s2")}
                yield handle
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def _completion(ref, name, value=""):
    """Build ``completion/complete`` params for a resource template or a prompt."""
    return {"ref": ref, "argument": {"name": name, "value": value}}


def _template(label):
    """Return the resource template reference of one virtual server."""
    return {"type": "ref/resource", "uri": f"docs://{label}/{{name}}"}


def _prompt(label):
    """Return the prompt reference of one virtual server."""
    return {"type": "ref/prompt", "name": f"{label}-prompt"}


def _rpc(client, params):
    """Send ``completion/complete`` to ``/rpc`` and return the JSON-RPC body."""
    response = client.post("/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "completion/complete", "params": params})
    assert response.status_code == 200, response.text
    return response.json()


def _mcp(gateway, server_id, params):
    """Send ``completion/complete`` to ``/servers/{id}/mcp`` on a fresh session and return the JSON-RPC body."""
    return _mcp_at(gateway, f"/servers/{server_id}/mcp/", params)


def _mcp_at(gateway, path, params):
    """Send ``completion/complete`` to the streamable HTTP endpoint at ``path`` on a fresh session and return the JSON-RPC body."""
    headers = {**gateway.admin.headers, "Accept": "application/json, text/event-stream", "Content-Type": "application/json", "mcp-protocol-version": MCP_PROTOCOL_VERSION}
    url = f"{gateway.base_url}{path}"
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "scope-e2e", "version": "1"}}}
    opened = httpx.post(url, headers=headers, json=init, timeout=20)
    opened.raise_for_status()
    if session_id := opened.headers.get("mcp-session-id"):
        headers["mcp-session-id"] = session_id
        httpx.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, timeout=20)
    response = httpx.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "completion/complete", "params": params}, timeout=20)
    response.raise_for_status()
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line.removeprefix("data:").strip() for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])
    return response.json()


def _values(body):
    """Return the completion values of a successful JSON-RPC body."""
    assert "error" not in body, body
    return body["result"]["completion"]["values"]


def _assert_not_found(body, what):
    """Assert that the JSON-RPC body is an error that names ``what`` as not found."""
    assert "error" in body, body
    assert what in body["error"]["message"], body


# --- /rpc with an explicit server_id ---------------------------------------------------------


def test_rpc_uri_listing_is_limited_to_the_named_server(gateway):
    """Naming S1 lists the S1 resource and not the S2 resource."""
    params = {**_completion(_template("s1"), "name", "file:///"), "server_id": gateway.server_ids["s1"]}

    assert _values(_rpc(gateway.admin, params)) == [IN_SCOPE_URI]


def test_rpc_without_a_server_keeps_the_gateway_wide_listing(gateway):
    """A request with no server scope still lists every visible resource."""
    assert sorted(_values(_rpc(gateway.admin, _completion(_template("s1"), "name", "file:///")))) == [OUT_OF_SCOPE_URI, IN_SCOPE_URI]


def test_rpc_template_of_another_server_is_not_found(gateway):
    """Naming S1 cannot resolve the template that only S2 holds."""
    params = {**_completion(_template("s2"), "name"), "server_id": gateway.server_ids["s1"]}

    _assert_not_found(_rpc(gateway.admin, params), "Resource template not found")


def test_rpc_prompt_of_another_server_is_not_found_and_own_prompt_is_found(gateway):
    """Naming S1 finds the S1 prompt and cannot find the S2 prompt."""
    own = {**_completion(_prompt("s1"), "arg"), "server_id": gateway.server_ids["s1"]}
    other = {**_completion(_prompt("s2"), "arg"), "server_id": gateway.server_ids["s1"]}

    # A prompt that REST creates has no enum, so the lookup succeeds and the argument lookup then fails. That error proves the S1 prompt was found.
    assert _rpc(gateway.admin, own)["error"]["message"] == "Argument not found: arg"
    _assert_not_found(_rpc(gateway.admin, other), "Prompt not found")


# --- /rpc with a server-scoped API token (server_id injected from the token) -------------------


def test_server_scoped_token_is_limited_to_its_server_without_naming_it(gateway):
    """A token scoped to S1 gets S1 results although the request carries no server_id."""
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, scopes={"server_id": gateway.server_ids["s1"]}, secret=gateway.signing_key, algorithm="HS256")
    with gateway.client(token) as scoped:
        assert _values(_rpc(scoped, _completion(_template("s1"), "name", "file:///"))) == [IN_SCOPE_URI]
        _assert_not_found(_rpc(scoped, _completion(_prompt("s2"), "arg")), "Prompt not found")
        _assert_not_found(_rpc(scoped, _completion(_template("s2"), "name")), "Resource template not found")


# --- /servers/{id}/mcp -----------------------------------------------------------------------


def test_streamable_http_uri_listing_is_limited_to_the_connected_server(gateway):
    """A session on S1 lists only the S1 resource."""
    assert _values(_mcp(gateway, gateway.server_ids["s1"], _completion(_template("s1"), "name", "file:///"))) == [IN_SCOPE_URI]


def test_streamable_http_prompt_and_template_of_another_server_are_not_found(gateway):
    """A session on S1 cannot resolve the S2 prompt or the S2 template."""
    _assert_not_found(_mcp(gateway, gateway.server_ids["s1"], _completion(_prompt("s2"), "arg")), "Prompt not found")
    _assert_not_found(_mcp(gateway, gateway.server_ids["s1"], _completion(_template("s2"), "name")), "Resource template not found")


def test_server_scoped_token_cannot_name_another_server(gateway):
    """A token scoped to S1 is denied with 403 when the request names S2."""
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, scopes={"server_id": gateway.server_ids["s1"]}, secret=gateway.signing_key, algorithm="HS256")
    params = {**_completion(_template("s2"), "name", "file:///"), "server_id": gateway.server_ids["s2"]}
    with gateway.client(token) as scoped:
        response = scoped.post("/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "completion/complete", "params": params})

    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == -32003


def test_unknown_server_is_reported_as_not_found(gateway):
    """Naming a server that does not exist returns "Server not found", as tools/call does."""
    params = {**_completion(_template("s1"), "name", "file:///"), "server_id": "ffffffffffffffffffffffffffffffff"}

    body = _rpc(gateway.admin, params)

    assert body["error"]["code"] == -32002, body
    assert "Server not found" in body["error"]["message"]


# --- global /mcp (no server in the path) keeps its gateway-wide behavior -----------------------


def test_global_mcp_completion_stays_gateway_wide(gateway):
    """Without a server in the path, completion still finds every visible resource, prompt and template."""
    listing = _mcp_at(gateway, "/mcp/", _completion(_template("s1"), "name", "file:///"))
    assert sorted(_values(listing)) == [OUT_OF_SCOPE_URI, IN_SCOPE_URI]

    other_template = _mcp_at(gateway, "/mcp/", _completion(_template("s2"), "name", "file:///"))
    assert "error" not in other_template, other_template

    other_prompt = _mcp_at(gateway, "/mcp/", _completion(_prompt("s2"), "arg"))
    assert other_prompt["error"]["message"] == "Argument not found: arg"
