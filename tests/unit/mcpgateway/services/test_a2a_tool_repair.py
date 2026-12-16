# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_tool_repair.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Registration, update and card apply of A2A agents against a real SQLite database and the real tool service (#7604).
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
from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate
from mcpgateway.services.a2a_service import A2AAgentService, A2AAgentToolSyncError
from mcpgateway.services.tool_service import ToolService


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


async def test_register_agent_creates_and_links_the_tool(service, engine):
    """A registration persists the tool and links it to the agent."""
    with Session(engine) as db:
        created = await service.register_agent(db, A2AAgentCreate(name="Agent", endpoint_url="https://agent.example.com"), created_by="owner@example.com")
    with Session(engine) as db:
        agent = db.get(DbA2AAgent, created.id)
        tool = db.scalar(select(DbTool).where(DbTool.original_name == "a2a_agent"))
        assert tool is not None
        assert agent.tool_id == tool.id


async def test_register_agent_passes_the_caller_scope_to_tool_creation(service, engine, monkeypatch):
    """Tool creation receives the caller scope and the creator metadata of the registration."""
    # First-Party
    from mcpgateway.services.tool_service import tool_service

    spy = AsyncMock(wraps=tool_service.create_tool_from_a2a_agent)
    monkeypatch.setattr(tool_service, "create_tool_from_a2a_agent", spy)
    with Session(engine) as db:
        await service.register_agent(
            db,
            A2AAgentCreate(name="Agent", endpoint_url="https://agent.example.com"),
            created_by="creator",
            created_from_ip="10.0.0.1",
            created_via="api",
            created_user_agent="pytest",
            owner_email="owner@example.com",
            token_teams=["team-1"],
        )

    kwargs = spy.await_args.kwargs
    assert (kwargs["token_teams"], kwargs["user_email"], kwargs["created_by"]) == (["team-1"], "owner@example.com", "creator")
    assert (kwargs["created_from_ip"], kwargs["created_via"], kwargs["created_user_agent"]) == ("10.0.0.1", "api", "pytest")


async def _register(service, db, name="Agent", **kwargs):
    """Register an agent and return its ID."""
    created = await service.register_agent(db, A2AAgentCreate(name=name, endpoint_url="https://agent.example.com"), created_by="owner@example.com", owner_email="owner@example.com", **kwargs)
    return created.id


def _drop_tool(db, agent_id, keep_dangling_id=None):
    """Remove the tool of an agent, leave the agent without a tool or with a dangling tool ID."""
    agent = db.get(DbA2AAgent, agent_id)
    tool = db.get(DbTool, agent.tool_id)
    agent.tool_id = None
    db.flush()
    db.delete(tool)
    agent.tool_id = keep_dangling_id
    db.commit()


async def test_update_agent_creates_the_missing_tool(service, engine):
    """An update gives an agent without a tool its tool."""
    with Session(engine) as db:
        agent_id = await _register(service, db)
        _drop_tool(db, agent_id)
        assert db.get(DbA2AAgent, agent_id).tool_id is None

        await service.update_agent(db, agent_id, A2AAgentUpdate(description="new"), modified_by="owner@example.com", user_email="owner@example.com")

    with Session(engine) as db:
        agent = db.get(DbA2AAgent, agent_id)
        tool = db.scalar(select(DbTool).where(DbTool.original_name == "a2a_agent"))
        assert tool is not None and agent.tool_id == tool.id


async def test_update_agent_replaces_a_dangling_tool_id(service, engine):
    """An agent whose tool_id points to no tool gets a new tool and a valid tool_id."""
    with Session(engine) as db:
        agent_id = await _register(service, db)
        _drop_tool(db, agent_id, keep_dangling_id="gone-tool-id")

        await service.update_agent(db, agent_id, A2AAgentUpdate(description="new"), modified_by="owner@example.com", user_email="owner@example.com")

    with Session(engine) as db:
        tool = db.scalar(select(DbTool).where(DbTool.original_name == "a2a_agent"))
        assert tool is not None
        assert db.get(DbA2AAgent, agent_id).tool_id == tool.id


async def test_update_agent_reports_a_tool_that_cannot_be_created(service, engine):
    """An agent without a tool gets an error when a tool of another owner blocks the name. The update stays saved."""
    with Session(engine) as db:
        agent_id = await _register(service, db)
        _drop_tool(db, agent_id)
        db.add(DbTool(original_name="a2a_agent", name="a2a_agent", url="https://other.example.com", integration_type="REST", request_type="GET", input_schema={}, visibility="public"))
        db.commit()

        with pytest.raises(A2AAgentToolSyncError) as raised:
            await service.update_agent(db, agent_id, A2AAgentUpdate(description="saved anyway"), modified_by="owner@example.com", user_email="owner@example.com")

    assert "other.example.com" not in str(raised.value)
    with Session(engine) as db:
        agent = db.get(DbA2AAgent, agent_id)
        assert agent.description == "saved anyway"
        assert agent.tool_id is None


@pytest.mark.parametrize(
    ("visibility", "user_email", "modified_by", "allowed"),
    [
        ("public", None, None, True),
        ("private", "owner@example.com", None, True),
        ("private", None, "owner@example.com", True),
        ("private", None, None, False),
        ("private", "other@example.com", "other@example.com", False),
    ],
    ids=["public-anonymous", "private-owner-email", "private-owner-modifier", "private-anonymous", "private-other-user"],
)
async def test_tool_creation_on_update_checks_the_caller(service, engine, visibility, user_email, modified_by, allowed):
    """The tool of a private agent is created for its owner and refused for anyone else."""
    # First-Party
    from mcpgateway.services.tool_service import ToolError, tool_service

    with Session(engine) as db:
        agent_id = await _register(service, db, visibility=visibility)
        _drop_tool(db, agent_id)
        agent = db.get(DbA2AAgent, agent_id)

        if allowed:
            tool = await tool_service.update_tool_from_a2a_agent(
                db, agent, modified_by=modified_by, modified_from_ip="10.0.0.2", modified_via="api", modified_user_agent="pytest", user_email=user_email
            )
            row = db.get(DbTool, agent.tool_id)
            assert tool is not None
            assert (row.created_by, row.created_from_ip, row.created_via, row.created_user_agent) == (modified_by, "10.0.0.2", "api", "pytest")
        else:
            with pytest.raises(ToolError):
                await tool_service.update_tool_from_a2a_agent(db, agent, modified_by=modified_by, user_email=user_email)
            assert agent.tool_id is None


async def test_card_apply_creates_the_missing_tool(service, engine):
    """Applying a card gives an agent without a tool its tool, for the user who applied it."""
    with Session(engine) as db:
        agent_id = await _register(service, db, visibility="private")
        _drop_tool(db, agent_id)
        agent = db.get(DbA2AAgent, agent_id)

        await service._sync_tool_after_card_apply(db, agent, "owner@example.com", None)

        assert db.get(DbA2AAgent, agent_id).tool_id is not None


async def test_tool_committed_before_a_later_failure_leaves_no_orphan(service, engine, monkeypatch):
    """When a step after the tool commit fails, the registration removes the agent and its tool, and the name stays free."""
    # First-Party
    from mcpgateway.services.tool_service import tool_service

    real_create = tool_service.create_tool_from_a2a_agent

    async def create_then_fail(*args, **kwargs):
        await real_create(*args, **kwargs)
        raise RuntimeError("failure after the tool commit")

    invalidated = AsyncMock()
    monkeypatch.setattr(tool_service, "create_tool_from_a2a_agent", create_then_fail)
    monkeypatch.setattr(A2AAgentService, "_invalidate_after_agent_removal", invalidated)
    with Session(engine) as db:
        with pytest.raises(Exception, match="could not create its tool"):
            await service.register_agent(db, A2AAgentCreate(name="Agent", endpoint_url="https://agent.example.com"), created_by="owner@example.com")

    with Session(engine) as db:
        assert db.scalar(select(DbTool.id)) is None
        assert db.scalar(select(DbA2AAgent.id)) is None
    invalidated.assert_awaited_once()

    monkeypatch.setattr(tool_service, "create_tool_from_a2a_agent", real_create)
    with Session(engine) as db:
        await service.register_agent(db, A2AAgentCreate(name="Agent", endpoint_url="https://agent.example.com"), created_by="owner@example.com")


async def test_abort_tolerates_an_agent_that_is_already_gone(service, engine):
    """Cleanup of an agent that another request already deleted succeeds and reports it as removed."""
    agent = MagicMock(team_id=None, owner_email=None)
    with Session(engine) as db:
        removed = await service._abort_registration_without_tool(db, agent, "missing-id", "ghost", Exception("tool fail"), created_by=None, created_from_ip=None, created_user_agent=None)

    assert removed is True
