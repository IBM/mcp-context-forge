# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_tool_service_deprecated.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for storing the tool ``deprecated`` flag (issue #7816).
"""

# Standard
from urllib.parse import urlparse
import uuid

# Third-Party
import pytest
from sqlalchemy import select

# First-Party
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import ToolCreate, ToolUpdate
from mcpgateway.services.tool_service import ToolService

OWNER = "owner@example.com"


@pytest.fixture
def tool_service(monkeypatch):
    """A ToolService that never resolves hostnames."""

    async def validate_without_pinning(value: str, _field_name: str = "URL"):
        parsed = urlparse(value)
        return {"validated_url": value, "hostname": parsed.hostname, "original_authority": parsed.netloc, "resolved_ip": None}

    monkeypatch.setattr("mcpgateway.services.tool_service.SecurityValidator.validate_url_for_connection_pinning", validate_without_pinning)
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.ssrf_protection_enabled", False)
    return ToolService()


def _tool_create(name: str, **extra) -> ToolCreate:
    """Build a REST tool with the given name."""
    return ToolCreate(name=name, url="http://example.com/tools/x", integration_type="REST", request_type="GET", **extra)


def _stored(db, name: str) -> DbTool:
    """Read the tool row back from the database."""
    db.expire_all()
    return db.execute(select(DbTool).where(DbTool.original_name == name)).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra,expected", [({"deprecated": True}, True), ({"deprecated": False}, False), ({"deprecated": None}, False), ({}, False)])
async def test_register_tool_stores_deprecated(tool_service, test_db, extra, expected):
    """Single registration stores the requested flag."""
    name = f"dep-{uuid.uuid4().hex[:8]}"

    created = await tool_service.register_tool(test_db, _tool_create(name, **extra))

    assert created.deprecated is expected
    assert _stored(test_db, name).deprecated is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,extra,expected", [(False, {"deprecated": True}, True), (True, {"deprecated": False}, False), (True, {"deprecated": None}, True), (True, {}, True)])
async def test_update_tool_applies_only_explicit_deprecated(tool_service, test_db, initial, extra, expected):
    """An update applies an explicit Boolean and keeps the stored flag otherwise."""
    name = f"dep-{uuid.uuid4().hex[:8]}"
    created = await tool_service.register_tool(test_db, _tool_create(name))
    _stored(test_db, name).deprecated = initial
    test_db.commit()

    updated = await tool_service.update_tool(test_db, created.id, ToolUpdate(**extra))

    assert updated.deprecated is expected
    assert _stored(test_db, name).deprecated is expected


@pytest.mark.asyncio
async def test_bulk_registration_stores_deprecated(tool_service, test_db):
    """Bulk registration stores the requested flag."""
    name = f"dep-{uuid.uuid4().hex[:8]}"

    stats = await tool_service.register_tools_bulk(test_db, [_tool_create(name, deprecated=True)])

    assert stats["created"] == 1, stats
    assert _stored(test_db, name).deprecated is True


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,extra,expected", [(False, {"deprecated": True}, True), (True, {"deprecated": False}, False), (True, {"deprecated": None}, True), (True, {}, True)])
async def test_bulk_conflict_update_applies_only_explicit_deprecated(tool_service, test_db, initial, extra, expected):
    """A bulk conflict update does not let the schema default clear the stored flag."""
    name = f"dep-{uuid.uuid4().hex[:8]}"
    await tool_service.register_tools_bulk(test_db, [_tool_create(name)], created_by=OWNER)
    _stored(test_db, name).deprecated = initial
    test_db.commit()

    stats = await tool_service.register_tools_bulk(test_db, [_tool_create(name, **extra)], created_by=OWNER, conflict_strategy="update", user_email=OWNER)

    assert stats["updated"] == 1, stats
    assert _stored(test_db, name).deprecated is expected
