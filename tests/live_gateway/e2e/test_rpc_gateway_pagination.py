# -*- coding: utf-8 -*-
# Copyright contributors to the MCP-CONTEXT-FORGE project
# SPDX-License-Identifier: Apache-2.0
"""Verify RPC gateway pagination and visibility through a private live gateway."""

# Future
from __future__ import annotations

# Standard
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import threading
from typing import Any

# Third-Party
import httpx
import psutil
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt, make_test_password
from tests.live_gateway.e2e.test_candidate_credential_handshake import (
    _DualStackThreadingHTTPServer,
    _GatewayFixture,
    _request_json,
    isolated_gateway,  # noqa: F401  pylint: disable=unused-import
)

pytestmark = pytest.mark.e2e


@pytest.fixture
def gateway_environment(tmp_path: Path) -> Iterator[dict[str, str]]:
    """Configure isolated pagination tests and clean up their Windows worker processes."""
    yield {
        "PAGINATION_DEFAULT_PAGE_SIZE": "2",
        "GATEWAY_ASYNC_LIFECYCLE_ENABLED": "false",
        "MCP_CLIENT_CONNECT_MODE": "legacy",
        "AUTO_CREATE_PERSONAL_TEAMS": "false",
        "LLMCHAT_ENABLED": "false",
        "PYTHONUTF8": "1",
        "RATE_LIMITING_ENABLED": "false",
        "ARGON2ID_TIME_COST": "1",
        "ARGON2ID_MEMORY_COST": "1024",
        "TMP": str(tmp_path),
        "TEMP": str(tmp_path),
        "TMPDIR": str(tmp_path),
        **{key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ},
    }
    if os.name == "nt":
        # TerminateProcess skips the gateway's lifespan cleanup on Windows.
        workers = []
        for process in psutil.process_iter(["name"]):
            try:
                if "python" in (process.info["name"] or "").lower() and Path(process.cwd()) == tmp_path:
                    process.terminate()
                    workers.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        _, alive = psutil.wait_procs(workers, timeout=5)
        for process in alive:
            process.kill()
        _, alive = psutil.wait_procs(alive, timeout=5)
        assert not alive, "Gateway workers did not exit"


@pytest.fixture
def upstream() -> Iterator[str]:
    """Serve the MCP initialization and catalog requests required for synchronous registration."""

    class Handler(BaseHTTPRequestHandler):
        """Expose an empty MCP catalog over real Streamable HTTP connections."""

        def do_POST(self) -> None:  # noqa: N802
            """Initialize legacy clients, acknowledge notifications, and return an empty tool list."""
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            response: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
            if body["method"] == "initialize":
                response["result"] = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "pagination-upstream", "version": "1"}}
            elif body["method"] == "tools/list":
                response["result"] = {"tools": []}
            elif body["method"] == "ping":
                response["result"] = {}
            else:
                response["error"] = {"code": -32601, "message": "Method not found"}
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            """Reject optional SSE listening on this stateless upstream."""
            self.send_response(405)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            """Suppress fixture HTTP logs."""

    server = _DualStackThreadingHTTPServer(("::", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://localhost:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def test_rpc_gateway_cursor_preserves_visibility(isolated_gateway: _GatewayFixture, upstream: str) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Follow the cursor without duplicates or hidden gateways, and reject unauthorized callers."""
    admin, _, base_url, signing_key = isolated_gateway
    team_a, team_b = [_request_json(admin, "POST", "/teams/", json={"name": name, "visibility": "private"})["id"] for name in ("pagination-team-a", "pagination-team-b")]
    email = "pagination-reader@example.com"
    _request_json(
        admin,
        "POST",
        "/auth/email/admin/users",
        expected=(201,),
        json={"email": email, "password": make_test_password(), "full_name": "Pagination Reader", "is_admin": False, "is_active": True, "password_change_required": False},
    )
    _request_json(admin, "POST", f"/teams/{team_a}/members", json={"email": email, "role": "member"})
    role = _request_json(admin, "POST", "/rbac/roles", json={"name": "pagination-reader", "scope": "team", "permissions": ["gateways.read"]})
    _request_json(admin, "POST", f"/rbac/users/{email}/roles", json={"role_id": role["id"], "scope": "team", "scope_id": team_a})
    token = make_test_jwt(email, teams=[team_a], secret=signing_key, algorithm="HS256", include_email_claim=True)

    visible: set[str] = set()
    hidden: set[str] = set()
    for name, visibility, team_id in (
        ("foreign-private", "private", team_b),
        ("visible-team-oldest", "team", team_a),
        ("own-team-private", "private", team_a),
        ("visible-public", "public", None),
        ("foreign-team", "team", team_b),
        ("visible-team-newest", "team", team_a),
    ):
        gateway = _request_json(
            admin,
            "POST",
            "/gateways",
            json={"name": name, "url": f"{upstream}/{name}", "transport": "STREAMABLEHTTP", "visibility": visibility, "team_id": team_id},
            timeout=30,
        )
        assert gateway["enabled"] is True
        assert gateway["visibility"] == visibility
        assert gateway.get("teamId") == team_id
        assert gateway["ownerEmail"] == "admin@example.com"
        (visible if name.startswith("visible-") else hidden).add(gateway["id"])
    assert len(visible) == len(hidden) == 3

    with httpx.Client(base_url=base_url, headers=make_auth_headers(token), timeout=30, trust_env=False) as reader:
        first = _request_json(reader, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "list_gateways", "params": {}})
        assert "error" not in first, first
        assert first["id"] == 1
        first_page = first["result"]
        assert len(first_page["gateways"]) == 2
        cursor = first_page["nextCursor"]
        assert isinstance(cursor, str) and cursor
        second = _request_json(reader, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 2, "method": "list_gateways", "params": {"cursor": cursor}})
        assert "error" not in second, second
        assert second["id"] == 2
        second_page = second["result"]
        assert len(second_page["gateways"]) == 1
        assert "nextCursor" not in second_page

    first_ids = {gateway["id"] for gateway in first_page["gateways"]}
    second_ids = {gateway["id"] for gateway in second_page["gateways"]}
    assert len(first_ids) == 2
    assert first_ids.isdisjoint(second_ids)
    assert first_ids | second_ids == visible
    for page in (first_page, second_page):
        assert hidden.isdisjoint(gateway["id"] for gateway in page["gateways"])
        assert all(gateway["visibility"] == "public" or (gateway["visibility"] == "team" and gateway["teamId"] == team_a) for gateway in page["gateways"])

    restricted_token = make_test_jwt(
        email,
        teams=[team_a],
        scopes={"permissions": ["tools.read"]},
        secret=signing_key,
        algorithm="HS256",
        include_email_claim=True,
    )
    with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as caller:
        for params in ({}, {"cursor": cursor}):
            payload = {"jsonrpc": "2.0", "id": 3, "method": "list_gateways", "params": params}
            anonymous = caller.post("/rpc", json=payload)
            assert anonymous.status_code == 401, anonymous.text
            denied = _request_json(caller, "POST", "/rpc", json=payload, headers=make_auth_headers(restricted_token))
            assert denied["error"]["code"] == -32003, denied
            assert "result" not in denied
