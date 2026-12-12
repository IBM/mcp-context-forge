# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_dns_pinning_live.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box regression for outbound DNS pinning at connection time against an isolated
running gateway.

Each test boots its own gateway subprocess (uvicorn, SQLite, no Redis) with SSRF
protection on. A launcher replaces ``socket.getaddrinfo`` in that subprocess with a
resolver that reads a JSON file, so a test can make ``rebind.test`` resolve to a
reachable upstream at registration and to a blocked address afterwards (DNS rebinding).
The blocked address is the IPv6 loopback, which the policy blocks through
``SSRF_BLOCKED_NETWORKS``. A recording server listens there, so a gateway that dials
the rebound address leaves a visible request. No Docker stack is required.

Covered behaviours:

1. A literal metadata address is refused at registration, test-connection and handshake.
2. A hostname that re-resolves to a blocked address is refused for ``POST /prompts/{id}``
   and ``GET /resources/{id}``, and the blocked address receives no request.
3. The same calls succeed while, and once again after, the hostname resolves to the reachable upstream.
"""

from __future__ import annotations

# Standard
from collections.abc import Generator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import textwrap
import threading
import time
from typing import cast

# Third-Party
import httpx
from mcp.server.mcpserver import MCPServer
import pytest
import uvicorn

# First-Party
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
_REBIND_HOST = "rebind.test"
_REACHABLE_IP = "127.0.0.1"
_BLOCKED_IP = "::1"
_RESOURCE_URI = "test://dns-pinning/note"

_LAUNCHER = textwrap.dedent("""
    import json
    import os
    import socket
    import sys

    import uvicorn

    _real_getaddrinfo = socket.getaddrinfo


    def _getaddrinfo(host, *args, **kwargs):
        try:
            with open(os.environ["DNS_PINNING_TEST_MAP"], encoding="utf-8") as handle:
                mapped = json.load(handle).get(host)
        except (OSError, ValueError):
            mapped = None
        if not mapped:
            return _real_getaddrinfo(host, *args, **kwargs)
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0)) if ":" in ip else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
            for ip in mapped
        ]


    socket.getaddrinfo = _getaddrinfo
    uvicorn.run("mcpgateway.main:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
    """)

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    """Reserve and return one free TCP port on 127.0.0.1.

    Returns:
        int: A free TCP port number.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return cast(tuple[str, int], listener.getsockname())[1]


def _base_env(tmp_path: Path, signing_key: str, encryption_secret: str) -> dict[str, str]:
    """Return the environment for an isolated gateway subprocess.

    SSRF protection is on and loopback is allowed so the upstream on 127.0.0.1 is
    reachable, while the IPv6 loopback stays blocked through ``SSRF_BLOCKED_NETWORKS``.

    Args:
        tmp_path: Temporary directory for the SQLite database, log file and DNS map.
        signing_key: JWT signing key injected into the subprocess environment.
        encryption_secret: Encryption secret injected into the subprocess environment.

    Returns:
        dict[str, str]: Environment mapping for the subprocess.
    """
    return {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), *[str(Path(p).resolve()) for p in os.getenv("PYTHONPATH", "").split(os.pathsep) if p]]),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'gateway.db'}",
        "DNS_PINNING_TEST_MAP": str(tmp_path / "dns.json"),
        "CACHE_TYPE": "memory",
        "REDIS_URL": "",
        "JWT_SECRET_KEY": signing_key,
        "AUTH_ENCRYPTION_SECRET": encryption_secret,
        "PLATFORM_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "DEFAULT_USER_PASSWORD": secrets.token_urlsafe(32),
        "PLATFORM_ADMIN_EMAIL": "admin@example.com",
        "AUTH_REQUIRED": "true",
        "REQUIRE_USER_IN_DB": "false",
        "MCPGATEWAY_ADMIN_API_ENABLED": "true",
        "MCPGATEWAY_UI_ENABLED": "false",
        "MCPGATEWAY_A2A_ENABLED": "false",
        "SSRF_PROTECTION_ENABLED": "true",
        "SSRF_ALLOW_LOCALHOST": "true",
        "SSRF_ALLOW_PRIVATE_NETWORKS": "false",
        "SSRF_BLOCKED_NETWORKS": json.dumps([f"{_BLOCKED_IP}/128"]),
        "SSRF_BLOCKED_HOSTS": "[]",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }


def _wait_for_gateway(client: httpx.Client, process: subprocess.Popen, log_path: Path, deadline_seconds: float = 60.0) -> None:  # type: ignore[type-arg]
    """Poll the gateway health endpoint until it responds 200 or the deadline passes.

    Args:
        client: HTTP client pointed at the gateway.
        process: Gateway subprocess handle used to detect crashes.
        log_path: Path to the subprocess log file, printed on timeout.
        deadline_seconds: Maximum seconds to wait before failing the test.

    Raises:
        AssertionError: If the subprocess exits before the gateway becomes healthy.
        pytest.fail: If the deadline expires without a healthy response.
    """
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        assert process.poll() is None, log_path.read_text(encoding="utf-8")[-5000:]
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    pytest.fail(f"Gateway startup timed out:\n{log_path.read_text(encoding='utf-8')[-5000:]}")


def _terminate(process: subprocess.Popen) -> None:  # type: ignore[type-arg]
    """Terminate and wait for a subprocess, force-killing if necessary.

    Args:
        process: Subprocess to terminate.
    """
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class _RecordingHandler(BaseHTTPRequestHandler):
    """Record every request that arrives — the gateway must never reach this server."""

    def _record(self) -> None:
        """Record the unexpected incoming request."""
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        cast("_RecordingServer", self.server).requests.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _record  # noqa: N815

    def log_message(self, format: str, *args: object) -> None:
        """Keep test HTTP server quiet."""


class _RecordingServer(ThreadingHTTPServer):
    """IPv6-loopback server that keeps the requests it received."""

    address_family = socket.AF_INET6

    def __init__(self, port: int = 0) -> None:
        """Bind the IPv6 loopback.

        Args:
            port: Port to bind, or 0 for any free port.
        """
        self.requests: list[tuple[str, str]] = []
        super().__init__((_BLOCKED_IP, port), _RecordingHandler)


def _bind_upstream_and_recorder() -> tuple[_RecordingServer, socket.socket]:
    """Bind a recording server on the IPv6 loopback and a socket on 127.0.0.1 with the same port.

    Returns:
        tuple[_RecordingServer, socket.socket]: The recorder and the bound upstream socket.
    """
    for _ in range(10):
        try:
            recorder = _RecordingServer()
        except OSError:
            pytest.skip("IPv6 loopback is not available")
        upstream_socket = socket.socket()
        try:
            upstream_socket.bind((_REACHABLE_IP, recorder.server_port))
        except OSError:
            upstream_socket.close()
            recorder.server_close()
            continue
        return recorder, upstream_socket
    pytest.skip("No port is free on both loopback families")


def _build_upstream() -> MCPServer:
    """Build a real MCP upstream with one tool, one prompt and one resource.

    Returns:
        MCPServer: The upstream server.
    """
    upstream = MCPServer("dns-pinning-upstream")

    @upstream.tool()
    def ping() -> str:
        """Return a fixed reply."""
        return "pong"

    @upstream.prompt()
    def greet(name: str) -> str:
        """Greet ``name``."""
        return f"hello {name}"

    @upstream.resource(_RESOURCE_URI)
    def note() -> str:
        """Return the note."""
        return "note-body"

    return upstream


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _GatewayStack:
    """Resources exposed by the isolated gateway fixture."""

    client: httpx.Client
    upstream_port: int
    recorder: _RecordingServer
    dns_map: Path

    @property
    def rebind_url(self) -> str:
        """URL of the upstream through the hostname the tests re-point.

        Returns:
            str: Streamable-HTTP URL of the upstream.
        """
        return f"http://{_REBIND_HOST}:{self.upstream_port}/mcp/"

    def resolve_to(self, address: str) -> None:
        """Make ``rebind.test`` resolve to ``address`` in the gateway subprocess.

        Args:
            address: IP address the hostname resolves to from now on.
        """
        self.dns_map.write_text(json.dumps({_REBIND_HOST: [address]}), encoding="utf-8")


@pytest.fixture
def gateway_stack(tmp_path: Path) -> Generator[_GatewayStack, None, None]:
    """Start a real MCP upstream, an IPv6 recording server and an isolated gateway.

    Args:
        tmp_path: Pytest-provided temporary directory.

    Yields:
        _GatewayStack: Shared resources for the test body.
    """
    recorder, upstream_socket = _bind_upstream_and_recorder()
    recorder_thread = threading.Thread(target=recorder.serve_forever, daemon=True)
    recorder_thread.start()
    # host=0.0.0.0 turns the SDK's Host-header allowlist off: requests carry Host: rebind.test.
    upstream_app = _build_upstream().streamable_http_app(host="0.0.0.0", stateless_http=True, json_response=True)  # nosec B104  # noqa: S104
    upstream = uvicorn.Server(uvicorn.Config(upstream_app, log_level="error"))
    upstream_thread = threading.Thread(target=upstream.run, kwargs={"sockets": [upstream_socket]}, daemon=True)
    upstream_thread.start()

    gateway_port = _free_port()
    signing_key = secrets.token_urlsafe(48)
    encryption_secret = secrets.token_urlsafe(48)
    env = _base_env(tmp_path, signing_key, encryption_secret)
    launcher = tmp_path / "launch_gateway.py"
    launcher.write_text(_LAUNCHER, encoding="utf-8")
    dns_map = tmp_path / "dns.json"
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key)
    log_path = tmp_path / "gateway.log"

    with log_path.open("w") as log_file:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, str(launcher), str(gateway_port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        client = httpx.Client(base_url=f"http://127.0.0.1:{gateway_port}", headers=make_auth_headers(token), timeout=30, trust_env=False, follow_redirects=False)
        try:
            deadline = time.monotonic() + 10
            while not upstream.started and upstream_thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert upstream.started, "MCP upstream failed to start"
            stack = _GatewayStack(client=client, upstream_port=upstream_socket.getsockname()[1], recorder=recorder, dns_map=dns_map)
            stack.resolve_to(_REACHABLE_IP)
            _wait_for_gateway(client, process, log_path)
            yield stack
        finally:
            client.close()
            _terminate(process)
            upstream.should_exit = True
            upstream_thread.join(timeout=10)
            recorder.shutdown()
            recorder.server_close()
            recorder_thread.join(timeout=5)


def _register_rebind_gateway(stack: _GatewayStack) -> tuple[str, str, str]:
    """Register the upstream through ``rebind.test`` and return its resource and prompt IDs.

    Args:
        stack: Isolated gateway fixture.

    Returns:
        tuple[str, str, str]: Gateway ID, resource ID and prompt ID.
    """
    response = stack.client.post("/gateways", json={"name": "rebind", "url": stack.rebind_url, "transport": "STREAMABLEHTTP"})
    assert response.status_code in (200, 201), response.text
    gateway_id = response.json()["id"]
    resources = [item for item in stack.client.get("/resources", params={"gateway_id": gateway_id}).json() if item.get("gatewayId") == gateway_id]
    prompts = [item for item in stack.client.get("/prompts", params={"gateway_id": gateway_id}).json() if item.get("gatewayId") == gateway_id]
    assert [item["uri"] for item in resources] == [_RESOURCE_URI]
    assert len(prompts) == 1
    return gateway_id, resources[0]["id"], prompts[0]["id"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
def test_registration_refuses_a_literal_metadata_address(gateway_stack: _GatewayStack, transport: str) -> None:
    """Registration of 169.254.169.254, the cloud metadata address, fails with a URL-policy error.

    Args:
        gateway_stack: Isolated gateway fixture.
        transport: MCP transport to register with.
    """
    response = gateway_stack.client.post("/gateways", json={"name": f"metadata-{transport.lower()}", "url": "http://169.254.169.254/mcp", "transport": transport})

    assert response.status_code in (400, 422), response.text
    assert "blocked" in response.text.lower()
    assert gateway_stack.recorder.requests == []


def test_test_connection_refuses_a_literal_metadata_address(gateway_stack: _GatewayStack) -> None:
    """POST /v1/mcp-servers/test reports a failure for the metadata address.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    response = gateway_stack.client.post("/v1/mcp-servers/test", json={"base_url": "http://169.254.169.254/mcp", "method": "GET", "path": ""})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["statusCode"] >= 400, body
    assert gateway_stack.recorder.requests == []


def test_handshake_refuses_a_literal_metadata_address(gateway_stack: _GatewayStack) -> None:
    """POST /v1/mcp-servers/test-handshake fails for the metadata address.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    response = gateway_stack.client.post("/v1/mcp-servers/test-handshake", json={"base_url": "http://169.254.169.254/mcp"})

    assert response.status_code == 200, response.text
    assert response.json()["success"] is False
    assert gateway_stack.recorder.requests == []


def test_registration_and_reads_succeed_while_the_hostname_resolves_to_the_upstream(gateway_stack: _GatewayStack) -> None:
    """Pinning does not break the happy path: the registered upstream serves its prompt and resource.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    _, resource_id, prompt_id = _register_rebind_gateway(gateway_stack)

    resource = gateway_stack.client.get(f"/resources/{resource_id}")
    prompt = gateway_stack.client.post(f"/prompts/{prompt_id}", json={"name": "world"})

    assert resource.status_code == 200, resource.text
    assert "note-body" in resource.text
    assert prompt.status_code == 200, prompt.text
    assert "hello world" in prompt.text
    assert gateway_stack.recorder.requests == []


def test_prompt_and_resource_refuse_a_rebound_hostname(gateway_stack: _GatewayStack) -> None:
    """A hostname that re-resolves to a blocked address is refused, and the blocked address receives nothing.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    _, resource_id, prompt_id = _register_rebind_gateway(gateway_stack)

    gateway_stack.resolve_to(_BLOCKED_IP)
    resource = gateway_stack.client.get(f"/resources/{resource_id}")
    prompt = gateway_stack.client.post(f"/prompts/{prompt_id}", json={"name": "world"})

    assert resource.status_code >= 400, resource.text
    assert prompt.status_code >= 400, prompt.text
    assert "note-body" not in resource.text
    assert "hello world" not in prompt.text
    assert gateway_stack.recorder.requests == [], "gateway must never dial the rebound address"

    gateway_stack.resolve_to(_REACHABLE_IP)
    assert gateway_stack.client.get(f"/resources/{resource_id}").status_code == 200
    assert gateway_stack.client.post(f"/prompts/{prompt_id}", json={"name": "world"}).status_code == 200
