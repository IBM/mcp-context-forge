# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_main_gateway_credential_warning.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the _warn_tools_without_gateway_credentials startup check.
"""

# Standard
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
import mcpgateway.db as db_mod
import mcpgateway.main as main_mod
from mcpgateway.services.team_management_service import TeamManagementService

OWNER = "owner@example.com"
ADMIN = "admin@example.com"
TEAM_OWNER = "lead@example.com"
MEMBER = "member@example.com"


@pytest.fixture
def factory(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db_mod.Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(main_mod, "SessionLocal", session_factory)
    monkeypatch.setattr(main_mod.settings, "platform_admin_email", "root@example.com")
    monkeypatch.setattr(main_mod.settings, "identity_propagation_enabled", True)
    monkeypatch.setattr(TeamManagementService, "_get_auth_cache", lambda _self: None)
    yield session_factory
    engine.dispose()


def _seed(factory, *, passing_only=False):
    """Create one gateway per visibility and one REST tool per owner kind; return the ids of the tools that must be listed.

    The tool of the quiet gateway is not listed: that gateway has no credential at stake.
    A platform admin is listed on the private gateway of another user, as at invocation time.
    """
    with factory() as db:
        for email, is_admin in ((OWNER, False), (ADMIN, True), (TEAM_OWNER, False), (MEMBER, False)):
            db.add(db_mod.EmailUser(email=email, password_hash="x", full_name=email, is_admin=is_admin))  # pragma: allowlist secret
        team = db_mod.EmailTeam(name="T", slug="t", created_by=OWNER, is_personal=False)
        db.add(team)
        db.flush()
        db.add(db_mod.EmailTeamMember(team_id=team.id, user_email=TEAM_OWNER, role="owner", is_active=True))
        db.add(db_mod.EmailTeamMember(team_id=team.id, user_email=MEMBER, role="member", is_active=True))
        gateways = {}
        for visibility in ("team", "public", "private"):
            gw = db_mod.Gateway(name=f"gw-{visibility}", slug=f"gw-{visibility}", url=f"http://{visibility}.example/mcp", capabilities={}, visibility=visibility, team_id=team.id, owner_email=OWNER)
            db.add(gw)
            db.flush()
            gateways[visibility] = gw.id
        expected = []
        for visibility, owner, listed in (
            ("team", OWNER, False),
            ("public", ADMIN, False),
            ("team", ADMIN, False),
            ("team", TEAM_OWNER, False),
            ("team", MEMBER, True),
            ("team", None, True),
            ("public", TEAM_OWNER, True),
            ("private", ADMIN, True),
        ):
            if passing_only and listed:
                continue
            tool = db_mod.Tool(
                original_name=f"t-{visibility}-{owner}", url="http://tool.example/x", integration_type="REST", request_type="POST", input_schema={}, gateway_id=gateways[visibility], owner_email=owner
            )
            db.add(tool)
            db.flush()
            if listed:
                expected.append(tool.id)
        quiet = db_mod.Gateway(name="gw-quiet", slug="gw-quiet", url="http://quiet.example/mcp", capabilities={}, visibility="public", owner_email=OWNER, auth_type="bearer", identity_propagation={"enabled": False})
        db.add(quiet)
        db.flush()
        db.add(db_mod.Tool(original_name="t-quiet", url="http://tool.example/q", integration_type="REST", request_type="POST", input_schema={}, gateway_id=quiet.id, owner_email=MEMBER))
        db.add(db_mod.Tool(original_name="t-mcp", url="http://tool.example/m", integration_type="MCP", request_type="SSE", input_schema={}, gateway_id=gateways["team"], owner_email=MEMBER))
        db.commit()
        return expected


def test_warning_lists_only_tools_whose_owner_fails_the_bind_check(factory, caplog):
    expected = _seed(factory)

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())  # pylint: disable=protected-access

    [record] = [r for r in caplog.records if "get no gateway credential" in r.getMessage()]
    message = record.getMessage()
    assert message.startswith(f"{len(expected)} REST tool(s)")
    for tool_id in expected:
        assert tool_id in message


def test_no_warning_without_affected_tools(factory, caplog):
    _seed(factory, passing_only=True)

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())  # pylint: disable=protected-access

    warnings = [record.getMessage() for record in caplog.records if record.name == main_mod.logger.name and record.levelno >= logging.WARNING]
    assert not any("get no gateway credential" in message or "Gateway credential check skipped" in message for message in warnings), warnings


def test_database_error_is_logged_and_ignored(monkeypatch, caplog):
    monkeypatch.setattr(main_mod, "SessionLocal", MagicMock(side_effect=SQLAlchemyError("down")))

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())  # pylint: disable=protected-access

    assert "Gateway credential check skipped: diagnostic failed (SQLAlchemyError)" in caplog.text


@pytest.mark.parametrize("auth_type, oauth_config, tool_auth_type", [
    ("oauth", {"grant_type": "token-exchange"}, None),
    ("sigv4", None, "sigv4"),
])
def test_warning_covers_gateway_auth_without_identity(factory, monkeypatch, caplog, auth_type, oauth_config, tool_auth_type):
    monkeypatch.setattr(main_mod.settings, "identity_propagation_enabled", False)
    with factory() as db:
        gateway = db_mod.Gateway(name="auth", slug="auth", url="https://gw.example/mcp", capabilities={}, visibility="public", owner_email=OWNER,
                                 auth_type=auth_type, oauth_config=oauth_config)
        db.add(gateway)
        db.flush()
        tool = db_mod.Tool(original_name="client", url="https://tool.example/", integration_type="REST", request_type="POST",
                           input_schema={}, gateway_id=gateway.id, owner_email=None, auth_type=tool_auth_type)
        db.add(tool)
        db.commit()

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())

    [message] = [r.getMessage() for r in caplog.records if "get no gateway credential" in r.getMessage()]
    assert message.endswith(f"Tool ids: {tool.id}")


@pytest.mark.parametrize("count", [20, 21])
def test_warning_reports_full_count_and_a_bounded_sample(factory, caplog, monkeypatch, count):
    with factory() as db:
        gateway = db_mod.Gateway(name="identity", slug="identity", url="https://gw.example/mcp", capabilities={}, visibility="public")
        db.add(gateway)
        db.flush()
        db.add_all([
            db_mod.Tool(id=f"{i:032x}", original_name=f"tool-{i}", url="https://tool.example/", integration_type="REST",
                        request_type="POST", input_schema={}, gateway_id=gateway.id, owner_email=None)
            for i in reversed(range(count))
        ])
        db.commit()
    decision = AsyncMock(wraps=main_mod.tool_service.owner_may_use_gateway_credential)
    monkeypatch.setattr(main_mod.tool_service, "owner_may_use_gateway_credential", decision)

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())

    decision.assert_awaited_once()
    [message] = [r.getMessage() for r in caplog.records if "get no gateway credential" in r.getMessage()]
    assert message.startswith(f"{count} REST tool(s)")
    ids = ", ".join(f"{i:032x}" for i in range(20))
    suffix = " ... and 1 more" if count == 21 else ""
    assert message.endswith(f"Tool ids: {ids}{suffix}")


def test_diagnostic_error_is_logged_without_error_contents(factory, monkeypatch, caplog):
    decision = AsyncMock(side_effect=RuntimeError("test-only credential value"))
    monkeypatch.setattr(main_mod.tool_service, "find_tools_without_gateway_credential", decision)

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        asyncio.run(main_mod._warn_tools_without_gateway_credentials())

    assert "Gateway credential check skipped: diagnostic failed (RuntimeError)" in caplog.text
    assert "test-only credential value" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.asyncio
async def test_startup_credential_scan_memoizes_each_owner_and_gateway_pair(factory, monkeypatch):
    service = main_mod.tool_service
    gateway_ids = ("gateway-allowed", "gateway-denied")
    denied_ids = ["tool-denied-1", "tool-denied-2", "tool-denied-3"]
    with factory.begin() as db:
        for gateway_id in gateway_ids:
            db.add(db_mod.Gateway(id=gateway_id, name=gateway_id, slug=gateway_id, url="https://gw.example/mcp", capabilities={}, visibility="public", owner_email=OWNER))
        db.flush()
        for gateway_id, tool_ids in zip(gateway_ids, (["tool-allowed-1", "tool-allowed-2"], denied_ids)):
            db.add_all(
                db_mod.Tool(id=tool_id, original_name=tool_id, url="https://tool.example/x", integration_type="REST", request_type="POST", input_schema={}, gateway_id=gateway_id, owner_email=MEMBER)
                for tool_id in reversed(tool_ids)
            )

    async def evaluate(_db, _owner, gateway):
        return gateway.id == gateway_ids[0]

    check = AsyncMock(side_effect=evaluate)
    monkeypatch.setattr(service, "owner_may_use_gateway_credential", check)
    with factory() as db:
        assert await service.find_tools_without_gateway_credential(db) == denied_ids
    assert [(call.args[1], call.args[2].id) for call in check.await_args_list] == [(MEMBER, gateway_id) for gateway_id in gateway_ids]
