# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_agent_card_by_id_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks for ``GET /v1/a2a/{agent_id}/card`` against an isolated gateway subprocess.

The gateway uses a private SQLite DB and real HTTP requests. Authentication,
RBAC, token scoping, and visibility run exactly as in production.
"""

# Standard
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import uuid

# Third-Party
import httpx
import pytest

# First-Party
from tests.helpers.auth import make_auth_headers, make_test_jwt

pytestmark = pytest.mark.e2e
_REPO_ROOT = Path(__file__).resolve().parents[3]

ADMIN_EMAIL = "admin@example.com"
OTHER_EMAIL = "other@example.com"


def _free_port():
    """Return an ephemeral loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _bearer(email, signing_key, **kwargs):
    """Return Authorization headers for a JWT signed with the gateway key."""
    return make_auth_headers(make_test_jwt(email, secret=signing_key, algorithm="HS256", **kwargs))


@pytest.fixture(scope="module")
def card_gateway(tmp_path_factory):
    """Start an authenticated gateway and seed agents of every visibility.

    Yields a namespace-like dict with the admin client, the signing key, and the
    IDs of the seeded agents and virtual server.
    """
    tmp_path = tmp_path_factory.mktemp("a2a-card-gateway")
    db_path = tmp_path / "gateway.db"
    gateway_port = _free_port()
    signing_key = secrets.token_urlsafe(48)

    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
        if key in os.environ
    }
    env.update({
        "PYTHONPATH": str(_REPO_ROOT),
        "DATABASE_URL": f"sqlite:///{db_path}",
        "CACHE_TYPE": "memory",
        "REDIS_URL": "",
        "JWT_SECRET_KEY": signing_key,
        "AUTH_ENCRYPTION_SECRET": secrets.token_urlsafe(48),
        "PLATFORM_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "DEFAULT_USER_PASSWORD": secrets.token_urlsafe(32),
        "PLATFORM_ADMIN_EMAIL": ADMIN_EMAIL,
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
        "PYTHONIOENCODING": "utf-8",
    })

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
            admin_headers = _bearer(ADMIN_EMAIL, signing_key, is_admin=True, teams=None)
            with httpx.Client(base_url=base_url, headers=admin_headers, timeout=15, trust_env=False) as client:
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

                response = client.post("/auth/email/admin/users", json={"email": OTHER_EMAIL, "password": secrets.token_urlsafe(24), "full_name": "Other User"})
                assert response.status_code in (200, 201), response.text

                agent_ids = {}
                for visibility in ("public", "private"):
                    response = client.post(
                        "/v1/a2a",
                        json={
                            "agent": {
                                "name": f"card-{visibility}-agent",
                                "description": f"{visibility} agent",
                                "endpoint_url": "http://127.0.0.1:9/invoke",
                                "agent_type": "generic",
                                "capabilities": {"skills": [{"id": f"{visibility}-skill", "name": f"{visibility} skill"}]},
                            },
                            "visibility": visibility,
                        },
                    )
                    assert response.status_code in (200, 201), response.text
                    agent_ids[visibility] = response.json()["id"]

                response = client.post(
                    "/servers",
                    json={
                        "server": {"name": "card-public-server", "description": "A2A-exposing server", "associated_a2a_agents": list(agent_ids.values())},
                        "visibility": "public",
                    },
                )
                assert response.status_code in (200, 201), response.text
                server_id = response.json()["id"]

            connection = sqlite3.connect(db_path)
            try:
                other_team_id = connection.execute("SELECT team_id FROM email_team_members WHERE user_email = ?", (OTHER_EMAIL,)).fetchone()[0]
                connection.execute(
                    "INSERT INTO server_interfaces (id, server_id, protocol, binding, version, enabled, created_at, updated_at) "
                    "VALUES (?, ?, 'a2a', 'http://127.0.0.1:9/a2a', '1.0', 1, datetime('now'), datetime('now'))",
                    (str(uuid.uuid4()), server_id),
                )
                connection.commit()
            finally:
                connection.close()

            yield {"base_url": base_url, "key": signing_key, "agents": agent_ids, "server_id": server_id, "other_team_id": other_team_id}
        finally:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def _get(gateway, path, headers=None):
    """Issue a GET against the gateway without environment proxies."""
    with httpx.Client(base_url=gateway["base_url"], timeout=15, trust_env=False) as client:
        return client.get(path, headers=headers or {})


def test_card_for_public_agent(card_gateway):
    """An authorized admin reads a standalone agent's card, and the response is not cacheable."""
    headers = _bearer(ADMIN_EMAIL, card_gateway["key"], is_admin=True, teams=None)
    response = _get(card_gateway, f"/v1/a2a/{card_gateway['agents']['public']}/card", headers)
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "card-public-agent"
    assert {part.strip() for part in response.headers["cache-control"].split(",")} >= {"private", "no-store"}


def test_card_falls_back_to_virtual_server(card_gateway):
    """A virtual server ID resolves to a server card that lists the skills of attached agents."""
    admin = _bearer(ADMIN_EMAIL, card_gateway["key"], is_admin=True, teams=None)
    response = _get(card_gateway, f"/v1/a2a/{card_gateway['server_id']}/card", admin)
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "card-public-server"
    assert {skill["id"] for skill in response.json()["skills"]} == {"public-skill", "private-skill"}


def test_server_card_hides_private_agent_skills_from_other_user(card_gateway):
    """A public-only caller sees a public server but never the skills of the admin's private agent."""
    other = _bearer(OTHER_EMAIL, card_gateway["key"], teams=[])
    response = _get(card_gateway, f"/v1/a2a/{card_gateway['server_id']}/card", other)
    assert response.status_code == 200, response.text
    assert "private-skill" not in {skill["id"] for skill in response.json()["skills"]}


def test_unknown_id_returns_404(card_gateway):
    """An unknown ID returns 404."""
    headers = _bearer(ADMIN_EMAIL, card_gateway["key"], is_admin=True, teams=None)
    assert _get(card_gateway, "/v1/a2a/does-not-exist/card", headers).status_code == 404


def test_private_agent_of_another_user_returns_404(card_gateway):
    """A non-owner gets a 404 that does not reveal the agent exists, for public-only and own-team tokens."""
    path = f"/v1/a2a/{card_gateway['agents']['private']}/card"
    for teams in ([], [card_gateway["other_team_id"]]):
        response = _get(card_gateway, path, _bearer(OTHER_EMAIL, card_gateway["key"], teams=teams))
        assert response.status_code == 404, response.text
        assert card_gateway["agents"]["private"] not in response.text


def test_missing_token_returns_401(card_gateway):
    """A request without a token is rejected."""
    assert _get(card_gateway, f"/v1/a2a/{card_gateway['agents']['public']}/card").status_code == 401


def test_token_without_a2a_read_returns_403(card_gateway):
    """A token whose scope omits a2a.read is rejected even for an admin identity."""
    headers = _bearer(ADMIN_EMAIL, card_gateway["key"], is_admin=True, teams=None, scopes={"permissions": ["tools.read"]})
    assert _get(card_gateway, f"/v1/a2a/{card_gateway['agents']['public']}/card", headers).status_code == 403


SKILL = {"id": "summarize", "name": "Summarize", "description": "Summarize text", "tags": ["text"]}


def _admin_client(gateway):
    """Return an admin HTTP client for the gateway."""
    headers = _bearer(ADMIN_EMAIL, gateway["key"], is_admin=True, teams=None)
    return httpx.Client(base_url=gateway["base_url"], headers=headers, timeout=15, trust_env=False)


def _create_agent(client, name, **fields):
    """Create a public agent and return its read payload."""
    body = {"name": name, "endpoint_url": "http://127.0.0.1:9/invoke", "agent_type": "generic", **fields}
    response = client.post("/v1/a2a", json={"agent": body, "visibility": "public"})
    assert response.status_code in (200, 201), response.text
    return response.json()


def test_get_agent_by_id_includes_tool_id(card_gateway):
    """GET /v1/a2a/{agent_id} exposes the associated tool ID."""
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"tool-id-detail-{uuid.uuid4().hex[:8]}")
        response = client.get(f"/v1/a2a/{agent['id']}")

        assert response.status_code == 200, response.text
        tool_id = response.json().get("toolId")
        assert tool_id == agent["toolId"]

        tool_response = client.get(f"/tools/{tool_id}")
        assert tool_response.status_code == 200, tool_response.text
        assert tool_response.json()["annotations"]["a2a_agent_id"] == agent["id"]


def test_list_agents_includes_tool_id(card_gateway):
    """GET /v1/a2a exposes the associated tool ID in each agent."""
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"tool-id-list-{uuid.uuid4().hex[:8]}")
        response = client.get("/v1/a2a")

        assert response.status_code == 200, response.text
        listed_agent = next(
            (item for item in response.json() if item["id"] == agent["id"]),
            None,
        )
        assert listed_agent is not None
        tool_id = listed_agent.get("toolId")
        assert tool_id == agent["toolId"]

        tool_response = client.get(f"/tools/{tool_id}")
        assert tool_response.status_code == 200, tool_response.text
        assert tool_response.json()["annotations"]["a2a_agent_id"] == agent["id"]


def test_tool_id_becomes_null_after_tool_deletion(card_gateway):
    """Agent detail and list responses expose None after its tool is deleted."""
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"tool-id-delete-{uuid.uuid4().hex[:8]}")
        tool_id = agent.get("toolId")
        assert tool_id is not None

        delete_response = client.delete(f"/tools/{tool_id}")
        assert delete_response.status_code == 200, delete_response.text

        detail_response = client.get(f"/v1/a2a/{agent['id']}")
        assert detail_response.status_code == 200, detail_response.text
        assert detail_response.json().get("toolId") is None

        list_response = client.get("/v1/a2a")
        assert list_response.status_code == 200, list_response.text
        listed_agent = next(
            (item for item in list_response.json() if item["id"] == agent["id"]),
            None,
        )
        assert listed_agent is not None
        assert listed_agent.get("toolId") is None


def test_create_with_skills_publishes_them_on_card(card_gateway):
    """Skills sent at creation are stored on the agent and published on its card."""
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"skills-create-{uuid.uuid4().hex[:8]}", skills=[SKILL])
        assert agent["skills"] == [SKILL]
        card = client.get(f"/v1/a2a/{agent['id']}/card")
    assert card.status_code == 200, card.text
    assert card.json()["skills"] == [SKILL]


def test_update_with_only_skills_keeps_capabilities(card_gateway):
    """An update that sends only skills changes the card skills and leaves capabilities unchanged."""
    capabilities = {"streaming": True, "pushNotifications": True}
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"skills-update-{uuid.uuid4().hex[:8]}", capabilities=capabilities)
        response = client.put(f"/a2a/{agent['id']}", json={"skills": [SKILL]})
        assert response.status_code == 200, response.text
        assert response.json()["capabilities"] == capabilities
        card = client.get(f"/v1/a2a/{agent['id']}/card")
    assert card.json()["skills"] == [SKILL]
    assert card.json()["capabilities"]["streaming"] is True


def test_legacy_capabilities_skills_fallback_and_empty_override(card_gateway):
    """An agent without the skills field publishes capabilities skills. An explicit empty list overrides them."""
    legacy = {"id": "legacy", "name": "Legacy", "description": "Old", "tags": []}
    with _admin_client(card_gateway) as client:
        agent = _create_agent(client, f"skills-legacy-{uuid.uuid4().hex[:8]}", capabilities={"skills": [legacy]})
        assert client.get(f"/v1/a2a/{agent['id']}/card").json()["skills"] == [legacy]
        assert client.put(f"/a2a/{agent['id']}", json={"skills": []}).status_code == 200
        assert client.get(f"/v1/a2a/{agent['id']}/card").json()["skills"] == []


@pytest.mark.parametrize(
    "skills",
    [
        [{**SKILL, "name": "<script>alert(1)</script>"}],
        [{**SKILL, "description": "<img src=x onerror=alert(1)>"}],
        [SKILL, SKILL],
        [{**SKILL, "tags": ["x" * 100000]}],
    ],
)
def test_invalid_skills_are_rejected(card_gateway, skills):
    """Markup, duplicate ids, and oversized values return 422."""
    with _admin_client(card_gateway) as client:
        response = client.post(
            "/v1/a2a",
            json={"agent": {"name": f"skills-bad-{uuid.uuid4().hex[:8]}", "endpoint_url": "http://127.0.0.1:9/invoke", "skills": skills}, "visibility": "public"},
        )
    assert response.status_code == 422, response.text
