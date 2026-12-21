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
        payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        """Silence request logging."""


class _Gateway(tuple):
    """The ``(admin, other, agent_id)`` triple, plus the clients and IDs the follow-up tests need."""

    db_path = None
    invoker = None
    reader = None
    creator = None
    stub_agent_id = None


@pytest.fixture(scope="module")
def stub_agent():
    """Serve a stub A2A agent; yield its URL."""
    server = HTTPServer(("127.0.0.1", _free_port()), _StubAgent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/invoke"
    server.shutdown()


@pytest.fixture(scope="module")
def task_gateway(tmp_path_factory, stub_agent):
    """Start a gateway with public agents and seeded tasks; yield (admin client, other-user client, agent id)."""
    tmp_path = tmp_path_factory.mktemp("a2a-task-gateway")
    port = _free_port()
    signing_key = secrets.token_urlsafe(48)
    db_path = tmp_path / "gateway.db"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT), *[str(Path(path).resolve()) for path in os.getenv("PYTHONPATH", "").split(os.pathsep) if path]]),
        "DATABASE_URL": f"sqlite:///{db_path}",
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
        "PLUGINS_ENABLED": "false",
        "OBSERVABILITY_ENABLED": "false",
        "LOG_LEVEL": "ERROR",
        "PYTHONUNBUFFERED": "1",
    }
    admin_token = make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=signing_key, algorithm="HS256")
    other_token = make_test_jwt("other@example.com", is_admin=False, teams=[], secret=signing_key, algorithm="HS256")
    invoker_token = make_test_jwt("invoker@example.com", is_admin=False, teams=[], scopes={"permissions": ["a2a.invoke"]}, secret=signing_key, algorithm="HS256")
    reader_token = make_test_jwt("reader@example.com", is_admin=False, teams=[], scopes={"permissions": ["a2a.read"]}, secret=signing_key, algorithm="HS256")
    creator_token = make_test_jwt("creator@example.com", is_admin=False, teams=[], scopes={"permissions": ["a2a.read", "a2a.invoke"]}, secret=signing_key, algorithm="HS256")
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
            base_url = f"http://127.0.0.1:{port}"
            with (
                httpx.Client(base_url=base_url, headers=make_auth_headers(admin_token), timeout=15, trust_env=False) as admin,
                httpx.Client(base_url=base_url, headers=make_auth_headers(other_token), timeout=15, trust_env=False) as other,
                httpx.Client(base_url=base_url, headers=make_auth_headers(invoker_token), timeout=15, trust_env=False) as invoker,
                httpx.Client(base_url=base_url, headers=make_auth_headers(reader_token), timeout=15, trust_env=False) as reader,
                httpx.Client(base_url=base_url, headers=make_auth_headers(creator_token), timeout=15, trust_env=False) as creator,
            ):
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

                agent = {"name": "task-e2e", "description": "Task routes e2e", "endpoint_url": "http://127.0.0.1:9/invoke", "agent_type": "generic", "protocol_version": "1.0"}
                created = admin.post("/a2a", json={"agent": agent, "visibility": "public"})
                assert created.status_code in (200, 201), created.text
                agent_id = created.json()["id"]

                stub = {**agent, "name": "task-stub", "endpoint_url": stub_agent}
                created_stub = admin.post("/a2a", json={"agent": stub, "visibility": "public"})
                assert created_stub.status_code in (200, 201), created_stub.text
                stub_agent_id = created_stub.json()["id"]

                role = admin.post("/rbac/roles", json={"name": "a2a-tester", "description": "Invoke A2A agents", "scope": "global", "permissions": ["a2a.read", "a2a.invoke"]})
                assert role.status_code == 200, role.text
                for email in ("invoker@example.com", "reader@example.com", "creator@example.com"):
                    user = {"email": email, "password": _test_password(), "full_name": email, "is_admin": False}
                    assert admin.post("/auth/email/admin/users", json=user).status_code == 201
                    granted = admin.post(f"/rbac/users/{email}/roles", json={"role_id": role.json()["id"], "scope": "global"})
                    assert granted.status_code == 200, granted.text

                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
                with sqlite3.connect(db_path) as conn:
                    for i in range(TASK_COUNT):
                        conn.execute(
                            "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, payload, created_at, updated_at) VALUES (?, ?, ?, 'working', '{\"history\": [\"private\"]}', ?, ?)",
                            (f"row-{i}", agent_id, f"task-{i}", stamp, stamp),
                        )
                    conn.execute(
                        "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, payload, created_at, updated_at) VALUES ('row-sev', ?, 'task-sev', 'working', NULL, ?, ?)",
                        (agent_id, stamp, stamp),
                    )
                    conn.execute(
                        "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, payload, created_at, updated_at) VALUES ('row-wait', ?, 'task-wait', 'input-required', NULL, ?, ?)",
                        (agent_id, stamp, stamp),
                    )
                    for row_id, task_id, state in (
                        ("stub-row-0", "ask-1", "input-required"),
                        ("stub-row-1", "ask-2", "input-required"),
                        ("stub-row-2", "ask-3", "input-required"),
                        ("stub-row-3", "done-1", "completed"),
                        ("stub-row-4", "auth-1", "auth-required"),
                        ("stub-row-5", "ask-4", "input-required"),
                        ("stub-row-6", "auth-2", "auth-required"),
                    ):
                        conn.execute(
                            "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, context_id, payload, created_at, updated_at) VALUES (?, ?, ?, ?, 'ctx-1', NULL, ?, ?)",
                            (row_id, stub_agent_id, task_id, state, stamp, stamp),
                        )
                    for row_id, task_id, state in (
                        ("creator-row-0", "creator-task", "input-required"),
                        ("creator-row-1", "creator-cancel", "working"),
                        ("creator-row-2", "creator-manager", "input-required"),
                    ):
                        conn.execute(
                            "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, context_id, owner_email, created_at, updated_at) VALUES (?, ?, ?, ?, 'ctx-2', 'creator@example.com', ?, ?)",
                            (row_id, stub_agent_id, task_id, state, stamp, stamp),
                        )
                gateway = _Gateway((admin, other, agent_id))
                gateway.db_path, gateway.invoker, gateway.reader, gateway.creator, gateway.stub_agent_id = db_path, invoker, reader, creator, stub_agent_id
                yield gateway
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def test_list_paginates_without_history(task_gateway):
    """Pages of two cover all tasks once and omit history."""
    admin, _other, agent_id = task_gateway
    seen, token = [], None
    for _ in range(len(SEEDED_TASK_IDS)):
        params = {"pageSize": 2, **({"pageToken": token} if token else {})}
        response = admin.get(f"/v1/a2a/{agent_id}/tasks", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert all("history" not in task for task in body["tasks"])
        seen += [task["id"] for task in body["tasks"]]
        token = body["nextPageToken"]
        if not token:
            break
    assert sorted(seen) == sorted(SEEDED_TASK_IDS)


def test_list_returns_state_counts_on_every_page(task_gateway):
    """stateCounts matches a direct row count and does not change with the page or the state filter."""
    admin, _other, agent_id = task_gateway
    with sqlite3.connect(task_gateway.db_path) as conn:
        direct = dict(conn.execute("SELECT state, COUNT(*) FROM a2a_tasks WHERE a2a_agent_id = ? GROUP BY state", (agent_id,)).fetchall())

    first = admin.get(f"/v1/a2a/{agent_id}/tasks", params={"pageSize": 2})
    assert first.status_code == 200, first.text
    assert first.json()["stateCounts"] == direct
    second = admin.get(f"/v1/a2a/{agent_id}/tasks", params={"pageSize": 2, "pageToken": first.json()["nextPageToken"]})
    assert second.json()["stateCounts"] == direct
    filtered = admin.get(f"/v1/a2a/{agent_id}/tasks", params={"state": "input-required"})
    assert filtered.json()["stateCounts"] == direct
    assert len(filtered.json()["tasks"]) == direct.get("input-required", 0)


def test_creator_state_counts_exclude_other_callers_tasks(task_gateway):
    """A creator who does not manage the agent gets counts of their own tasks only, and the admin gets the counts of all tasks."""
    admin, creator, stub_agent_id = task_gateway[0], task_gateway.creator, task_gateway.stub_agent_id
    base = f"/v1/a2a/{stub_agent_id}/tasks"
    with sqlite3.connect(task_gateway.db_path) as conn:
        query = "SELECT state, COUNT(*) FROM a2a_tasks WHERE a2a_agent_id = ?{} GROUP BY state"
        own = dict(conn.execute(query.format(" AND owner_email = 'creator@example.com'"), (stub_agent_id,)).fetchall())
        everyone = dict(conn.execute(query.format(""), (stub_agent_id,)).fetchall())

    creator_counts = creator.get(base, params={"pageSize": 1}).json()["stateCounts"]
    admin_counts = admin.get(base, params={"pageSize": 1}).json()["stateCounts"]

    assert sum(own.values()) == 3
    assert creator_counts == own
    assert admin_counts == everyone
    assert sum(admin_counts.values()) > sum(creator_counts.values())


def test_bad_page_token_is_400(task_gateway):
    """A malformed pageToken returns 400, not 500."""
    admin, _other, agent_id = task_gateway
    assert admin.get(f"/v1/a2a/{agent_id}/tasks", params={"pageToken": "!!"}).status_code == 400


def test_get_includes_history_and_cancel(task_gateway):
    """GET returns history; cancel moves the task to canceled."""
    admin, _other, agent_id = task_gateway
    assert admin.get(f"/v1/a2a/{agent_id}/tasks/task-0").json()["history"] == ["private"]
    canceled = admin.post(f"/v1/a2a/{agent_id}/tasks/task-0/cancel")
    assert canceled.status_code == 200, canceled.text
    assert canceled.json()["status"]["state"] == "canceled"


def test_task_responses_carry_times_and_severity(task_gateway):
    """List, get and cancel return the state change time, create and complete times, and severity."""
    admin, _other, agent_id = task_gateway
    base = f"/v1/a2a/{agent_id}/tasks"

    working = admin.get(f"{base}/task-sev").json()
    assert working["metadata"]["severity"] == "info"
    assert working["metadata"]["createdAt"] and working["status"]["timestamp"]
    assert "completedAt" not in working["metadata"]
    assert admin.get(f"{base}/task-wait").json()["metadata"]["severity"] == "warning"

    listed = {task["id"]: task for task in admin.get(base, params={"pageSize": 100}).json()["tasks"]}
    assert listed["task-wait"]["metadata"]["severity"] == "warning"
    assert all(task["metadata"]["severity"] and task["status"]["timestamp"] for task in listed.values())

    canceled = admin.post(f"{base}/task-sev/cancel").json()
    assert canceled["status"]["state"] == "canceled"
    assert canceled["metadata"]["severity"] == "info"
    assert canceled["metadata"]["completedAt"]
    assert canceled["metadata"]["createdAt"] == working["metadata"]["createdAt"]


def test_openapi_types_task_routes(task_gateway):
    """OpenAPI describes a typed response for the task routes."""
    admin, _other, _agent_id = task_gateway
    document = admin.get("/openapi.json").json()
    schemas = document["components"]["schemas"]
    assert {"A2ATaskResponse", "A2ATaskListResponse", "A2APushNotificationConfigListResponse"} <= set(schemas)
    assert schemas["A2ATaskResponse"]["properties"]["metadata"]["$ref"].endswith("A2ATaskResponseMetadata")

    register = document["paths"]["/v1/a2a/{agent_id}/tasks/{task_id}/pushNotificationConfigs"]["post"]["responses"]
    for status in ("200", "201"):
        assert register[status]["content"]["application/json"]["schema"]["$ref"].endswith("A2APushNotificationConfigRead")


def test_push_config_crud(task_gateway):
    """Create returns 201, re-register returns 200, and delete removes the config."""
    admin, _other, agent_id = task_gateway
    url = f"/v1/a2a/{agent_id}/tasks/task-1/pushNotificationConfigs"
    first = admin.post(url, json=WEBHOOK)
    assert first.status_code == 201, first.text
    assert "auth_token" not in first.json()
    assert admin.post(url, json=WEBHOOK).status_code == 200
    config_id = first.json()["id"]
    assert admin.get(f"{url}/{config_id}").json()["id"] == config_id
    assert admin.delete(f"{url}/{config_id}").json() == {"deleted": True}
    assert admin.get(f"{url}/{config_id}").status_code == 404


def test_second_user_is_denied_everywhere(task_gateway):
    """A user who does not own the agent cannot read, cancel, or register webhooks."""
    admin, other, agent_id = task_gateway
    base = f"/v1/a2a/{agent_id}/tasks"
    config_url = f"{base}/task-2/pushNotificationConfigs"
    denied = {401, 403, 404}
    assert other.get(base).status_code in denied
    assert other.get(f"{base}/task-2").status_code in denied
    assert other.post(f"{base}/task-2/cancel").status_code in denied
    assert other.post(config_url, json=WEBHOOK).status_code in denied
    assert admin.get(config_url).json() == {"configs": []}
    assert admin.get(f"{base}/task-2").json()["status"]["state"] == "working"


def _messages_url(agent_id, task_id):
    """Return the follow-up message route."""
    return f"/v1/a2a/{agent_id}/tasks/{task_id}/messages"


def _event_payloads(db_path, task_id):
    """Return the stored task_continued payloads for a task."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT payload FROM a2a_task_events WHERE task_id = ? AND event_type = 'task_continued'", (task_id,)).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_owner_continues_an_input_required_task(task_gateway):
    """A follow-up reaches the agent bound to the stored task, updates the task, and logs a redacted event."""
    admin = task_gateway[0]
    stub_agent_id = task_gateway.stub_agent_id
    sent = len(_StubAgent.received)
    response = admin.post(_messages_url(stub_agent_id, "ask-1"), json={"text": "my-password-is-hunter2"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["id"] == "ask-1"
    received = _StubAgent.received[sent]["params"]["message"]
    assert received["taskId"] == "ask-1" and received["contextId"] == "ctx-1"
    assert admin.get(f"/v1/a2a/{stub_agent_id}/tasks/ask-1").json()["status"]["state"] == "completed"
    [event] = _event_payloads(task_gateway.db_path, "ask-1")
    assert event["previous_state"] == "input-required" and event["state"] == "completed"
    assert event["parts"] == [{"kind": "text", "length": 22}]
    assert "hunter2" not in json.dumps(event)


def _saved_task(db_path, task_id):
    """Return the saved columns of a task row: state, message, payload, error, and context ID."""
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT state, latest_message, payload, last_error, context_id FROM a2a_tasks WHERE task_id = ?", (task_id,)).fetchone()


def _withheld_events(db_path, task_id):
    """Return the stored task_content_withheld payloads for a task."""
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT payload FROM a2a_task_events WHERE task_id = ? AND event_type = 'task_content_withheld' ORDER BY sequence", (task_id,)).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_auth_required_answer_is_not_saved(task_gateway):
    """The agent repeats the answer in its reply. The caller sees it, and the gateway saves only the new state and the context ID."""
    admin = task_gateway[0]
    stub_agent_id = task_gateway.stub_agent_id
    answer = "FAKE-TOKEN-not-a-real-secret-0000"  # pragma: allowlist secret
    response = admin.post(_messages_url(stub_agent_id, "auth-1"), json={"text": answer})
    assert response.status_code == 200, response.text
    assert answer in response.text, "the caller receives the full reply"

    assert _saved_task(task_gateway.db_path, "auth-1") == ("completed", None, None, None, "ctx-1")
    assert answer not in admin.get(f"/v1/a2a/{stub_agent_id}/tasks/auth-1").text
    assert answer not in admin.get(f"/v1/a2a/{stub_agent_id}/tasks").text
    [event] = _withheld_events(task_gateway.db_path, "auth-1")
    assert event["parts"] == [{"kind": "text"}]
    assert answer not in json.dumps(event)


def test_answer_sent_through_invoke_is_protected_like_a_continuation(task_gateway):
    """POST /a2a/{name}/invoke with a taskId gets the same protection, with no flag from the caller."""
    admin = task_gateway[0]
    answer = "FAKE-TOKEN-not-a-real-secret-0002"  # pragma: allowlist secret
    body = {"parameters": {"message": {"role": "user", "messageId": "m-1", "taskId": "auth-2", "parts": [{"text": answer}]}}, "interaction_type": "query"}
    response = admin.post("/a2a/task-stub/invoke", json=body)
    assert response.status_code == 200, response.text
    assert answer in response.text, "the caller receives the full reply"

    state, latest_message, payload, last_error, _ = _saved_task(task_gateway.db_path, "auth-2")
    assert state == "completed" and (latest_message, payload, last_error) == (None, None, None)
    [event] = _withheld_events(task_gateway.db_path, "auth-2")
    assert event["message_id"] == "m-1"


def test_turn_after_authentication_on_the_same_task_is_saved(task_gateway):
    """Only the turn that answers an auth-required task is withheld. A later turn on the task saves its content."""
    admin = task_gateway[0]
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(task_gateway.db_path) as conn:
        conn.execute(
            "INSERT INTO a2a_tasks (id, a2a_agent_id, task_id, state, context_id, created_at, updated_at) VALUES ('row-after-auth', ?, 'after-auth', 'input-required', 'ctx-3', ?, ?)",
            (task_gateway.stub_agent_id, stamp, stamp),
        )
    assert admin.post(_messages_url(task_gateway.stub_agent_id, "after-auth"), json={"text": "Draft the summary"}).status_code == 200

    state, latest_message, payload, _, _ = _saved_task(task_gateway.db_path, "after-auth")
    assert state == "completed"
    assert "Received Draft the summary" in latest_message and "Stored Draft the summary" in payload
    assert _withheld_events(task_gateway.db_path, "after-auth") == []


def test_input_required_reply_keeps_an_echoed_multi_word_prompt(task_gateway):
    """The agent echo is the only record of what the user sent, so a reply to an input-required task saves it in full."""
    admin = task_gateway[0]
    prompt = "Summarize the Q3 revenue report"
    assert admin.post(_messages_url(task_gateway.stub_agent_id, "ask-4"), json={"text": prompt}).status_code == 200

    _, latest_message, payload, _, _ = _saved_task(task_gateway.db_path, "ask-4")
    assert f"Received {prompt}" in latest_message and "Agent note: kept" in latest_message
    assert f"Stored {prompt}" in payload and prompt in payload


def test_terminal_task_returns_409(task_gateway):
    """A completed task does not accept follow-ups."""
    sent = len(_StubAgent.received)
    response = task_gateway[0].post(_messages_url(task_gateway.stub_agent_id, "done-1"), json={"text": "more"})
    assert response.status_code == 409, response.text
    assert len(_StubAgent.received) == sent


def test_unknown_task_returns_404(task_gateway):
    """An unknown task returns 404 and never reaches the agent."""
    sent = len(_StubAgent.received)
    assert task_gateway[0].post(_messages_url(task_gateway.stub_agent_id, "missing"), json={"text": "x"}).status_code == 404
    assert len(_StubAgent.received) == sent


def test_mismatching_identity_fields_return_400(task_gateway):
    """A message that names another task or context is rejected."""
    admin = task_gateway[0]
    url = _messages_url(task_gateway.stub_agent_id, "ask-2")
    assert admin.post(url, json={"message": {"taskId": "other", "parts": [{"text": "x"}]}}).status_code == 400
    assert admin.post(url, json={"message": {"contextId": "other", "parts": [{"text": "x"}]}}).status_code == 400
    assert admin.post(url, json={"message": {"role": "agent", "parts": [{"text": "x"}]}}).status_code == 400


def test_follow_up_without_credentials_is_401(task_gateway):
    """A request without a token is rejected and never reaches the agent."""
    sent = len(_StubAgent.received)
    with httpx.Client(base_url=str(task_gateway[0].base_url), timeout=15, trust_env=False) as anonymous:
        assert anonymous.post(_messages_url(task_gateway.stub_agent_id, "ask-3"), json={"text": "x"}).status_code == 401
    assert len(_StubAgent.received) == sent


def test_follow_up_without_invoke_permission_is_403(task_gateway):
    """A token limited to a2a.read cannot send a follow-up."""
    sent = len(_StubAgent.received)
    assert task_gateway.reader.post(_messages_url(task_gateway.stub_agent_id, "ask-3"), json={"text": "x"}).status_code == 403
    assert len(_StubAgent.received) == sent


def test_invoker_who_does_not_own_the_agent_gets_404(task_gateway):
    """A caller with a2a.invoke who can see a public agent still cannot continue another user's task."""
    admin, invoker = task_gateway[0], task_gateway.invoker
    sent = len(_StubAgent.received)
    url = _messages_url(task_gateway.stub_agent_id, "ask-3")
    assert invoker.get(f"/v1/a2a/{task_gateway.stub_agent_id}/tasks/ask-3").status_code in (403, 404)
    assert invoker.post(url, json={"text": "hijack"}).status_code == 404
    assert len(_StubAgent.received) == sent
    assert admin.get(f"/v1/a2a/{task_gateway.stub_agent_id}/tasks/ask-3").json()["status"]["state"] == "input-required"


def test_creator_who_does_not_own_the_agent_reads_only_their_own_tasks(task_gateway):
    """A caller with a2a.read and a2a.invoke lists and reads the tasks their calls created, and no others."""
    creator, stub_agent_id = task_gateway.creator, task_gateway.stub_agent_id
    base = f"/v1/a2a/{stub_agent_id}/tasks"
    listed = creator.get(base, params={"pageSize": 100})
    assert listed.status_code == 200, listed.text
    assert sorted(task["id"] for task in listed.json()["tasks"]) == ["creator-cancel", "creator-manager", "creator-task"]
    assert creator.get(f"{base}/creator-task").status_code == 200
    assert creator.get(f"{base}/ask-3").status_code == 404
    assert len(task_gateway[0].get(base, params={"pageSize": 100}).json()["tasks"]) > 2


def test_creator_continues_and_cancels_only_their_own_task(task_gateway):
    """The creator sends a follow-up and cancels their own task. A task another caller created returns 404 and never reaches the agent."""
    admin, creator, stub_agent_id = task_gateway[0], task_gateway.creator, task_gateway.stub_agent_id
    sent = len(_StubAgent.received)
    assert creator.post(_messages_url(stub_agent_id, "ask-3"), json={"text": "hijack"}).status_code == 404
    assert creator.post(f"/v1/a2a/{stub_agent_id}/tasks/ask-3/cancel").status_code == 404
    assert len(_StubAgent.received) == sent

    followed = creator.post(_messages_url(stub_agent_id, "creator-task"), json={"text": "my answer"})
    assert followed.status_code == 200, followed.text
    assert len(_StubAgent.received) == sent + 1

    canceled = creator.post(f"/v1/a2a/{stub_agent_id}/tasks/creator-cancel/cancel")
    assert canceled.status_code == 200, canceled.text
    assert canceled.json()["status"]["state"] == "canceled"
    assert admin.get(f"/v1/a2a/{stub_agent_id}/tasks/ask-3").json()["status"]["state"] == "input-required"


def test_follow_up_does_not_change_the_task_creator(task_gateway):
    """A manager who continues the creator's task does not take over the task."""
    admin, creator, stub_agent_id = task_gateway[0], task_gateway.creator, task_gateway.stub_agent_id
    base = f"/v1/a2a/{stub_agent_id}/tasks"
    sent = len(_StubAgent.received)
    followed = admin.post(_messages_url(stub_agent_id, "creator-manager"), json={"text": "manager reply"})
    assert followed.status_code == 200, followed.text
    assert len(_StubAgent.received) == sent + 1
    message = _StubAgent.received[sent]["params"]["message"]
    assert message["taskId"] == "creator-manager"
    assert message["parts"][0]["text"] == "manager reply"
    assert creator.get(f"{base}/creator-manager").status_code == 200
    with sqlite3.connect(task_gateway.db_path) as conn:
        assert conn.execute("SELECT owner_email FROM a2a_tasks WHERE task_id = 'creator-manager'").fetchone()[0] == "creator@example.com"


def test_reader_cannot_read_or_list_the_creators_tasks(task_gateway):
    """A second non-manager with a2a.read sees the public agent, gets an empty list, and gets 404 for a task another caller created."""
    reader, stub_agent_id = task_gateway.reader, task_gateway.stub_agent_id
    base = f"/v1/a2a/{stub_agent_id}/tasks"

    listed = reader.get(base, params={"pageSize": 100})

    assert listed.status_code == 200, listed.text
    assert listed.json() == {"tasks": [], "nextPageToken": "", "stateCounts": {}}
    assert reader.get(f"{base}/creator-task").status_code == 404
    assert reader.get(f"{base}/ask-3").status_code == 404


def test_a_call_records_its_caller_as_the_task_creator(task_gateway):
    """A task that a caller's own call creates is readable by that caller, and a second non-manager gets exactly 404 for it."""
    creator, reader, stub_agent_id = task_gateway.creator, task_gateway.reader, task_gateway.stub_agent_id
    called = creator.post("/a2a/task-stub/invoke", json={"parameters": {"message": {"role": "user", "parts": [{"text": "hello"}]}}})
    assert called.status_code == 200, called.text
    task_id = called.json()["result"]["id"]
    with sqlite3.connect(task_gateway.db_path) as conn:
        assert conn.execute("SELECT owner_email FROM a2a_tasks WHERE task_id = ?", (task_id,)).fetchone()[0] == "creator@example.com"
    assert creator.get(f"/v1/a2a/{stub_agent_id}/tasks/{task_id}").status_code == 200
    assert reader.get(f"/v1/a2a/{stub_agent_id}/tasks/{task_id}").status_code == 404
