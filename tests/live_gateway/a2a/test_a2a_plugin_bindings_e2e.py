# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_plugin_bindings_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that A2A agent plugin bindings apply when an agent is invoked (#7589).

The gateway boots with ``HeaderFilterPlugin`` loaded but disabled. A binding switches it on for one
team and one name. A loopback server plays the remote agent and reports the headers it receives.
"""

# Standard
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import uuid

# Third-Party
import httpx
import pytest
import yaml

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import _free_port, _REPO_ROOT

pytestmark = pytest.mark.e2e

SECRET_HEADER = "X-Binding-Probe"


class _Remote:
    """A remote agent that records the headers of its last call."""

    def __init__(self):
        self.port = _free_port()
        self.headers = {}
        remote = self

        class Handler(BaseHTTPRequestHandler):
            """Answer every JSON-RPC call and remember the request headers."""

            def do_POST(self):  # noqa: N802
                """Record headers and return a JSON-RPC result."""
                remote.headers = {key.lower(): value for key, value in self.headers.items()}
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                """Silence request logging."""

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def remote():
    """Run the recording remote agent on loopback."""
    server = _Remote()
    yield server
    server.server.shutdown()


def _plugin_config(tmp_path):
    """Write a config that loads HeaderFilterPlugin in disabled mode and return its path."""
    source = yaml.safe_load((_REPO_ROOT / "plugins" / "header_filter" / "config.yaml").read_text())
    for plugin in source["plugins"]:
        plugin["mode"] = "disabled"
    source["plugin_dirs"] = [str(_REPO_ROOT / "plugins" / "header_filter")]
    path = tmp_path / "plugins.yaml"
    path.write_text(yaml.safe_dump(source))
    return path


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    """Start an authenticated gateway with plugins on; yield its base URL and signing key."""
    tmp_path = tmp_path_factory.mktemp("a2a-plugin-bindings-gateway")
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
        "MCPGATEWAY_A2A_ENABLED": "true",
        "SSRF_ALLOW_LOCALHOST": "true",
        "PLUGINS_ENABLED": "true",
        "PLUGINS_CONFIG_FILE": str(_plugin_config(tmp_path)),
        "OBSERVABILITY_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    log_path = tmp_path / "gateway.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=_REPO_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 90
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False) as probe:
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-5000:]
                    try:
                        if probe.get("/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    time.sleep(0.2)
                else:
                    pytest.fail(f"Gateway startup timed out: {log_path.read_text()[-5000:]}")
            yield f"http://127.0.0.1:{port}", signing_key
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()


def _request(gateway, method, path, **kwargs):  # noqa: F811
    """Send one request to the gateway with an admin token."""
    base, key = gateway
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=key, algorithm="HS256")
    headers = {**make_auth_headers(token), **kwargs.pop("headers", {})}
    with httpx.Client(base_url=base, timeout=30, trust_env=False) as client:
        return client.request(method, path, headers=headers, **kwargs)


def _team(gateway):  # noqa: F811
    """Create a team and return its id."""
    created = _request(gateway, "POST", "/teams/", json={"name": f"bindings-{uuid.uuid4().hex[:8]}", "visibility": "private"})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _agent(gateway, remote, team_id, name):  # noqa: F811
    """Register a team agent that passes the probe header through."""
    body = {
        "name": name,
        "endpoint_url": f"http://127.0.0.1:{remote.port}/rpc",
        "agent_type": "generic",
        "protocol_version": "1.0",
        "passthrough_headers": [SECRET_HEADER],
    }
    created = _request(gateway, "POST", "/a2a", json={"agent": body, "visibility": "team", "team_id": team_id})
    assert created.status_code == 201, created.text


def _filter_binding(gateway, team_id, *, agent_name=None, tool_name=None):  # noqa: F811
    """Bind HeaderFilterPlugin in enforce mode so it removes the probe header."""
    config = {"filter_headers": [SECRET_HEADER], "log_filtered_headers": False}
    if agent_name is not None:
        response = _request(
            gateway,
            "POST",
            f"/v1/a2a-agents/plugin-bindings/?team_id={team_id}",
            json={"agent_name": agent_name, "plugin_id": "HeaderFilterPlugin", "mode": "enforce", "priority": 10, "config": config},
        )
    else:
        response = _request(
            gateway,
            "POST",
            "/v1/tools/plugin_bindings/",
            json={"teams": {team_id: {"policies": [{"tool_names": [tool_name], "plugin_id": "HeaderFilterPlugin", "mode": "enforce", "priority": 10, "config": config}]}}},
        )
    assert response.status_code == 200, response.text
    return response


def _invoke(gateway, remote, name):  # noqa: F811
    """Invoke the agent with the probe header and return the headers the remote saw."""
    remote.headers = {}
    response = _request(gateway, "POST", f"/a2a/{name}/invoke", json={"parameters": {"query": "hi"}}, headers={SECRET_HEADER: "leak-me"})
    assert response.status_code == 200, response.text
    return remote.headers


def test_agent_binding_runs_when_the_agent_is_invoked(gateway, remote):  # noqa: F811
    """A binding written for an agent applies on the next invocation of that agent."""
    team_id, name = _team(gateway), f"agent-{uuid.uuid4().hex[:8]}"
    _agent(gateway, remote, team_id, name)
    assert _invoke(gateway, remote, name).get(SECRET_HEADER.lower()) == "leak-me"

    _filter_binding(gateway, team_id, agent_name=name)

    assert SECRET_HEADER.lower() not in _invoke(gateway, remote, name)


def test_tool_binding_with_the_same_name_does_not_apply_to_the_agent(gateway, remote):  # noqa: F811
    """A tool binding for a tool called like the agent leaves the agent unfiltered."""
    team_id, name = _team(gateway), f"agent-{uuid.uuid4().hex[:8]}"
    _agent(gateway, remote, team_id, name)

    _filter_binding(gateway, team_id, tool_name=name)

    assert _invoke(gateway, remote, name).get(SECRET_HEADER.lower()) == "leak-me"


def test_wildcard_tool_binding_does_not_apply_to_the_agent(gateway, remote):  # noqa: F811
    """A team-wide tool binding leaves the agent unfiltered."""
    team_id, name = _team(gateway), f"agent-{uuid.uuid4().hex[:8]}"
    _agent(gateway, remote, team_id, name)

    _filter_binding(gateway, team_id, tool_name="*")

    assert _invoke(gateway, remote, name).get(SECRET_HEADER.lower()) == "leak-me"


def test_deleting_the_agent_binding_stops_the_policy(gateway, remote):  # noqa: F811
    """After the binding is deleted the next invocation passes the header again."""
    team_id, name = _team(gateway), f"agent-{uuid.uuid4().hex[:8]}"
    _agent(gateway, remote, team_id, name)
    binding = _filter_binding(gateway, team_id, agent_name=name).json()
    assert SECRET_HEADER.lower() not in _invoke(gateway, remote, name)

    deleted = _request(gateway, "DELETE", f"/v1/a2a-agents/plugin-bindings/{binding['id']}")
    assert deleted.status_code == 200, deleted.text

    assert _invoke(gateway, remote, name).get(SECRET_HEADER.lower()) == "leak-me"


def test_list_routes_filter_by_agent_name(gateway, remote):  # noqa: F811
    """The list route returns only the named agent's bindings."""
    team_id = _team(gateway)
    first, second = f"agent-{uuid.uuid4().hex[:8]}", f"agent-{uuid.uuid4().hex[:8]}"
    _filter_binding(gateway, team_id, agent_name=first)
    _filter_binding(gateway, team_id, agent_name=second)

    listed = _request(gateway, "GET", f"/v1/a2a-agents/plugin-bindings/{team_id}", params={"agent_name": first})

    assert listed.status_code == 200, listed.text
    assert [b["agentName"] for b in listed.json()["bindings"]] == [first]
