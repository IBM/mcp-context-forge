# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_a2a_task_routes.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Client-facing A2A task and push notification config routes (issue #6702).
"""

# Standard
import base64
from datetime import datetime, timedelta, timezone
import json
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.db import A2AAgent, A2APushNotificationConfig, A2ATask, A2ATaskEvent, Base
from mcpgateway.main import _decode_a2a_event_page_token, _decode_a2a_page_token, _encode_a2a_event_page_token, _encode_a2a_page_token, app, get_current_user_with_permissions, get_db
from mcpgateway.services.a2a_service import A2AAgentService

BASE = "/v1/a2a/agent-1/tasks"
HEADERS = {"Authorization": "Bearer test-token"}
CONFIG = {
    "id": "cfg-1",
    "a2a_agent_id": "agent-1",
    "task_id": "t1",
    "webhook_url": "https://example.com/hook",
    "events": None,
    "enabled": True,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def _wire(task_id: str, state: str = "working", severity: str = "info") -> dict:
    """Return a task in the wire format the service emits."""
    return {"id": task_id, "contextId": None, "status": {"state": state, "timestamp": "2026-01-01T00:00:00Z"}, "metadata": {"severity": severity, "createdAt": "2026-01-01T00:00:00Z"}}


@pytest.fixture
def service():
    """Patch the module-level A2A service."""
    with patch("mcpgateway.main.a2a_service") as svc:
        svc.get_task = AsyncMock(return_value=_wire("t1"))
        svc.cancel_task = AsyncMock(return_value=_wire("t1", "canceled"))
        svc.check_agent_manage_access = AsyncMock(return_value=True)
        svc.check_agent_visible = AsyncMock(return_value=True)
        svc.list_tasks_page = MagicMock(return_value=[])
        svc.count_tasks_by_state = MagicMock(return_value={})
        svc.has_push_config = MagicMock(return_value=False)
        svc.find_push_config = MagicMock(return_value=CONFIG)
        svc.list_push_configs = MagicMock(return_value=[CONFIG])
        svc.create_push_config = MagicMock(return_value=CONFIG)
        svc.delete_push_config = MagicMock(return_value=True)
        yield svc


@pytest.fixture
def client():
    """Test client authenticated as an admin."""
    app.dependency_overrides[get_current_user_with_permissions] = lambda: {"sub": "a@example.com", "email": "a@example.com", "is_admin": True, "teams": None}
    yield TestClient(app)
    app.dependency_overrides.clear()


def _raw_token(payload) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


class TestPageToken:
    """pageToken round trip and validation."""

    def test_round_trip(self):
        """An encoded cursor decodes to itself."""
        ts = datetime(2026, 1, 2, 3, 4, 5, 678, tzinfo=timezone.utc)
        assert _decode_a2a_page_token(_encode_a2a_page_token(ts, "row-1")) == (ts, "row-1")

    def test_missing_token_is_none(self):
        """No token starts at the first page."""
        assert _decode_a2a_page_token(None) is None

    @pytest.mark.parametrize(
        "token",
        [
            "not-base64!!",
            "e30=",
            _raw_token({"o": 1e309}),
            _raw_token({"o": 2**64}),
            _raw_token({"u": 5, "i": "x"}),
            _raw_token({"u": "2026-01-01T00:00:00", "i": 7}),
            _raw_token({"u": "2026-01-01T00:00:00", "i": ""}),
            _raw_token({"u": "2026-01-01T00:00:00", "i": "x" * 37}),
            _raw_token({"u": "not-a-date", "i": "x"}),
            _raw_token([1, 2]),
        ],
    )
    def test_invalid_token_rejected(self, token):
        """Malformed tokens raise 400."""
        with pytest.raises(Exception) as exc:
            _decode_a2a_page_token(token)
        assert getattr(exc.value, "status_code", None) == 400


class TestTasks:
    """List, get and cancel."""

    def test_list_paginates(self, service, client):
        """A full extra row yields a nextPageToken built from the last returned row."""
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        service.list_tasks_page.return_value = [(_wire(f"t{i}"), ts, f"r{i}") for i in range(3)]
        body = client.get(BASE, params={"pageSize": 2}, headers=HEADERS).json()
        assert [t["id"] for t in body["tasks"]] == ["t0", "t1"]
        assert _decode_a2a_page_token(body["nextPageToken"]) == (ts, "r1")
        assert service.list_tasks_page.call_args.kwargs["limit"] == 3

    def test_list_last_page_has_empty_token(self, service, client):
        """The last page returns an empty nextPageToken and passes the cursor to the service."""
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        service.list_tasks_page.return_value = [(_wire("t0"), ts, "r0")]
        body = client.get(BASE, params={"pageSize": 2, "pageToken": _encode_a2a_page_token(ts, "r9")}, headers=HEADERS).json()
        assert body == {"tasks": [_wire("t0")], "nextPageToken": "", "stateCounts": {}}
        assert service.list_tasks_page.call_args.kwargs["after"] == (ts, "r9")

    def test_list_returns_state_counts_for_every_page_and_filter(self, service, client):
        """stateCounts comes from the aggregate, not from the page, and ignores the state filter."""
        service.count_tasks_by_state.return_value = {"input-required": 3, "completed": 41}
        ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        service.list_tasks_page.return_value = [(_wire("t0"), ts, "r0")]
        for params in ({"pageSize": 1}, {"pageSize": 1, "state": "completed"}, {"pageToken": _encode_a2a_page_token(ts, "r9")}):
            body = client.get(BASE, params=params, headers=HEADERS).json()
            assert body["stateCounts"] == {"input-required": 3, "completed": 41}
            assert service.count_tasks_by_state.call_args.kwargs == {"owner_email": None}

    @pytest.mark.usefixtures("allow_rbac")
    def test_list_state_counts_use_the_callers_email_when_the_caller_does_not_manage_the_agent(self, service):
        """A caller who does not manage the agent gets counts and a page limited to their own email."""
        service.check_agent_manage_access.return_value = False
        try:
            response = _as("creator@example.com", []).get(BASE, headers=HEADERS)
        finally:
            app.dependency_overrides.clear()
        assert response.status_code == 200
        assert service.count_tasks_by_state.call_args.kwargs == {"owner_email": "creator@example.com"}
        assert service.list_tasks_page.call_args.kwargs["owner_email"] == "creator@example.com"

    def test_list_bad_state_422(self, service, client):
        """An unknown state filter is rejected."""
        assert client.get(BASE, params={"state": "bogus"}, headers=HEADERS).status_code == 422

    def test_agent_not_visible_404(self, service, client):
        """List, get and cancel return 404 when the caller cannot see the agent."""
        service.check_agent_manage_access.return_value = False
        service.check_agent_visible.return_value = False
        assert client.get(BASE, headers=HEADERS).status_code == 404
        assert client.get(f"{BASE}/t1", headers=HEADERS).status_code == 404
        assert client.post(f"{BASE}/t1/cancel", headers=HEADERS).status_code == 404
        service.cancel_task.assert_not_called()

    def test_list_bad_token_400(self, service, client):
        """An invalid pageToken returns 400."""
        assert client.get(BASE, params={"pageToken": "!!"}, headers=HEADERS).status_code == 400

    def test_get_found(self, service, client):
        """GET returns the task."""
        assert client.get(f"{BASE}/t1", headers=HEADERS).json() == _wire("t1")

    def test_get_not_visible_404(self, service, client):
        """A task hidden by visibility scoping returns 404."""
        service.get_task.return_value = None
        assert client.get(f"{BASE}/t1", headers=HEADERS).status_code == 404

    def test_cancel(self, service, client):
        """POST cancel returns the canceled task."""
        assert client.post(f"{BASE}/t1/cancel", headers=HEADERS).json()["status"]["state"] == "canceled"

    def test_cancel_not_visible_404(self, service, client):
        """Cancel of a hidden task returns 404."""
        service.cancel_task.return_value = None
        assert client.post(f"{BASE}/t1/cancel", headers=HEADERS).status_code == 404

    def test_service_disabled_404(self, client):
        """A disabled A2A service returns the typed a2a_disabled 404."""
        with patch("mcpgateway.services.a2a_service.settings.mcpgateway_a2a_enabled", False):
            response = client.get(BASE, headers=HEADERS)
        assert response.status_code == 404
        assert response.json()["detail"]["error"] == "a2a_disabled"


class TestPushConfigs:
    """Push notification config CRUD."""

    URL = f"{BASE}/t1/pushNotificationConfigs"

    def test_create_takes_ids_from_path(self, service, client):
        """Agent and task IDs come from the path, never the body."""
        resp = client.post(self.URL, json={"webhook_url": "https://example.com/hook", "a2a_agent_id": "evil", "task_id": "evil"}, headers=HEADERS)
        assert resp.status_code == 201
        data = service.create_push_config.call_args.args[1]
        assert data["a2a_agent_id"] == "agent-1" and data["task_id"] == "t1"

    def test_create_rejects_ssrf_url(self, service, client):
        """A webhook URL pointing at metadata endpoints is rejected."""
        assert client.post(self.URL, json={"webhook_url": "http://169.254.169.254/x"}, headers=HEADERS).status_code == 422

    def test_create_hidden_task_404(self, service, client):
        """Creating a config for an invisible task returns 404 and writes nothing."""
        service.get_task.return_value = None
        assert client.post(self.URL, json={"webhook_url": "https://example.com/hook"}, headers=HEADERS).status_code == 404
        service.create_push_config.assert_not_called()

    def test_list(self, service, client):
        """GET lists configs."""
        assert client.get(self.URL, headers=HEADERS).json() == {"configs": [CONFIG]}

    def test_create_existing_returns_200(self, service, client):
        """Re-registering an existing webhook URL returns 200, not 201."""
        service.has_push_config.return_value = True
        resp = client.post(self.URL, json={"webhook_url": "https://example.com/hook"}, headers=HEADERS)
        assert resp.status_code == 200

    def test_get_and_missing(self, service, client):
        """GET by ID returns the config, or 404 for an unknown ID."""
        assert client.get(f"{self.URL}/cfg-1", headers=HEADERS).json()["id"] == "cfg-1"
        service.find_push_config.return_value = None
        assert client.get(f"{self.URL}/nope", headers=HEADERS).status_code == 404

    def test_delete(self, service, client):
        """DELETE removes the config."""
        assert client.delete(f"{self.URL}/cfg-1", headers=HEADERS).json() == {"deleted": True}
        service.delete_push_config.assert_called_once_with(service.delete_push_config.call_args.args[0], "cfg-1", agent_id="agent-1", task_id="t1")

    def test_delete_other_task_config_404(self, service, client):
        """A config ID that does not belong to the path task cannot be deleted."""
        service.delete_push_config.return_value = False
        assert client.delete(f"{self.URL}/other", headers=HEADERS).status_code == 404

    def test_hidden_task_blocks_all_operations(self, service, client):
        """Every config operation returns 404 when the task is not visible."""
        service.get_task.return_value = None
        assert client.get(self.URL, headers=HEADERS).status_code == 404
        assert client.get(f"{self.URL}/cfg-1", headers=HEADERS).status_code == 404
        assert client.delete(f"{self.URL}/cfg-1", headers=HEADERS).status_code == 404
        service.delete_push_config.assert_not_called()

    def test_config_writes_return_404_for_a_caller_who_does_not_manage_the_agent(self, service, client):
        """Config create and delete return 404 before the task is read when the caller does not manage the agent, even for their own task."""
        service.check_agent_manage_access.return_value = False
        assert client.post(self.URL, json={"webhook_url": "https://example.com/hook"}, headers=HEADERS).status_code == 404
        assert client.delete(f"{self.URL}/cfg-1", headers=HEADERS).status_code == 404
        service.get_task.assert_not_awaited()
        service.create_push_config.assert_not_called()
        service.delete_push_config.assert_not_called()

    def test_config_writes_return_404_when_a_manager_names_a_task_that_is_not_stored(self, service, client):
        """A manager gets 404 for a task the gateway does not hold, and no config is written."""
        service.check_agent_manage_access.return_value = True
        service.get_task.return_value = None
        assert client.post(self.URL, json={"webhook_url": "https://example.com/hook"}, headers=HEADERS).status_code == 404
        service.get_task.assert_awaited_once()
        service.create_push_config.assert_not_called()


class TestTokenScopeMapping:
    """Token-scoping permission mapping for the new routes."""

    def test_mapping(self):
        """Reads map to a2a.read, cancel to a2a.invoke, config writes to a2a.update."""
        # First-Party
        from mcpgateway.middleware import token_scoping

        table = next(v for v in vars(token_scoping).values() if isinstance(v, list) and v and isinstance(v[0], tuple) and len(v[0]) == 3 and hasattr(v[0][1], "match"))

        def perm(method: str, path: str) -> Optional[str]:
            return next((p for m, rx, p in table if m == method and rx.match(path)), None)

        assert perm("GET", "/a2a/a/tasks/t") == "a2a.read"
        assert perm("GET", "/a2a/a/tasks/t/events") == "a2a.read"
        assert perm("POST", "/a2a/a/tasks/t/cancel") == "a2a.invoke"
        assert perm("POST", "/a2a/a/tasks/t/pushNotificationConfigs") == "a2a.update"
        assert perm("DELETE", "/a2a/a/tasks/t/pushNotificationConfigs/c") == "a2a.update"


OWNER = "owner@example.com"
OTHER = "other@example.com"
THIRD = "third@example.com"


@pytest.fixture
def real_db():
    """In-memory SQLite database with one team agent, its task, and a webhook config."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    db = session_factory()
    db.add(A2AAgent(id="agent-1", name="a", slug="a", endpoint_url="https://agent.example.com", owner_email=OWNER, visibility="public", team_id="team-1"))
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i in range(5):
        db.add(A2ATask(id=f"row-{i}", a2a_agent_id="agent-1", task_id=f"t{i}", state="working", payload={"history": ["secret"]}, updated_at=base))
    db.query(A2ATask).filter(A2ATask.task_id == "t3").one().owner_email = OTHER
    db.query(A2ATask).filter(A2ATask.task_id == "t4").one().owner_email = THIRD
    db.add(A2AAgent(id="agent-2", name="p", slug="p", endpoint_url="https://private.example.com", owner_email=OWNER, visibility="private"))
    db.add(A2ATask(id="row-p0", a2a_agent_id="agent-2", task_id="p0", state="working", owner_email=OTHER, updated_at=base))
    db.add(A2APushNotificationConfig(id="cfg-1", a2a_agent_id="agent-1", task_id="t0", webhook_url="https://example.com/hook"))
    db.commit()

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    yield db
    app.dependency_overrides.clear()
    db.close()


def _as(email: str, teams, is_admin: bool = False) -> TestClient:
    app.dependency_overrides[get_current_user_with_permissions] = lambda: {"sub": email, "email": email, "is_admin": is_admin, "teams": teams}
    return TestClient(app)


@pytest.fixture(autouse=False)
def allow_rbac():
    """Grant every RBAC permission so the tests exercise ownership and visibility only."""
    with patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new=AsyncMock(return_value=True)):
        yield


@pytest.mark.usefixtures("real_db", "allow_rbac")
class TestOwnershipDenyPaths:
    """Real-DB deny paths: only the agent owner may read tasks or manage webhooks."""

    URL = f"{BASE}/t0/pushNotificationConfigs"

    def test_owner_allowed(self):
        """The agent owner lists, reads and cancels tasks."""
        c = _as(OWNER, ["team-1"])
        assert len(c.get(BASE, headers=HEADERS).json()["tasks"]) == 5
        assert c.get(f"{BASE}/t0", headers=HEADERS).status_code == 200
        assert c.post(f"{BASE}/t0/cancel", headers=HEADERS).json()["status"]["state"] == "canceled"

    def test_list_omits_history(self):
        """List summaries omit history while a single GET includes it."""
        c = _as(OWNER, ["team-1"])
        assert "history" not in c.get(BASE, headers=HEADERS).json()["tasks"][0]
        assert c.get(f"{BASE}/t1", headers=HEADERS).json()["history"] == ["secret"]

    @pytest.mark.parametrize("teams", [[], ["team-1"]])
    def test_non_owner_cannot_read_or_cancel_a_task_they_did_not_create(self, teams):
        """A caller who sees the public agent but does not own it gets 404 for a task another caller created, including with a public-only token."""
        c = _as(OTHER, teams)
        assert c.get(f"{BASE}/t0", headers=HEADERS).status_code == 404
        assert c.get(f"{BASE}/t4", headers=HEADERS).status_code == 404
        assert c.post(f"{BASE}/t0/cancel", headers=HEADERS).status_code == 404
        assert c.post(f"{BASE}/t4/cancel", headers=HEADERS).status_code == 404

    @pytest.mark.parametrize("teams", [[], ["team-1"]])
    def test_creator_reads_and_cancels_their_own_task(self, teams):
        """A caller who sees the agent but does not own it reads and cancels the task their call created."""
        c = _as(OTHER, teams)
        assert c.get(f"{BASE}/t3", headers=HEADERS).status_code == 200
        assert c.post(f"{BASE}/t3/cancel", headers=HEADERS).json()["status"]["state"] == "canceled"

    def test_list_returns_only_the_callers_own_tasks(self):
        """The list route returns the tasks the caller created, and a caller with none gets an empty list."""
        assert [t["id"] for t in _as(OTHER, []).get(BASE, headers=HEADERS).json()["tasks"]] == ["t3"]
        assert [t["id"] for t in _as(THIRD, []).get(BASE, headers=HEADERS).json()["tasks"]] == ["t4"]
        stranger = _as("stranger@example.com", []).get(BASE, headers=HEADERS)
        assert stranger.status_code == 200 and stranger.json() == {"tasks": [], "nextPageToken": "", "stateCounts": {}}

    def test_list_state_counts_only_count_the_callers_own_tasks(self, real_db):
        """Each caller sees counts of the tasks they created, and the agent manager sees the counts of all tasks."""
        real_db.query(A2ATask).filter(A2ATask.task_id == "t3").one().state = "input-required"
        real_db.commit()

        assert _as(OTHER, []).get(BASE, headers=HEADERS).json()["stateCounts"] == {"input-required": 1}
        assert _as(THIRD, []).get(BASE, headers=HEADERS).json()["stateCounts"] == {"working": 1}
        assert _as("stranger@example.com", []).get(BASE, headers=HEADERS).json()["stateCounts"] == {}
        manager_counts = _as(OWNER, ["team-1"]).get(BASE, headers=HEADERS).json()["stateCounts"]
        assert manager_counts == {"working": 4, "input-required": 1}
        assert sum(manager_counts.values()) == 5

    def test_creator_cannot_reach_webhooks_on_their_own_task(self, real_db):
        """Push config rows store no creator, so a caller who only created the task cannot create, list, read or delete configs."""
        c = _as(OTHER, [])
        url = f"{BASE}/t3/pushNotificationConfigs"
        assert c.post(url, json={"webhook_url": "https://example.com/mine"}, headers=HEADERS).status_code == 404
        assert c.get(url, headers=HEADERS).status_code == 404
        assert c.get(f"{url}/cfg-1", headers=HEADERS).status_code == 404
        assert c.delete(f"{url}/cfg-1", headers=HEADERS).status_code == 404
        assert c.post(f"{BASE}/t4/pushNotificationConfigs", json={"webhook_url": "https://example.com/theirs"}, headers=HEADERS).status_code == 404

    def test_caller_who_cannot_see_the_agent_gets_404_for_their_own_task(self):
        """A task the caller created on a private agent they cannot see is not readable."""
        c = _as(OTHER, [])
        assert c.get("/v1/a2a/agent-2/tasks", headers=HEADERS).status_code == 404
        assert c.get("/v1/a2a/agent-2/tasks/p0", headers=HEADERS).status_code == 404
        assert c.post("/v1/a2a/agent-2/tasks/p0/cancel", headers=HEADERS).status_code == 404

    def test_a_task_without_an_owner_is_readable_only_by_a_manager(self):
        """A row from before the owner column stays readable by the agent owner and a platform admin."""
        assert _as(OWNER, ["team-1"]).get(f"{BASE}/t0", headers=HEADERS).status_code == 200
        assert _as("admin@example.com", None, is_admin=True).get(f"{BASE}/t0", headers=HEADERS).status_code == 200
        assert _as(OTHER, []).get(f"{BASE}/t0", headers=HEADERS).status_code == 404

    def test_non_owner_cannot_write_configs(self, real_db):
        """A non-owner cannot create, overwrite, list, or delete webhook configs."""
        c = _as(OTHER, [])
        assert c.post(self.URL, json={"webhook_url": "https://example.com/hook", "auth_token": "x"}, headers=HEADERS).status_code == 404
        assert c.get(self.URL, headers=HEADERS).status_code == 404
        assert c.delete(f"{self.URL}/cfg-1", headers=HEADERS).status_code == 404
        cfg = real_db.query(A2APushNotificationConfig).filter_by(id="cfg-1").one()
        assert cfg.auth_token is None

    def test_owner_config_lifecycle(self):
        """The owner creates (201), updates (200), reads, and deletes a config."""
        c = _as(OWNER, ["team-1"])
        first = c.post(self.URL, json={"webhook_url": "https://example.com/new"}, headers=HEADERS)
        assert first.status_code == 201
        assert c.post(self.URL, json={"webhook_url": "https://example.com/new", "enabled": False}, headers=HEADERS).status_code == 200
        cfg_id = first.json()["id"]
        assert c.get(f"{self.URL}/{cfg_id}", headers=HEADERS).json()["webhook_url"] == "https://example.com/new"
        assert c.delete(f"{self.URL}/{cfg_id}", headers=HEADERS).json() == {"deleted": True}
        assert c.get(f"{self.URL}/{cfg_id}", headers=HEADERS).status_code == 404

    def test_config_of_other_task_not_reachable(self):
        """A config ID scoped to task t0 is not readable or deletable under task t1."""
        c = _as(OWNER, ["team-1"])
        other = f"{BASE}/t1/pushNotificationConfigs/cfg-1"
        assert c.get(other, headers=HEADERS).status_code == 404
        assert c.delete(other, headers=HEADERS).status_code == 404


class TestCallerWithoutEmail:
    """A caller whose scope has no email reads only through the manager rule (#7790)."""

    @pytest.fixture(autouse=True)
    def _no_email(self, service, client):
        service.check_agent_visible = AsyncMock(return_value=True)
        service.check_agent_manage_access.return_value = False
        service.continue_task = AsyncMock()
        with patch("mcpgateway.main.get_scoped_resource_access_context", return_value=(None, [])):
            yield

    def test_every_task_route_returns_404_and_reaches_no_task_method(self, service, client):
        """The list, read, cancel and follow-up routes return 404 for a visible public agent, and the service reads no task."""
        assert client.get(BASE, headers=HEADERS).status_code == 404
        assert client.get(f"{BASE}/t1", headers=HEADERS).status_code == 404
        assert client.post(f"{BASE}/t1/cancel", headers=HEADERS).status_code == 404
        assert client.post(f"{BASE}/t1/messages", json={"text": "hi"}, headers=HEADERS).status_code == 404
        service.check_agent_visible.assert_not_awaited()
        service.list_tasks_page.assert_not_called()
        service.get_task.assert_not_awaited()
        service.cancel_task.assert_not_awaited()
        service.continue_task.assert_not_awaited()


class TestOwnerScopeIsPassedToTheService:
    """A caller who only created tasks gets the owner filter on every route."""

    @pytest.fixture(autouse=True)
    def _creator(self, service, client):
        service.check_agent_visible = AsyncMock(return_value=True)
        service.check_agent_manage_access.return_value = False
        service.continue_task = AsyncMock(return_value={"ok": True})
        with patch("mcpgateway.main.get_scoped_resource_access_context", return_value=("creator@example.com", ["team-1"])):
            yield

    def test_list_read_cancel_and_follow_up_carry_the_owner(self, service, client):
        client.get(BASE, headers=HEADERS)
        client.get(f"{BASE}/t1", headers=HEADERS)
        client.post(f"{BASE}/t1/cancel", headers=HEADERS)
        client.post(f"{BASE}/t1/messages", json={"text": "hi"}, headers=HEADERS)

        assert service.list_tasks_page.call_args.kwargs["owner_email"] == "creator@example.com"
        assert service.get_task.call_args.kwargs["owner_email"] == "creator@example.com"
        assert service.cancel_task.call_args.kwargs["owner_email"] == "creator@example.com"
        assert service.continue_task.call_args.kwargs["owner_email"] == "creator@example.com"

    def test_a_manager_gets_no_owner_filter(self, service, client):
        service.check_agent_manage_access.return_value = True

        client.get(BASE, headers=HEADERS)
        client.get(f"{BASE}/t1", headers=HEADERS)

        assert service.list_tasks_page.call_args.kwargs["owner_email"] is None
        assert service.get_task.call_args.kwargs["owner_email"] is None


@pytest.mark.usefixtures("real_db", "allow_rbac")
class TestKeysetPagination:
    """Rows sharing an updated_at page without gaps or duplicates."""

    def test_full_walk_has_no_gaps_or_duplicates(self):
        """Walking pages of two over five tied rows returns each task exactly once."""
        c = _as(OWNER, ["team-1"])
        seen, token = [], None
        for _ in range(5):
            params = {"pageSize": 2, **({"pageToken": token} if token else {})}
            body = c.get(BASE, params=params, headers=HEADERS).json()
            seen += [t["id"] for t in body["tasks"]]
            token = body["nextPageToken"]
            if not token:
                break
        assert sorted(seen) == [f"t{i}" for i in range(5)]
        assert len(seen) == len(set(seen))

    def test_cancel_between_pages_does_not_skip(self):
        """Updating a task that was already returned does not shift later pages."""
        c = _as(OWNER, ["team-1"])
        first = c.get(BASE, params={"pageSize": 2}, headers=HEADERS).json()
        assert c.post(f"{BASE}/{first['tasks'][0]['id']}/cancel", headers=HEADERS).status_code == 200
        rest = c.get(BASE, params={"pageSize": 10, "pageToken": first["nextPageToken"]}, headers=HEADERS).json()
        assert len(first["tasks"]) + len(rest["tasks"]) == 5


EVENTS = "/v1/a2a/agent-1/tasks/t0/events"


@pytest.fixture
def events_db(real_db):
    """Add events for t0 (five, inserted out of order) and a same-named task with an event on another agent."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for sequence in (3, 1, 5, 2, 4):
        real_db.add(
            A2ATaskEvent(
                a2a_agent_id="agent-1", task_id="t0", event_id=f"e{sequence}", sequence=sequence, event_type="task_continued", payload={"n": sequence}, created_at=base + timedelta(seconds=sequence)
            )
        )
    real_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t3", event_id="mine", sequence=1, event_type="task_continued", payload={"n": 1}, created_at=base))
    real_db.add(A2AAgent(id="agent-5", name="b5", slug="b5", endpoint_url="https://other.example.com", owner_email=OWNER, visibility="public", team_id="team-1"))
    real_db.add(A2ATask(id="row-x", a2a_agent_id="agent-5", task_id="t0", state="working"))
    real_db.add(A2ATaskEvent(a2a_agent_id="agent-5", task_id="t0", event_id="foreign", sequence=1, event_type="task_continued", payload={"agent": "two"}, created_at=base))
    real_db.commit()
    return real_db


class TestEventPageToken:
    """Event pageToken round trip and validation."""

    def test_round_trip(self):
        """An encoded cursor decodes to itself, and no token starts at the first event."""
        assert _decode_a2a_event_page_token(_encode_a2a_event_page_token(42, "row-1")) == (42, "row-1")
        assert _decode_a2a_event_page_token(None) is None

    @pytest.mark.parametrize(
        "payload",
        [
            {"s": -1, "i": "x"},
            {"s": "3", "i": "x"},
            {"s": True, "i": "x"},
            {"s": 2**63, "i": "x"},
            {"s": 1},
            {"s": 1, "i": 7},
            {"s": 1, "i": ""},
            {"s": 1, "i": "x" * 37},
            {"s": 1.5, "i": "x"},
            {"x": 1},
            [1],
            7,
            "text",
            None,
        ],
        ids=["negative", "string", "bool", "overflow", "no-id", "int-id", "empty-id", "long-id", "float-sequence", "missing", "list", "scalar-number", "scalar-string", "scalar-null"],
    )
    def test_malformed_token_is_400(self, payload):
        """A token outside the cursor shape is rejected."""
        with pytest.raises(HTTPException) as excinfo:
            _decode_a2a_event_page_token(_raw_token(payload))
        assert excinfo.value.status_code == 400

    def test_garbage_token_is_400(self):
        """A token that is not base64 JSON is rejected."""
        with pytest.raises(HTTPException):
            _decode_a2a_event_page_token("not-base64!!")


@pytest.mark.usefixtures("events_db", "allow_rbac")
class TestTaskEvents:
    """GET /v1/a2a/{agent_id}/tasks/{task_id}/events (issue #7788)."""

    def test_manager_reads_events_in_sequence_order(self):
        """Events come back ordered by sequence in the wire shape, whatever the insert order."""
        body = _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS).json()
        assert [e["sequence"] for e in body["events"]] == [1, 2, 3, 4, 5]
        assert body["nextPageToken"] == ""
        first = body["events"][0]
        assert set(first) == {"eventId", "sequence", "eventType", "payload", "createdAt"}
        assert (first["eventId"], first["eventType"], first["payload"]) == ("e1", "task_continued", {"n": 1})

    def test_full_walk_has_no_gaps_or_duplicates(self):
        """Pages of two return each event once, and the last page has an empty token."""
        c = _as(OWNER, ["team-1"])
        seen, token, pages = [], None, 0
        while True:
            params = {"pageSize": 2, **({"pageToken": token} if token else {})}
            body = c.get(EVENTS, params=params, headers=HEADERS).json()
            seen += [e["sequence"] for e in body["events"]]
            token, pages = body["nextPageToken"], pages + 1
            if not token:
                break
        assert seen == [1, 2, 3, 4, 5] and pages == 3

    def test_page_ending_on_the_last_event_has_no_token(self):
        """A page that holds exactly the remaining events does not offer an empty next page."""
        body = _as(OWNER, ["team-1"]).get(EVENTS, params={"pageSize": 5}, headers=HEADERS).json()
        assert len(body["events"]) == 5 and body["nextPageToken"] == ""

    def test_event_added_between_pages_appears_on_a_later_page(self, events_db):
        """A new event has a higher sequence, so a cursor never skips it."""
        c = _as(OWNER, ["team-1"])
        first = c.get(EVENTS, params={"pageSize": 5}, headers=HEADERS).json()
        events_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t0", event_id="e6", sequence=6, event_type="task_continued", payload=None, created_at=datetime(2026, 1, 2, tzinfo=timezone.utc)))
        events_db.commit()
        last = events_db.query(A2ATaskEvent).filter(A2ATaskEvent.task_id == "t0", A2ATaskEvent.a2a_agent_id == "agent-1", A2ATaskEvent.sequence == 5).one()
        later = c.get(EVENTS, params={"pageToken": _encode_a2a_event_page_token(first["events"][-1]["sequence"], last.id)}, headers=HEADERS).json()
        assert [e["sequence"] for e in later["events"]] == [6]

    def test_events_with_the_same_sequence_are_each_returned_once(self, events_db):
        """Two writers can store the same sequence. A page that ends between them loses neither event."""
        base = datetime(2026, 1, 3, tzinfo=timezone.utc)
        for event_id in ("dup-a", "dup-b", "dup-c"):
            events_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t0", event_id=event_id, sequence=9, event_type="task_continued", payload=None, created_at=base))
        events_db.commit()
        c = _as(OWNER, ["team-1"])
        seen, token = [], None
        for _ in range(10):
            body = c.get(EVENTS, params={"pageSize": 1, **({"pageToken": token} if token else {})}, headers=HEADERS).json()
            seen += [e["eventId"] for e in body["events"]]
            token = body["nextPageToken"]
            if not token:
                break
        assert sorted(seen) == ["dup-a", "dup-b", "dup-c", "e1", "e2", "e3", "e4", "e5"]
        assert len(seen) == len(set(seen))

    def test_the_events_route_checks_the_task_without_building_it_in_wire_format(self):
        """The route needs only the answer, so it does not convert the history and the artifacts of the task for every page."""
        with patch("mcpgateway.main.a2a_service.get_task", AsyncMock(side_effect=AssertionError("get_task must not run"))):
            response = _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS)

        assert response.status_code == 200 and len(response.json()["events"]) == 5

    def test_an_event_stored_with_no_agent_id_is_not_returned(self, events_db):
        """The route reads only the events of the agent in the path, so an event with no agent ID stays out."""
        events_db.add(A2ATaskEvent(a2a_agent_id=None, task_id="t0", event_id="orphan", sequence=7, event_type="task_continued", payload=None, created_at=datetime(2026, 1, 3, tzinfo=timezone.utc)))
        events_db.commit()
        body = _as(OWNER, ["team-1"]).get(EVENTS, params={"pageSize": 50}, headers=HEADERS).json()
        assert "orphan" not in {e["eventId"] for e in body["events"]}

    def test_events_of_another_agent_with_the_same_task_id_are_not_returned(self):
        """Two agents can share a task_id. The route returns only the events of the agent in the path."""
        body = _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS).json()
        assert "foreign" not in {e["eventId"] for e in body["events"]}
        other = _as(OWNER, ["team-1"]).get("/v1/a2a/agent-5/tasks/t0/events", headers=HEADERS).json()
        assert [e["eventId"] for e in other["events"]] == ["foreign"]

    def test_unknown_task_is_404(self):
        """A task the gateway does not store returns 404."""
        assert _as(OWNER, ["team-1"]).get("/v1/a2a/agent-1/tasks/missing/events", headers=HEADERS).status_code == 404

    def test_events_without_a_task_row_are_not_readable(self, events_db):
        """Events whose task row is gone return 404, so a deleted task leaves no readable history."""
        events_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="gone", event_id="g1", sequence=1, event_type="task_continued", payload=None, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)))
        events_db.commit()
        assert _as(OWNER, ["team-1"]).get("/v1/a2a/agent-1/tasks/gone/events", headers=HEADERS).status_code == 404

    def test_unknown_agent_is_404(self):
        """An agent that does not exist returns 404."""
        assert _as(OWNER, ["team-1"]).get("/v1/a2a/nope/tasks/t0/events", headers=HEADERS).status_code == 404

    @pytest.mark.parametrize("token", ["not-base64!!", "e30=", base64.urlsafe_b64encode(b"[" * 5000).decode()], ids=["garbage", "empty-object", "nested"])
    def test_malformed_page_token_is_400(self, token):
        """A malformed pageToken returns 400 and no events."""
        assert _as(OWNER, ["team-1"]).get(EVENTS, params={"pageToken": token}, headers=HEADERS).status_code == 400

    @pytest.mark.parametrize("page_size", [0, 101])
    def test_page_size_outside_the_range_is_422(self, page_size):
        """pageSize accepts 1 to 100."""
        assert _as(OWNER, ["team-1"]).get(EVENTS, params={"pageSize": page_size}, headers=HEADERS).status_code == 422

    @pytest.mark.parametrize("teams", [[], ["team-1"]])
    def test_caller_who_does_not_manage_the_agent_gets_404(self, teams):
        """A caller who sees the public agent but did not create the task gets 404, with a public-only token or a team token."""
        assert _as(OTHER, teams).get(EVENTS, headers=HEADERS).status_code == 404

    def test_team_narrowed_token_of_the_agent_owner_still_reads_the_events(self):
        """The owner of the agent manages it, whatever team a narrowed API token names."""
        assert _as(OWNER, ["team-9"]).get(EVENTS, headers=HEADERS).status_code == 200

    def test_team_narrowed_token_does_not_widen_a_creator_to_other_tasks(self):
        """A creator with a team token reads only the events of the task they created."""
        c = _as(OTHER, ["team-1"])
        assert c.get("/v1/a2a/agent-1/tasks/t3/events", headers=HEADERS).status_code == 200
        assert c.get(EVENTS, headers=HEADERS).status_code == 404

    def test_creator_gets_only_allow_listed_payload_fields(self, real_db):
        """A creator who does not manage the agent never sees a payload field outside the allow-list, nor any payload of an unknown event type."""
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        real_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t3", event_id="leak", sequence=2, event_type="task_continued", payload={"message_id": "m", "text": "secret"}, created_at=base))
        real_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t3", event_id="unknown", sequence=3, event_type="custom", payload={"text": "secret"}, created_at=base))
        real_db.commit()
        by_id = {e["eventId"]: e for e in _as(OTHER, []).get("/v1/a2a/agent-1/tasks/t3/events", headers=HEADERS).json()["events"]}
        assert by_id["leak"]["payload"] == {"message_id": "m"}
        assert by_id["unknown"]["payload"] is None

    def test_manager_gets_the_payload_as_stored(self, real_db):
        """A caller who manages the agent reads the whole payload."""
        real_db.add(A2ATaskEvent(a2a_agent_id="agent-1", task_id="t0", event_id="full", sequence=99, event_type="custom", payload={"text": "x"}, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)))
        real_db.commit()
        events = _as(OWNER, ["team-1"]).get(EVENTS, params={"pageSize": 100}, headers=HEADERS).json()["events"]
        assert events[-1]["payload"] == {"text": "x"}

    def test_a_read_of_the_events_is_audited_with_ids_only(self):
        """A successful read records one audit entry that holds IDs and no payload."""
        with patch("mcpgateway.main.get_audit_trail_service") as audit:
            assert _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS).status_code == 200
        kwargs = audit.return_value.log_action.call_args.kwargs
        assert kwargs["action"] == "read_a2a_task_events"
        assert kwargs["details"] == {"agent_id": "agent-1"}

    def test_creator_reads_the_events_of_their_own_task(self):
        """A caller who does not manage the agent reads the events of the task they created."""
        response = _as(OTHER, []).get("/v1/a2a/agent-1/tasks/t3/events", headers=HEADERS)
        assert response.status_code == 200
        assert [e["eventId"] for e in response.json()["events"]] == ["mine"]

    def test_creator_cannot_read_the_events_of_a_task_another_caller_created(self):
        """The events of a task follow the task: another non-manager gets 404, like the single-task route."""
        assert _as(THIRD, []).get("/v1/a2a/agent-1/tasks/t3/events", headers=HEADERS).status_code == 404

    def test_caller_outside_the_team_cannot_read_a_team_agent(self, events_db):
        """A caller who cannot see the agent gets 404 and learns nothing about its tasks."""
        events_db.add(A2AAgent(id="agent-3", name="c", slug="c", endpoint_url="https://third.example.com", owner_email=OWNER, visibility="team", team_id="team-9"))
        events_db.add(A2ATask(id="row-y", a2a_agent_id="agent-3", task_id="t0", state="working"))
        events_db.commit()
        assert _as(OTHER, []).get("/v1/a2a/agent-3/tasks/t0/events", headers=HEADERS).status_code == 404


@pytest.mark.usefixtures("events_db")
class TestTaskEventsDenyPaths:
    """The events route refuses a caller without the permission, without authentication, or when A2A is off."""

    def test_missing_permission_is_403(self):
        """a2a.read is required."""
        with patch("mcpgateway.middleware.rbac.PermissionService.check_permission", new=AsyncMock(return_value=False)):
            assert _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS).status_code == 403

    def test_unauthenticated_is_401(self):
        """A request without credentials does not reach the route."""
        app.dependency_overrides.pop(get_current_user_with_permissions, None)
        assert TestClient(app).get(EVENTS).status_code == 401

    def test_a2a_disabled_is_404(self, allow_rbac):
        """With A2A turned off, an authenticated caller gets the typed 404."""
        with patch("mcpgateway.main.settings.mcpgateway_a2a_enabled", False):
            response = _as(OWNER, ["team-1"]).get(EVENTS, headers=HEADERS)
        assert response.status_code == 404


class TestManageAccess:
    """check_agent_manage_access on the service."""

    @pytest.mark.asyncio
    async def test_unknown_agent_denied(self, real_db):
        """A missing agent is denied."""
        assert not await A2AAgentService().check_agent_manage_access(real_db, "nope", OWNER, ["team-1"])

    @pytest.mark.asyncio
    async def test_owner_allowed_other_denied(self, real_db):
        """The owner passes and a different user fails."""
        svc = A2AAgentService()
        assert await svc.check_agent_manage_access(real_db, "agent-1", OWNER, ["team-1"])
        assert not await svc.check_agent_manage_access(real_db, "agent-1", OTHER, ["team-1"])

    @pytest.mark.asyncio
    async def test_anonymous_requires_admin_bypass(self, real_db):
        """Without an email, only admin bypass (token_teams None) passes."""
        svc = A2AAgentService()
        assert await svc.check_agent_manage_access(real_db, "agent-1", None, None)
        assert not await svc.check_agent_manage_access(real_db, "agent-1", None, [])


class TestOpenApiTypes:
    """The task routes declare typed responses (issue #7796)."""

    def test_task_routes_reference_models(self):
        """Each task route names its response model in OpenAPI."""
        schema = app.openapi()
        path = "/v1/a2a/{agent_id}/tasks"

        def ref(route: str, method: str) -> str:
            return schema["paths"][route][method]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]

        assert ref(path, "get").endswith("/A2ATaskListResponse")
        counts = schema["components"]["schemas"]["A2ATaskListResponse"]["properties"]["stateCounts"]
        assert counts["type"] == "object" and counts["additionalProperties"] == {"type": "integer"}
        assert ref(f"{path}/{{task_id}}", "get").endswith("/A2ATaskResponse")
        assert ref(f"{path}/{{task_id}}/cancel", "post").endswith("/A2ATaskResponse")
        assert ref(f"{path}/{{task_id}}/events", "get").endswith("/A2ATaskEventListResponse")
        assert ref(f"{path}/{{task_id}}/pushNotificationConfigs", "get").endswith("/A2APushNotificationConfigListResponse")
        register = schema["paths"][f"{path}/{{task_id}}/pushNotificationConfigs"]["post"]["responses"]
        for status in ("200", "201"):
            assert register[status]["content"]["application/json"]["schema"]["$ref"].endswith("/A2APushNotificationConfigRead")
        assert ref(f"{path}/{{task_id}}/pushNotificationConfigs/{{config_id}}", "get").endswith("/A2APushNotificationConfigRead")
        assert ref(f"{path}/{{task_id}}/pushNotificationConfigs/{{config_id}}", "delete").endswith("/A2APushNotificationConfigDeleteResponse")

    def test_task_model_requires_severity_and_state(self):
        """The task model marks the id, status, and metadata as required."""
        props = app.openapi()["components"]["schemas"]["A2ATaskResponse"]["required"]
        assert {"id", "status", "metadata"} <= set(props)
