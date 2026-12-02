# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_gateway_refresh_report.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for reporting effective catalog refresh interval, next refresh time,
and hot/cold classification on GatewayRead (#7016).
"""

# Future
from __future__ import annotations

# Standard
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import pytest

# First-Party
from mcpgateway.schemas import GatewayRead
from mcpgateway.services.gateway_service import GatewayService
from mcpgateway.services.server_classification_service import (
    ServerClassificationService,
    catalog_next_refresh_at,
    catalog_refresh_interval_seconds,
)


def _fake_gateway(**kwargs):
    values = {
        "id": "gw-1",
        "name": "example",
        "url": "https://example.com/mcp",
        "auth_value": None,
        "tags": [],
        "created_by": None,
        "modified_by": None,
        "created_at": None,
        "updated_at": None,
        "version": 1,
        "team": None,
        "refresh_interval_seconds": None,
        "last_refresh_at": None,
        "tools": [],
        "prompts": [],
        "resources": [],
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def test_interval_uses_global_default_when_unclassified():
    """Without an active classification, the global default is used."""
    assert catalog_refresh_interval_seconds(None, None, global_interval=300, classification_enabled=False) == 300
    assert catalog_refresh_interval_seconds(None, None, global_interval=300, classification_enabled=True) == 300


def test_interval_uses_per_gateway_override():
    """A per-gateway interval replaces the global default when classification is inactive."""
    assert catalog_refresh_interval_seconds(120, None, global_interval=300, classification_enabled=True) == 120


def test_interval_hot_uses_one_times_global_or_override():
    """A hot gateway uses the longer of the 1x global interval and the per-gateway override."""
    assert catalog_refresh_interval_seconds(None, "hot", global_interval=300, classification_enabled=True) == 300
    assert catalog_refresh_interval_seconds(600, "hot", global_interval=300, classification_enabled=True) == 600


def test_interval_cold_uses_three_times_global():
    """A cold gateway's effective interval is at least 3x the global default."""
    assert catalog_refresh_interval_seconds(None, "cold", global_interval=300, classification_enabled=True) == 900
    assert catalog_refresh_interval_seconds(120, "cold", global_interval=300, classification_enabled=True) == 900
    assert catalog_refresh_interval_seconds(1200, "cold", global_interval=300, classification_enabled=True) == 1200


def test_interval_ignores_classification_when_flag_off():
    """The cold multiplier is not applied when classification is disabled."""
    assert catalog_refresh_interval_seconds(None, "cold", global_interval=300, classification_enabled=False) == 300


def test_next_refresh_at_from_last_refresh():
    """next_refresh_at is last_refresh_at plus the effective interval."""
    last = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
    assert catalog_next_refresh_at(last, 300) == datetime(2026, 12, 1, 6, 5, tzinfo=timezone.utc)


def test_next_refresh_at_treats_naive_stamp_as_utc():
    """A naive last_refresh_at is treated as UTC."""
    last = datetime(2026, 12, 1, 6, 0)
    result = catalog_next_refresh_at(last, 60)
    assert result == datetime(2026, 12, 1, 6, 1, tzinfo=timezone.utc)
    assert result.tzinfo == timezone.utc


def test_next_refresh_at_none_when_never_refreshed():
    """No successful refresh means next_refresh_at is null (due immediately)."""
    assert catalog_next_refresh_at(None, 300) is None


def test_gateway_read_exposes_refresh_report_fields():
    """GatewayRead accepts and serializes the new report fields, including camelCase aliases."""
    last = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
    nxt = last + timedelta(seconds=900)
    gw = GatewayRead(
        name="gw",
        url="https://example.com",
        last_refresh_at=last,
        classification="cold",
        effective_refresh_interval_seconds=900,
        next_refresh_at=nxt,
    )
    assert gw.classification == "cold"
    assert gw.effective_refresh_interval_seconds == 900
    assert gw.next_refresh_at == nxt
    data = gw.model_dump(by_alias=True)
    assert data["classification"] == "cold"
    assert data["effectiveRefreshIntervalSeconds"] == 900
    assert "nextRefreshAt" in data
    assert "effective_refresh_interval_seconds" not in data


def test_gateway_read_defaults_report_fields_to_none():
    """Existing constructors stay valid when the report fields are omitted."""
    gw = GatewayRead(name="gw", url="https://example.com")
    assert gw.classification is None
    assert gw.effective_refresh_interval_seconds is None
    assert gw.next_refresh_at is None


def test_convert_gateway_to_read_populates_schedule(monkeypatch):
    """convert_gateway_to_read fills interval and next_refresh_at from last_refresh_at."""
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.hot_cold_classification_enabled",
        False,
    )
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.gateway_auto_refresh_interval",
        300,
    )
    last = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
    gateway = _fake_gateway(refresh_interval_seconds=None, last_refresh_at=last, created_at=last, updated_at=last)
    read = GatewayService().convert_gateway_to_read(gateway)
    assert read.classification is None
    assert read.effective_refresh_interval_seconds == 300
    assert read.next_refresh_at == datetime(2026, 12, 1, 6, 5, tzinfo=timezone.utc)


def test_convert_gateway_to_read_applies_cold_classification(monkeypatch):
    """A cold classification lengthens the reported interval to 3x the global default."""
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.hot_cold_classification_enabled",
        True,
    )
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.gateway_auto_refresh_interval",
        300,
    )
    last = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
    gateway = _fake_gateway(refresh_interval_seconds=120, last_refresh_at=last, created_at=last, updated_at=last)
    read = GatewayService().convert_gateway_to_read(gateway, classification="cold")
    assert read.classification == "cold"
    assert read.effective_refresh_interval_seconds == 900
    assert read.next_refresh_at == datetime(2026, 12, 1, 6, 15, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_get_classifications_batches_redis_and_decodes_members(monkeypatch):
    """One SMEMBERS pair covers every URL, including bytes members."""
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.hot_cold_classification_enabled",
        True,
    )
    redis = AsyncMock()
    redis.smembers = AsyncMock(
        side_effect=[
            {b"https://hot.example/mcp"},
            {"https://cold.example/mcp"},
        ]
    )
    svc = ServerClassificationService(redis_client=redis)
    result = await svc.get_classifications(
        [
            "https://hot.example/mcp",
            "https://cold.example/mcp",
            "https://unknown.example/mcp",
            "https://hot.example/mcp",
            "",
        ]
    )
    assert result == {
        "https://hot.example/mcp": "hot",
        "https://cold.example/mcp": "cold",
        "https://unknown.example/mcp": None,
    }
    assert redis.smembers.await_count == 2


@pytest.mark.asyncio
async def test_get_classifications_fails_open_without_redis_or_on_error(monkeypatch):
    """Missing Redis, a disabled flag, or a Redis error yields None classifications."""
    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.hot_cold_classification_enabled",
        True,
    )
    svc = ServerClassificationService(redis_client=None)
    assert await svc.get_classifications(["https://example.com"]) == {"https://example.com": None}

    redis = AsyncMock()
    redis.smembers = AsyncMock(side_effect=RuntimeError("redis down"))
    svc = ServerClassificationService(redis_client=redis)
    assert await svc.get_classifications(["https://example.com"]) == {"https://example.com": None}

    monkeypatch.setattr(
        "mcpgateway.services.server_classification_service.settings.hot_cold_classification_enabled",
        False,
    )
    redis = AsyncMock()
    svc = ServerClassificationService(redis_client=redis)
    assert await svc.get_classifications(["https://example.com"]) == {"https://example.com": None}
    redis.smembers.assert_not_called()


@pytest.mark.asyncio
async def test_classifications_for_gateways_uses_service(monkeypatch):
    """GatewayService batches classification lookup through the classification service."""
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.settings.hot_cold_classification_enabled",
        True,
    )
    service = GatewayService()
    service._classification_service = MagicMock()
    service._classification_service.get_classifications = AsyncMock(return_value={"https://hot.example/mcp": "hot"})
    gateways = [SimpleNamespace(url="https://hot.example/mcp"), SimpleNamespace(url="https://hot.example/mcp")]
    result = await service._classifications_for_gateways(gateways)
    assert result == {"https://hot.example/mcp": "hot"}
    service._classification_service.get_classifications.assert_awaited_once()
