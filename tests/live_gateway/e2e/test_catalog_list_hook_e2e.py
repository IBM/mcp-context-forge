# -*- coding: utf-8 -*-
# pylint: disable=redefined-outer-name
"""Location: ./tests/live_gateway/e2e/test_catalog_list_hook_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check of the ``catalog_list_post`` plugin hook.

Starts a private gateway subprocess with plugins enabled and the test plugin
``tests.live_gateway.fixtures.catalog_filter``. Each test runs twice: with the
plugin loaded in the gateway, and with the plugin in an external STDIO MCP plugin
server. The plugin removes items whose
name starts with ``hidden`` and raises on items whose name starts with ``boom``:

- ``tools/list`` on a virtual server's MCP transport omits the hidden tool.
- ``tools/list`` on the public RPC endpoint omits the hidden tool.
- A plugin failure returns a JSON-RPC error, not an unfiltered list.
"""

from __future__ import annotations

# Standard
import contextlib
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from typing import NamedTuple

# Third-Party
import httpx
import pytest
import yaml

# First-Party
from tests.helpers.auth import make_test_jwt
from tests.live_gateway.plugins._helpers import create_virtual_server, initialize_session, mcp_headers

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
_PLUGIN_CONFIG = _REPO_ROOT / "tests" / "live_gateway" / "fixtures" / "catalog_filter_config.yaml"


class _PluginGateway(NamedTuple):
    """Hold the API client and admin token of one gateway."""

    client: httpx.Client
    token: str


def _external_plugin_config(tmp_path, pythonpath):
    """Write a gateway plugin config that runs the catalog filter plugin in an external STDIO server.

    Args:
        tmp_path: Directory for the config file.
        pythonpath: ``PYTHONPATH`` of the plugin server process.

    Returns:
        Path: The config file.
    """
    config = {
        "plugin_settings": {"plugin_timeout": 30, "fail_on_plugin_error": False, "enable_plugin_api": True, "plugin_health_check_interval": 120},
        "plugins": [
            {
                "name": "CatalogFilterE2E",
                "kind": "external",
                "mcp": {
                    "proto": "STDIO",
                    "cmd": [sys.executable, "-m", "cpex.framework.external.mcp.server.runtime"],
                    "env": {"PATH": os.environ["PATH"], "PYTHONPATH": pythonpath, "PLUGINS_CONFIG_PATH": str(_PLUGIN_CONFIG)},
                    "cwd": str(_REPO_ROOT),
                },
            }
        ],
    }
    path = tmp_path / "external_plugins.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.fixture(params=["native", "external"])
def plugin_gateway(tmp_path, request):
    """Start a private gateway subprocess with the catalog filter plugin.

    The ``native`` run loads the plugin in the gateway. The ``external`` run loads it
    in an external STDIO MCP plugin server.

    Yields:
        The authenticated client and the admin bearer token.
    """
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    signing_key = secrets.token_urlsafe(48)
    pythonpath = os.pathsep.join([str(_REPO_ROOT), *[str(Path(path).resolve()) for path in os.getenv("PYTHONPATH", "").split(os.pathsep) if path]])
    plugin_config = _PLUGIN_CONFIG if request.param == "native" else _external_plugin_config(tmp_path, pythonpath)
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": pythonpath,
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
        "MCPGATEWAY_A2A_ENABLED": "false",
        "SSRF_ALLOW_LOCALHOST": "true",
        "PLUGINS_ENABLED": "true",
        "PLUGINS_CONFIG_FILE": str(plugin_config),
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
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"}, timeout=15, trust_env=False) as client:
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
                yield _PluginGateway(client, token)
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@contextlib.contextmanager
def _registered_tools(client, names):
    """Register one REST tool per name; delete them on exit.

    Args:
        client: Authenticated client for the gateway.
        names: Tool names to register.

    Yields:
        The registered tools as returned by the API.
    """
    tools = []
    try:
        for name in names:
            response = client.post(
                "/tools",
                json={
                    "tool": {
                        "name": name,
                        "description": "Catalog list hook probe",
                        "integration_type": "REST",
                        "url": "http://127.0.0.1:9/probe",
                        "request_type": "GET",
                        "visibility": "public",
                    },
                    "team_id": None,
                },
            )
            assert response.status_code == 200, response.text
            tools.append(response.json())
        yield tools
    finally:
        for tool in tools:
            client.delete(f"/tools/{tool['id']}")


def _server_tools_list(client, token, tool_ids, server_name):
    """Return the JSON-RPC response of ``tools/list`` on a new virtual server.

    Args:
        client: Authenticated client for the gateway.
        token: Bearer token for the MCP transport.
        tool_ids: Tools to attach to the server.
        server_name: Unique server name.

    Returns:
        The decoded JSON-RPC response.
    """
    server_id = create_virtual_server(client, name=server_name, tool_ids=tool_ids)
    try:
        session_id = initialize_session(client, server_id=server_id, token=token)
        response = client.post(
            f"/servers/{server_id}/mcp/",
            headers=mcp_headers(token, session_id=session_id),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 200, response.text
        return response.json()
    finally:
        client.delete(f"/servers/{server_id}")


def test_server_tools_list_omits_hidden_tool(plugin_gateway):
    """The plugin removes the hidden tool from a virtual server's ``tools/list``."""
    client, token = plugin_gateway
    with _registered_tools(client, ["visible_probe", "hidden_probe"]) as tools:
        payload = _server_tools_list(client, token, [tool["id"] for tool in tools], "catalog_hook_server")
        names = [tool["name"] for tool in payload["result"]["tools"]]
        assert names == [tools[0]["name"]]


def test_rpc_tools_list_omits_hidden_tool(plugin_gateway):
    """The plugin removes the hidden tool from ``tools/list`` on the public RPC endpoint."""
    client, _ = plugin_gateway
    with _registered_tools(client, ["visible_rpc_probe", "hidden_rpc_probe"]) as tools:
        response = client.post("/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert response.status_code == 200, response.text
        names = {tool["name"] for tool in response.json()["result"]["tools"]}
        assert tools[0]["name"] in names
        assert tools[1]["name"] not in names


def test_plugin_failure_returns_error_not_unfiltered_list(plugin_gateway):
    """A failing plugin returns a JSON-RPC error and no tool list."""
    client, token = plugin_gateway
    with _registered_tools(client, ["boom_probe", "hidden_boom_probe"]) as tools:
        payload = _server_tools_list(client, token, [tool["id"] for tool in tools], "catalog_hook_boom_server")
        assert "result" not in payload, payload
        assert payload["error"]["code"] == -32603
