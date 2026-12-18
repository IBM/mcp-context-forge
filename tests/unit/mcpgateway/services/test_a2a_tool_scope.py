# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_tool_scope.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Scope of the tool of an A2A agent, against a real SQLite database and the real agent and tool services (#7668).
"""

# Standard
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import Base
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate, ToolCreate
from mcpgateway.services.a2a_service import A2AAgentNameConflictError, A2AAgentService, A2ARegistrationToolConflictError
from mcpgateway.services.tool_service import ToolService
from mcpgateway.utils.services_auth import decode_auth

ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.fixture
def engine():
    """Create an in-memory database with every table."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def service(monkeypatch):
    """Create the agent service with its caches and audit trail replaced, and a fresh tool service."""
    monkeypatch.setattr("mcpgateway.services.tool_service.tool_service", ToolService())
    monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: MagicMock(invalidate_agents=AsyncMock()))
    monkeypatch.setattr("mcpgateway.services.a2a_service._schedule_a2a_invalidation", MagicMock())
    monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", MagicMock)
    monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
    return A2AAgentService()


async def _register(service, db, name, owner, team_id, visibility, endpoint="https://agent.example.com", token="token"):
    """Register an agent with a bearer token through the real service and return its ID."""
    created = await service.register_agent(
        db,
        A2AAgentCreate(name=name, endpoint_url=endpoint, auth_type="bearer", auth_token=token),
        created_by=owner,
        owner_email=owner,
        team_id=team_id,
        visibility=visibility,
        token_teams=[team_id] if team_id else None,
    )
    return created.id


def _a2a_tools(db):
    """Return every tool of type A2A."""
    return db.scalars(select(DbTool).where(DbTool.integration_type == "A2A")).all()


@pytest.mark.parametrize(
    ("visibility", "team_a", "team_b"),
    [
        ("team", "team-a", "team-b"),
        ("private", "team-a", "team-b"),
        ("private", "team-a", "team-a"),
        ("private", None, None),
    ],
    ids=["team-two-teams", "private-two-teams", "private-same-team-two-owners", "private-no-team-two-owners"],
)
async def test_same_agent_name_in_two_scopes_gets_two_tools(service, engine, visibility, team_a, team_b):
    """Each agent gets its own tool with its own url and auth_value, and a delete leaves the other tool intact.

    Invocation follows the ``a2a_agent_id`` annotation of the tool and calls that agent with its ``auth_value``.
    """
    with Session(engine) as db:
        agent_a = await _register(service, db, "Router", ALICE, team_a, visibility, endpoint="https://a.example.com", token="token-a")
        agent_b = await _register(service, db, "Router", BOB, team_b, visibility, endpoint="https://b.example.com", token="token-b")

    with Session(engine) as db:
        a, b = db.get(DbA2AAgent, agent_a), db.get(DbA2AAgent, agent_b)
        tool_a, tool_b = db.get(DbTool, a.tool_id), db.get(DbTool, b.tool_id)
        assert tool_a.id != tool_b.id
        assert (tool_a.url, tool_a.annotations["a2a_agent_id"], decode_auth(a.auth_value)) == ("https://a.example.com", agent_a, {"Authorization": "Bearer token-a"})
        assert (tool_b.url, tool_b.annotations["a2a_agent_id"], decode_auth(b.auth_value)) == ("https://b.example.com", agent_b, {"Authorization": "Bearer token-b"})
        assert (tool_a.team_id, tool_a.owner_email, tool_b.team_id, tool_b.owner_email) == (team_a, ALICE, team_b, BOB)
        tool_b_id = tool_b.id

        await service.delete_agent(db, agent_a)

    with Session(engine) as db:
        assert db.get(DbA2AAgent, agent_a) is None
        assert [tool.id for tool in _a2a_tools(db)] == [tool_b_id]
        assert db.get(DbA2AAgent, agent_b).tool_id == tool_b_id
        assert db.get(DbTool, tool_b_id).url == "https://b.example.com"


@pytest.mark.parametrize(("first", "second"), [("Router", "Router"), ("my_router", "my-router")], ids=["same-name", "underscore-vs-hyphen"])
async def test_two_public_agents_with_the_same_name_conflict(service, engine, first, second):
    """A second public agent with the same slug is refused, and only the first public tool exists."""
    with Session(engine) as db:
        agent_a = await _register(service, db, first, ALICE, "team-a", "public")
        with pytest.raises(A2AAgentNameConflictError):
            await _register(service, db, second, BOB, "team-b", "public")

    with Session(engine) as db:
        tools = _a2a_tools(db)
        assert [tool.annotations["a2a_agent_id"] for tool in tools] == [agent_a]
        assert db.scalars(select(DbA2AAgent.id)).all() == [agent_a]


async def _register_plain_tool(db, name, owner, team_id, visibility):
    """Register a tool that does not belong to an agent through the real tool service."""
    tool_service = ToolService()
    tool_service._notify_tool_added = AsyncMock()
    created = await tool_service.register_tool(
        db,
        ToolCreate(name=name, url="https://plain.example.com", integration_type="REST", request_type="POST"),
        created_by=owner,
        owner_email=owner,
        team_id=team_id,
        visibility=visibility,
    )
    return created.id


@pytest.mark.parametrize(
    ("visibility", "tool_name"),
    [("public", "a2a_router"), ("public", "a2a-router"), ("team", "a2a_router"), ("team", "a2a-router")],
    ids=["public-underscore", "public-hyphen", "team-underscore", "team-hyphen"],
)
async def test_agent_tool_name_taken_in_its_visibility_scope_conflicts(service, engine, visibility, tool_name):
    """A tool of another owner that holds the slugified name in the same visibility scope blocks the agent with a generic message."""
    with Session(engine) as db:
        plain_tool_id = await _register_plain_tool(db, tool_name, BOB, "team-a", visibility)
        with pytest.raises(A2ARegistrationToolConflictError) as raised:
            await _register(service, db, "Router", ALICE, "team-a", visibility)

    message = str(raised.value)
    assert message == "Agent 'Router' was not registered because its tool name conflicts with an existing tool. Change the agent name."
    assert plain_tool_id not in message and BOB not in message and visibility not in message.lower()
    with Session(engine) as db:
        assert db.scalars(select(DbA2AAgent.id)).all() == []
        assert [tool.id for tool in db.scalars(select(DbTool)).all()] == [plain_tool_id]


async def test_update_relinks_the_own_tool_of_an_agent_without_a_team(service, engine):
    """An agent without a team that lost its tool link gets its own tool back, not a new one."""
    with Session(engine) as db:
        agent_id = await _register(service, db, "Router", ALICE, None, "public")
        own_tool_id = db.get(DbA2AAgent, agent_id).tool_id
        db.get(DbA2AAgent, agent_id).tool_id = None
        db.commit()

        await service.update_agent(db, agent_id, A2AAgentUpdate(description="new"), modified_by=ALICE, user_email=ALICE)

    with Session(engine) as db:
        assert db.get(DbA2AAgent, agent_id).tool_id == own_tool_id
        assert [tool.id for tool in _a2a_tools(db)] == [own_tool_id]


async def test_update_creates_the_missing_tool_in_the_agent_scope(service, engine):
    """An update that creates a missing tool ignores the same-named tool of another team."""
    with Session(engine) as db:
        agent_a = await _register(service, db, "Router", ALICE, "team-a", "team", endpoint="https://a.example.com")
        agent_b = await _register(service, db, "Router", BOB, "team-b", "team", endpoint="https://b.example.com")
        tool_a_id = db.get(DbA2AAgent, agent_a).tool_id
        b = db.get(DbA2AAgent, agent_b)
        lost_tool = db.get(DbTool, b.tool_id)
        b.tool_id = None
        db.flush()
        db.delete(lost_tool)
        db.commit()

        await service.update_agent(db, agent_b, A2AAgentUpdate(description="new"), modified_by=BOB, user_email=BOB, token_teams=["team-b"])

    with Session(engine) as db:
        tool_b = db.get(DbTool, db.get(DbA2AAgent, agent_b).tool_id)
        assert tool_b.id != tool_a_id
        assert (tool_b.url, tool_b.team_id, tool_b.annotations["a2a_agent_id"]) == ("https://b.example.com", "team-b", agent_b)
        assert db.get(DbTool, tool_a_id).url == "https://a.example.com"


async def test_two_own_tools_with_the_stored_name_give_a_conflict(service, engine):
    """Two tools of the owner without a team that store the same name block the agent with the generic conflict."""
    with Session(engine) as db:
        plain_ids = {await _register_plain_tool(db, "a2a_router", ALICE, None, "private"), await _register_plain_tool(db, "a2a-router", ALICE, None, "private")}
        with pytest.raises(A2ARegistrationToolConflictError):
            await _register(service, db, "Router", ALICE, None, "private")

    with Session(engine) as db:
        assert db.scalars(select(DbA2AAgent.id)).all() == []
        assert set(db.scalars(select(DbTool.id)).all()) == plain_ids


async def test_update_relinks_the_own_tool_next_to_a_same_named_tool(service, engine):
    """An agent that lost its tool link gets its own tool back when another tool of the owner stores the same name."""
    with Session(engine) as db:
        agent_id = await _register(service, db, "Router", ALICE, None, "private")
        own_tool_id = db.get(DbA2AAgent, agent_id).tool_id
        await _register_plain_tool(db, "a2a_router", ALICE, None, "private")
        db.get(DbA2AAgent, agent_id).tool_id = None
        db.commit()

        await service.update_agent(db, agent_id, A2AAgentUpdate(description="new"), modified_by=ALICE, user_email=ALICE)

    with Session(engine) as db:
        assert db.get(DbA2AAgent, agent_id).tool_id == own_tool_id


def _rename_tool(db, tool_id, custom_name):
    """Rename a tool the way ``update_tool`` does, which changes ``name`` but keeps ``original_name``."""
    db.get(DbTool, tool_id).custom_name = custom_name
    db.commit()


@pytest.mark.parametrize(("team_id", "visibility"), [("team-a", "team"), (None, "private")], ids=["team", "private-no-team"])
async def test_update_relinks_the_renamed_own_tool(service, engine, team_id, visibility):
    """An agent that lost its tool link gets its own tool back after the tool was renamed, not a second tool."""
    with Session(engine) as db:
        agent_id = await _register(service, db, "Router", ALICE, team_id, visibility)
        own_tool_id = db.get(DbA2AAgent, agent_id).tool_id
        _rename_tool(db, own_tool_id, "my router")
        assert db.get(DbTool, own_tool_id).name == "my-router"
        db.get(DbA2AAgent, agent_id).tool_id = None
        db.commit()

        await service.update_agent(db, agent_id, A2AAgentUpdate(description="new"), modified_by=ALICE, user_email=ALICE, token_teams=[team_id] if team_id else None)

    with Session(engine) as db:
        assert db.get(DbA2AAgent, agent_id).tool_id == own_tool_id
        assert [tool.id for tool in _a2a_tools(db)] == [own_tool_id]


@pytest.mark.parametrize(("team_id", "visibility"), [("team-a", "team"), (None, "private")], ids=["team", "private-no-team"])
async def test_renamed_plain_tool_does_not_block_the_agent(service, engine, team_id, visibility):
    """A plain tool first named like the agent tool and then renamed no longer holds the name, so the agent gets its own tool."""
    with Session(engine) as db:
        plain_tool_id = await _register_plain_tool(db, "a2a_router", ALICE, team_id, visibility)
        _rename_tool(db, plain_tool_id, "weather")
        agent_id = await _register(service, db, "Router", ALICE, team_id, visibility)

    with Session(engine) as db:
        agent_tool_id = db.get(DbA2AAgent, agent_id).tool_id
        assert agent_tool_id not in (None, plain_tool_id)
        assert db.get(DbTool, agent_tool_id).name == "a2a-router"
        assert db.get(DbTool, plain_tool_id).name == "weather"
