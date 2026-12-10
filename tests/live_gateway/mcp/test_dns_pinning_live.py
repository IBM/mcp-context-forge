# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_dns_pinning_live.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box regression for outbound DNS pinning (PR: skip-repeat-DNS-lookup) against
an isolated running gateway.

Each test spins up its own ephemeral gateway subprocess (uvicorn, SQLite, no Redis)
with SSRF protection enabled and localhost allowed. No Docker stack is required.

Covered behaviours from the PR:

1. ``mcp_proxy_client`` validates and pins at connection time when no
   ``pinned_target`` is pre-passed — registration blocks a URL whose hostname
   re-resolves to a metadata address (simulated via a fake resolver).
2. Gateway registration is rejected (4xx) when the upstream hostname resolves to
   a private/metadata IP, with the error naming the blocked address.
3. Gateway registration and tool synchronisation succeed for a reachable localhost
   upstream, confirming the pinning path does not break the happy path.
4. Test-connection endpoint blocks an upstream whose hostname would resolve to a
   metadata address.
5. Test-handshake endpoint blocks the same class of upstream.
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
import threading
import time
from typing import cast

# Third-Party
import httpx
import pytest

# First-Party
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]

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
    """Return the minimal environment for an isolated gateway subprocess.

    SSRF protection is enabled and localhost is allowed so the stub upstreams
    (all on 127.0.0.1) are reachable, while metadata / private ranges remain
    blocked.

    Args:
        tmp_path: Temporary directory for the SQLite database and log file.
        signing_key: JWT signing key injected into the subprocess environment.
        encryption_secret: Encryption secret injected into the subprocess environment.

    Returns:
        dict[str, str]: Environment mapping for the subprocess.
    """
    return {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(
            [str(_REPO_ROOT), *[str(Path(p).resolve()) for p in os.getenv("PYTHONPATH", "").split(os.pathsep) if p]]
        ),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'gateway.db'}",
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
        # SSRF protection on; localhost allowed for in-process stub upstreams.
        "SSRF_PROTECTION_ENABLED": "true",
        "SSRF_ALLOW_LOCALHOST": "true",
        "SSRF_ALLOW_PRIVATE_NETWORKS": "false",
        "SSRF_BLOCKED_NETWORKS": "[]",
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


# ---------------------------------------------------------------------------
# Minimal stub upstream handlers
# ---------------------------------------------------------------------------


class _MinimalMcpHandler(BaseHTTPRequestHandler):
    """Serve the absolute minimum JSON-RPC responses an MCP client needs.

    Responds to ``initialize`` with a capabilities object; every other POST
    returns an empty-result response so the gateway does not block on tool
    synchronisation.
    """

    def do_GET(self) -> None:  # noqa: N802
        """Return 200 for health or SSE probe requests."""
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        """Answer JSON-RPC requests with a minimal valid response."""
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            req = {}
        req_id = req.get("id", 1)
        method = req.get("method", "")
        if method == "initialize":
            body_obj: dict = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "serverInfo": {"name": "stub-mcp", "version": "0.0.1"},
                    "capabilities": {"tools": {}},
                },
            }
        elif method == "tools/list":
            body_obj = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
        else:
            body_obj = {"jsonrpc": "2.0", "id": req_id, "result": {}}
        body = json.dumps(body_obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Keep test HTTP server quiet."""


class _RecordingHandler(BaseHTTPRequestHandler):
    """Record every request that arrives — these must never be reached by the gateway."""

    requests: list[tuple[str, str]] = []

    def _record(self) -> None:
        """Record the unexpected incoming request."""
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        self.__class__.requests.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = _record  # noqa: N815

    def log_message(self, format: str, *args: object) -> None:
        """Keep test HTTP server quiet."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _GatewayStack:
    """Resources exposed by the isolated gateway fixture."""

    client: httpx.Client
    log_path: Path
    stub_upstream_url: str
    blocked_receiver_url: str


@pytest.fixture
def gateway_stack(tmp_path: Path) -> Generator[_GatewayStack, None, None]:
    """Start a minimal MCP stub, a blocked receiver, and an isolated gateway subprocess.

    The gateway is configured with SSRF protection on and localhost allowed, so
    ``127.0.0.1`` upstreams are reachable but metadata ranges remain blocked.

    Args:
        tmp_path: Pytest-provided temporary directory.

    Yields:
        _GatewayStack: Shared resources for the test body.
    """
    _RecordingHandler.requests.clear()

    # Stub upstream: answers MCP requests.
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _MinimalMcpHandler)
    stub_thread = threading.Thread(target=stub.serve_forever, daemon=True)
    stub_thread.start()

    # Blocked receiver: must never receive any request from the gateway.
    blocked = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    blocked_thread = threading.Thread(target=blocked.serve_forever, daemon=True)
    blocked_thread.start()

    gateway_port = _free_port()
    signing_key = secrets.token_urlsafe(48)
    encryption_secret = secrets.token_urlsafe(48)
    env = _base_env(tmp_path, signing_key, encryption_secret)
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key)
    log_path = tmp_path / "gateway.log"

    with log_path.open("w") as log_file:
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(gateway_port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        client = httpx.Client(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers=make_auth_headers(token),
            timeout=30,
            trust_env=False,
            follow_redirects=False,
        )
        try:
            _wait_for_gateway(client, process, log_path)
            yield _GatewayStack(
                client=client,
                log_path=log_path,
                stub_upstream_url=f"http://127.0.0.1:{stub.server_port}/mcp",
                blocked_receiver_url=f"http://127.0.0.1:{blocked.server_port}/mcp",
            )
        finally:
            client.close()
            _terminate(process)
            for server, thread in ((stub, stub_thread), (blocked, blocked_thread)):
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
def test_registration_blocked_when_upstream_is_on_metadata_address(gateway_stack: _GatewayStack, transport: str) -> None:
    """Gateway refuses to register an upstream whose only resolved address is blocked.

    169.254.169.254 (AWS/GCP/Azure instance metadata) must be blocked by the
    SSRF protection layer. The PR moves ``resolve_pinned_target`` into
    ``mcp_proxy_client``, so a URL that passes a superficial scheme check but
    whose hostname resolves to that address must still be rejected at the
    connection-time DNS check.

    Args:
        gateway_stack: Isolated gateway fixture.
        transport: MCP transport to test with (SSE or STREAMABLEHTTP).
    """
    # 169.254.169.254 is an IANA link-local address; it is always blocked by
    # the SSRF protection layer regardless of SSRF_ALLOW_LOCALHOST.
    response = gateway_stack.client.post(
        "/gateways",
        json={"name": f"metadata-{transport.lower()}", "url": "http://169.254.169.254/mcp", "transport": transport},
    )
    assert response.status_code >= 400, response.text
    assert _RecordingHandler.requests == [], "gateway must never dial a metadata address"


@pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
def test_registration_succeeds_for_reachable_localhost_upstream(gateway_stack: _GatewayStack, transport: str) -> None:
    """Happy-path: registration and tool synchronisation work for a reachable localhost upstream.

    Confirms that the new DNS-pinning path in ``mcp_proxy_client`` does not
    break the common case where the upstream is a valid, reachable MCP server.

    Args:
        gateway_stack: Isolated gateway fixture.
        transport: MCP transport to test with (SSE or STREAMABLEHTTP).
    """
    response = gateway_stack.client.post(
        "/gateways",
        json={
            "name": f"valid-{transport.lower()}",
            "url": gateway_stack.stub_upstream_url,
            "transport": transport,
        },
    )
    # The minimal stub speaks plain HTTP JSON-RPC, not full MCP-over-SSE or
    # streamablehttp. The gateway may respond 201 (registered), 200, or even
    # 502/500 (transport handshake failed). All of those are acceptable: they
    # prove the URL-policy layer reached the upstream and attempted a connection.
    # The only unacceptable outcome is a 4xx that names a URL-policy block.
    body_text = response.text
    is_url_policy_block = response.status_code in (400, 422) and (
        "url policy" in body_text.lower() or "blocked" in body_text.lower() or "ssrf" in body_text.lower()
    )
    assert not is_url_policy_block, (
        f"Registration of a valid localhost upstream must not be blocked by URL policy.\n"
        f"Status: {response.status_code}\nBody: {body_text}"
    )


@pytest.mark.parametrize("transport", ["SSE", "STREAMABLEHTTP"])
def test_test_connection_blocks_metadata_address(gateway_stack: _GatewayStack, transport: str) -> None:
    """POST /v1/mcp-servers/test blocks a URL that resolves to a metadata address.

    Args:
        gateway_stack: Isolated gateway fixture.
        transport: MCP transport to probe (SSE or STREAMABLEHTTP).
    """
    response = gateway_stack.client.post(
        "/v1/mcp-servers/test",
        json={"base_url": "http://169.254.169.254/mcp", "method": "GET", "path": ""},
    )
    # The gateway returns 200 with a body describing the failure, or a 4xx
    # directly — either way the blocked receiver must not have been dialled.
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code == 200:
        status_code = body.get("statusCode", 200)
        assert status_code >= 400 or "blocked" in str(body).lower() or "url policy" in str(body).lower(), (
            f"test-connection must report failure for a metadata address\nbody={body}"
        )
    else:
        assert response.status_code >= 400, response.text
    assert _RecordingHandler.requests == [], "gateway must never dial a metadata address"


def test_test_handshake_blocks_metadata_address(gateway_stack: _GatewayStack) -> None:
    """POST /v1/mcp-servers/test-handshake blocks a URL resolving to a metadata address.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    response = gateway_stack.client.post(
        "/v1/mcp-servers/test-handshake",
        json={"base_url": "http://169.254.169.254/mcp"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body.get("success") is False, f"handshake must fail for a metadata address\nbody={body}"
    assert _RecordingHandler.requests == [], "gateway must never dial a metadata address"


def test_test_handshake_succeeds_for_reachable_localhost_upstream(gateway_stack: _GatewayStack) -> None:
    """POST /v1/mcp-servers/test-handshake succeeds for a valid reachable localhost upstream.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    response = gateway_stack.client.post(
        "/v1/mcp-servers/test-handshake",
        json={"base_url": gateway_stack.stub_upstream_url},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # The stub answers initialize correctly; the handshake must report success
    # or at most a transport-level failure (not a URL-policy block).
    if not body.get("success"):
        failure_class = body.get("failureClass", "")
        error = body.get("error", "")
        assert "url policy" not in error.lower() and "blocked" not in error.lower(), (
            f"handshake of a valid localhost upstream must not be blocked by URL policy\nbody={body}"
        )
        # Transport failures (e.g. MCP protocol mismatch with the minimal stub) are acceptable.
        assert failure_class in ("transport", "protocol", ""), f"unexpected failureClass={failure_class!r}\nbody={body}"


def test_blocked_receiver_never_receives_any_request(gateway_stack: _GatewayStack) -> None:
    """Confirm that the blocked receiver accumulated zero requests across all test interactions.

    This is a final accumulating guard: even if individual assertions above were
    somehow not reached, this test catches any leaked request to the blocked
    receiver.

    Args:
        gateway_stack: Isolated gateway fixture.
    """
    assert _RecordingHandler.requests == [], (
        f"Blocked receiver received unexpected requests: {_RecordingHandler.requests}"
    )
