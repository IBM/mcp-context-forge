# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_task_routes_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks for the client-facing ``/v1/a2a/{agent_id}/tasks`` routes.

The gateway runs as a subprocess with a private SQLite DB. The test registers an
agent over HTTP, seeds task rows directly (tasks are normally written by the
invoke path), and drives list, get, cancel, push config CRUD, and follow-up
messages as the owner and as other users. A stub JSON-RPC agent answers follow-ups.
"""

# Standard
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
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

# Third-Party
import httpx
import pytest

# First-Party
from mcpgateway.services.password_policy_service import PasswordPolicyService

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
TASK_COUNT = 3
SEEDED_TASK_IDS = [f"task-{i}" for i in range(TASK_COUNT)] + ["task-sev", "task-wait"]
WEBHOOK = {"webhook_url": "https://example.com/hook", "auth_token": "webhook-secret"}  # pragma: allowlist secret


def _free_port():
    """Return an ephemeral loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _test_password():
    """Return a random password that the gateway password policy accepts.

    The policy rejects runs of sequential characters, such as ``abc`` in any letter case, which a random string
    sometimes contains. The check below is the policy's own, so the two cannot drift apart.
    """
    while True:
        candidate = f"Aa1!{secrets.token_urlsafe(24)}"
        if not PasswordPolicyService._has_sequential_chars(candidate):  # pylint: disable=protected-access
            return candidate


class _StubAgent(BaseHTTPRequestHandler):
    """Answer every JSON-RPC POST with a completed task that echoes the follow-up's task ID and text."""

    received = []

    def do_POST(self):  # noqa: N802
        """Record the request and reply with a completed task."""
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        _StubAgent.received.append(body)
        message = body.get("params", {}).get("message", {})
        text = next((part["text"] for part in message.get("parts", []) if "text" in part), "")
        result = {
            "id": message.get("taskId") or f"created-{len(_StubAgent.received)}",
            "contextId": message.get("contextId"),
            "status": {"state": "completed", "message": {"role": "agent", "parts": [{"text": f"Received {text}"}, {"text": "Agent note: kept"}]}},
            "artifacts": [{"artifactId": "a1", "parts": [{"text": text}]}],
            "history": [{"role": "agent", "parts": [{"text": f"Stored {text}"}]}],
        }
