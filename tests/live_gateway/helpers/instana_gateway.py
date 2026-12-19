# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/helpers/instana_gateway.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Shared helpers for the Instana AutoTrace live-gateway suites.

Boots an isolated gateway subprocess under the real Instana bootstrap
(``AUTOWRAPT_BOOTSTRAP=instana``) and registers a streamable-HTTP MCP upstream.
Used by ``mcp/test_legacy_instana_e2e.py`` and ``mcp/test_instana_traceparent_e2e.py``.
"""

# Future
from __future__ import annotations

# Standard
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

# Third-Party
import httpx
import pytest

# First-Party
from tests.helpers.auth import make_auth_headers, make_test_jwt

_REPO_ROOT = Path(__file__).resolve().parents[3]


def opt_in_enabled(variable: str) -> bool:
    """Return whether the environment variable ``variable`` opts in to fail-instead-of-skip.

    Args:
        variable: Environment variable name.

    Returns:
        True when the variable is ``1``, ``true`` or ``yes``.
    """
    return os.getenv(variable, "").lower() in {"1", "true", "yes"}


def unavailable(reason: str, opt_in: bool) -> None:
    """Fail when the suite is explicitly enabled; otherwise skip.

    Args:
        reason: Why the suite cannot run.
        opt_in: Whether the suite's opt-in variable is set.
    """
    if opt_in:
        pytest.fail(reason)
    pytest.skip(reason)


def free_port() -> int:
    """Return an ephemeral loopback port.

    Returns:
        Free TCP port on ``127.0.0.1``.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def installed_instana_version(opt_in: bool) -> tuple[int, ...]:
    """Return the installed Instana version as a ``(major, minor)`` tuple.

    Args:
        opt_in: Whether the calling suite's opt-in variable is set. Decides fail versus skip when Instana is absent.

    Returns:
        ``(major, minor)`` of the installed ``instana`` distribution.
    """
    try:
        instana_version = version("instana")
    except PackageNotFoundError:
        unavailable("instana is not installed; run with --with 'instana==<version>'", opt_in)
    return tuple(int(part) for part in instana_version.split(".")[:2])


def serve_upstream_mcp() -> Iterator[str]:
    """Serve a real streamable-HTTP MCP upstream exposing an ``echo`` tool.

    Yields:
        URL of the upstream ``/mcp`` endpoint.
    """
    # Third-Party
    from mcp.server.mcpserver import MCPServer
    import uvicorn

    app = MCPServer("instana-upstream")

    @app.tool()
    def echo(text: str) -> str:
        """Return the supplied text."""
        return f"echo:{text}"

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app.streamable_http_app(host="127.0.0.1", stateless_http=True, json_response=True), host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "upstream MCP server failed to start"
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    worker.join(timeout=5)


def boot_instana_gateway(tmp_path_factory: Any, upstream_mcp_server: str) -> Iterator[dict[str, Any]]:
    """Boot a gateway subprocess under Instana AutoTrace and register the upstream MCP server.

    Args:
        tmp_path_factory: pytest ``tmp_path_factory`` fixture value.
        upstream_mcp_server: URL of the upstream MCP server to register.

    Yields:
        Mapping with the HTTP client, base URL, admin token, echo tool name, log path, gateway ID and upstream URL.
    """
    tmp_path = tmp_path_factory.mktemp("instana-gateway")
    gateway_port = free_port()
    signing_key = secrets.token_urlsafe(48)
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(_REPO_ROOT),
        "AUTOWRAPT_BOOTSTRAP": "instana",
        "INSTANA_SERVICE_NAME": "contextforge-instana-e2e",
        "INSTANA_AGENT_HOST": "127.0.0.1",
        "INSTANA_AGENT_PORT": str(free_port()),
        # gevent is only present in dev envs (via locust); production images lack it.
        # Instana would otherwise gevent.monkey.patch_all(), which breaks anyio.
        "INSTANA_GEVENT_MONKEY_OPTIONS": "no-socket,no-dns,no-time,no-select,no-thread,no-os,no-ssl,no-subprocess,no-sys,no-aggressive,no-event,no-builtins,no-signal,no-queue,no-contextvars",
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
        "SSRF_ALLOW_LOCALHOST": "true",
        "PLUGINS_ENABLED": "false",
        "OBSERVABILITY_ENABLED": "false",
        # ContextForge's own request-root middleware runs on the Instana global provider.
        "OTEL_ENABLE_OBSERVABILITY": "true",
        "OTEL_TRACES_EXPORTER": "console",
        "LOG_LEVEL": "INFO",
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
            base_url = f"http://127.0.0.1:{gateway_port}"
            with httpx.Client(base_url=base_url, headers=make_auth_headers(token), timeout=15, trust_env=False) as client:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    assert process.poll() is None, log_path.read_text()[-5000:]
                    try:
                        client.get("/health")
                        break
                    except httpx.TransportError:
                        time.sleep(0.2)
                else:
                    pytest.fail(f"Gateway startup timed out: {log_path.read_text()[-5000:]}")

                response = client.post(
                    "/gateways",
                    json={"name": "instana-upstream", "url": upstream_mcp_server, "transport": "STREAMABLEHTTP", "visibility": "public"},
                )
                assert response.status_code in (200, 201), response.text
                gateway_id = response.json()["id"]

                tool_name = None
                deadline = time.monotonic() + 30
                while tool_name is None and time.monotonic() < deadline:
                    tools = client.get("/tools", params={"limit": 0, "gateway_id": gateway_id})
                    if tools.status_code == 200:
                        tool_name = next((tool["name"] for tool in tools.json() if tool.get("name", "").endswith("echo")), None)
                    if tool_name is None:
                        time.sleep(0.5)
                assert tool_name, f"upstream echo tool was not discovered: {log_path.read_text()[-3000:]}"

                yield {"client": client, "base_url": base_url, "token": token, "tool_name": tool_name, "log_path": log_path, "gateway_id": gateway_id, "upstream_url": upstream_mcp_server}
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
