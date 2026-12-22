# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_jsonrpc_error_sanitization_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check that a JSON-RPC client never receives upstream error detail.
The gateway runs as a subprocess with a private SQLite database and a local
stub agent that answers with HTTP 500 and a traceback; no existing gateway,
Redis instance, or credentials are used.
"""

# Standard
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
FAILING_AGENT_NAME = "jsonrpc-http-500-e2e-agent"
UNREACHABLE_AGENT_NAME = "jsonrpc-unreachable-e2e-agent"
LEAKED_FRAGMENTS = ("Traceback", "/srv/agent", "db.py", "SELECT", "internal_users", "10.20.30.40", "5432")
UPSTREAM_BODY = (
    "Traceback (most recent call last):\n"
    '  File "/srv/agent/app/db.py", line 88, in query\n'
    '    cur.execute("SELECT * FROM internal_users WHERE token=%s")\n'
    'psycopg.OperationalError: connection to server at "10.20.30.40", port 5432 failed'
)
SEND_MESSAGE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {"message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": "hi"}]}},
}


class FailingAgentHandler(BaseHTTPRequestHandler):
    """Answer every invocation with HTTP 500 and an internal traceback."""

    def do_POST(self):
        """Return the traceback body with a 500 status."""
        body = UPSTREAM_BODY.encode()
        self.send_response(500)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        """Keep the stub server quiet."""


def _free_port():
    """Return an ephemeral loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _register(client, name, port):
    """Register a public JSON-RPC agent that listens on the given port."""
    response = client.post(
        "/a2a",
        json={"agent": {"name": name, "description": "Error sanitization agent", "endpoint_url": f"http://127.0.0.1:{port}/rpc", "agent_type": "jsonrpc"}, "visibility": "public"},
    )
    assert response.status_code in (200, 201), response.text


@pytest.fixture(scope="module")
def isolated_a2a_gateway(tmp_path_factory):
    """Start a gateway and register an agent that returns HTTP 500 and one that refuses connections."""
    tmp_path = tmp_path_factory.mktemp("a2a-jsonrpc-sanitization-gateway")
    agent_server = ThreadingHTTPServer(("127.0.0.1", 0), FailingAgentHandler)
    agent_worker = threading.Thread(target=agent_server.serve_forever, daemon=True)
    agent_worker.start()
    unreachable_port = _free_port()

    gateway_port = _free_port()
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
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "PLUGINS_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
    log_path = tmp_path / "gateway.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(gateway_port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{gateway_port}", headers=make_auth_headers(token), timeout=30, trust_env=False) as client:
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

                _register(client, FAILING_AGENT_NAME, agent_server.server_port)
                _register(client, UNREACHABLE_AGENT_NAME, unreachable_port)
                yield client
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            agent_server.shutdown()
            agent_server.server_close()
            agent_worker.join(timeout=5)


def test_http_500_body_is_not_returned_to_the_json_rpc_client(isolated_a2a_gateway):
    """The caller learns the status code only; the traceback stays in the server logs."""
    response = isolated_a2a_gateway.post(f"/a2a/{FAILING_AGENT_NAME}/jsonrpc", json=SEND_MESSAGE)

    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == -32603
    assert error["message"] == "Agent returned HTTP 500"
    for fragment in LEAKED_FRAGMENTS:
        assert fragment not in response.text


def test_connection_failure_detail_is_not_returned_to_the_json_rpc_client(isolated_a2a_gateway):
    """An unreachable agent gives a generic error without the host, the port, or the exception text."""
    response = isolated_a2a_gateway.post(f"/a2a/{UNREACHABLE_AGENT_NAME}/jsonrpc", json=SEND_MESSAGE)

    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == -32603
    assert error["message"].startswith("Failed to invoke A2A agent: ")
    assert "127.0.0.1" not in response.text
