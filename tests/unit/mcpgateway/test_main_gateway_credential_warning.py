# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_main_gateway_credential_warning.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the _warn_tools_without_gateway_credentials startup check.
"""

# Standard
import logging
from unittest.mock import MagicMock

# Third-Party
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
import mcpgateway.db as db_mod
import mcpgateway.main as main_mod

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
    yield session_factory
    engine.dispose()


def _seed(factory):
    """Create one gateway per visibility and one REST tool per owner kind; return the ids of the tools that must be listed."""
    with factory() as db:
        for email, is_admin in ((OWNER, False), (ADMIN, True), (TEAM_OWNER, False), (MEMBER, False)):
            db.add(db_mod.EmailUser(email=email, password_hash="x", full_name=email, is_admin=is_admin))  # pragma: allowlist secret
        team = db_mod.EmailTeam(name="T", slug="t", created_by=OWNER, is_personal=False)
        db.add(team)
        db.flush()
        db.add(db_mod.EmailTeamMember(team_id=team.id, user_email=TEAM_OWNER, role="owner", is_active=True))
        db.add(db_mod.EmailTeamMember(team_id=team.id, user_email=MEMBER, role="member", is_active=True))
        gateways = {}
        for visibility in ("team", "public"):
            gw = db_mod.Gateway(name=f"gw-{visibility}", slug=f"gw-{visibility}", url=f"http://{visibility}.example/mcp", capabilities={}, visibility=visibility, team_id=team.id, owner_email=OWNER)
            db.add(gw)
            db.flush()
            gateways[visibility] = gw.id
        expected = []
        for visibility, owner, listed in (
            ("team", OWNER, False),
            ("team", ADMIN, False),
            ("team", TEAM_OWNER, False),
            ("team", MEMBER, True),
            ("team", None, True),
            ("public", TEAM_OWNER, True),
        ):
            tool = db_mod.Tool(
                original_name=f"t-{visibility}-{owner}", url="http://tool.example/x", integration_type="REST", request_type="POST", input_schema={}, gateway_id=gateways[visibility], owner_email=owner
            )
            db.add(tool)
            db.flush()
            if listed:
                expected.append(tool.id)
        db.add(db_mod.Tool(original_name="t-mcp", url="http://tool.example/m", integration_type="MCP", request_type="SSE", input_schema={}, gateway_id=gateways["team"], owner_email=MEMBER))
        db.commit()
        return expected


def test_warning_lists_only_tools_whose_owner_fails_the_bind_check(factory, caplog):
    expected = _seed(factory)

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        main_mod._warn_tools_without_gateway_credentials()  # pylint: disable=protected-access

    [record] = [r for r in caplog.records if "get no gateway credential" in r.getMessage()]
    message = record.getMessage()
    assert message.startswith(f"{len(expected)} REST tool(s)")
    for tool_id in expected:
        assert tool_id in message


def test_no_warning_without_affected_tools(factory, caplog):
    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        main_mod._warn_tools_without_gateway_credentials()  # pylint: disable=protected-access

    assert not [r for r in caplog.records if "gateway credential" in r.getMessage()]


def test_database_error_is_logged_and_ignored(monkeypatch, caplog):
    monkeypatch.setattr(main_mod, "SessionLocal", MagicMock(side_effect=SQLAlchemyError("down")))

    with caplog.at_level(logging.WARNING, logger=main_mod.logger.name):
        main_mod._warn_tools_without_gateway_credentials()  # pylint: disable=protected-access

    assert any("Gateway credential check skipped" in r.getMessage() for r in caplog.records)
