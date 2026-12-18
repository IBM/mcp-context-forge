# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_task_retention_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box check that a running gateway deletes old A2A task and event rows (#7797).

The test starts a gateway, stores an agent, and seeds task and event rows in its database.
It restarts the gateway on that database with a short startup delay, so the first cleanup pass runs a moment later.
"""

# Standard
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time

# Third-Party
import httpx
import pytest

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import _free_port

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]
_STAMP = "%Y-%m-%d %H:%M:%S.%f"
NOW = datetime.now(timezone.utc)
OLD = (NOW - timedelta(days=90)).strftime(_STAMP)
RECENT = (NOW - timedelta(days=1)).strftime(_STAMP)


@contextmanager
def _gateway(tmp_path, signing_key, encryption_secret, passwords, extra_env):
    """Run a gateway on the database in ``tmp_path`` and yield an admin client."""
    port = _free_port()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), *[str(Path(path).resolve()) for path in os.getenv("PYTHONPATH", "").split(os.pathsep) if path]]),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'gateway.db'}",
        "CACHE_TYPE": "memory",
        "REDIS_URL": "",
        "JWT_SECRET_KEY": signing_key,
        "AUTH_ENCRYPTION_SECRET": encryption_secret,
        "PLATFORM_ADMIN_PASSWORD": passwords[0],
        "DEFAULT_USER_PASSWORD": passwords[1],
        "PLATFORM_ADMIN_EMAIL": "admin@example.com",
        "AUTH_REQUIRED": "true",
        "REQUIRE_USER_IN_DB": "false",
        "MCPGATEWAY_ADMIN_API_ENABLED": "true",
        "MCPGATEWAY_UI_ENABLED": "false",
        "MCPGATEWAY_A2A_ENABLED": "true",
        "SSRF_ALLOW_LOCALHOST": "true",
        "PLUGINS_ENABLED": "false",
        "OBSERVABILITY_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
        **extra_env,
    }
    token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
    log_path = tmp_path / f"gateway-{port}.log"
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=make_auth_headers(token), timeout=15, trust_env=False) as admin:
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
                yield admin
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _seed(db_path, agent_id):
    """Store four tasks and their events: a terminal task that is old, a terminal task that is recent, and a waiting task that is old."""
    tasks = [
        ("row-old", "old-terminal", "completed", OLD, OLD),
        ("row-recent", "recent-terminal", "completed", RECENT, RECENT),
        ("row-waiting", "old-waiting", "input-required", None, OLD),
    ]
    events = [
        ("old-terminal", 0, OLD),
        ("old-terminal", 1, OLD),
        ("recent-terminal", 0, OLD),
        ("recent-terminal", 1, RECENT),
        ("old-waiting", 0, OLD),
    ]
    with sqlite3.connect(db_path) as conn:
        for row_id, task_id, state, completed_at, updated_at in tasks:
            conn.execute(
                "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, payload, created_at, updated_at, completed_at) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                (row_id, agent_id, task_id, state, updated_at, updated_at, completed_at),
            )
        for task_id, sequence, created_at in events:
            conn.execute(
                "INSERT INTO a2a_task_events (id, a2a_agent_id, task_id, event_id, sequence, event_type, payload, created_at) VALUES (?, ?, ?, ?, ?, 'status', NULL, ?)",
                (f"ev-{task_id}-{sequence}", agent_id, task_id, f"{task_id}-{sequence}", sequence, created_at),
            )


def _rows(db_path):
    """Return the stored task IDs and the stored event IDs."""
    with sqlite3.connect(db_path) as conn:
        tasks = {row[0] for row in conn.execute("SELECT task_id FROM a2a_tasks")}
        events = {row[0] for row in conn.execute("SELECT id FROM a2a_task_events")}
    return tasks, events


def test_a_running_gateway_deletes_old_terminal_tasks_and_events_and_keeps_the_rest(tmp_path):
    """After the first pass, the old terminal task and its events are gone, the old event of a recent task is gone, and a waiting task keeps its events."""
    signing_key, encryption_secret = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    passwords = (secrets.token_urlsafe(32), secrets.token_urlsafe(32))
    db_path = tmp_path / "gateway.db"

    with _gateway(tmp_path, signing_key, encryption_secret, passwords, {"A2A_TASK_RETENTION_DAYS": "0", "A2A_TASK_EVENT_RETENTION_DAYS": "0"}) as admin:
        agent = {"name": "retention-e2e", "description": "Retention e2e", "endpoint_url": "http://127.0.0.1:9/invoke", "agent_type": "generic", "protocol_version": "1.0"}
        created = admin.post("/a2a", json={"agent": agent, "visibility": "public"})
        assert created.status_code in (200, 201), created.text
        agent_id = created.json()["id"]
    _seed(db_path, agent_id)
    tasks, events = _rows(db_path)
    assert tasks == {"old-terminal", "recent-terminal", "old-waiting"} and len(events) == 5

    extra = {"A2A_TASK_RETENTION_DAYS": "30", "A2A_TASK_EVENT_RETENTION_DAYS": "30", "A2A_TASK_CLEANUP_STARTUP_DELAY_SECONDS": "1"}
    with _gateway(tmp_path, signing_key, encryption_secret, passwords, extra) as admin:
        expected = ({"recent-terminal", "old-waiting"}, {"ev-recent-terminal-1", "ev-old-waiting-0"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and _rows(db_path) != expected:
            time.sleep(0.5)

        tasks, events = _rows(db_path)
        assert tasks == {"recent-terminal", "old-waiting"}
        assert events == {"ev-recent-terminal-1", "ev-old-waiting-0"}
        assert admin.get(f"/v1/a2a/{agent_id}/tasks/old-terminal").status_code == 404
        assert admin.get(f"/v1/a2a/{agent_id}/tasks/recent-terminal").status_code == 200
        assert admin.get(f"/v1/a2a/{agent_id}/tasks/old-waiting").status_code == 200
