# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/e2e/test_tool_deprecated_flag.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Live-gateway checks for the tool ``deprecated`` flag (issue #7816).

``POST /tools`` and ``PUT /tools/{id}`` store the flag, and the gateway refuses
to execute a deprecated tool.
"""

# Future
from __future__ import annotations

# Standard
import os
import subprocess
import sys
import uuid

# Third-Party
import httpx
import pytest

pytestmark = pytest.mark.e2e

BASE_URL = os.getenv("MCP_CLI_BASE_URL", "http://127.0.0.1:8080").replace("//localhost", "//127.0.0.1")
JWT_SECRET = os.getenv("JWT_SECRET_KEY", "my-test-key-but-now-longer-than-32-bytes")  # pragma: allowlist secret
ADMIN_EMAIL = os.getenv("PLATFORM_ADMIN_EMAIL", "admin@example.com")
TOKEN_EXPIRY = os.getenv("MCP_CLI_TOKEN_EXPIRY", "60")


def _gateway_reachable() -> bool:
    try:
        return httpx.get(f"{BASE_URL}/health", timeout=5).status_code == 200
    except Exception:
        return False


skip_no_gateway = pytest.mark.skipif(not _gateway_reachable(), reason=f"Gateway not reachable at {BASE_URL}")


@pytest.fixture(scope="module")
def auth_headers() -> dict[str, str]:
    """Build admin bearer headers for the test module."""
    result = subprocess.run(
        [sys.executable, "-m", "mcpgateway.utils.create_jwt_token", "--username", ADMIN_EMAIL, "--exp", TOKEN_EXPIRY, "--secret", JWT_SECRET],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, f"JWT generation failed: {result.stderr}"
    return {"Authorization": f"Bearer {result.stdout.strip().strip(chr(34))}"}


@skip_no_gateway
def test_deprecated_flag_is_stored_and_blocks_execution(auth_headers):
    """Create and update store the flag, and a deprecated tool does not execute."""
    name = f"deprecated-{uuid.uuid4().hex[:8]}"
    tool = {"name": name, "url": "https://example.com/x", "integration_type": "REST", "request_type": "GET", "deprecated": True}
    with httpx.Client(base_url=BASE_URL, headers=auth_headers, timeout=30) as client:
        created = client.post("/tools", json={"tool": tool, "visibility": "public"})
        assert created.status_code in (200, 201), created.text
        tool_id = created.json()["id"]
        try:
            assert client.get(f"/tools/{tool_id}").json()["deprecated"] is True

            call = client.post(
                "/mcp/",
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": created.json()["name"], "arguments": {}}},
            )
            assert "is deprecated and cannot be executed" in call.text, call.text

            for body, expected in (({"deprecated": False}, False), ({"deprecated": True}, True), ({"description": "kept"}, True)):
                updated = client.put(f"/tools/{tool_id}", json=body)
                assert updated.status_code == 200, updated.text
                assert client.get(f"/tools/{tool_id}").json()["deprecated"] is expected
        finally:
            client.delete(f"/tools/{tool_id}")
