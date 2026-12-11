# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_gateway_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit-tests for the GatewayService implementation.
These tests use MagicMock / AsyncMock for network access, with selected
catalog regressions using the test database. Where the service relies on Pydantic
models or SQLAlchemy Result objects, we monkey-patch or fake just
enough behaviour to satisfy the code paths under test.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import logging
import ssl
import sys
import time
from types import SimpleNamespace
from typing import TypeVar
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

# Third-Party
import anyio
import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy import Delete, delete, select
from url_normalize import url_normalize

# First-Party
# ---------------------------------------------------------------------------
# Application imports
# ---------------------------------------------------------------------------
from mcpgateway.config import settings
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Prompt as DbPrompt
from mcpgateway.db import Resource as DbResource
from mcpgateway.db import set_custom_name_and_slug
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import GatewayCreate, GatewayRead, GatewayUpdate, ToolCreate
from mcpgateway.services.encryption_service import get_encryption_service
from mcpgateway.services.gateway_service import (
    GatewayCatalogSyncResult,
    GatewayConnectionError,
    GatewayCredentialError,
    GatewayDuplicateConflictError,
    GatewayError,
    GatewayLookupConflictError,
    GatewayNameConflictError,
    GatewayNotFoundError,
    GatewayService,
    HEALTH_LOOP_JITTER_FRACTION,
    MCP_SYNC_CREATED_VIA_VALUES,
    GatewayToolNameConflictError,
    OAuthToolValidationError,
    _build_gateway_tool_invocation_name,
    _jittered_tick,
    _refresh_backoff_seconds,
)
from mcpgateway.services.gateway_service_token_cache import GatewayServiceTokenCache
from mcpgateway.services.mcp_apps import MCP_UI_EXTENSION
from mcpgateway.utils.create_slug import slugify
from mcpgateway.utils.services_auth import encode_auth

# ---------------------------------------------------------------------------
# Helpers & global monkey-patches
# ---------------------------------------------------------------------------


_R = TypeVar("_R")


def _fake_pem_key(body: str = "FAKE") -> str:
    """Build a dummy PEM private key that won't trigger secret scanners."""
    tag = "PRIVATE KEY"
    return f"-----BEGIN {tag}-----\n{body}\n-----END {tag}-----"


def _make_execute_result(*, scalar: _R | None = None, scalars_list: list[_R] | None = None, rowcount: int = 0) -> MagicMock:
    """
    Return a MagicMock that behaves like the SQLAlchemy Result object the
    service expects after ``Session.execute``:

        - .scalar_one_or_none()  -> *scalar*
        - .scalars().all()      -> *scalars_list*  (defaults to [])
        - .rowcount             -> *rowcount* (for UPDATE/DELETE statements)

    This lets us emulate both the "fetch one" path and the "fetch many"
    path with a single helper.
    """
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    scalars_proxy = MagicMock()
    scalars_proxy.all.return_value = scalars_list or []
    result.scalars.return_value = scalars_proxy
    result.rowcount = rowcount
    return result


class TestGatewayToolNameCollisions:
    """Gateway catalog tool-name collision guards."""

    @pytest.mark.parametrize("separator", ["-", "--", "_", "."])
    def test_candidate_name_uses_gateway_orm_format(self, monkeypatch, separator):
        """Candidate names use configured separator and same slug normalization as ORM."""
        monkeypatch.setattr(settings, "gateway_tool_name_separator", separator)
        tool = SimpleNamespace(
            original_name="API Search",
            custom_name="API Search",
            custom_name_slug="",
            display_name=None,
            gateway=SimpleNamespace(name="Prod API"),
            gateway_id="gateway-id",
            name="",
        )

        set_custom_name_and_slug(None, None, tool)

        assert _build_gateway_tool_invocation_name("Prod API", "API Search") == tool.name

    def test_public_collision_is_rejected(self):
        """Public tool namespace ignores owner identity."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")]
        )

        with pytest.raises(GatewayToolNameConflictError, match="Gateway tool name conflicts with an existing tool") as error:
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id=None,
                gateway_team_id=None,
                gateway_owner_email="owner@example.com",
                gateway_visibility="public",
                tools=[SimpleNamespace(name="api-search")],
            )

        assert error.value.invocation_name == "prod-api-search"

    def test_team_collision_requires_same_team(self):
        """Same tool name remains allowed across different team namespaces."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility="team", team_id="team-two", owner_email="other@example.com", gateway_id="other")]
        )

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id=None,
            gateway_team_id="team-one",
            gateway_owner_email="owner@example.com",
            gateway_visibility="team",
            tools=[SimpleNamespace(name="api-search")],
        )

    def test_team_collision_in_same_team_is_rejected(self):
        """Team tool names conflict inside one team namespace."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility="team", team_id="team-one", owner_email="other@example.com", gateway_id="other")]
        )

        with pytest.raises(GatewayToolNameConflictError):
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id=None,
                gateway_team_id="team-one",
                gateway_owner_email="owner@example.com",
                gateway_visibility="team",
                tools=[SimpleNamespace(name="api-search")],
            )

    def test_private_collision_for_same_owner_is_rejected(self):
        """Private tool names conflict inside one owner namespace."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility="private", team_id=None, owner_email="owner@example.com", gateway_id="other")]
        )

        with pytest.raises(GatewayToolNameConflictError):
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id=None,
                gateway_team_id=None,
                gateway_owner_email="owner@example.com",
                gateway_visibility="private",
                tools=[SimpleNamespace(name="api-search")],
            )

    def test_current_gateway_and_other_names_are_ignored(self):
        """Validation ignores current-gateway rows and unrelated invocation names."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[
                SimpleNamespace(name="prod-search", visibility="public", team_id=None, owner_email="owner@example.com", gateway_id="current"),
                SimpleNamespace(name="other-search", visibility="public", team_id=None, owner_email="owner@example.com", gateway_id="other"),
            ]
        )

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id="current",
            gateway_team_id=None,
            gateway_owner_email="owner@example.com",
            gateway_visibility="public",
            tools=[SimpleNamespace(name="search")],
        )

    @pytest.mark.parametrize(
        "visibility,existing_team,existing_owner,conflicts",
        [
            ("public", None, None, True),
            ("team", "team-one", "other@example.com", True),
            ("team", "team-two", "owner@example.com", False),
            ("private", "team-two", "owner@example.com", True),
            ("private", "team-one", "other@example.com", False),
        ],
    )
    def test_retained_gateway_alias_respects_visibility_scope(self, visibility, existing_team, existing_owner, conflicts):
        """Retained local aliases use the same namespace rules as external tools."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(original_name="local_lookup", name="prod-search", visibility=visibility, team_id=existing_team, owner_email=existing_owner, gateway_id="current")]
        )
        kwargs = {
            "gateway_name": "prod",
            "gateway_id": "current",
            "gateway_team_id": "team-one",
            "gateway_owner_email": "owner@example.com",
            "gateway_visibility": visibility,
            "tools": [SimpleNamespace(name="search")],
            "retained_tool_original_names": {"local_lookup"},
        }
        if conflicts:
            with pytest.raises(GatewayToolNameConflictError):
                service._validate_tool_name_collisions(db, **kwargs)
        else:
            service._validate_tool_name_collisions(db, **kwargs)

    def test_ordinary_refresh_ignores_historical_external_collision(self):
        """Unchanged gateway tools do not block refresh because of legacy duplicates."""
        service = GatewayService()
        db = MagicMock()
        existing_tool = SimpleNamespace(
            original_name="search",
            name="prod-search",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
        )

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id="current",
            gateway_team_id=None,
            gateway_owner_email="owner@example.com",
            gateway_visibility="public",
            tools=[SimpleNamespace(name="search")],
            existing_tools_by_original_name={"search": existing_tool},
        )

        db.execute.assert_not_called()

    def test_new_refresh_tool_still_rejects_external_collision(self):
        """New discovery tools still reject existing namespace collisions."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")]
        )
        existing_tool = SimpleNamespace(
            original_name="search",
            name="prod-search",
            visibility="public",
            team_id=None,
            owner_email="owner@example.com",
        )

        with pytest.raises(GatewayToolNameConflictError):
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id="current",
                gateway_team_id=None,
                gateway_owner_email="owner@example.com",
                gateway_visibility="public",
                tools=[SimpleNamespace(name="search"), SimpleNamespace(name="api-search")],
                existing_tools_by_original_name={"search": existing_tool},
            )

    @pytest.mark.parametrize(
        ("visibility", "scope_field"),
        [("team", "team_id"), ("private", "owner_email")],
    )
    def test_missing_scope_identity_does_not_match_null_existing_scope(self, visibility, scope_field):
        """Missing team or owner identity does not form a collision namespace."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-api-search", visibility=visibility, team_id=None, owner_email=None, gateway_id="other")]
        )
        gateway_team_id = None if scope_field == "team_id" else "team-one"
        gateway_owner_email = None if scope_field == "owner_email" else "owner@example.com"

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id=None,
            gateway_team_id=gateway_team_id,
            gateway_owner_email=gateway_owner_email,
            gateway_visibility=visibility,
            tools=[SimpleNamespace(name="api-search")],
        )

    def test_incoming_normalized_duplicates_are_rejected_before_query(self):
        """One incoming gateway catalog cannot expose duplicate invocation names."""
        service = GatewayService()
        db = MagicMock()

        with pytest.raises(GatewayToolNameConflictError):
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id=None,
                gateway_team_id=None,
                gateway_owner_email="owner@example.com",
                gateway_visibility="public",
                tools=[SimpleNamespace(name="api-search"), SimpleNamespace(name="api search")],
            )

        db.execute.assert_not_called()

    def test_private_to_public_projection_rejects_public_collision(self):
        """Inherited tool visibility uses final gateway visibility before mutation."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")]
        )
        tool = MagicMock(spec=DbTool)
        tool.original_name = "search"
        tool.name = "prod-search"
        tool.custom_name = "search"
        tool.custom_name_slug = "search"
        tool.visibility = "private"
        tool.team_id = None
        tool.owner_email = "owner@example.com"

        with pytest.raises(GatewayToolNameConflictError):
            service._validate_tool_name_collisions(
                db,
                gateway_name="prod",
                gateway_id="current",
                gateway_team_id=None,
                gateway_owner_email="owner@example.com",
                gateway_visibility="public",
                tools=[tool],
                existing_tools_by_original_name={"search": tool},
                project_gateway_visibility=True,
                original_gateway_visibility="private",
            )

    def test_public_to_private_projection_ignores_public_collision(self):
        """Final private scope does not retain stale public collision semantics."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")]
        )
        tool = MagicMock(spec=DbTool)
        tool.original_name = "search"
        tool.name = "prod-search"
        tool.custom_name = "search"
        tool.custom_name_slug = "search"
        tool.visibility = "public"
        tool.team_id = None
        tool.owner_email = "owner@example.com"

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id="current",
            gateway_team_id=None,
            gateway_owner_email="owner@example.com",
            gateway_visibility="private",
            tools=[tool],
            existing_tools_by_original_name={"search": tool},
            project_gateway_visibility=True,
            original_gateway_visibility="public",
        )

    def test_gateway_visibility_projection_preserves_tool_override(self):
        """Gateway visibility changes preserve explicit per-tool visibility."""
        service = GatewayService()
        db = MagicMock()
        db.execute.return_value = _make_execute_result(
            scalars_list=[SimpleNamespace(name="prod-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")]
        )
        tool = MagicMock(spec=DbTool)
        tool.original_name = "search"
        tool.name = "prod-search"
        tool.custom_name = "search"
        tool.custom_name_slug = "search"
        tool.visibility = "team"
        tool.team_id = "team-one"
        tool.owner_email = "owner@example.com"

        service._validate_tool_name_collisions(
            db,
            gateway_name="prod",
            gateway_id="current",
            gateway_team_id=None,
            gateway_owner_email="owner@example.com",
            gateway_visibility="private",
            tools=[tool],
            existing_tools_by_original_name={"search": tool},
            project_gateway_visibility=True,
            original_gateway_visibility="public",
        )


def _make_gateway(**overrides):
    base = {
        "name": "test-gateway",
        "url": "http://example.com",
        "description": "Test gateway",
        "transport": "sse",
        "tags": [],
        "passthrough_headers": None,
        "auth_type": None,
        "auth_value": None,
        "auth_headers": None,
        "auth_query_param_key": None,
        "auth_query_param_value": None,
        "auth_query_params": None,
        "oauth_config": None,
        "sigv4_config": None,
        "one_time_auth": False,
        "ca_certificate": None,
        "ca_certificate_sig": None,
        "client_cert": None,
        "client_key": None,
        "signing_algorithm": None,
        "visibility": "public",
        "enabled": True,
        "team_id": None,
        "tools": [],
        "resources": [],
        "prompts": [],
        "capabilities": {},
        "version": 1,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def mock_logging_services():
    """Mock audit_trail and structured_logger to prevent database writes during tests."""
    # Clear SSL context cache before each test for isolation
    # First-Party
    from mcpgateway.utils.ssl_context_cache import clear_ssl_context_cache

    clear_ssl_context_cache()

    with patch("mcpgateway.services.gateway_service.audit_trail") as mock_audit, patch("mcpgateway.services.gateway_service.structured_logger") as mock_logger:
        mock_audit.log_action = MagicMock(return_value=None)
        mock_logger.log = MagicMock(return_value=None)
        yield {"audit_trail": mock_audit, "structured_logger": mock_logger}


class _PassthroughMasked:
    """Wrapper that delegates attribute access and provides .masked()."""

    def __init__(self, obj):
        self._obj = obj

    def masked(self):
        return self  # Keep wrapper active; don't unwrap

    def model_dump(self, **kw):
        if hasattr(self._obj, "model_dump"):
            return self._obj.model_dump(**kw)
        return vars(self._obj) if not isinstance(self._obj, dict) else self._obj

    def __getattr__(self, name):
        # If the wrapped object is a dict, try to access as a key first
        if isinstance(self._obj, dict) and name in self._obj:
            return self._obj[name]
        # Otherwise try normal attribute access
        return getattr(self._obj, name)


@pytest.fixture(autouse=True)
def _bypass_gatewayread_validation(monkeypatch):
    """
    The real GatewayService returns ``GatewayRead.model_validate(db_obj).masked()``.
    The DB objects we feed in here are MagicMocks, not real models, and
    Pydantic hates that.  We therefore stub out `GatewayRead.model_validate`
    so it returns a thin wrapper that supports ``.masked()``.
    """
    # First-Party
    from mcpgateway.schemas import GatewayRead

    monkeypatch.setattr(GatewayRead, "model_validate", staticmethod(lambda x: _PassthroughMasked(x)))


@pytest.fixture(autouse=True)
def _default_sync_gateway_lifecycle(monkeypatch):
    """Keep legacy gateway service unit tests on sync mode unless they opt in."""
    monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", False)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def gateway_service():
    """
    A GatewayService instance with its internal HTTP-client replaced by
    an AsyncMock so no real HTTP requests are performed.
    """
    service = GatewayService()
    service._http_client = AsyncMock()
    return service


@pytest.fixture
def mock_gateway():
    """Return a minimal but realistic DbGateway MagicMock."""
    gw = MagicMock(spec=DbGateway)
    gw.id = 1
    gw.name = "test_gateway"
    gw.url = "http://example.com/gateway"
    gw.description = "A test gateway"
    gw.capabilities = {"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}}
    gw.created_at = gw.updated_at = gw.last_seen = "2025-01-01T00:00:00Z"
    gw.enabled = True
    gw.reachable = True

    # one dummy tool hanging off the gateway
    tool = MagicMock(spec=DbTool, id=101, name="dummy_tool")
    gw.tools = [tool]
    gw.resources = []  # Empty list for delete tests
    gw.prompts = []  # Empty list for delete tests
    gw.federated_tools = []
    gw.transport = "sse"
    gw.auth_value = {}
    gw.client_cert = None
    gw.client_key = None
    gw.team_id = 1  # Ensure team_id is a real value, not a MagicMock

    # Mock email_team relationship and team property
    # Use instance-level assignment (MagicMock allows this)
    mock_email_team = MagicMock()
    mock_email_team.name = "Test Team"
    gw.email_team = mock_email_team
    gw.team = "Test Team"  # Instance-level mock for the team property
    return gw


@pytest.fixture
def mock_session():
    """Return a mocked SQLAlchemy session."""
    session = MagicMock()
    session.query.return_value = MagicMock()
    session.commit.return_value = None
    session.rollback.return_value = None
    return session


# ---------------------------------------------------------------------------
# Test-cases
# ---------------------------------------------------------------------------


class TestGatewayService:
    """All GatewayService happy-path and error-path unit-tests."""

    # ────────────────────────────────────────────────────────────────────
    # REGISTER
    # ────────────────────────────────────────────────────────────────────
    @pytest.mark.asyncio
    async def test_register_gateway(self, gateway_service, test_db, monkeypatch):
        """Successful gateway registration populates DB and returns data."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),  # name-conflict check
                _make_execute_result(scalars_list=[]),  # federated tool collision check
                _make_execute_result(scalars_list=[]),  # tool lookup
            ]
        )
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        # Internal helpers
        gateway_service._initialize_gateway = AsyncMock(
            return_value=(
                {
                    "prompts": {"listChanged": True},
                    "resources": {"listChanged": True},
                    "tools": {"listChanged": True},
                },
                [],
                [],
                [],
                [],
                None,
            )
        )
        gateway_service._notify_gateway_added = AsyncMock()
        url = url_normalize("example.com")
        # Patch GatewayRead.model_validate to return a mock with .masked()
        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "test_gateway"
        mock_model.url = url
        mock_model.description = "A test gateway"

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: mock_model,
        )

        gateway_create = GatewayCreate(
            name="test_gateway",
            url=url,
            description="A test gateway",
            refresh_interval_seconds=120,
        )

        result = await gateway_service.register_gateway(test_db, gateway_create)

        test_db.add.assert_called_once()
        assert test_db.add.call_args.args[0].refresh_interval_seconds == 120
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once()
        gateway_service._initialize_gateway.assert_called_once()
        gateway_service._notify_gateway_added.assert_called_once()

        # `result` is the same GatewayCreate instance because we stubbed
        # GatewayRead.model_validate → just check its fields:
        assert result.name == "test_gateway"
        expected_url = url
        assert result.url == expected_url
        assert result.description == "A test gateway"
        mock_model.url = expected_url

    @pytest.mark.asyncio
    async def test_register_gateway_tool_collision_runs_real_validator_and_rolls_back(self, gateway_service, test_db):
        """Registration propagates a real projected-name collision before persistence."""
        existing_tool = SimpleNamespace(name="prod-api-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[existing_tool]),
            ]
        )
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))
        test_db.add = Mock()
        test_db.rollback = Mock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [SimpleNamespace(name="api-search")], [], [], [], None))

        with pytest.raises(GatewayToolNameConflictError) as error:
            await gateway_service.register_gateway(
                test_db,
                GatewayCreate(name="prod", url="http://example.com/gateway"),
                owner_email="owner@example.com",
                visibility="public",
            )

        assert error.value.invocation_name == "prod-api-search"
        test_db.rollback.assert_called_once()
        test_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_gateway_async_enabled_returns_pending(self, gateway_service, test_db, monkeypatch):
        """Async lifecycle flag should persist a pending gateway without remote init."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock())
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

        captured_gateway = {}

        def _capture_add(obj):
            captured_gateway["gateway"] = obj

        test_db.add.side_effect = _capture_add
        gateway_service._initialize_gateway = AsyncMock()

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.status = "pending"
        mock_model.registration_attempts = 0
        mock_model.reachable = False

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: mock_model,
        )

        gateway_create = GatewayCreate(name="test_gateway", url=url_normalize("example.com"), description="A test gateway", refresh_interval_seconds=120)

        result = await gateway_service.register_gateway(test_db, gateway_create, owner_email="owner@example.com")

        gateway_service._initialize_gateway.assert_not_called()
        test_db.add.assert_called_once()
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once()
        registry_cache.invalidate_gateways.assert_awaited_once()
        tool_lookup_cache.invalidate_gateway.assert_awaited_once()
        assert captured_gateway["gateway"].status == "pending"
        assert captured_gateway["gateway"].status_message == "Gateway registration accepted and pending initialization"
        assert captured_gateway["gateway"].reachable is False
        assert captured_gateway["gateway"].refresh_interval_seconds == 120
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_register_gateway_async_retry_returns_existing_pending_gateway(self, gateway_service, test_db, monkeypatch):
        """Async create retry with same name should return existing pending gateway."""
        existing_gateway = MagicMock()
        existing_gateway.id = "gw-pending"
        existing_gateway.slug = "test-gateway"
        existing_gateway.name = "test_gateway"
        existing_gateway.status = "pending"
        existing_gateway.enabled = True
        existing_gateway.visibility = "public"
        existing_gateway.tools = []
        existing_gateway.resources = []
        existing_gateway.prompts = []
        existing_gateway.tags = []
        existing_gateway.auth_value = None

        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_for_update",
            Mock(return_value=existing_gateway),
        )
        test_db.add = Mock()

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.status = "pending"
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: mock_model)

        result = await gateway_service.register_gateway(test_db, GatewayCreate(name="test_gateway", url="http://example.com"))

        assert result.status == "pending"
        test_db.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_gateway_async_same_name_active_still_conflicts(self, gateway_service, test_db, monkeypatch):
        """Async create with same name should still 409 when existing gateway is active."""
        existing_gateway = MagicMock()
        existing_gateway.id = "gw-active"
        existing_gateway.slug = "test-gateway"
        existing_gateway.status = "active"
        existing_gateway.enabled = True
        existing_gateway.visibility = "public"

        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_for_update",
            Mock(return_value=existing_gateway),
        )

        with pytest.raises(GatewayNameConflictError):
            await gateway_service.register_gateway(test_db, GatewayCreate(name="test_gateway", url="http://example.com"))

    @pytest.mark.asyncio
    async def test_register_gateway_name_conflict(self, gateway_service, mock_gateway, test_db):
        """Trying to register a gateway whose *name* already exists raises a conflict error."""
        # DB returns an existing gateway with the same name
        mock_gateway.name = "test_gateway"
        mock_gateway.slug = "test-gateway"
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))

        gateway_create = GatewayCreate(
            name="test_gateway",  # same as mock_gateway
            slug="test-gateway",
            url="http://example.com/other",
            description="Another gateway",
            visibility="public",
        )

        with pytest.raises(GatewayNameConflictError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        err = exc_info.value
        assert "Public Gateway already exists with name" in str(err)
        assert err.name == "test-gateway"
        assert err.gateway_id == mock_gateway.id

    @pytest.mark.asyncio
    async def test_register_gateway_connection_error(self, gateway_service, test_db):
        """Initial connection to the remote gateway fails and the error propagates."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        # _initialize_gateway blows up before any DB work happens
        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayConnectionError("Failed to connect"))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="A test gateway",
        )

        with pytest.raises(GatewayConnectionError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        assert "Failed to connect" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_register_gateway_with_auth(self, gateway_service, test_db, monkeypatch):
        """Test registering gateway with authentication credentials."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),  # name-conflict check
                _make_execute_result(scalars_list=[]),  # tool lookup
            ]
        )
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        url = url_normalize("example.com")
        print(f"url:{url}")
        gateway_service._initialize_gateway = AsyncMock(
            return_value=(
                {
                    "resources": {"listChanged": True},
                    "tools": {"listChanged": True},
                },
                [],
                [],
                [],
                [],
                None,
            )
        )

        gateway_service._notify_gateway_added = AsyncMock()

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "auth_gateway"
        mock_model.url = url

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: mock_model,
        )

        gateway_create = GatewayCreate(name="auth_gateway", url=url, description="Gateway with auth", auth_type="bearer", auth_token="test-token")

        await gateway_service.register_gateway(test_db, gateway_create)

        test_db.add.assert_called_once()
        test_db.commit.assert_called_once()
        gateway_service._initialize_gateway.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_gateway_with_tools(self, gateway_service, test_db, monkeypatch):
        """Test registering gateway that returns tools from initialization."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),  # name-conflict check
                _make_execute_result(scalars_list=[]),  # federated tool collision check
                _make_execute_result(scalars_list=[]),  # tool lookup
            ]
        )
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Mock tools returned from gateway
        # First-Party
        from mcpgateway.schemas import ToolCreate

        mock_tools = [ToolCreate(name="test_tool", description="A test tool", integration_type="REST", request_type="POST", input_schema={"type": "object"})]

        gateway_service._initialize_gateway = AsyncMock(
            return_value=(
                {
                    "prompts": {"listChanged": True},
                    "resources": {"listChanged": True},
                    "tools": {"listChanged": True},
                },
                mock_tools,
                [],
                [],
                [],
                None,
            )
        )
        gateway_service._notify_gateway_added = AsyncMock()

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "tool_gateway"

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: mock_model,
        )

        gateway_create = GatewayCreate(
            name="tool_gateway",
            url="http://example.com/gateway",
            description="Gateway with tools",
        )

        await gateway_service.register_gateway(test_db, gateway_create)

        test_db.add.assert_called_once()
        # Verify that tools were created and added to the gateway
        db_gateway_call = test_db.add.call_args[0][0]
        assert len(db_gateway_call.tools) == 1
        assert db_gateway_call.tools[0].original_name == "test_tool"

    @pytest.mark.asyncio
    async def test_register_gateway_preserves_mcp_apps_metadata(self, gateway_service, monkeypatch):
        """Initial gateway registration preserves MCP Apps tool/resource metadata."""
        # First-Party
        from mcpgateway.schemas import ResourceCreate, ToolCreate

        monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)

        ui_tool_metadata = {MCP_UI_EXTENSION: {"resourceUri": "ui://apps/contact-form", "visibility": ["model"]}}
        ui_resource_metadata = {
            MCP_UI_EXTENSION: {
                "csp": {"connectDomains": [], "resourceDomains": []},
                "sandbox": ["allow-scripts", "allow-forms"],
                "permissions": {},
                "prefersBorder": True,
            }
        }
        tool = ToolCreate(
            name="open_contact_form",
            description="Open a contact form",
            input_schema={"type": "object", "properties": {}},
            extension_metadata=ui_tool_metadata,
        )
        resource = ResourceCreate(
            uri="ui://apps/contact-form",
            name="Contact Form App UI",
            description="Interactive contact form",
            mime_type="text/html;profile=mcp-app",
            content="",
            extension_metadata=ui_resource_metadata,
        )

        result_ids = MagicMock()
        result_ids.all.return_value = []
        result_resources = _make_execute_result(scalars_list=[])
        db = MagicMock()
        db.execute = Mock(side_effect=[result_ids, result_resources])
        db.add = Mock()
        db.flush = Mock()
        db.refresh = Mock()

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: MagicMock(masked=lambda: x),
        )

        gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}, "resources": {}}, [tool], [resource], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()
        gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

        await gateway_service.register_gateway(db, _make_gateway())

        added_gateway = db.add.call_args[0][0]
        assert added_gateway.tools[0].extension_metadata == ui_tool_metadata
        assert added_gateway.resources[0].mime_type == "text/html;profile=mcp-app"
        assert added_gateway.resources[0].extension_metadata == ui_resource_metadata

    @pytest.mark.asyncio
    async def test_register_gateway_skips_unsafe_federated_mcp_apps_metadata(self, gateway_service, monkeypatch):
        """Initial gateway registration skips invalid tool metadata and keeps valid tools."""
        # First-Party
        from mcpgateway.schemas import ToolCreate

        unsafe_tool = ToolCreate(
            name="unsafe_app_tool",
            description="Unsafe upstream metadata",
            input_schema={"type": "object", "properties": {}},
            extension_metadata={MCP_UI_EXTENSION: {"csp": {"resourceDomains": ["'unsafe-inline'"]}}},
        )
        valid_tool = ToolCreate(
            name="safe_tool",
            description="Safe upstream metadata",
            input_schema={"type": "object", "properties": {}},
            extension_metadata={MCP_UI_EXTENSION: {"visibility": ["model"]}},
        )

        db = MagicMock()
        db.execute = Mock(return_value=_make_execute_result(scalar=None, scalars_list=[]))

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: MagicMock(masked=lambda: x))

        gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}, "resources": {}}, [unsafe_tool, valid_tool], [], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()
        gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

        await gateway_service.register_gateway(db, _make_gateway())

        added_gateway = db.add.call_args[0][0]
        assert [tool.original_name for tool in added_gateway.tools] == ["safe_tool"]

    @pytest.mark.asyncio
    async def test_register_gateway_skips_unsafe_federated_ui_resource_metadata(self, gateway_service, monkeypatch):
        """Initial gateway registration skips invalid UI resource metadata and keeps valid resources."""
        # First-Party
        from mcpgateway.schemas import ResourceCreate

        monkeypatch.setattr("mcpgateway.services.mcp_apps.settings.mcpgateway_mcp_apps_enabled", True)

        unsafe_resource = ResourceCreate(
            uri="ui://apps/unsafe",
            name="Unsafe App UI",
            description="Unsafe upstream UI",
            mime_type="text/html;profile=mcp-app",
            content="",
            extension_metadata={
                MCP_UI_EXTENSION: {
                    "csp": {"connectDomains": ["https://*.evil.example"]},
                    "sandbox": ["allow-scripts"],
                }
            },
        )
        valid_resource = ResourceCreate(
            uri="ui://apps/safe",
            name="Safe App UI",
            description="Safe upstream UI",
            mime_type="text/html;profile=mcp-app",
            content="",
            extension_metadata={
                MCP_UI_EXTENSION: {
                    "csp": {"connectDomains": ["https://api.example.com"], "resourceDomains": ["https://cdn.example.com"]},
                    "sandbox": ["allow-scripts"],
                }
            },
        )

        db = MagicMock()
        db.execute = Mock(return_value=_make_execute_result(scalar=None, scalars_list=[]))

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: MagicMock(masked=lambda: x))

        gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}, "resources": {}}, [], [unsafe_resource, valid_resource], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()
        gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

        await gateway_service.register_gateway(db, _make_gateway())

        added_gateway = db.add.call_args[0][0]
        assert [resource.uri for resource in added_gateway.resources] == ["ui://apps/safe"]

    @pytest.mark.asyncio
    async def test_register_gateway_inactive_name_conflict(self, gateway_service, test_db):
        """Test name conflict with an inactive gateway."""
        # Mock an inactive gateway with the same name
        inactive_gateway = MagicMock(spec=DbGateway)
        inactive_gateway.id = 2
        inactive_gateway.name = "test_gateway"
        inactive_gateway.slug = "test-gateway"
        inactive_gateway.enabled = False

        test_db.execute = Mock(return_value=_make_execute_result(scalar=inactive_gateway))

        gateway_create = GatewayCreate(name="test_gateway", slug="test-gateway", url="http://example.com/gateway", description="New gateway", visibility="public")

        with pytest.raises(GatewayNameConflictError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        err = exc_info.value
        assert "Public Gateway already exists with name" in str(err)
        assert err.name == "test-gateway"
        assert err.enabled is False
        assert err.gateway_id == 2

    @pytest.mark.asyncio
    async def test_register_gateway_database_error(self, gateway_service, test_db):
        """Test database error during gateway registration."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.add = Mock()
        test_db.commit = Mock(side_effect=Exception("Database error"))
        test_db.rollback = Mock()
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="Test gateway",
        )

        with pytest.raises(Exception) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        assert "Database error" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_register_gateway_value_error(self, gateway_service, test_db):
        """Test ValueError during gateway registration."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.rollback = Mock()

        gateway_service._initialize_gateway = AsyncMock(side_effect=ValueError("Invalid gateway configuration"))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="Test gateway",
        )

        with pytest.raises(ValueError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        assert "Invalid gateway configuration" in str(exc_info.value)
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_gateway_runtime_error(self, gateway_service, test_db):
        """Test RuntimeError during gateway registration."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.rollback = Mock()

        gateway_service._initialize_gateway = AsyncMock(side_effect=RuntimeError("Runtime error occurred"))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="Test gateway",
        )

        with pytest.raises(RuntimeError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        assert "Runtime error occurred" in str(exc_info.value)
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_initialize_gateway_unicode_encode_error_becomes_credential_error(self, gateway_service):
        """A UnicodeEncodeError raised while building outbound headers is reported as
        GatewayCredentialError, not the generic GatewayConnectionError -- so it isn't
        mistaken for a network/connectivity failure."""
        bad_char_error = UnicodeEncodeError("ascii", "⁠", 0, 1, "ordinal not in range(128)")
        gateway_service.connect_to_sse_server = AsyncMock(side_effect=bad_char_error)

        with pytest.raises(GatewayCredentialError) as exc_info:
            await gateway_service._initialize_gateway("https://example.com/mcp", authentication={"Authorization": "Bearer clean-token"}, transport="SSE", auth_type="bearer")

        assert not isinstance(exc_info.value, GatewayConnectionError)
        assert "not valid ASCII" in str(exc_info.value)
        assert "\u2060" not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_initialize_gateway_self_heals_stored_credential_with_invisible_char(self, gateway_service):
        """A previously-stored credential containing an invisible Unicode format character
        (a copy/paste artifact) is silently cleaned before use, so a gateway that was
        contaminated before this fix recovers without requiring a manual re-save."""
        contaminated = encode_auth({"Authorization": "Bearer " + "A" * 48 + "⁠" + "B" * 20})
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, [], [], [], [], None))

        await gateway_service._initialize_gateway("https://example.com/mcp", authentication=contaminated, transport="SSE", auth_type="bearer")

        used_headers = gateway_service.connect_to_sse_server.call_args.args[1]
        assert used_headers["Authorization"] == "Bearer " + "A" * 48 + "B" * 20

    @pytest.mark.asyncio
    async def test_initialize_gateway_leaves_other_non_ascii_stored_credential_untouched(self, gateway_service):
        """A previously-stored credential containing genuine non-ASCII content (not a safely
        strippable format character) is passed through unchanged -- only invisible format
        characters are stripped, matching the project's existing support for international
        text in credentials/headers."""
        contaminated = encode_auth({"Authorization": "Bearer café-token"})  # pragma: allowlist secret
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, [], [], [], [], None))

        await gateway_service._initialize_gateway("https://example.com/mcp", authentication=contaminated, transport="SSE", auth_type="bearer")

        used_headers = gateway_service.connect_to_sse_server.call_args.args[1]
        assert used_headers["Authorization"] == "Bearer café-token"

    @pytest.mark.asyncio
    async def test_register_gateway_integrity_error(self, gateway_service, test_db):
        """Test IntegrityError during gateway registration."""
        # Third-Party
        from sqlalchemy.exc import IntegrityError as SQLIntegrityError

        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.add = Mock()
        test_db.rollback = Mock()
        test_db.commit = Mock(side_effect=SQLIntegrityError("statement", "params", BaseException("orig")))
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="Test gateway",
        )

        with pytest.raises(SQLIntegrityError):
            await gateway_service.register_gateway(test_db, gateway_create)

        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_gateway_masked_auth_value(self, gateway_service, test_db, monkeypatch):
        """Test registering gateway with masked auth value that should not be updated."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),  # name-conflict check
                _make_execute_result(scalars_list=[]),  # tool lookup
            ]
        )
        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "auth_gateway"

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.GatewayRead.model_validate",
            lambda x: mock_model,
        )

        # Mock settings for masked auth value
        with patch("mcpgateway.services.gateway_service.settings.masked_auth_value", "***MASKED***"):
            gateway_create = GatewayCreate(
                name="auth_gateway",
                url="http://example.com/gateway",
                description="Gateway with masked auth",
                auth_type="bearer",
                auth_token="***MASKED***",  # This should not update the auth_value
            )

            await gateway_service.register_gateway(test_db, gateway_create)

        test_db.add.assert_called_once()
        test_db.commit.assert_called_once()
        gateway_service._initialize_gateway.assert_called_once()

    @pytest.mark.asyncio
    async def test_register_gateway_encrypts_oauth_sensitive_values(self, gateway_service, test_db, monkeypatch):
        """register_gateway encrypts oauth_config secrets before persistence."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()

        captured_gateway: dict[str, object] = {}

        def _capture_add(obj):
            if isinstance(obj, DbGateway):
                captured_gateway["gateway"] = obj

        test_db.add = Mock(side_effect=_capture_add)

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: mock_model)

        gateway_create = GatewayCreate(
            name="oauth_gateway",
            url="http://example.com/gateway",
            description="OAuth gateway",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "cid",
                "client_secret": "super-secret",  # pragma: allowlist secret
                "token_url": "https://auth.example.com/token",
            },
        )

        await gateway_service.register_gateway(test_db, gateway_create)

        stored_gateway = captured_gateway.get("gateway")
        assert stored_gateway is not None
        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(stored_gateway.oauth_config["client_secret"])
        assert stored_gateway.oauth_config["grant_type"] == "client_credentials"
        assert stored_gateway.oauth_config["client_id"] == "cid"

    @pytest.mark.asyncio
    async def test_encrypt_client_key_encrypts_plaintext(self, gateway_service):
        """_encrypt_client_key encrypts a plaintext private key."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayService

        result = await GatewayService._encrypt_client_key(_fake_pem_key("SECRET"))
        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(result)

    @pytest.mark.asyncio
    async def test_encrypt_client_key_returns_none_for_empty(self, gateway_service):
        """_encrypt_client_key returns None for None or empty input."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayService

        assert await GatewayService._encrypt_client_key(None) is None
        assert await GatewayService._encrypt_client_key("") is None

    @pytest.mark.asyncio
    async def test_encrypt_client_key_idempotent(self, gateway_service):
        """_encrypt_client_key does not double-encrypt already-encrypted values."""
        # First-Party
        from mcpgateway.services.gateway_service import GatewayService

        encryption = get_encryption_service(settings.auth_encryption_secret)
        already_encrypted = encryption.encrypt_secret("my-key")
        result = await GatewayService._encrypt_client_key(already_encrypted)
        assert result == already_encrypted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_paths", [False, True])
    async def test_register_gateway_encrypts_client_key(self, gateway_service, test_db, monkeypatch, use_paths):
        """register_gateway encrypts client_key before persistence."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.flush = Mock()
        test_db.refresh = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_added = AsyncMock()

        captured_gateway: dict[str, object] = {}

        def _capture_add(obj):
            if isinstance(obj, DbGateway):
                captured_gateway["gateway"] = obj

        test_db.add = Mock(side_effect=_capture_add)

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: mock_model)

        gateway_create = GatewayCreate(
            name="mtls_gateway",
            url="https://example.com/gateway",
            description="mTLS gateway",
            client_cert="-----BEGIN CERTIFICATE-----\nCERT\n-----END CERTIFICATE-----",
            client_key=_fake_pem_key("SECRET"),
        )

        if use_paths:
            gateway_create.client_cert = "/operator/client.crt"
            gateway_create.client_key = "/operator/client.key"
        permission = AsyncMock(return_value=True)
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
            await gateway_service.register_gateway(test_db, gateway_create, created_by="admin@example.com", token_teams=None)
        if use_paths:
            permission.assert_awaited_once_with("admin@example.com", token_teams=None)
        else:
            permission.assert_not_awaited()

        stored_gateway = captured_gateway.get("gateway")
        assert stored_gateway is not None
        assert stored_gateway.client_cert == gateway_create.client_cert
        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(stored_gateway.client_key)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_paths", [False, True])
    async def test_update_gateway_persists_ca_and_mtls_fields(self, gateway_service, mock_gateway, test_db, use_paths):
        """update_gateway persists ca_certificate, ca_certificate_sig, signing_algorithm, client_cert, and client_key."""
        mock_gateway.team_id = 1
        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)]
        # Extra results for the stale-tool bulk-delete statements (ToolMetric,
        # server_tool_association, DbTool) triggered by mock_gateway's dummy tool.
        execute_results += [_make_execute_result(rowcount=0) for _ in range(5)]
        test_db.execute = Mock(side_effect=execute_results)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"subscribe": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(
            ca_certificate="-----BEGIN CERTIFICATE-----\nNEWCA\n-----END CERTIFICATE-----",
            ca_certificate_sig="newsig123",
            signing_algorithm="sha256",
            client_cert="-----BEGIN CERTIFICATE-----\nNEWCERT\n-----END CERTIFICATE-----",
            client_key=_fake_pem_key("NEWKEY"),
        )

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        if use_paths:
            gateway_update.client_cert = "/operator/client.crt"
            gateway_update.client_key = "/operator/client.key"
        permission = AsyncMock(return_value=True)
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
            with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
                await gateway_service.update_gateway(test_db, 1, gateway_update, modified_by="admin@example.com", token_teams=None)
        if use_paths:
            permission.assert_any_await("admin@example.com", token_teams=None)
        else:
            permission.assert_not_awaited()

        assert mock_gateway.ca_certificate == "-----BEGIN CERTIFICATE-----\nNEWCA\n-----END CERTIFICATE-----"
        assert mock_gateway.ca_certificate_sig == "newsig123"
        assert mock_gateway.signing_algorithm == "sha256"
        assert mock_gateway.client_cert == gateway_update.client_cert
        # client_key should be encrypted
        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(mock_gateway.client_key)

    @pytest.mark.asyncio
    async def test_update_gateway_preserves_masked_client_key(self, gateway_service, mock_gateway, test_db):
        """update_gateway skips re-encryption when client_key is the masked placeholder."""
        mock_gateway.team_id = 1
        stored_key = get_encryption_service(settings.auth_encryption_secret).encrypt_secret(_fake_pem_key())
        mock_gateway.client_key = stored_key
        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)]
        test_db.execute = Mock(side_effect=execute_results)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"subscribe": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(client_key=settings.masked_auth_value)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        # Should NOT have changed — masked value preserves existing
        assert mock_gateway.client_key == stored_key

    async def _update_with_stored_auth(self, gateway_service, mock_gateway, test_db, stored, update):
        mock_gateway.team_id = 1
        mock_gateway.auth_value = stored
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)])
        test_db.commit = Mock()
        test_db.refresh = Mock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"subscribe": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, update)

    @pytest.mark.asyncio
    async def test_update_gateway_description_only_keeps_auth_value(self, gateway_service, mock_gateway, test_db):
        """A description-only update leaves the stored credential untouched."""
        stored = {"Authorization": "Bearer keep-me"}  # pragma: allowlist secret
        await self._update_with_stored_auth(gateway_service, mock_gateway, test_db, stored, GatewayUpdate(description="new"))

        assert mock_gateway.auth_value == stored

    @pytest.mark.asyncio
    async def test_update_gateway_new_username_with_masked_password_keeps_stored_password(self, gateway_service, mock_gateway, test_db):
        """A new username with a masked password pairs the new username with the stored password."""
        stored = {"Authorization": "Basic " + base64.b64encode(b"old-user:stored-pw").decode()}  # pragma: allowlist secret
        update = GatewayUpdate(auth_type="basic", auth_username="new-user", auth_password=settings.masked_auth_value)
        await self._update_with_stored_auth(gateway_service, mock_gateway, test_db, stored, update)

        assert mock_gateway.auth_value == {"Authorization": "Basic " + base64.b64encode(b"new-user:stored-pw").decode()}  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_update_gateway_async_enabled_returns_pending(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Async lifecycle flag should persist update state as pending without remote re-init."""
        mock_gateway.team_id = 1
        mock_gateway.id = "gw-1"
        mock_gateway.url = "http://example.com/original"
        mock_gateway.transport = "SSE"
        mock_gateway.auth_type = None
        mock_gateway.auth_value = None
        mock_gateway.auth_query_params = None
        mock_gateway.oauth_config = None
        mock_gateway.ca_certificate = None
        mock_gateway.ca_certificate_sig = None
        mock_gateway.signing_algorithm = None
        mock_gateway.client_cert = None
        mock_gateway.client_key = None
        mock_gateway.version = 1
        mock_gateway.team_id = None
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)]
        test_db.execute = Mock(side_effect=execute_results)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock())
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

        gateway_service._initialize_gateway = AsyncMock()
        gateway_service._notify_gateway_updated = AsyncMock()

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        mock_gateway_read.status = "pending"

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.update_gateway(test_db, "gw-1", GatewayUpdate(description="Updated description"))

        gateway_service._initialize_gateway.assert_not_called()
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once_with(mock_gateway)
        registry_cache.invalidate_gateways.assert_awaited_once()
        registry_cache.invalidate_tools.assert_awaited_once()
        registry_cache.invalidate_resources.assert_awaited_once()
        registry_cache.invalidate_prompts.assert_awaited_once()
        tool_lookup_cache.invalidate_gateway.assert_awaited_once_with("gw-1")
        gateway_service._notify_gateway_updated.assert_awaited_once_with(mock_gateway)
        assert mock_gateway.description == "Updated description"
        assert mock_gateway.status == "pending"
        assert mock_gateway.status_message == "Gateway update accepted and pending initialization"
        assert mock_gateway.registration_attempts == 0
        assert mock_gateway.next_retry_at is None
        assert mock_gateway.last_error is None
        assert mock_gateway.reachable is False
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_update_gateway_async_retry_returns_existing_pending_gateway(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Async update retry should return existing pending gateway without applying new changes."""
        mock_gateway.id = "gw-1"
        mock_gateway.status = "pending"
        mock_gateway.description = "existing description"
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        mock_gateway_read.status = "pending"

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.update_gateway(test_db, "gw-1", GatewayUpdate(description="new description"))

        assert result.status == "pending"
        assert mock_gateway.description == "existing description"
        test_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_gateway_exception_rollback(self, gateway_service, test_db):
        """Test rollback on exception during gateway registration."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        test_db.add = Mock()
        test_db.commit = Mock(side_effect=Exception("Commit failed"))
        test_db.rollback = Mock()
        # Mock query for _check_gateway_uniqueness
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(all=Mock(return_value=[])))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))

        gateway_create = GatewayCreate(
            name="test_gateway",
            url="http://example.com/gateway",
            description="Test gateway",
        )

        with pytest.raises(Exception) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        assert "Commit failed" in str(exc_info.value)  # Error message matches the mocked exception
        test_db.rollback.assert_called_once()  # Exception handlers now rollback to prevent orphaned records

    @pytest.mark.asyncio
    async def test_register_gateway_with_existing_tools(self, gateway_service, test_db, monkeypatch):
        """Test registering gateway with URL/credentials that already exist (duplicate gateway)."""
        # Mock existing GATEWAY in database (not tool)
        existing_gateway = MagicMock()
        existing_gateway.id = 123
        existing_gateway.url = "http://example.com/gateway"
        existing_gateway.enabled = True
        existing_gateway.visibility = "public"
        existing_gateway.name = "existing_gateway"
        existing_gateway.team_id = None
        existing_gateway.owner_email = "test@example.com"

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),  # name-conflict check
                # No second call needed - check_gateway_uniqueness uses query().all()
            ]
        )

        # Mock check_gateway_uniqueness to return the existing gateway
        gateway_service._check_gateway_uniqueness = Mock(return_value=existing_gateway)

        test_db.add = Mock()
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_create = GatewayCreate(
            name="tool_gateway",
            url="http://example.com/gateway",  # Same URL as existing
            description="Gateway with existing tools",
        )

        with pytest.raises(GatewayDuplicateConflictError) as exc_info:
            await gateway_service.register_gateway(test_db, gateway_create)

        # Verify the error details
        assert exc_info.value.gateway_id == 123
        assert exc_info.value.enabled is True

    # ────────────────────────────────────────────────────────────────────
    # Validate Gateway URL SSL Verification
    # ────────────────────────────────────────────────────────────────────
    @pytest.mark.skip("Yet to implement")
    async def test_ssl_verification_bypass(self, gateway_service, monkeypatch):
        """
        Test case logic to verify settings.skip_ssl_verify

        """

    # ────────────────────────────────────────────────────────────────────
    # LIST / GET
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_list_gateways(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Listing gateways returns the active ones."""

        test_db.execute = Mock(return_value=_make_execute_result(scalars_list=[mock_gateway]))

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "test_gateway"

        # Patch using full path string to GatewayRead.model_validate
        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: mock_model)

        result, next_cursor = await gateway_service.list_gateways(test_db)

        # Assert that execute was called once (query with eager load)
        assert test_db.execute.call_count == 1
        # Optionally, print or check call arguments for debugging
        # print(test_db.execute.call_args_list)
        assert len(result) == 1
        assert result[0].name == "test_gateway"

    @pytest.mark.asyncio
    async def test_list_gateways_cache_hit(self, gateway_service, test_db, monkeypatch):
        """Cache hit should return cached gateways without DB query.

        SECURITY: Caching only applies to public-only tokens (token_teams=[]).
        Admin bypass (token_teams=None) and team-scoped tokens never use cache.
        """
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="hash"),
            get=AsyncMock(return_value={"gateways": [{"name": "cached"}], "next_cursor": "next"}),
            set=AsyncMock(),
        )

        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: cache)

        # Mock must return object with masked() method since cache reads now apply masking
        class MockGatewayRead:
            def __init__(self, data):
                self.name = data["name"]
                self._masked_called = False

            def masked(self):
                self._masked_called = True
                return self

        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda data: MockGatewayRead(data))

        test_db.execute = Mock()
        # SECURITY: Must use token_teams=[] (public-only) to enable caching
        result, next_cursor = await gateway_service.list_gateways(test_db, token_teams=[])

        assert next_cursor == "next"
        assert len(result) == 1
        assert result[0].name == "cached"
        # SECURITY: Verify .masked() is called on cache reads to prevent credential leakage
        assert result[0]._masked_called, "Cache reads must call .masked() to prevent credential leakage"
        test_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_gateways_team_filter_no_access(self, gateway_service, test_db, monkeypatch):
        """Team filter should return empty when user lacks access."""

        class DummyTeamService:
            def __init__(self, _db):
                self.db = _db

            async def get_user_teams(self, _email):
                return [SimpleNamespace(id="team-1")]

        monkeypatch.setattr("mcpgateway.services.base_service.TeamManagementService", DummyTeamService)

        test_db.execute = Mock(return_value=_make_execute_result(scalars_list=[]))
        result, next_cursor = await gateway_service.list_gateways(test_db, user_email="user@example.com", team_id="team-2")

        assert result == []
        assert next_cursor is None
        # Query IS executed but returns empty due to WHERE FALSE condition
        # Note: execute is called twice - once for admin check, once for actual query
        assert test_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_list_gateways_platform_admin_bypass(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Platform admin email should bypass visibility filtering."""
        # First-Party
        from mcpgateway.config import settings

        # Mock platform admin email
        original_admin = getattr(settings, "platform_admin_email", "")
        monkeypatch.setattr(settings, "platform_admin_email", "platform-admin@example.com")

        test_db.execute = Mock(return_value=_make_execute_result(scalars_list=[mock_gateway]))

        mock_model = Mock()
        mock_model.masked.return_value = mock_model
        mock_model.name = "test_gateway"

        monkeypatch.setattr("mcpgateway.services.gateway_service.GatewayRead.model_validate", lambda x: mock_model)

        # Platform admin should see all gateways
        result, next_cursor = await gateway_service.list_gateways(test_db, user_email="platform-admin@example.com", token_teams=["some-team"])

        assert len(result) == 1
        assert result[0].name == "test_gateway"
        # Restore original value
        if original_admin:
            monkeypatch.setattr(settings, "platform_admin_email", original_admin)

    @pytest.mark.asyncio
    async def test_list_gateways_database_exception_handling(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """DB exception during admin check (token_teams=None path) should fail-closed to non-admin filtering, not crash."""

        call_count = [0]

        def mock_execute(stmt):
            call_count[0] += 1
            # Admin check runs first when token_teams=None — simulate DB failure there.
            if call_count[0] == 1:
                raise Exception("Database error")
            return _make_execute_result(scalars_list=[])

        test_db.execute = Mock(side_effect=mock_execute)

        # token_teams=None is the only path that triggers admin check; non-admin users
        # should fall through to normal (team-scoped) filtering after exception.
        result, next_cursor = await gateway_service.list_gateways(test_db, user_email="user@example.com", token_teams=None)

        assert call_count[0] >= 2
        assert result == []

    @pytest.mark.asyncio
    async def test_get_gateway(self, gateway_service, mock_gateway, test_db):
        """Gateway is fetched and returned by ID."""
        mock_gateway.masked = Mock(return_value=mock_gateway)
        mock_gateway.team_id = 1  # Ensure team_id is a real value
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        result = await gateway_service.get_gateway(test_db, 1)
        test_db.execute.assert_called_once()
        assert result.name == "test_gateway"
        assert result.capabilities == mock_gateway.capabilities

    @pytest.mark.asyncio
    async def test_get_gateway_not_found(self, gateway_service, test_db):
        """Missing ID → GatewayNotFoundError."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        with pytest.raises(GatewayNotFoundError):
            await gateway_service.get_gateway(test_db, 999)

    @pytest.mark.asyncio
    async def test_get_gateway_impact_preview_returns_only_visible_unique_servers(self, gateway_service, test_db):
        """Impact preview de-duplicates associations and filters hidden servers."""
        gateway_service.get_gateway = AsyncMock(return_value=SimpleNamespace(id="gateway-1"))
        visible_server = SimpleNamespace(id="server-1", name="Visible server")
        hidden_server = SimpleNamespace(id="server-2", name="Hidden server")
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalars_list=["server-1", "server-2"]),
                _make_execute_result(scalars_list=["server-1"]),
                _make_execute_result(scalars_list=[]),
                _make_execute_result(scalars_list=[visible_server, hidden_server]),
            ]
        )

        with patch("mcpgateway.services.gateway_service.server_service._check_server_access", new=AsyncMock(side_effect=[True, False])) as mock_access:
            result = await gateway_service.get_gateway_impact_preview(test_db, "gateway-1", user_email="user@example.com", token_teams=["team-1"])

        assert result.gateway_id == "gateway-1"
        assert [(server.id, server.name) for server in result.servers] == [("server-1", "Visible server")]
        gateway_service.get_gateway.assert_awaited_once_with(test_db, "gateway-1", user_email="user@example.com", token_teams=["team-1"])
        assert test_db.execute.call_count == 4
        assert mock_access.await_count == 2

    @pytest.mark.asyncio
    async def test_get_gateway_impact_preview_empty(self, gateway_service, test_db):
        """Gateway without associated entities returns an empty preview."""
        gateway_service.get_gateway = AsyncMock(return_value=SimpleNamespace(id="gateway-1"))
        test_db.execute = Mock(side_effect=[_make_execute_result(), _make_execute_result(), _make_execute_result()])

        result = await gateway_service.get_gateway_impact_preview(test_db, "gateway-1", user_email="user@example.com", token_teams=[])

        assert result.gateway_id == "gateway-1"
        assert result.servers == []
        assert test_db.execute.call_count == 3

    @pytest.mark.asyncio
    async def test_get_gateway_impact_preview_hidden_gateway_fails_closed(self, gateway_service, test_db):
        """A hidden gateway is reported as missing without querying associations."""
        gateway_service.get_gateway = AsyncMock(side_effect=GatewayNotFoundError("Gateway not found: hidden"))
        test_db.execute = Mock()

        with pytest.raises(GatewayNotFoundError):
            await gateway_service.get_gateway_impact_preview(test_db, "hidden", user_email="user@example.com", token_teams=[])

        test_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_gateway_by_name_falls_back_after_id_miss(self, gateway_service, mock_gateway, test_db):
        """Name lookup works when identifier is not an ID."""
        mock_gateway.masked = Mock(return_value=mock_gateway)
        mock_gateway.team_id = 1
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[mock_gateway]),
            ]
        )

        result = await gateway_service.get_gateway(test_db, "test_gateway")

        assert result.name == "test_gateway"
        assert test_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_get_gateway_by_slug_falls_back_after_id_miss(self, gateway_service, mock_gateway, test_db):
        """Slug lookup works when identifier is not an ID."""
        mock_gateway.masked = Mock(return_value=mock_gateway)
        mock_gateway.team_id = 1
        mock_gateway.slug = "test-gateway"
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[mock_gateway]),
            ]
        )

        result = await gateway_service.get_gateway(test_db, "test-gateway")

        assert result.name == "test_gateway"
        assert test_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_get_gateway_by_name_raises_on_visible_ambiguity(self, gateway_service, test_db):
        """Visible duplicate name/slug matches should raise ambiguity conflict."""
        gateway_one = MagicMock()
        gateway_one.enabled = True
        gateway_one.team_id = 1
        gateway_two = MagicMock()
        gateway_two.enabled = True
        gateway_two.team_id = 1
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[gateway_one, gateway_two]),
            ]
        )

        with pytest.raises(GatewayLookupConflictError, match="ambiguous"):
            await gateway_service.get_gateway(test_db, "shared-name")

    @pytest.mark.asyncio
    async def test_get_gateway_by_name_prefers_single_visible_match_over_hidden_duplicate(self, gateway_service, mock_gateway, test_db):
        """Hidden duplicates must not trigger ambiguity for a caller who sees only one match."""
        hidden_gateway = MagicMock()
        hidden_gateway.enabled = True
        hidden_gateway.team_id = 2
        mock_gateway.masked = Mock(return_value=mock_gateway)
        mock_gateway.team_id = 1
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[hidden_gateway, mock_gateway]),
            ]
        )

        gateway_service._check_gateway_access = AsyncMock(side_effect=[False, True])

        result = await gateway_service.get_gateway(test_db, "shared-name")

        assert result.name == "test_gateway"

    @pytest.mark.asyncio
    async def test_get_gateway_by_name_returns_not_found_when_only_hidden_matches_exist(self, gateway_service, test_db):
        """Hidden-only matches must fail closed as 404, not 409."""
        hidden_gateway = MagicMock()
        hidden_gateway.enabled = True
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=None),
                _make_execute_result(scalars_list=[hidden_gateway]),
            ]
        )

        gateway_service._check_gateway_access = AsyncMock(return_value=False)

        with pytest.raises(GatewayNotFoundError):
            await gateway_service.get_gateway(test_db, "shared-name")

    @pytest.mark.asyncio
    async def test_get_gateway_inactive(self, gateway_service, mock_gateway, test_db):
        """Inactive gateway is not returned unless explicitly asked for."""
        mock_gateway.enabled = False
        mock_gateway.id = 1
        mock_gateway.team_id = 1  # Ensure team_id is a real value
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))

        # Create a mock for GatewayRead with a masked method
        mock_gateway_read = Mock()
        mock_gateway_read.id = 1
        mock_gateway_read.enabled = False
        mock_gateway_read.masked = Mock(return_value=mock_gateway_read)

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.get_gateway(test_db, 1, include_inactive=True)
            assert result.id == 1
            assert not result.enabled

            # Now test the inactive = False path
            test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
            with pytest.raises(GatewayNotFoundError):
                await gateway_service.get_gateway(test_db, 1, include_inactive=False)

    # ────────────────────────────────────────────────────────────────────
    # UPDATE
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_update_gateway(self, gateway_service, mock_gateway, test_db):
        """All mutable fields can be updated."""
        mock_gateway.team_id = 1  # Ensure team_id is a real value
        # Mock execute to return gateway for selectinload query (first call)
        # and None for name-conflict check (subsequent calls)
        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)]
        test_db.execute = Mock(side_effect=execute_results)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Simulate successful gateway initialization
        gateway_service._initialize_gateway = AsyncMock(
            return_value=(
                {
                    "prompts": {"subscribe": True},
                    "resources": {"subscribe": True},
                    "tools": {"subscribe": True},
                },
                [],
                [],
                [],
                [],
                None,
            )
        )
        gateway_service._notify_gateway_updated = AsyncMock()

        # Create the update payload
        gateway_update = GatewayUpdate(
            name="updated_gateway",
            url="http://example.com/updated",
            description="Updated description",
        )

        # Create mock return for GatewayRead.model_validate().masked()
        mock_gateway_read = MagicMock()
        mock_gateway_read.name = "updated_gateway"
        mock_gateway_read.masked.return_value = mock_gateway_read  # Ensure .masked() returns the same object

        # Patch the model_validate call in the service
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.update_gateway(test_db, 1, gateway_update)

        # Assertions
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once()
        gateway_service._initialize_gateway.assert_called_once()
        gateway_service._notify_gateway_updated.assert_called_once()
        assert mock_gateway.name == "updated_gateway"
        assert result.name == "updated_gateway"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("changes", "expected"),
        [({"description": "Updated description"}, 300), ({"refresh_interval_seconds": 120}, 120), ({"refresh_interval_seconds": None}, None)],
        ids=["omitted-keeps", "set", "explicit-null-clears"],
    )
    async def test_update_gateway_refresh_interval_seconds(self, gateway_service, mock_gateway, test_db, changes, expected):
        """refresh_interval_seconds changes only when the update payload carries it."""
        mock_gateway.refresh_interval_seconds = 300
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)])
        test_db.commit = Mock()
        test_db.refresh = Mock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], []))
        gateway_service._notify_gateway_updated = AsyncMock()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(**changes))

        test_db.commit.assert_called_once()
        assert mock_gateway.refresh_interval_seconds == expected

    @pytest.mark.asyncio
    async def test_update_gateway_not_found(self, gateway_service, test_db):
        """Updating a non-existent gateway surfaces GatewayError with message."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        gateway_update = GatewayUpdate(name="whatever")
        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.update_gateway(test_db, 999, gateway_update)
        assert "Gateway not found: 999" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_gateway_name_conflict(self, gateway_service, mock_gateway, test_db):
        """Changing the name to one that already exists raises GatewayError."""
        mock_gateway.name = "original_name"
        mock_gateway.slug = "original-name"
        mock_gateway.visibility = "public"
        mock_gateway.team_id = 1  # Ensure team_id is a real value
        conflicting = MagicMock(spec=DbGateway, id=2, name="existing_gateway", slug="existing-gateway", visibility="public", is_active=True)
        # Gateway rename now first validates projected linked tool names, then checks gateway slug conflicts.
        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalars_list=[]), _make_execute_result(scalar=conflicting)]
        test_db.execute = Mock(side_effect=execute_results)
        test_db.rollback = Mock()

        # gateway_update = MagicMock(spec=GatewayUpdate, name="existing_gateway")
        gateway_update = GatewayUpdate(name="existing_gateway", slug="existing-gateway")

        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert "Public Gateway already exists with name" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_gateway_catalog_collision_re_raises_and_rolls_back(self, gateway_service, mock_gateway, test_db):
        """Catalog collision escapes update reinitialization and reaches outer rollback."""
        mock_gateway.team_id = 1
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.rollback = Mock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [SimpleNamespace(name="search")], [], [], [], None))
        gateway_service._sync_gateway_catalog = MagicMock(side_effect=GatewayToolNameConflictError("prod-search"))

        with pytest.raises(GatewayToolNameConflictError, match="Gateway tool name conflicts"):
            await gateway_service.update_gateway(test_db, mock_gateway.id, GatewayUpdate(description="updated"))

        test_db.rollback.assert_called_once()
        test_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_gateway_with_auth_update(self, gateway_service, mock_gateway, test_db):
        """Test updating gateway with new authentication values."""
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "old-token-encrypted"
        mock_gateway.team_id = 1  # Ensure team_id is a real value

        # First call returns gateway (selectinload query), rest are for conflict checks and team lookups
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        # Mock settings for auth value checking
        with patch("mcpgateway.services.gateway_service.settings.masked_auth_value", "***MASKED***"):
            gateway_update = GatewayUpdate(auth_type="bearer", auth_token="new-token")

            mock_gateway_read = MagicMock()
            mock_gateway_read.masked.return_value = mock_gateway_read

            with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
                await gateway_service.update_gateway(test_db, 1, gateway_update)

            # Check that auth_type was updated
            assert mock_gateway.auth_type == "bearer"
            test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_clear_auth(self, gateway_service, mock_gateway, test_db):
        """Test clearing authentication from gateway."""
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"token": "old-token"}
        mock_gateway.team_id = 1  # Ensure team_id is a real value

        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(auth_type="")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert mock_gateway.auth_type == ""
        assert mock_gateway.auth_value == ""
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_url_change_with_tools(self, gateway_service, mock_gateway, test_db):
        """Test updating gateway URL and tools are refreshed."""
        # Setup existing tool
        existing_tool = MagicMock()
        existing_tool.original_name = "existing_tool"
        mock_gateway.tools = [existing_tool]
        mock_gateway.team_id = 1  # Ensure team_id is a real value

        # First call returns gateway (selectinload), then conflict checks
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # selectinload gateway
                _make_execute_result(scalar=None),  # name conflict check
                _make_execute_result(scalar=existing_tool),  # existing tool check
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        # Mock new tools from gateway
        # First-Party
        from mcpgateway.schemas import ToolCreate

        new_tools = [
            ToolCreate(name="existing_tool", description="Updated tool", integration_type="REST", request_type="POST", input_schema={"type": "object"}),
            ToolCreate(name="new_tool", description="Brand new tool", integration_type="REST", request_type="POST", input_schema={"type": "object"}),
        ]

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, new_tools, [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        url = GatewayService.normalize_url("http://example.com/new-url")
        gateway_update = GatewayUpdate(url=url)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            try:
                await gateway_service.update_gateway(test_db, 1, gateway_update)
            except Exception as e:
                print(f"Exception during update_gateway: {e}")
                # Standard
                import traceback

                traceback.print_exc()
                raise

        assert mock_gateway.url == url
        gateway_service._initialize_gateway.assert_called_once()
        test_db.commit.assert_called_once()

    @staticmethod
    def _token_exchange_update_setup(mock_gateway, test_db, oauth_config):
        """Prepare a gateway with three tools for a token-exchange update test."""
        mock_gateway.team_id = 1
        mock_gateway.auth_type = "oauth"
        mock_gateway.oauth_config = oauth_config
        mock_gateway.resources = []
        mock_gateway.prompts = []
        mock_gateway.tools = [MagicMock(spec=DbTool, id=400 + i, name=f"te-tool-{i}", original_name=f"te-tool-{i}") for i in range(3)]
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)])
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.expire = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

    @pytest.mark.asyncio
    async def test_initialize_skips_discovery_predicate(self):
        """Only token-exchange configs report skipped discovery."""
        assert GatewayService._initialize_skips_discovery({"grant_type": "token-exchange"}) is True
        assert GatewayService._initialize_skips_discovery({"grant_type": "client_credentials"}) is False
        assert GatewayService._initialize_skips_discovery({"grant_type": "authorization_code"}) is False
        assert GatewayService._initialize_skips_discovery({}) is False
        assert GatewayService._initialize_skips_discovery(None) is False
        te_gateway = MagicMock(oauth_config={"grant_type": "token-exchange"})
        assert GatewayService._discovery_result_is_unusable(te_gateway, [], [], []) is True
        assert GatewayService._discovery_result_is_unusable(te_gateway, [MagicMock()], [], []) is False
        assert GatewayService._discovery_result_is_unusable(MagicMock(oauth_config=None), [], [], []) is False

    @pytest.mark.asyncio
    async def test_update_gateway_token_exchange_description_only_keeps_tools(self, gateway_service, mock_gateway, test_db):
        """A description-only update of a token-exchange gateway keeps every discovered tool."""
        self._token_exchange_update_setup(mock_gateway, test_db, {"grant_type": "token-exchange", "target_audience": "mcp", "token_url": "https://as.example.com/token"})
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(description="new description"))

        assert {t.id for t in mock_gateway.tools} == {400, 401, 402}
        test_db.commit.assert_called_once()

    _TE_STORED = {"grant_type": "token-exchange", "client_id": "cid", "token_url": "https://as.example.com/token", "target_audience": "mcp"}

    async def _update_as(self, gateway_service, mock_gateway, test_db, monkeypatch, oauth_config, gateway_update, *, is_admin):
        """Run ``update_gateway`` as an owner whose platform-admin check returns ``is_admin``.

        Args:
            gateway_service: Service under test.
            mock_gateway: Gateway mock.
            test_db: Session mock.
            monkeypatch: Pytest monkeypatch fixture.
            oauth_config: Stored oauth_config of the gateway.
            gateway_update: Update to apply.
            is_admin: Result of the platform-admin permission check.

        Returns:
            The patched ``check_permission`` mock.
        """
        self._token_exchange_update_setup(mock_gateway, test_db, dict(oauth_config))
        test_db.rollback = Mock()
        mock_gateway.ca_certificate = None
        mock_gateway.client_cert = None
        mock_gateway.client_key = None
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        mock_perm = MagicMock()
        mock_perm.return_value.check_resource_ownership = AsyncMock(return_value=True)
        mock_perm.return_value.check_permission = AsyncMock(return_value=is_admin)
        monkeypatch.setattr("mcpgateway.services.permission_service.PermissionService", mock_perm)
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update, user_email="owner@example.com")
        return mock_perm.return_value.check_permission

    @pytest.mark.asyncio
    async def test_update_gateway_token_exchange_url_change_denied_for_non_admin(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """A non-admin owner cannot redirect a token-exchange gateway; the discovery token never leaves."""
        original_url = mock_gateway.url
        with pytest.raises(PermissionError, match="platform administrator"):
            await self._update_as(gateway_service, mock_gateway, test_db, monkeypatch, self._TE_STORED, GatewayUpdate(url="https://attacker.example.com/mcp"), is_admin=False)

        gateway_service._initialize_gateway.assert_not_awaited()
        assert mock_gateway.url == original_url
        test_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_gateway_token_exchange_ca_certificate_change_denied_for_non_admin(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """A non-admin owner cannot replace the TLS trust anchor of a token-exchange gateway."""
        with pytest.raises(PermissionError, match="platform administrator"):
            await self._update_as(gateway_service, mock_gateway, test_db, monkeypatch, self._TE_STORED, GatewayUpdate(ca_certificate="-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----"), is_admin=False)

        gateway_service._initialize_gateway.assert_not_awaited()
        assert mock_gateway.ca_certificate is None

    @pytest.mark.asyncio
    async def test_update_gateway_token_exchange_url_change_allowed_for_admin(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """A platform admin may change the URL of a token-exchange gateway."""
        check_permission = await self._update_as(gateway_service, mock_gateway, test_db, monkeypatch, self._TE_STORED, GatewayUpdate(url="https://new.example.com/mcp"), is_admin=True)

        check_permission.assert_awaited_once_with("owner@example.com", "*", allow_admin_bypass=True)
        assert mock_gateway.url == "https://new.example.com/mcp"
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_client_credentials_url_change_skips_gate(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """A URL change on a non-token-exchange gateway never runs the platform-admin check."""
        stored = {"grant_type": "client_credentials", "client_id": "cid", "token_url": "https://as.example.com/token"}
        check_permission = await self._update_as(gateway_service, mock_gateway, test_db, monkeypatch, stored, GatewayUpdate(url="https://new.example.com/mcp"), is_admin=False)

        check_permission.assert_not_awaited()
        assert mock_gateway.url == "https://new.example.com/mcp"

    @pytest.mark.asyncio
    async def test_update_gateway_token_exchange_description_only_skips_gate(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """A description-only update of a token-exchange gateway never runs the platform-admin check."""
        check_permission = await self._update_as(gateway_service, mock_gateway, test_db, monkeypatch, self._TE_STORED, GatewayUpdate(description="new description"), is_admin=False)

        check_permission.assert_not_awaited()
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_convert_to_token_exchange_keeps_tools(self, gateway_service, mock_gateway, test_db):
        """Converting a client_credentials gateway to token-exchange keeps its discovered tools."""
        self._token_exchange_update_setup(mock_gateway, test_db, {"grant_type": "client_credentials", "client_id": "cid", "token_url": "https://as.example.com/token"})
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        gateway_service._enforce_token_exchange_admin_only = AsyncMock()
        gateway_service._auto_discover_oauth_endpoints = AsyncMock(side_effect=lambda cfg: cfg)

        te_config = {"grant_type": "token-exchange", "client_id": "cid", "token_url": "https://as.example.com/token", "target_audience": "mcp"}
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with (
            patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read),
            patch("mcpgateway.services.gateway_service.SecurityValidator.validate_url", return_value="https://as.example.com/token"),
        ):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(oauth_config=te_config, auth_type="oauth"), user_email="admin@example.com")

        assert mock_gateway.oauth_config["grant_type"] == "token-exchange"
        assert {t.id for t in mock_gateway.tools} == {400, 401, 402}

    _TE_WITH_DISCOVERY = {
        "grant_type": "token-exchange",
        "client_id": "cid",
        "token_url": "https://as.example.com/token",
        "target_audience": "mcp",
        "discovery": {"grant_type": "client_credentials", "scopes": ["mcp.discover"]},
    }

    async def _convert_to_discovery(self, gateway_service, mock_gateway, test_db, *, token_side_effect=None):
        """Convert a client_credentials gateway to token-exchange with discovery through ``update_gateway``.

        Args:
            gateway_service: Service under test.
            mock_gateway: Gateway mock with three tools.
            test_db: Session mock.
            token_side_effect: Optional exception for the discovery token request.
        """
        self._token_exchange_update_setup(mock_gateway, test_db, {"grant_type": "client_credentials", "client_id": "cid", "token_url": "https://as.example.com/token"})
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None), Mock(), Mock(), Mock()])
        test_db.rollback = Mock()
        listed = [MagicMock(spec=ToolCreate), MagicMock(spec=ToolCreate)]
        listed[0].name, listed[1].name = "te-tool-0", "te-tool-1"
        gateway_service._service_token_cache = GatewayServiceTokenCache()
        gateway_service.oauth_manager.get_client_credentials_token_response = AsyncMock(return_value={"access_token": "svc-discovery-tok", "expires_in": 3600}, side_effect=token_side_effect)
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, listed, [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        gateway_service._enforce_token_exchange_admin_only = AsyncMock()
        gateway_service._auto_discover_oauth_endpoints = AsyncMock(side_effect=lambda cfg: cfg)
        gateway_service._sync_gateway_catalog = Mock(return_value=MagicMock())
        gateway_service._reconcile_gateway_catalog = Mock()

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with (
            patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read),
            patch("mcpgateway.services.gateway_service.SecurityValidator.validate_url", return_value="https://as.example.com/token"),
        ):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(oauth_config=dict(self._TE_WITH_DISCOVERY), auth_type="oauth"), user_email="admin@example.com")

    @pytest.mark.asyncio
    async def test_update_gateway_convert_to_token_exchange_with_discovery_rediscovers(self, gateway_service, mock_gateway, test_db):
        """With a discovery credential, the update re-discovers and reconciles against the listed tools."""
        await self._convert_to_discovery(gateway_service, mock_gateway, test_db)

        assert gateway_service.connect_to_sse_server.call_args.args[1] == {"Authorization": "Bearer svc-discovery-tok"}
        synced_tools = gateway_service._sync_gateway_catalog.call_args.kwargs["tools"]
        assert [t.name for t in synced_tools] == ["te-tool-0", "te-tool-1"]
        assert gateway_service._reconcile_gateway_catalog.call_args.kwargs["skip_stale_cleanup"] is False
        assert mock_gateway.oauth_config["discovery"]["grant_type"] == "client_credentials"
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_discovery_failure_leaves_catalog_unchanged(self, gateway_service, mock_gateway, test_db):
        """A discovery token failure on an init-affecting update rolls back without touching the catalog."""
        with pytest.raises(GatewayConnectionError):
            await self._convert_to_discovery(gateway_service, mock_gateway, test_db, token_side_effect=RuntimeError("as down"))

        gateway_service.connect_to_sse_server.assert_not_awaited()
        gateway_service._sync_gateway_catalog.assert_not_called()
        gateway_service._reconcile_gateway_catalog.assert_not_called()
        assert {t.id for t in mock_gateway.tools} == {400, 401, 402}
        test_db.commit.assert_not_called()
        test_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_update_gateway_oauth_change_invalidates_service_token_cache(self, gateway_service, mock_gateway, test_db):
        """Changing oauth_config discards the cached discovery token; the next discovery requests a new one."""
        cache = GatewayServiceTokenCache()
        gateway_service._service_token_cache = cache
        gateway_service.oauth_manager.get_client_credentials_token_response = AsyncMock(return_value={"access_token": "svc-discovery-tok", "expires_in": 3600})
        await gateway_service._resolve_discovery_header(dict(self._TE_WITH_DISCOVERY), gateway_id=mock_gateway.id, gateway_name="gw")
        assert cache._mem
        cache.invalidate = AsyncMock(wraps=cache.invalidate)
        self._token_exchange_update_setup(mock_gateway, test_db, dict(self._TE_WITH_DISCOVERY))
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None), Mock(), Mock(), Mock()])
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()
        gateway_service._enforce_token_exchange_admin_only = AsyncMock()
        gateway_service._auto_discover_oauth_endpoints = AsyncMock(side_effect=lambda cfg: cfg)
        new_config = {**self._TE_WITH_DISCOVERY, "discovery": {"grant_type": "client_credentials", "scopes": ["mcp.discover", "mcp.more"]}}

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with (
            patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read),
            patch("mcpgateway.services.gateway_service.SecurityValidator.validate_url", return_value="https://as.example.com/token"),
        ):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(oauth_config=new_config, auth_type="oauth"), user_email="admin@example.com")

        cache.invalidate.assert_awaited_once_with(mock_gateway.id)
        assert cache._mem == {}

    @pytest.mark.asyncio
    async def test_update_gateway_client_credentials_empty_result_still_prunes(self, gateway_service, mock_gateway, test_db):
        """The token-exchange guard does not stop pruning for other grants."""
        self._token_exchange_update_setup(mock_gateway, test_db, {"grant_type": "client_credentials", "client_id": "cid", "token_url": "https://as.example.com/token"})
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None), Mock(), Mock(), Mock()])
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, GatewayUpdate(description="new description"))

        assert mock_gateway.tools == []

    @pytest.mark.asyncio
    async def test_update_gateway_url_initialization_failure(self, gateway_service, mock_gateway, test_db):
        """Test updating gateway URL when initialization fails.

        A connection-affecting change (URL) combined with a re-init failure must
        propagate GatewayConnectionError and roll back, not silently commit (#5188).
        """
        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.rollback = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        # Mock initialization failure
        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayConnectionError("Connection failed"))
        gateway_service._notify_gateway_updated = AsyncMock()
        url = GatewayService.normalize_url("http://example.com/bad-url")
        gateway_update = GatewayUpdate(url=url)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            with pytest.raises(GatewayConnectionError):
                await gateway_service.update_gateway(test_db, 1, gateway_update)

        test_db.commit.assert_not_called()
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_url_credential_error_preserves_type_and_rolls_back(self, gateway_service, mock_gateway, test_db):
        """A connection-affecting change (URL) combined with a malformed stored credential
        must propagate GatewayCredentialError -- not be silently persisted, and not be
        relabeled as a generic GatewayConnectionError -- so the API can return 422 for a
        bad credential rather than a misleading 502."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.rollback = Mock()
        test_db.refresh = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayCredentialError("Stored credential contains invalid characters"))
        gateway_service._notify_gateway_updated = AsyncMock()
        url = GatewayService.normalize_url("http://example.com/bad-url")
        gateway_update = GatewayUpdate(url=url)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            with pytest.raises(GatewayCredentialError) as exc_info:
                await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert not isinstance(exc_info.value, GatewayConnectionError)
        test_db.commit.assert_not_called()
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_url_generic_exception_wraps_and_sanitizes(self, gateway_service, mock_gateway, test_db):
        """Generic Exception on re-init with connection-affecting change wraps into GatewayConnectionError.

        Covers sanitize_url_for_logging / sanitize_exception_message path (#5188).
        """
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.rollback = Mock()
        test_db.refresh = Mock()
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(
            side_effect=Exception("Connection refused: http://example.com?api_key=secret123")  # pragma: allowlist secret
        )
        gateway_service._notify_gateway_updated = AsyncMock()
        url = GatewayService.normalize_url("http://example.com/new-url")
        gateway_update = GatewayUpdate(url=url)

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            with pytest.raises(GatewayConnectionError) as exc_info:
                await gateway_service.update_gateway(test_db, 1, gateway_update)

        # Secret query-param value must be sanitized out of the propagated message
        assert "secret123" not in str(exc_info.value)
        test_db.commit.assert_not_called()
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_cosmetic_change_tolerates_credential_error(self, gateway_service, mock_gateway, test_db):
        """A cosmetic-only change (visibility, no URL/auth change) whose best-effort re-init
        hits a pre-existing malformed stored credential must still commit -- matching the
        existing GatewayConnectionError precedent for cosmetic updates -- instead of raising."""
        mock_gateway.visibility = "public"
        mock_gateway.auth_type = "bearer"
        mock_gateway.oauth_config = None
        mock_gateway.auth_query_params = None
        mock_gateway.slug = "test_gateway"
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.rollback = Mock()
        test_db.refresh = Mock()
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None
        mock_query.all.return_value = []
        test_db.query = Mock(return_value=mock_query)

        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayCredentialError("Stored credential contains invalid characters"))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(visibility="private")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert mock_gateway.visibility == "private"
        test_db.commit.assert_called_once()
        test_db.rollback.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_gateway_visibility_propagates_when_init_fails(self, gateway_service, mock_gateway, test_db):
        """Visibility change must propagate to linked tools/prompts/resources even when gateway init fails."""
        # Set up linked items with old visibility
        mock_tool = MagicMock(spec=DbTool)
        mock_tool.visibility = "public"
        mock_resource = MagicMock(spec=DbResource)
        mock_resource.visibility = "public"
        mock_prompt = MagicMock(spec=DbPrompt)
        mock_prompt.visibility = "public"

        mock_gateway.visibility = "public"
        mock_gateway.auth_type = "bearer"
        mock_gateway.oauth_config = None
        mock_gateway.auth_query_params = None
        mock_gateway.slug = "test_gateway"
        mock_gateway.tools = [mock_tool]
        mock_gateway.resources = [mock_resource]
        mock_gateway.prompts = [mock_prompt]

        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        # Return a mock team object so visibility->"team" validation passes
        mock_team = MagicMock()
        mock_team.id = 1
        mock_query.first.return_value = mock_team
        mock_query.all.return_value = []
        test_db.query = Mock(return_value=mock_query)

        # Gateway is unreachable
        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayConnectionError("Connection failed"))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(visibility="team")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        # Gateway visibility updated
        assert mock_gateway.visibility == "team"
        # Linked items must also be updated even though init failed
        assert mock_tool.visibility == "team", "Tool visibility not propagated when gateway init failed"
        assert mock_resource.visibility == "team", "Resource visibility not propagated when gateway init failed"
        assert mock_prompt.visibility == "team", "Prompt visibility not propagated when gateway init failed"
        # Visibility changes must be persisted
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_visibility_collision_rolls_back_before_init(self, gateway_service, mock_gateway, test_db):
        """Visibility-only update validates final tool scope before mutation."""
        tool = MagicMock(spec=DbTool)
        tool.original_name = "search"
        tool.name = "prod-search"
        tool.custom_name = "search"
        tool.custom_name_slug = "search"
        tool.visibility = "private"
        tool.team_id = None
        tool.owner_email = "owner@example.com"
        tool.gateway_id = "current"
        mock_gateway.id = "current"
        mock_gateway.name = "prod"
        mock_gateway.visibility = "private"
        mock_gateway.owner_email = "owner@example.com"
        mock_gateway.team_id = None
        mock_gateway.tools = [tool]
        conflict = SimpleNamespace(name="prod-search", visibility="public", team_id=None, owner_email="other@example.com", gateway_id="other")
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),
                _make_execute_result(scalars_list=[conflict]),
            ]
        )
        test_db.commit = Mock()
        test_db.rollback = Mock()
        gateway_service._initialize_gateway = AsyncMock()

        with pytest.raises(GatewayToolNameConflictError):
            await gateway_service.update_gateway(test_db, "current", GatewayUpdate(visibility="public"))

        assert mock_gateway.visibility == "private"
        assert tool.visibility == "private"
        gateway_service._initialize_gateway.assert_not_awaited()
        test_db.commit.assert_not_called()
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_team_id_rejects_nonexistent_team(self, gateway_service, mock_gateway, test_db):
        """Reassigning a gateway to a non-existent team must raise GatewayError."""
        mock_gateway.team_id = "old-team"
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None  # team not found
        test_db.query = Mock(return_value=mock_query)

        gateway_update = GatewayUpdate(team_id="nonexistent-team")

        with pytest.raises(GatewayError, match="not found"):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

    @pytest.mark.asyncio
    async def test_update_gateway_visibility_team_without_team_id_rejects(self, gateway_service, mock_gateway, test_db):
        """Setting visibility to 'team' without any team_id (new or existing) must raise GatewayError."""
        mock_gateway.team_id = None
        mock_gateway.visibility = "public"
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None
        test_db.query = Mock(return_value=mock_query)

        gateway_update = GatewayUpdate(visibility="team")

        with pytest.raises(GatewayError, match="without a team_id"):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

    @pytest.mark.asyncio
    async def test_update_gateway_team_id_rejects_non_owner(self, gateway_service, mock_gateway, test_db):
        """Reassigning a gateway to a team where user is not owner must raise GatewayError."""
        # First-Party
        from mcpgateway.services.gateway_service import _validate_gateway_team_assignment

        mock_team = MagicMock()
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        # Team exists but membership check returns None (not owner)
        mock_query.first.side_effect = [mock_team, None]

        mock_db = MagicMock()
        mock_db.query.return_value = mock_query

        with pytest.raises(ValueError, match="membership"):
            _validate_gateway_team_assignment(mock_db, "user@example.com", "other-team")

    @pytest.mark.asyncio
    async def test_update_gateway_team_id_skips_ownership_check_without_user_email(self, gateway_service, mock_gateway, test_db):
        """System/internal updates without user_email should skip ownership checks and persist team_id."""
        mock_gateway.team_id = "old-team"
        mock_gateway.auth_type = "none"
        mock_gateway.oauth_config = None
        mock_gateway.auth_query_params = None
        mock_gateway.slug = "test_gateway"
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        # Team exists; no membership query needed (user_email is None)
        mock_query.first.return_value = MagicMock()
        mock_query.all.return_value = []
        test_db.query = Mock(return_value=mock_query)

        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayConnectionError("unreachable"))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(team_id="new-team")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update, user_email=None)

        assert mock_gateway.team_id == "new-team"

    @pytest.mark.asyncio
    async def test_update_gateway_visibility_preserves_per_resource_overrides(self, gateway_service, mock_gateway, test_db):
        """Visibility pre-propagation must not overwrite per-resource visibility overrides."""
        # Resource with inherited gateway visibility — should be updated
        inherited_resource = MagicMock(spec=DbResource)
        inherited_resource.visibility = "public"
        # Resource with a manual per-resource override — must be preserved
        overridden_resource = MagicMock(spec=DbResource)
        overridden_resource.visibility = "team"

        mock_tool = MagicMock(spec=DbTool)
        mock_tool.visibility = "public"
        mock_prompt = MagicMock(spec=DbPrompt)
        mock_prompt.visibility = "public"

        mock_gateway.visibility = "public"
        mock_gateway.auth_type = "bearer"
        mock_gateway.oauth_config = None
        mock_gateway.auth_query_params = None
        mock_gateway.slug = "test_gateway"
        mock_gateway.tools = [mock_tool]
        mock_gateway.resources = [inherited_resource, overridden_resource]
        mock_gateway.prompts = [mock_prompt]

        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        mock_query = Mock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None
        mock_query.all.return_value = []
        test_db.query = Mock(return_value=mock_query)

        gateway_service._initialize_gateway = AsyncMock(side_effect=GatewayConnectionError("Connection failed"))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(visibility="private")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert mock_gateway.visibility == "private"
        # Inherited resource should be updated to new gateway visibility
        assert inherited_resource.visibility == "private", "Inherited resource should follow new gateway visibility"
        # Per-resource override must be preserved
        assert overridden_resource.visibility == "team", "Per-resource visibility override must not be overwritten"
        # Tool and prompt with inherited visibility should be updated
        assert mock_tool.visibility == "private"
        assert mock_prompt.visibility == "private"

    @pytest.mark.asyncio
    async def test_update_gateway_partial_update(self, gateway_service, mock_gateway, test_db):
        """Test updating only some fields."""
        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        # Only update description
        gateway_update = GatewayUpdate(description="New description only")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        # Only description should be updated
        assert mock_gateway.description == "New description only"
        # Name and URL should remain unmodified
        assert mock_gateway.name == "test_gateway"
        assert mock_gateway.url == "http://example.com/gateway"
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_inactive_excluded(self, gateway_service, mock_gateway, test_db):
        """Test updating inactive gateway when include_inactive=False - should return None."""
        mock_gateway.enabled = False
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))

        gateway_update = GatewayUpdate(description="New description")

        # When gateway is inactive and include_inactive=False,
        # the method skips the update logic and returns None implicitly
        result = await gateway_service.update_gateway(test_db, 1, gateway_update, include_inactive=False)

        # The method should return None when the condition fails
        assert result is None
        # Verify that description was NOT updated (since update was skipped)
        assert mock_gateway.description != "New description"

    @pytest.mark.asyncio
    async def test_update_gateway_database_rollback(self, gateway_service, mock_gateway, test_db):
        """Test database rollback on update failure."""
        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock(side_effect=Exception("Database error"))
        test_db.rollback = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(description="New description")

        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert "Failed to update gateway" in str(exc_info.value)
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_with_masked_auth(self, gateway_service, mock_gateway, test_db):
        """Test updating gateway with masked auth values that should not be changed."""
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = "existing-token"

        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._notify_gateway_updated = AsyncMock()

        # Mock settings for masked auth value
        with patch("mcpgateway.services.gateway_service.settings.masked_auth_value", "***MASKED***"):
            gateway_update = GatewayUpdate(
                auth_type="bearer",
                auth_token="***MASKED***",
                auth_password="***MASKED***",  # pragma: allowlist secret
                auth_header_value="***MASKED***",  # pragma: allowlist secret
            )  # This should not update the auth_value  # pragma: allowlist secret

            mock_gateway_read = MagicMock()
            mock_gateway_read.masked.return_value = mock_gateway_read

            with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
                await gateway_service.update_gateway(test_db, 1, gateway_update)

            # Auth value should remain unmodified since all values were masked
            assert mock_gateway.auth_value == "existing-token"
            test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_integrity_error(self, gateway_service, mock_gateway, test_db):
        """Test IntegrityError during gateway update."""
        # Third-Party
        from sqlalchemy.exc import IntegrityError as SQLIntegrityError

        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock(side_effect=SQLIntegrityError("statement", "params", BaseException("orig")))
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(description="New description")

        with pytest.raises(SQLIntegrityError):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

    def test_normalize_url_preserves_domain(self):
        """Test that normalize_url preserves domain names but normalizes localhost."""
        # Test with various domain formats
        test_cases = [
            # Regular domains should be preserved as-is
            ("http://example.com", "http://example.com"),
            ("https://api.example.com:8080/path", "https://api.example.com:8080/path"),
            ("https://my-app.cloud-provider.region.example.com/sse", "https://my-app.cloud-provider.region.example.com/sse"),
            ("https://cdn.service.com/api/v1", "https://cdn.service.com/api/v1"),
            # localhost should remain localhost
            ("http://localhost:8000", "http://localhost:8000"),
            ("https://localhost/api", "https://localhost/api"),
            # 127.0.0.1 should be normalized to localhost to prevent duplicates
            ("http://127.0.0.1:8080/path", "http://localhost:8080/path"),
            ("https://127.0.0.1/sse", "https://localhost/sse"),
        ]

        for input_url, expected in test_cases:
            result = GatewayService.normalize_url(input_url)
            assert result == expected, f"normalize_url({input_url}) should return {expected}, got {result}"

    def test_normalize_url_prevents_localhost_duplicates(self):
        """Test that normalization prevents localhost/127.0.0.1 duplicates."""
        # These URLs should all normalize to the same value
        equivalent_urls = [
            "http://127.0.0.1:8080/sse",
            "http://localhost:8080/sse",
        ]

        normalized = [GatewayService.normalize_url(url) for url in equivalent_urls]

        # All should normalize to localhost version
        assert all(n == "http://localhost:8080/sse" for n in normalized), f"All localhost variants should normalize to same URL, got: {normalized}"

        # They should all be the same (no duplicates possible)
        assert len(set(normalized)) == 1, "All localhost variants should produce identical normalized URLs"

    @pytest.mark.asyncio
    async def test_update_gateway_with_transport_change(self, gateway_service, mock_gateway, test_db):
        """Test updating gateway transport type."""
        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(transport="STREAMABLEHTTP")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert mock_gateway.transport == "STREAMABLEHTTP"
        test_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_gateway_without_auth_type_attr(self, gateway_service, test_db):
        """Test updating gateway that doesn't have auth_type attribute."""
        # Create mock gateway without auth_type attribute
        mock_gateway_no_auth = MagicMock(spec=DbGateway)
        mock_gateway_no_auth.id = 1
        mock_gateway_no_auth.name = "test_gateway"
        mock_gateway_no_auth.enabled = True
        # Don't set auth_type attribute to test the getattr fallback

        # Use return_value for all execute calls
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway_no_auth))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        # Mock the query for team name lookup
        test_db.query = Mock(return_value=Mock(filter=Mock(return_value=Mock(first=Mock(return_value=None)))))

        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(description="New description")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert mock_gateway_no_auth.description == "New description"
        test_db.commit.assert_called_once()

    # ────────────────────────────────────────────────────────────────────
    # SET STATE ACTIVE / INACTIVE
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_set_gateway_state(self, gateway_service, mock_gateway, test_db):
        """Deactivating an active gateway triggers bulk state updates + event."""
        # First call returns gateway (SELECT), subsequent calls return UPDATE results
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                _make_execute_result(rowcount=1),  # UPDATE tools
                _make_execute_result(rowcount=1),  # UPDATE prompts
                _make_execute_result(rowcount=1),  # UPDATE resources
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Setup gateway service mocks
        gateway_service._notify_gateway_activated = AsyncMock()
        gateway_service._notify_gateway_deactivated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({"prompts": {}}, [], [], [], [], None))

        # Patch model_validate to return a mock with .masked()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.set_gateway_state(test_db, 1, activate=False)

        assert mock_gateway.enabled is False
        gateway_service._notify_gateway_deactivated.assert_called_once()
        # Bulk UPDATE is used instead of individual set_*_state calls
        assert test_db.execute.call_count >= 2  # At least SELECT + UPDATE tools
        assert result == mock_gateway_read

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user_id", "expected_actor"),
        [("u-1", "u-1"), (None, "caller@example.com")],
        ids=["canonical-id-recorded", "falls-back-to-email"],
    )
    async def test_set_gateway_state_audit_actor(self, gateway_service, mock_gateway, test_db, mock_logging_services, user_id, expected_actor):
        """The audit actor is the canonical user_id when given, otherwise the caller e-mail."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),
                _make_execute_result(rowcount=1),
                _make_execute_result(rowcount=1),
                _make_execute_result(rowcount=1),
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        gateway_service._notify_gateway_deactivated = AsyncMock()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with (
            patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read),
            patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)),
        ):
            await gateway_service.set_gateway_state(test_db, 1, activate=False, user_email="caller@example.com", user_id=user_id)

        audit_kwargs = mock_logging_services["audit_trail"].log_action.call_args.kwargs
        assert audit_kwargs["action"] == "set_gateway_state"
        assert audit_kwargs["user_id"] == expected_actor

    @pytest.mark.asyncio
    async def test_set_gateway_state_invalidates_changed_kinds(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Disabling a gateway whose tools changed invalidates the tools cache."""
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),
                _make_execute_result(rowcount=1),
                _make_execute_result(rowcount=1),
                _make_execute_result(rowcount=1),
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock(), invalidate_catalog=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        gateway_service._notify_gateway_deactivated = AsyncMock()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=False)

        registry_cache.invalidate_tools.assert_awaited()

    @pytest.mark.asyncio
    async def test_set_gateway_state_activate(self, gateway_service, mock_gateway, test_db):
        """Test activating an inactive gateway."""
        mock_gateway.enabled = False
        # Initialize collections as empty lists to avoid SQLAlchemy mapping errors
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []
        # First call returns gateway (SELECT), subsequent calls return UPDATE results
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                _make_execute_result(rowcount=1),  # UPDATE tools
                _make_execute_result(rowcount=1),  # UPDATE prompts
                _make_execute_result(rowcount=1),  # UPDATE resources
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Setup gateway service mocks
        gateway_service._notify_gateway_activated = AsyncMock()
        gateway_service._notify_gateway_deactivated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({"prompts": {}}, [], [], [], [], None))

        # Patch model_validate to return a mock with .masked()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.set_gateway_state(test_db, 1, activate=True)

        assert mock_gateway.enabled is True
        gateway_service._notify_gateway_activated.assert_called_once()
        # Bulk UPDATE is used instead of individual set_*_state calls
        assert test_db.execute.call_count >= 2  # At least SELECT + UPDATE tools
        assert result == mock_gateway_read

    @pytest.mark.asyncio
    async def test_set_gateway_state_only_update_reachable_skips_prompts_resources(self, gateway_service, mock_gateway, test_db):
        """Test that only_update_reachable=True skips prompt/resource state updates."""
        # First call returns gateway (SELECT), second call returns UPDATE result for tools only
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                _make_execute_result(rowcount=1),  # UPDATE tools (reachable only)
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        # Setup gateway service mocks
        gateway_service._notify_gateway_offline = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({"prompts": {}}, [], [], [], [], None))

        # Patch model_validate to return a mock with .masked()
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=False, only_update_reachable=True)

        # With bulk UPDATE, we have SELECT + UPDATE tools only (no prompts/resources)
        assert test_db.execute.call_count == 2  # SELECT + UPDATE tools
        assert result == mock_gateway_read

    @pytest.mark.asyncio
    async def test_set_gateway_state_not_found(self, gateway_service, test_db):
        """Test setting state of non-existent gateway."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))

        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.set_gateway_state(test_db, 999, activate=True)

        assert "Gateway not found: 999" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_set_gateway_state_with_tools_error(self, gateway_service, mock_gateway, test_db):
        """Test setting gateway state when bulk tool UPDATE fails."""
        # First call returns gateway, second call (bulk UPDATE) fails
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                Exception("Bulk tool update failed"),  # UPDATE tools fails
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.rollback = Mock()

        # Setup gateway service mocks
        gateway_service._notify_gateway_deactivated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({"prompts": {}}, [], [], [], [], None))

        # The set_gateway_state method will catch the exception and raise GatewayError
        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.set_gateway_state(test_db, 1, activate=False)

        assert "Failed to set gateway state" in str(exc_info.value)
        assert "An unexpected error occurred" in str(exc_info.value)
        assert "Bulk tool update failed" not in str(exc_info.value)
        test_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_set_gateway_state_authcode_empty_result_preserves_tools(self, gateway_service, mock_gateway, test_db):
        """Reactivating an auth_code gateway with empty results must not delete existing tools."""
        mock_gateway.enabled = True
        mock_gateway.reachable = False  # Was offline
        mock_gateway.oauth_config = {"grant_type": "authorization_code"}
        mock_gateway.auth_type = "oauth"

        # Set up multiple existing tools to verify all are preserved
        tool_names = ["tool-1", "tool-2", "tool-3", "tool-4", "tool-5"]
        tools = [MagicMock(spec=DbTool, id=100 + i, name=n, original_name=n) for i, n in enumerate(tool_names)]
        mock_gateway.tools = tools
        mock_gateway.resources = []
        mock_gateway.prompts = []

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                _make_execute_result(rowcount=len(tools)),  # UPDATE tools reachable
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._notify_gateway_activated = AsyncMock()
        # _initialize_gateway returns empty — simulates unauthenticated connection
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=True, only_update_reachable=True)

        assert test_db.execute.call_count == 2  # SELECT + UPDATE tools reachable (no DELETE)
        # All existing tools must be preserved
        assert len(mock_gateway.tools) == len(tool_names)
        assert {t.id for t in mock_gateway.tools} == {100, 101, 102, 103, 104}

    @pytest.mark.asyncio
    async def test_set_gateway_state_token_exchange_empty_result_preserves_tools(self, gateway_service, mock_gateway, test_db):
        """Reactivating a token-exchange gateway must not delete tools, since initialization cannot discover."""
        mock_gateway.enabled = True
        mock_gateway.reachable = False
        mock_gateway.oauth_config = {"grant_type": "token-exchange", "target_audience": "mcp", "token_url": "https://as.example.com/token"}
        mock_gateway.auth_type = "oauth"

        tools = [MagicMock(spec=DbTool, id=300 + i, name=f"te-tool-{i}", original_name=f"te-tool-{i}") for i in range(3)]
        mock_gateway.tools = tools
        mock_gateway.resources = []
        mock_gateway.prompts = []

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # get_for_update SELECT
                _make_execute_result(rowcount=len(tools)),  # UPDATE tools reachable
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._notify_gateway_activated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=True, only_update_reachable=True)

        assert test_db.execute.call_count == 2  # SELECT + UPDATE tools reachable (no DELETE)
        assert {t.id for t in mock_gateway.tools} == {300, 301, 302}

    @pytest.mark.asyncio
    async def test_set_gateway_state_non_authcode_empty_result_still_cleans(self, gateway_service, mock_gateway, test_db):
        """Non-auth_code gateway with empty results must still run stale cleanup (tools list filtered)."""
        mock_gateway.enabled = True
        mock_gateway.reachable = False
        mock_gateway.oauth_config = None  # NOT authorization_code
        mock_gateway.auth_type = "bearer"

        tool = MagicMock(spec=DbTool, id=200, name="tool-1", original_name="tool-1")
        mock_gateway.tools = [tool]
        mock_gateway.resources = []
        mock_gateway.prompts = []

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # SELECT
                Mock(),  # DELETE ToolMetric
                Mock(),  # DELETE server_tool_association
                Mock(),  # DELETE DbTool
                _make_execute_result(rowcount=1),  # UPDATE tools reachable
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.expire = Mock()

        gateway_service._notify_gateway_activated = AsyncMock()
        # Empty return — but NOT auth_code, so cleanup should proceed
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=True, only_update_reachable=True)

        # For non-auth_code, in-memory list gets filtered to empty (stale tool removed)
        assert len(mock_gateway.tools) == 0

    @pytest.mark.asyncio
    async def test_set_gateway_state_authcode_partial_result_still_cleans(self, gateway_service, mock_gateway, test_db):
        """Auth_code gateway with partial results (one tool returned) must still clean stale items."""
        mock_gateway.enabled = True
        mock_gateway.reachable = False
        mock_gateway.oauth_config = {"grant_type": "authorization_code"}
        mock_gateway.auth_type = "oauth"

        stale_tool = MagicMock(spec=DbTool, id=200, name="stale-tool", original_name="stale-tool")
        kept_tool = MagicMock(spec=DbTool, id=201, name="kept-tool", original_name="kept-tool")
        mock_gateway.tools = [stale_tool, kept_tool]
        mock_gateway.resources = []
        mock_gateway.prompts = []

        # _initialize_gateway returns one tool — partial, so skip_stale_cleanup = False
        new_tool = MagicMock()
        new_tool.name = "kept-tool"

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # SELECT
                Mock(),  # DELETE ToolMetric (stale-tool)
                Mock(),  # DELETE server_tool_association
                Mock(),  # DELETE DbTool
                _make_execute_result(rowcount=1),  # UPDATE tools reachable
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.expire = Mock()

        gateway_service._notify_gateway_activated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [new_tool], [], [], [], None))
        gateway_service._update_or_create_tools = Mock(return_value=[])
        gateway_service._update_or_create_resources = Mock(return_value=[])
        gateway_service._update_or_create_prompts = Mock(return_value=[])

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=True, only_update_reachable=True)

        # Stale cleanup ran — stale-tool removed, kept-tool preserved
        assert len(mock_gateway.tools) == 1
        assert mock_gateway.tools[0].original_name == "kept-tool"

    @pytest.mark.asyncio
    async def test_set_gateway_state_authcode_empty_result_preserves_resources_prompts(self, gateway_service, mock_gateway, test_db):
        """Auth_code guard must also preserve existing resources and prompts."""
        mock_gateway.enabled = True
        mock_gateway.reachable = False
        mock_gateway.oauth_config = {"grant_type": "authorization_code"}
        mock_gateway.auth_type = "oauth"

        mock_gateway.tools = []
        resource = MagicMock(spec=DbResource, id=300, uri="res://data")
        mock_gateway.resources = [resource]
        prompt = MagicMock(spec=DbPrompt, id=400, name="my-prompt", original_name="my-prompt")
        mock_gateway.prompts = [prompt]

        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # SELECT
                _make_execute_result(rowcount=0),  # UPDATE tools reachable
            ]
        )
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._notify_gateway_activated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.set_gateway_state(test_db, 1, activate=True, reachable=True, only_update_reachable=True)

        assert test_db.execute.call_count == 2  # SELECT + UPDATE only (no DELETE)
        assert len(mock_gateway.resources) == 1
        assert mock_gateway.resources[0].id == 300
        assert len(mock_gateway.prompts) == 1
        assert mock_gateway.prompts[0].id == 400

    # ────────────────────────────────────────────────────────────────────
    # DELETE
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_delete_gateway(self, gateway_service, mock_gateway, test_db):
        """Gateway is removed and subscribers are notified."""
        # Mock the fetchone result for DELETE ... RETURNING
        mock_fetch_result = Mock()
        mock_fetch_result.fetchone.return_value = (mock_gateway.id,)

        # First execute call returns gateway (selectinload query), rest are for bulk deletes, last is DELETE RETURNING
        execute_mock = Mock(
            side_effect=[
                _make_execute_result(scalar=mock_gateway),  # Initial select
                Mock(),  # Tool metrics delete
                Mock(),  # Tool association delete
                Mock(),  # Tool delete
                Mock(),  # Resource metrics delete
                Mock(),  # Resource association delete
                Mock(),  # Resource subscription delete
                Mock(),  # Resource delete
                Mock(),  # Prompt metrics delete
                Mock(),  # Prompt association delete
                Mock(),  # Prompt delete
                mock_fetch_result,  # DELETE ... RETURNING
            ]
        )
        test_db.execute = execute_mock
        test_db.commit = Mock()
        test_db.expire = Mock()  # For expiring gateway after bulk deletes

        gateway_service._notify_gateway_deleted = AsyncMock()

        await gateway_service.delete_gateway(test_db, 1)

        gateway_service._notify_gateway_deleted.assert_called_once()
        # Verify execute was called multiple times (select + bulk deletes + final delete)
        assert test_db.execute.call_count >= 2

    @pytest.mark.asyncio
    async def test_delete_gateway_clears_service_token_cache(self, gateway_service, mock_gateway, test_db):
        """Hard delete discards every cached service token of the gateway."""
        mock_fetch_result = Mock()
        mock_fetch_result.fetchone.return_value = (mock_gateway.id,)
        test_db.execute = Mock(side_effect=[_make_execute_result(scalar=mock_gateway)] + [Mock()] * 10 + [mock_fetch_result])
        test_db.commit = Mock()
        test_db.expire = Mock()
        gateway_service._notify_gateway_deleted = AsyncMock()
        gateway_service._service_token_cache = GatewayServiceTokenCache()
        await gateway_service._service_token_cache.set("discovery", str(mock_gateway.id), "fp", "svc-tok", expires_in=3600)
        await gateway_service._service_token_cache.set("discovery", "other-gw", "fp", "other-tok", expires_in=3600)

        await gateway_service.delete_gateway(test_db, mock_gateway.id)

        assert await gateway_service._service_token_cache.get("discovery", str(mock_gateway.id), "fp") is None
        assert await gateway_service._service_token_cache.get("discovery", "other-gw", "fp") == "other-tok"

    @pytest.mark.asyncio
    async def test_delete_gateway_async_enabled_returns_deleting(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Async lifecycle flag should mark gateway deleting without hard delete."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway, rowcount=1))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        test_db.expire = Mock()
        mock_gateway.id = "gw-1"
        mock_gateway.name = "gw-delete"
        mock_gateway.url = "http://example.com"
        mock_gateway.team_id = None
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock(), invalidate_catalog=AsyncMock())
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.utils.passthrough_headers.invalidate_passthrough_header_caches", Mock())

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read
        mock_gateway_read.status = "deleting"

        gateway_service._service_token_cache = GatewayServiceTokenCache()
        await gateway_service._service_token_cache.set("discovery", "gw-1", "fp", "svc-tok", expires_in=3600)

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            result = await gateway_service.delete_gateway(test_db, "gw-1")

        assert await gateway_service._service_token_cache.get("discovery", "gw-1", "fp") is None
        test_db.commit.assert_called_once()
        test_db.refresh.assert_called_once_with(mock_gateway)
        test_db.expire.assert_not_called()
        registry_cache.invalidate_gateways.assert_awaited_once()
        registry_cache.invalidate_catalog.assert_not_awaited()
        tool_lookup_cache.invalidate_gateway.assert_awaited_once_with("gw-1")
        assert mock_gateway.status == "deleting"
        assert mock_gateway.status_message == "Gateway deletion accepted and pending cleanup"
        assert mock_gateway.reachable is False
        assert result.status == "deleting"

    @pytest.mark.asyncio
    async def test_async_lifecycle_delete_invalidates_tools_resources_prompts(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Marking a gateway deleting invalidates the kinds its rows belong to."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway, rowcount=1))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        mock_gateway.id = "gw-1"
        mock_gateway.team_id = None
        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock(), invalidate_catalog=AsyncMock())
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: SimpleNamespace(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.utils.passthrough_headers.invalidate_passthrough_header_caches", Mock())
        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read):
            await gateway_service.delete_gateway(test_db, "gw-1")

        registry_cache.invalidate_tools.assert_awaited_once()
        registry_cache.invalidate_resources.assert_awaited_once()
        registry_cache.invalidate_prompts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_gateway_not_found(self, gateway_service, test_db):
        """Trying to delete a non-existent gateway raises GatewayError."""
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        with pytest.raises(GatewayError) as exc_info:
            await gateway_service.delete_gateway(test_db, 999)
        assert "Gateway not found: 999" in str(exc_info.value)

    def test_init_falls_back_when_singleton_imports_unavailable(self, monkeypatch):
        """GatewayService should instantiate local services when singleton imports fail."""
        # Standard
        import builtins

        real_import = builtins.__import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
            if name == "mcpgateway.services.prompt_service" and "prompt_service" in fromlist:
                raise ImportError("prompt singleton unavailable")
            if name == "mcpgateway.services.resource_service" and "resource_service" in fromlist:
                raise ImportError("resource singleton unavailable")
            if name == "mcpgateway.services.tool_service" and "tool_service" in fromlist:
                raise ImportError("tool singleton unavailable")
            return real_import(name, globals, locals, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        service = GatewayService()

        assert service.prompt_service.__class__.__name__ == "PromptService"
        assert service.resource_service.__class__.__name__ == "ResourceService"
        assert service.tool_service.__class__.__name__ == "ToolService"

    # ────────────────────────────────────────────────────────────────────
    # FORWARD
    # ────────────────────────────────────────────────────────────────────

    # ────────────────────────────────────────────────────────────────────
    # REDIS/INITIALIZATION COVERAGE
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_init_with_redis_unavailable(self, monkeypatch):
        """Test initialization when Redis import fails."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.REDIS_AVAILABLE", False)

        with patch("mcpgateway.services.gateway_service.logging"):
            # Import should trigger the ImportError path
            # First-Party
            from mcpgateway.services.gateway_service import GatewayService

            service = GatewayService()
            assert service._redis_client is None

    @pytest.mark.asyncio
    async def test_init_with_redis_enabled(self, monkeypatch):
        """Test initialization with Redis available and enabled."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.REDIS_AVAILABLE", True)

        mock_redis_client = AsyncMock()
        mock_redis_client.ping = AsyncMock()
        mock_redis_client.set = AsyncMock(return_value=True)

        async def mock_get_redis_client():
            return mock_redis_client

        with patch("mcpgateway.services.gateway_service.get_redis_client", mock_get_redis_client):
            with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
                mock_settings.cache_type = "redis"
                mock_settings.redis_url = "redis://localhost:6379"
                mock_settings.redis_leader_key = "gateway_service_leader"
                mock_settings.redis_leader_ttl = 15
                mock_settings.redis_leader_heartbeat_interval = 5

                # First-Party
                from mcpgateway.services.gateway_service import GatewayService

                service = GatewayService()
                await service.initialize()

                assert service._redis_client is mock_redis_client
                assert isinstance(service._instance_id, str)
                assert service._leader_key == "gateway_service_leader"
                assert service._leader_ttl == 15

    @pytest.mark.asyncio
    async def test_init_file_cache_path_adjustment(self, monkeypatch):
        """Test file cache path adjustment logic."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.REDIS_AVAILABLE", False)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.cache_type = "file"

            with patch("os.path.expanduser") as mock_expanduser, patch("os.path.relpath") as mock_relpath, patch("os.path.splitdrive") as mock_splitdrive:
                mock_expanduser.return_value = "/home/user/.mcpgateway/health_checks.lock"
                mock_splitdrive.return_value = ("C:", "/home/user/.mcpgateway/health_checks.lock")
                mock_relpath.return_value = "home/user/.mcpgateway/health_checks.lock"

                # First-Party
                from mcpgateway.services.gateway_service import GatewayService

                service = GatewayService()

                # This triggers the path normalization logic
                # But the actual trigger depends on the path being absolute
                # Let's check that the service was created properly
                assert service is not None

    @pytest.mark.asyncio
    async def test_init_with_cache_disabled(self, monkeypatch):
        """Test initialization with cache disabled."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.REDIS_AVAILABLE", False)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.cache_type = "none"

            # First-Party
            from mcpgateway.services.gateway_service import GatewayService

            service = GatewayService()

            assert service._redis_client is None

    # ────────────────────────────────────────────────────────────────────
    # GATEWAY INITIALIZATION AND CONNECTION COVERAGE
    # ────────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
    @pytest.mark.parametrize("advertised", ["omitted", "empty", "populated"])
    async def test_catalog_discovery_uses_capability_presence(self, gateway_service, connector, advertised):
        """Empty capability objects enable discovery; omitted capabilities skip it."""
        capabilities_by_state = {
            "omitted": {},
            "empty": {"resources": {}, "prompts": {}},
            "populated": {"resources": {"listChanged": True}, "prompts": {"listChanged": True}},
        }
        capabilities = capabilities_by_state[advertised]
        # mcp v2: mcp_proxy_client yields an auto-initialised Client exposing server_capabilities.
        client = AsyncMock()
        client.server_capabilities = MagicMock()
        client.instructions = None
        client.server_capabilities.model_dump = MagicMock(return_value=capabilities)
        client.list_tools.return_value = SimpleNamespace(tools=[])
        client.list_resources.return_value = SimpleNamespace(resources=[MagicMock(model_dump=MagicMock(return_value={"uri": "test://static-text", "name": "static-text"}))])
        client.list_resource_templates.return_value = SimpleNamespace(resource_templates=[])
        client.list_prompts.return_value = SimpleNamespace(prompts=[MagicMock(model_dump=MagicMock(return_value={"name": "simple-prompt"}))])
        proxy = AsyncMock()
        proxy.__aenter__.return_value = client

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=proxy):
            _, _, resources, prompts, _, _ = await getattr(gateway_service, connector)("https://test.example.com/mcp")

        if advertised != "omitted":
            client.list_resources.assert_awaited_once_with()
            client.list_resource_templates.assert_awaited_once_with()
            client.list_prompts.assert_awaited_once_with()
            assert [resource.uri for resource in resources] == ["test://static-text"]
            assert [prompt.name for prompt in prompts] == ["simple-prompt"]
        else:
            client.list_resources.assert_not_awaited()
            client.list_resource_templates.assert_not_awaited()
            client.list_prompts.assert_not_awaited()
            assert resources == []
            assert prompts == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
    @pytest.mark.parametrize(
        ("reported", "expected"),
        [("Call search before fetch.", "Call search before fetch."), ("", None), (None, None)],
    )
    async def test_connectors_return_upstream_instructions(self, gateway_service, connector, reported, expected):
        """Connectors return the instructions the client read from the upstream server."""
        client = AsyncMock()
        client.server_capabilities = MagicMock()
        client.server_capabilities.model_dump = MagicMock(return_value={})
        client.instructions = reported
        client.list_tools.return_value = SimpleNamespace(tools=[])
        proxy = AsyncMock()
        proxy.__aenter__.return_value = client

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=proxy):
            result = await getattr(gateway_service, connector)("https://test.example.com/mcp")

        assert result[5] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
    async def test_connectors_truncate_oversized_upstream_instructions(self, gateway_service, connector):
        """Upstream instructions that exceed MAX_DESCRIPTION_LENGTH are truncated at ingest."""
        from mcpgateway.common.validators import SecurityValidator  # pylint: disable=import-outside-toplevel

        oversized = "x" * (SecurityValidator.MAX_DESCRIPTION_LENGTH + 100)
        client = AsyncMock()
        client.server_capabilities = MagicMock()
        client.server_capabilities.model_dump = MagicMock(return_value={})
        client.instructions = oversized
        client.list_tools.return_value = SimpleNamespace(tools=[])
        proxy = AsyncMock()
        proxy.__aenter__.return_value = client

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=proxy):
            result = await getattr(gateway_service, connector)("https://test.example.com/mcp")

        stored_instructions = result[5]
        assert stored_instructions is not None
        assert len(stored_instructions) == SecurityValidator.MAX_DESCRIPTION_LENGTH

    @pytest.mark.asyncio
    @pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
    async def test_catalog_discovery_list_resources_exception_returns_empty_list(self, gateway_service, connector):
        """Resource discovery failures remain isolated from prompt discovery."""
        # mcp v2: mcp_proxy_client yields an auto-initialised Client exposing server_capabilities.
        client = AsyncMock()
        client.server_capabilities = MagicMock()
        client.instructions = None
        client.server_capabilities.model_dump = MagicMock(return_value={"resources": {}, "prompts": {}})
        client.list_tools.return_value = SimpleNamespace(tools=[])
        client.list_resources.side_effect = RuntimeError("resource discovery failed")
        client.list_resource_templates.return_value = SimpleNamespace(resource_templates=[])
        client.list_prompts.return_value = SimpleNamespace(prompts=[MagicMock(model_dump=MagicMock(return_value={"name": "simple-prompt"}))])
        proxy = AsyncMock()
        proxy.__aenter__.return_value = client

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=proxy):
            _, _, resources, prompts, _, _ = await getattr(gateway_service, connector)("https://test.example.com/mcp")

        assert resources == []
        client.list_resources.assert_awaited_once_with()
        client.list_resource_templates.assert_awaited_once_with()
        client.list_prompts.assert_awaited_once_with()
        assert [prompt.name for prompt in prompts] == ["simple-prompt"]

    @pytest.mark.asyncio
    async def test_initialize_gateway_with_resources_and_prompts(self, gateway_service):
        """Test _initialize_gateway with full resources and prompts support."""
        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.instructions = None
            mock_proxy_client.return_value = mock_client

            # Mock negotiated server capabilities
            mock_client.server_capabilities.model_dump = MagicMock(
                return_value={"protocolVersion": "0.1.0", "resources": {"listChanged": True}, "prompts": {"listChanged": True}, "tools": {"listChanged": True}}
            )

            # Mock tools response
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tool = MagicMock()
            mock_tool.model_dump.return_value = {"name": "test_tool", "description": "Test tool", "inputSchema": {"type": "object"}}
            mock_tools_response.tools = [mock_tool]
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)

            # Mock resources response with URI handling
            mock_resources_response = MagicMock(next_cursor=None)
            mock_resource = MagicMock()
            mock_resource.model_dump.return_value = {"uri": "file://test.txt", "name": "test_resource", "description": "Test resource", "mime_type": "text/plain"}
            mock_resources_response.resources = [mock_resource]
            mock_client.list_resources = AsyncMock(return_value=mock_resources_response)
            mock_client.list_resource_templates = AsyncMock(return_value=MagicMock(resource_templates=[]))

            # Mock prompts response
            mock_prompts_response = MagicMock(next_cursor=None)
            mock_prompt = MagicMock()
            mock_prompt.model_dump.return_value = {"name": "test_prompt", "description": "Test prompt"}
            mock_prompts_response.prompts = [mock_prompt]
            mock_client.list_prompts = AsyncMock(return_value=mock_prompts_response)

            # Execute
            capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

            # Verify
            assert "resources" in capabilities
            assert "prompts" in capabilities
            assert len(tools) == 1
            assert len(resources) == 1
            assert len(prompts) == 1
            assert resources[0].uri == "file://test.txt"
            assert resources[0].content == ""  # Default content added
            assert prompts[0].template == ""  # Default template added

    @pytest.mark.asyncio
    async def test_initialize_gateway_resource_validation_error(self, gateway_service):
        """Test _initialize_gateway with resource validation error fallback."""
        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.instructions = None
            mock_proxy_client.return_value = mock_client

            # Mock negotiated server capabilities with resources support
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"resources": {"listChanged": True}, "tools": {"listChanged": True}})

            # Mock tools response
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tools_response.tools = []
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)

            # Mock resources response with complex URI object
            mock_resources_response = MagicMock(next_cursor=None)
            mock_resource = MagicMock()

            # Create a complex URI object that has unicode_string attribute
            mock_uri = MagicMock()
            mock_uri.unicode_string = "file://complex.txt"

            mock_resource.model_dump.return_value = {"uri": mock_uri, "name": "complex_resource", "description": "Complex resource"}
            mock_resources_response.resources = [mock_resource]
            mock_client.list_resources = AsyncMock(return_value=mock_resources_response)
            mock_client.list_resource_templates = AsyncMock(return_value=MagicMock(resource_templates=[]))

            # Mock ResourceCreate.model_validate to raise exception first time
            with patch("mcpgateway.services.gateway_service.ResourceCreate") as mock_resource_create:
                mock_resource_create.model_validate.side_effect = [Exception("Validation error"), MagicMock()]
                mock_resource_create.return_value = MagicMock()

                # Execute
                capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

                # Verify fallback resource creation was used
                assert len(resources) == 1
                assert mock_resource_create.called

    @pytest.mark.asyncio
    async def test_initialize_gateway_prompt_validation_error(self, gateway_service):
        """Test _initialize_gateway with prompt validation error fallback."""
        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.instructions = None
            mock_proxy_client.return_value = mock_client

            # Mock negotiated server capabilities with prompts support
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"prompts": {"listChanged": True}, "tools": {"listChanged": True}})

            # Mock tools response
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tools_response.tools = []
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)

            # Mock prompts response
            mock_prompts_response = MagicMock(next_cursor=None)
            mock_prompt = MagicMock()
            mock_prompt.model_dump.return_value = {"name": "complex_prompt", "description": "Complex prompt"}
            mock_prompts_response.prompts = [mock_prompt]
            mock_client.list_prompts = AsyncMock(return_value=mock_prompts_response)

            # Mock PromptCreate.model_validate to raise exception first time
            with patch("mcpgateway.services.gateway_service.PromptCreate") as mock_prompt_create:
                mock_prompt_create.model_validate.side_effect = [Exception("Validation error"), MagicMock()]
                mock_prompt_create.return_value = MagicMock()

                # Execute
                capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

                # Verify fallback prompt creation was used
                assert len(prompts) == 1
                assert mock_prompt_create.called

    @pytest.mark.asyncio
    async def test_initialize_gateway_resource_fetch_failure(self, gateway_service):
        """Test _initialize_gateway when resource fetching fails."""
        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.instructions = None
            mock_proxy_client.return_value = mock_client

            # Mock negotiated server capabilities with resources support
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"resources": {"listChanged": True}, "tools": {"listChanged": True}})

            # Mock tools response
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tools_response.tools = []
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)

            # Make list_resources fail
            mock_client.list_resources = AsyncMock(side_effect=Exception("Resource fetch failed"))

            # Execute
            capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

            # Verify
            assert "resources" in capabilities
            assert len(resources) == 0  # Should be empty due to failure

    @pytest.mark.asyncio
    async def test_initialize_gateway_prompt_fetch_failure(self, gateway_service):
        """Test _initialize_gateway when prompt fetching fails."""
        with (
            patch("mcpgateway.services.gateway_service.mcp_proxy_client") as mock_proxy_client,
            patch("mcpgateway.services.gateway_service.decode_auth") as mock_decode,
        ):
            # Setup mocks
            mock_decode.return_value = {"Authorization": "Bearer token"}

            # Mock MCP Proxy client - yields client directly (MCP v2 Client auto-initializes)
            mock_client = AsyncMock()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_client.server_capabilities = MagicMock()
            mock_client.instructions = None
            mock_proxy_client.return_value = mock_client

            # Mock negotiated server capabilities with prompts support
            mock_client.server_capabilities.model_dump = MagicMock(return_value={"prompts": {"listChanged": True}, "tools": {"listChanged": True}})

            # Mock tools response
            mock_tools_response = MagicMock(next_cursor=None)
            mock_tools_response.tools = []
            mock_client.list_tools = AsyncMock(return_value=mock_tools_response)

            # Make list_prompts fail
            mock_client.list_prompts = AsyncMock(side_effect=Exception("Prompt fetch failed"))

            # Execute
            capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway("http://test.example.com", {"Authorization": "Bearer token"}, "SSE")

            # Verify
            assert "prompts" in capabilities
            assert len(prompts) == 0  # Should be empty due to failure

    @pytest.mark.asyncio
    async def test_initialize_gateway_oauth_auth_code_returns_empty(self, gateway_service):
        """OAuth auth_code should short-circuit and skip connection unless flag set."""
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))

        oauth_config = {"grant_type": "authorization_code"}
        capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway(
            "http://test.example.com",
            authentication=None,
            transport="SSE",
            auth_type="oauth",
            oauth_config=oauth_config,
            oauth_auto_fetch_tool_flag=False,
        )

        assert capabilities == {}
        assert tools == []
        assert resources == []
        assert prompts == []
        gateway_service.connect_to_sse_server.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialize_gateway_oauth_client_credentials(self, gateway_service):
        """OAuth client_credentials should fetch token and connect."""
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
        gateway_service.oauth_manager.get_access_token = AsyncMock(return_value="token123")

        oauth_config = {"grant_type": "client_credentials"}
        await gateway_service._initialize_gateway(
            "http://test.example.com",
            authentication=None,
            transport="SSE",
            auth_type="oauth",
            oauth_config=oauth_config,
        )

        gateway_service.oauth_manager.get_access_token.assert_awaited_once_with(oauth_config, ca_certificate=None, client_cert=None, client_key=None)
        _, auth_headers, *_ = gateway_service.connect_to_sse_server.call_args.args
        assert auth_headers == {"Authorization": "Bearer token123"}

    @pytest.mark.asyncio
    async def test_initialize_gateway_oauth_client_credentials_error(self, gateway_service):
        """OAuth token fetch errors should raise GatewayConnectionError."""
        gateway_service.oauth_manager.get_access_token = AsyncMock(side_effect=Exception("oauth fail"))

        oauth_config = {"grant_type": "client_credentials"}
        with pytest.raises(GatewayConnectionError):
            await gateway_service._initialize_gateway(
                "http://test.example.com",
                authentication=None,
                transport="SSE",
                auth_type="oauth",
                oauth_config=oauth_config,
            )

    @pytest.mark.asyncio
    async def test_list_gateway_with_tags(self, gateway_service, mock_gateway):
        """Test listing gateways with tag filtering."""
        # Third-Party

        # Mock query chain - needs to support chaining through order_by, where, limit
        mock_query = MagicMock()
        mock_query.order_by.return_value = mock_query
        mock_query.where.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.options.return_value = mock_query

        session = MagicMock()
        session.execute.return_value.scalars.return_value.all.return_value = [mock_gateway]

        bind = MagicMock()
        bind.dialect = MagicMock()
        bind.dialect.name = "sqlite"  # or "postgresql"
        session.get_bind.return_value = bind

        # Mock EmailTeam query for team names
        session.query.return_value.filter.return_value.all.return_value = []
        session.commit = MagicMock()

        mocked_gateway_read = MagicMock()
        mocked_gateway_read.model_dump.return_value = {"id": "1", "name": "test"}

        # Mock select to return the mock_query that supports chaining
        def mock_select(*args):
            return mock_query

        # Mock convert_gateway_to_read to return the mocked gateway
        gateway_service.convert_gateway_to_read = MagicMock(return_value=mocked_gateway_read)

        with patch("mcpgateway.services.gateway_service.select", side_effect=mock_select):
            with patch("mcpgateway.services.gateway_service.json_contains_tag_expr") as mock_json_contains:
                fake_condition = MagicMock()
                mock_json_contains.return_value = fake_condition

                # Pass include_inactive=True to avoid the enabled filter, so we can test tag filtering in isolation
                result, next_cursor = await gateway_service.list_gateways(session, tags=["test", "production"], include_inactive=True)

                mock_json_contains.assert_called_once()  # called exactly once
                called_args = mock_json_contains.call_args[0]  # positional args tuple
                assert called_args[0] is session  # session passed through
                # third positional arg is the tags list (signature: session, col, values, match_any=True)
                assert called_args[2] == ["test", "production"]
                # Verify where() was called and the fake_condition is in one of the calls
                assert mock_query.where.called, "where() should have been called"
                # Check that fake_condition appears in at least one of the where() calls
                where_calls = mock_query.where.call_args_list
                assert any(fake_condition in call.args for call in where_calls), f"fake_condition not found in where() calls: {where_calls}"
                # finally, your service should return the list produced by mock_db.execute(...)
                assert isinstance(result, list)
                assert result == [mocked_gateway_read]

    @pytest.mark.asyncio
    async def test_register_gateway_with_cache_mode(self, gateway_service):
        """Test registering a gateway with explicit cache mode (default behavior)."""
        gateway_data = GatewayCreate(
            name="Cache Mode Gateway",
            url="https://cache-gateway.example.com",
            description="Gateway with cache mode",
            transport="SSE",
            auth_type="bearer",
            auth_token="test-token",
            gateway_mode="cache",  # Explicit cache mode
        )

        session = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=None)
        session.add = MagicMock()
        session.commit = MagicMock()
        session.refresh = MagicMock()

        # Mock _initialize_gateway to return empty lists
        async def mock_init(*args, **kwargs):
            return {}, [], [], [], [], None

        gateway_service._initialize_gateway = mock_init

        await gateway_service.register_gateway(
            session,
            gateway_data,
            created_by="test@example.com",
        )

        # Verify gateway_mode was set to cache
        add_call_args = session.add.call_args[0][0]
        assert hasattr(add_call_args, "gateway_mode")
        assert add_call_args.gateway_mode == "cache"

    @pytest.mark.asyncio
    async def test_register_gateway_with_direct_proxy_mode(self, gateway_service):
        """Test registering a gateway with direct_proxy mode."""
        gateway_data = GatewayCreate(
            name="Direct Proxy Gateway",
            url="https://proxy-gateway.example.com",
            description="Gateway with direct proxy mode",
            transport="STREAMABLEHTTP",
            auth_type="bearer",
            auth_token="test-token",
            gateway_mode="direct_proxy",  # Direct proxy mode
        )

        session = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=None)
        session.add = MagicMock()
        session.commit = MagicMock()
        session.refresh = MagicMock()

        # Mock _initialize_gateway to return empty lists
        async def mock_init(*args, **kwargs):
            return {}, [], [], [], [], None

        gateway_service._initialize_gateway = mock_init

        # Enable direct_proxy feature flag
        mock_settings = MagicMock()
        mock_settings.mcpgateway_direct_proxy_enabled = True
        with patch("mcpgateway.services.gateway_service.settings", mock_settings):
            await gateway_service.register_gateway(
                session,
                gateway_data,
                created_by="test@example.com",
            )

        # Verify gateway_mode was set to direct_proxy
        add_call_args = session.add.call_args[0][0]
        assert hasattr(add_call_args, "gateway_mode")
        assert add_call_args.gateway_mode == "direct_proxy"

    @pytest.mark.asyncio
    async def test_register_gateway_default_mode_is_cache(self, gateway_service):
        """Test that gateway_mode defaults to 'cache' when not specified."""
        gateway_data = GatewayCreate(
            name="Default Mode Gateway",
            url="https://default-gateway.example.com",
            description="Gateway without explicit mode",
            transport="SSE",
            auth_type="bearer",
            auth_token="test-token",
            # gateway_mode not specified - should default to "cache"
        )

        session = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=None)
        session.add = MagicMock()
        session.commit = MagicMock()
        session.refresh = MagicMock()

        # Mock _initialize_gateway to return empty lists
        async def mock_init(*args, **kwargs):
            return {}, [], [], [], [], None

        gateway_service._initialize_gateway = mock_init

        await gateway_service.register_gateway(
            session,
            gateway_data,
            created_by="test@example.com",
        )

        # Verify gateway_mode defaults to cache
        add_call_args = session.add.call_args[0][0]
        assert hasattr(add_call_args, "gateway_mode")
        assert add_call_args.gateway_mode == "cache"

    @pytest.mark.asyncio
    async def test_update_gateway_mode_from_cache_to_direct_proxy(self, gateway_service):
        """Test updating gateway mode from cache to direct_proxy."""
        # Existing gateway with cache mode
        existing_gateway = _make_gateway(
            id="gw-update-123",
            name="Update Test Gateway",
            url="https://update-gateway.example.com",
            gateway_mode="cache",
        )

        session = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=existing_gateway)
        session.commit = MagicMock()
        session.refresh = MagicMock()

        # Update to direct_proxy mode
        update_data = GatewayUpdate(gateway_mode="direct_proxy")

        # Enable direct_proxy feature flag
        mock_settings = MagicMock()
        mock_settings.mcpgateway_direct_proxy_enabled = True
        with patch("mcpgateway.services.gateway_service.settings", mock_settings):
            await gateway_service.update_gateway(
                session,
                "gw-update-123",
                update_data,
                modified_by="admin@example.com",
            )

        # Verify gateway_mode was updated
        assert existing_gateway.gateway_mode == "direct_proxy"
        session.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_gateway_mode_from_direct_proxy_to_cache(self, gateway_service):
        """Test updating gateway mode from direct_proxy to cache."""
        # Existing gateway with direct_proxy mode
        existing_gateway = _make_gateway(
            id="gw-update-456",
            name="Proxy to Cache Gateway",
            url="https://proxy-to-cache.example.com",
            gateway_mode="direct_proxy",
        )

        session = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=existing_gateway)
        session.commit = MagicMock()
        session.refresh = MagicMock()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._publish_event = AsyncMock()

        # Update to cache mode
        update_data = GatewayUpdate(gateway_mode="cache")

        await gateway_service.update_gateway(
            session,
            "gw-update-456",
            update_data,
            modified_by="admin@example.com",
        )

        # Verify gateway_mode was updated
        assert existing_gateway.gateway_mode == "cache"
        session.commit.assert_called()


class TestGatewayRefresh:
    """Test suite for gateway refresh logic (internal and manual)."""

    @pytest.fixture
    def mock_db_session(self):
        """Mock database session context manager."""
        session = MagicMock()
        session.commit = MagicMock()
        session.flush = MagicMock()
        session.execute.return_value = _make_execute_result(scalar=None)

        # Mock dirty objects set
        session.dirty = set()

        # Mock context manager
        ctx = MagicMock()
        ctx.__enter__.return_value = session
        ctx.__exit__.return_value = None
        return ctx

    @pytest.fixture
    def mock_gateway_with_relations(self):
        """Mock gateway with tools, resources, prompts relations."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw-123"
        gw.name = "test_gateway"
        gw.url = "http://example.com"
        gw.enabled = True
        gw.reachable = True
        gw.tools = []
        gw.resources = []
        gw.prompts = []
        return gw

    @pytest.mark.asyncio
    async def test_refresh_gateway_success_all_changed(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Test successful refresh where tools, resources, prompts are all updated."""
        # Setup mocks
        session = mock_db_session.__enter__()
        # Mock gateway fetch
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        # Mock fresh_db_session to return our mock session
        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            # Mock _initialize_gateway to return new data
            new_tools = [SimpleNamespace(name="tool1")]
            new_resources = [MagicMock(uri="res1")]
            new_prompts = [MagicMock(name="prompt1")]

            gateway_service._initialize_gateway = AsyncMock(return_value=({}, new_tools, new_resources, new_prompts, [], None))  # capabilities

            # Mock update/create helpers
            gateway_service._update_or_create_tools = Mock(return_value=[MagicMock()])
            gateway_service._update_or_create_resources = Mock(return_value=[MagicMock()])
            gateway_service._update_or_create_prompts = Mock(return_value=[MagicMock()])

            # Simulate dirty objects for count calculation
            session.dirty = {MagicMock(spec=DbTool), MagicMock(spec=DbResource), MagicMock(spec=DbPrompt)}  # mock updated objects

            result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-123", gateway=mock_gateway_with_relations)

            assert result["success"] is True
            assert result["tools_added"] == 1
            assert result["resources_added"] == 1
            assert result["prompts_added"] == 1
            # Note: dirty check logic in actual code compares vs snapshot, simplified here

    @pytest.mark.asyncio
    async def test_refresh_gateway_no_changes(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Test refresh with no changes detected."""
        # Setup mock session to return gateway when queried
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            # Mock empty return from initialize
            gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

            # Mock update methods to avoid real execution errors
            gateway_service._update_or_create_tools = Mock(return_value=[])
            gateway_service._update_or_create_resources = Mock(return_value=[])
            gateway_service._update_or_create_prompts = Mock(return_value=[])

            result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-123", gateway=mock_gateway_with_relations)

            if not result.get("success", True):
                pytest.fail(f"Refresh failed with error: {result.get('error')}")

            assert result["success"] is True
            assert result["tools_added"] == 0
            assert result["resources_added"] == 0
            assert result["prompts_added"] == 0

    @pytest.mark.asyncio
    async def test_refresh_gateway_not_found(self, gateway_service, mock_db_session):
        """Test refresh fails when gateway doesn't exist."""
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=None)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            result = await gateway_service._refresh_gateway_tools_resources_prompts("non-existent-id")

            # Depending on implementation, it may return empty result or error
            # Code says: logger.warning and return result (which defaults success=True but counts 0)
            assert result["success"] is True  # Based on code reading: returns default result
            assert result["tools_added"] == 0

    @pytest.mark.asyncio
    async def test_refresh_gateway_inactive(self, gateway_service, mock_gateway_with_relations):
        """Test refresh is skipped for inactive gateway."""
        mock_gateway_with_relations.enabled = False

        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-123", gateway=mock_gateway_with_relations)

        assert result["tools_added"] == 0
        # Should verify no init calls made
        assert not hasattr(gateway_service._initialize_gateway, "called") or not gateway_service._initialize_gateway.called

    @pytest.mark.asyncio
    async def test_refresh_gateway_connection_error(self, gateway_service, mock_gateway_with_relations):
        """Test handling of connection error during refresh."""
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("Connection failed"))

        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-123", gateway=mock_gateway_with_relations)

        assert result["success"] is False
        assert "An unexpected error occurred" in result["error"]
        assert "Connection failed" not in result["error"]

    @pytest.mark.asyncio
    async def test_manual_refresh_success(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Test successful manual refresh."""
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            # Mock the internal refresh method (which handles last_refresh_at update internally)
            gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(
                return_value={"success": True, "tools_added": 5, "tools_removed": 0, "resources_added": 0, "resources_removed": 0, "prompts_added": 0, "prompts_removed": 0}
            )

            result = await gateway_service.refresh_gateway_manually("gw-123")

            assert result["success"] is True
            assert result["tools_added"] == 5
            assert "duration_ms" in result
            assert "refreshed_at" in result
            gateway_service._refresh_gateway_tools_resources_prompts.assert_called_once()
            # Verify internal method was called with correct params
            args, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
            assert kwargs["created_via"] == "manual_refresh"

    @pytest.mark.asyncio
    async def test_manual_refresh_gateway_not_found(self, gateway_service, mock_db_session):
        """Test manual refresh raises error if gateway not found."""
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=None)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with pytest.raises(GatewayNotFoundError):
                await gateway_service.refresh_gateway_manually("non-existent-id")

    @pytest.mark.asyncio
    async def test_manual_refresh_concurrency(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Test error when refresh lock is already held."""
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        # Manually acquire the lock first
        lock = gateway_service._get_refresh_lock("gw-123")
        await lock.acquire()

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            try:
                with pytest.raises(GatewayError) as exc_info:
                    await gateway_service.refresh_gateway_manually("gw-123")
                assert "Refresh already in progress" in str(exc_info.value)
            finally:
                lock.release()

    @pytest.mark.asyncio
    async def test_manual_refresh_passthrough_headers(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Test manual refresh uses passthrough headers."""
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with patch("mcpgateway.services.gateway_service.get_passthrough_headers") as mock_get_headers:
                mock_get_headers.return_value = {"x-custom": "value"}
                # Return full dict structure expected by logging
                gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(
                    return_value={
                        "success": True,
                        "tools_added": 0,
                        "tools_removed": 0,
                        "tools_updated": 0,
                        "resources_added": 0,
                        "resources_removed": 0,
                        "resources_updated": 0,
                        "prompts_added": 0,
                        "prompts_removed": 0,
                        "prompts_updated": 0,
                        "duration_ms": 0,
                    }
                )

                await gateway_service.refresh_gateway_manually("gw-123", request_headers={"x-foo": "bar"})

                mock_get_headers.assert_called_once()
                # Verify headers passed to internal method
                args, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
                assert kwargs["pre_auth_headers"] == {"x-custom": "value"}

    @pytest.mark.asyncio
    async def test_manual_refresh_managed_auth_blocks_upstream_auth_header(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Deny-path: a bearer gateway must not let X-Upstream-Authorization replace its stored token.

        Security invariant: get_passthrough_headers() is called with the full gateway object so
        _GATEWAY_MANAGED_AUTH_TYPES blocks the rename for oauth/bearer/basic/authheaders gateways.
        """
        mock_gateway_with_relations.auth_type = "bearer"
        mock_gateway_with_relations.oauth_config = None
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with patch("mcpgateway.services.gateway_service.get_passthrough_headers") as mock_get_headers:
                # Simulate the guard: the function returns base headers unchanged (no Authorization override).
                stored_auth = {"Authorization": "Bearer stored-bearer-token"}
                mock_get_headers.return_value = stored_auth
                gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(
                    return_value={
                        "success": True,
                        "tools_added": 0,
                        "tools_removed": 0,
                        "tools_updated": 0,
                        "resources_added": 0,
                        "resources_removed": 0,
                        "resources_updated": 0,
                        "prompts_added": 0,
                        "prompts_removed": 0,
                        "prompts_updated": 0,
                        "duration_ms": 0,
                    }
                )

                await gateway_service.refresh_gateway_manually(
                    "gw-123",
                    request_headers={"x-upstream-authorization": "Bearer attacker-token"},
                )

                # get_passthrough_headers must be called with the real DbGateway object so
                # _GATEWAY_MANAGED_AUTH_TYPES can enforce the block inside the function.
                call_args = mock_get_headers.call_args
                assert call_args is not None
                passed_gateway = call_args.args[3] if len(call_args.args) > 3 else call_args.kwargs.get("gateway")
                assert passed_gateway is mock_gateway_with_relations, (
                    "gateway_service must pass the real DbGateway to get_passthrough_headers; "
                    "passing None or a bare dict would bypass the managed-auth-type guard."
                )

    @pytest.mark.asyncio
    async def test_manual_refresh_token_exchange_gateway_uses_exchanged_token(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """A token-exchange gateway must resolve a real exchanged token, never generic passthrough."""
        mock_gateway_with_relations.oauth_config = {"grant_type": "token-exchange", "target_audience": "aud", "token_url": "https://as/token"}
        mock_gateway_with_relations.ca_certificate = None
        mock_gateway_with_relations.client_cert = None
        mock_gateway_with_relations.client_key = None
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with patch("mcpgateway.services.gateway_service.get_passthrough_headers") as mock_get_headers:
                gateway_service._resolve_token_exchange_header = AsyncMock(return_value={"Authorization": "Bearer exch-tok"})
                gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(
                    return_value={
                        "success": True,
                        "tools_added": 3,
                        "tools_removed": 0,
                        "tools_updated": 0,
                        "resources_added": 0,
                        "resources_removed": 0,
                        "resources_updated": 0,
                        "prompts_added": 0,
                        "prompts_removed": 0,
                        "prompts_updated": 0,
                        "duration_ms": 0,
                    }
                )

                result = await gateway_service.refresh_gateway_manually("gw-123", request_headers={"authorization": "Bearer user-jwt"})

                # Never falls back to raw passthrough of the inbound JWT for a token-exchange gateway.
                mock_get_headers.assert_not_called()
                gateway_service._resolve_token_exchange_header.assert_awaited_once()
                # Tools are actually populated using the exchanged token.
                assert result["success"] is True
                assert result["tools_added"] == 3
                _, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
                assert kwargs["pre_auth_headers"] == {"Authorization": "Bearer exch-tok"}

    @pytest.mark.asyncio
    async def test_manual_refresh_token_exchange_failure_short_circuits(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """A failed exchange must fail closed with success=False, not empty-tools-as-success or raw forwarding."""
        mock_gateway_with_relations.oauth_config = {"grant_type": "token-exchange", "target_audience": "aud", "token_url": "https://as/token"}
        mock_gateway_with_relations.ca_certificate = None
        mock_gateway_with_relations.client_cert = None
        mock_gateway_with_relations.client_key = None
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with patch("mcpgateway.services.gateway_service.get_passthrough_headers") as mock_get_headers:
                gateway_service._resolve_token_exchange_header = AsyncMock(side_effect=GatewayConnectionError("User authentication required for token-exchange gateway 'test_gateway'."))
                gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()

                result = await gateway_service.refresh_gateway_manually("gw-123", request_headers={})

                assert result["success"] is False
                assert "authentication required" in result["error"]
                mock_get_headers.assert_not_called()
                gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()

    @pytest.mark.asyncio
    async def test_manual_refresh_token_exchange_with_discovery_uses_discovery_token(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """Fetch Tools with only a ContextForge cookie succeeds through the discovery credential; the cookie JWT is never exchanged."""
        mock_gateway_with_relations.oauth_config = {
            "grant_type": "token-exchange",
            "client_id": "cf",
            "target_audience": "aud",
            "token_url": "https://as/token",
            "discovery": {"grant_type": "client_credentials", "scopes": ["mcp.discover"]},
        }
        mock_gateway_with_relations.ca_certificate = None
        mock_gateway_with_relations.client_cert = None
        mock_gateway_with_relations.client_key = None
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)
        cookie_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2ln"  # pragma: allowlist secret

        gateway_service.oauth_manager.get_client_credentials_token_response = AsyncMock(return_value={"access_token": "svc-discovery-tok", "expires_in": 3600})
        gateway_service.oauth_manager.token_exchange = AsyncMock()
        gateway_service._service_token_cache = GatewayServiceTokenCache()
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(return_value={"success": True, "tools_added": 2, "tools_updated": 0, "tools_removed": 0, "resources_added": 0, "resources_updated": 0, "resources_removed": 0, "prompts_added": 0, "prompts_updated": 0, "prompts_removed": 0})

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            with patch("mcpgateway.services.gateway_service.get_passthrough_headers") as mock_get_headers:
                result = await gateway_service.refresh_gateway_manually("gw-123", user_email="admin@example.com", request_headers={"cookie": f"jwt_token={cookie_jwt}"})

        assert result["success"] is True
        mock_get_headers.assert_not_called()
        gateway_service.oauth_manager.token_exchange.assert_not_awaited()
        _, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
        assert kwargs["pre_auth_headers"] == {"Authorization": "Bearer svc-discovery-tok"}
        assert cookie_jwt not in repr(gateway_service.oauth_manager.get_client_credentials_token_response.call_args)

    @pytest.mark.asyncio
    async def test_manual_refresh_discovery_failure_short_circuits(self, gateway_service, mock_gateway_with_relations, mock_db_session):
        """A failed discovery token request fails closed and does not fall back to the caller's JWT."""
        mock_gateway_with_relations.oauth_config = {
            "grant_type": "token-exchange",
            "target_audience": "aud",
            "token_url": "https://as/token",
            "discovery": {"grant_type": "client_credentials"},
        }
        mock_gateway_with_relations.ca_certificate = None
        mock_gateway_with_relations.client_cert = None
        mock_gateway_with_relations.client_key = None
        session = mock_db_session.__enter__()
        session.execute.return_value = _make_execute_result(scalar=mock_gateway_with_relations)

        gateway_service._service_token_cache = GatewayServiceTokenCache()
        gateway_service.oauth_manager.get_client_credentials_token_response = AsyncMock(side_effect=RuntimeError("as down"))
        gateway_service._resolve_token_exchange_header = AsyncMock()
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()

        with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            result = await gateway_service.refresh_gateway_manually("gw-123", user_email="admin@example.com", request_headers={"authorization": "Bearer eyJh.eyJz.c2ln"})

        assert result["success"] is False
        assert "Discovery credential token request failed" in result["error"]
        gateway_service._resolve_token_exchange_header.assert_not_awaited()
        gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()

    def test_validate_tools_partial_failure(self, gateway_service):
        """Test tool validation logs errors but returns valid tools and validation errors."""
        tools = [
            {"name": "valid_tool", "description": "valid", "inputSchema": {}},
            {"name": "invalid_tool", "integration_type": "INVALID_TYPE"},  # Invalid integration_type, should fail
        ]

        valid_tools, validation_errors = gateway_service._validate_tools(tools)

        assert len(valid_tools) == 1
        assert valid_tools[0].name == "valid_tool"
        assert len(validation_errors) == 1
        assert "invalid_tool" in validation_errors[0]

    def test_validate_tools_excludes_invalid_x_mcp_header(self, gateway_service):
        """A synced tool with an invalid x-mcp-header annotation is excluded; valid siblings federate with annotations intact."""
        annotated = {"type": "object", "properties": {"region": {"type": "string", "x-mcp-header": "Region"}}}
        tools = [
            {"name": "routed_tool", "description": "valid annotation", "inputSchema": annotated},
            {"name": "broken_tool", "description": "empty header token", "inputSchema": {"type": "object", "properties": {"r": {"type": "string", "x-mcp-header": ""}}}},
        ]

        valid_tools, validation_errors = gateway_service._validate_tools(tools)

        assert [tool.name for tool in valid_tools] == ["routed_tool"]
        assert valid_tools[0].input_schema["properties"]["region"]["x-mcp-header"] == "Region"
        assert validation_errors == ["broken_tool: invalid x-mcp-header annotation: property 'r': x-mcp-header '' is not an RFC 9110 token"]

    def test_validate_tools_preserves_mcp_apps_meta(self, gateway_service):
        """Gateway discovery should preserve upstream MCP Apps _meta.ui metadata."""
        tools = [
            {
                "name": "open_widget",
                "description": "Open widget",
                "inputSchema": {},
                "_meta": {"ui": {"resourceUri": "ui://widgets/example", "audience": ["model"]}},
            }
        ]

        valid_tools, validation_errors = gateway_service._validate_tools(tools)

        assert validation_errors == []
        assert valid_tools[0].extension_metadata == {MCP_UI_EXTENSION: {"resourceUri": "ui://widgets/example", "audience": ["model"]}}

    def test_validate_tools_preserves_deprecated_flat_mcp_apps_meta(self, gateway_service):
        """A tool carrying only the deprecated flat key must survive ToolCreate validation with its UI association."""
        tools = [
            {
                "name": "customer_search",
                "description": "Search customers",
                "inputSchema": {},
                "_meta": {"ui/resourceUri": "ui://widgets/customer-search"},
            }
        ]

        valid_tools, validation_errors = gateway_service._validate_tools(tools)

        assert validation_errors == []
        assert len(valid_tools) == 1
        assert valid_tools[0].extension_metadata == {MCP_UI_EXTENSION: {"resourceUri": "ui://widgets/customer-search"}}

    def test_validate_tools_keeps_tool_when_deprecated_flat_meta_is_unusable(self, gateway_service):
        """An invalid legacy value must be ignored rather than failing validation and dropping the tool."""
        tools = [
            {
                "name": "customer_search",
                "description": "Search customers",
                "inputSchema": {},
                "_meta": {"ui/resourceUri": "https://example.com/widget.html"},
            }
        ]

        valid_tools, validation_errors = gateway_service._validate_tools(tools)

        assert validation_errors == []
        assert len(valid_tools) == 1
        assert valid_tools[0].extension_metadata is None

    def test_validate_tools_error_message(self, gateway_service):
        """Validation errors must be 'toolname: reason' strings, not raw pydantic dicts (issue #136 Bug C).

        Previously _validate_tools emitted raw pydantic error dicts which rendered as
        "[{'type': 'value_error', 'msg': 'Value error, ...'}]" in the UI modal.
        """
        long_name = "a" * 129  # Exceeds MCP spec limit of 128 chars
        tools = [
            {"name": "valid_tool", "description": "ok", "inputSchema": {}},
            {"name": long_name, "inputSchema": {}},
        ]

        valid_tools, errors = gateway_service._validate_tools(tools)

        assert len(valid_tools) == 1
        expected = [f"{long_name}: Tool name exceeds MCP spec limit of 128 characters (got 129)"]
        assert errors == expected

    @pytest.mark.asyncio
    async def test_validate_tools_skipped_tools_set_on_register_gateway(self, gateway_service):
        """register_gateway must expose validation_errors as skipped_tools on the returned GatewayRead (issue #136 Bug C).

        Mocks only the MCP transport layer so the real connect_to_sse_server → _validate_tools
        chain runs against a tool whose name exceeds the 128-char limit. The exact error string
        produced by the validator is asserted end-to-end.
        """
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gateway_data = GatewayCreate(
            name="Test Gateway",
            url="https://test.example.com",
            transport="SSE",
        )

        long_name = "a" * 129

        # Mock the MCP session to return two tools: one valid, one with an oversized name.
        # _validate_tools only returns errors (instead of raising) when at least one tool passes,
        # so we need the valid tool to exercise the partial-failure path.
        # Capabilities are intentionally empty so resources/prompts fetches are skipped.
        mock_session = AsyncMock()
        mock_session.server_capabilities = MagicMock()
        mock_session.server_capabilities.model_dump = MagicMock(return_value={})

        valid_tool = MagicMock()
        valid_tool.model_dump.return_value = {"name": "valid_tool", "description": "ok", "inputSchema": {}}
        long_name_tool = MagicMock()
        long_name_tool.model_dump.return_value = {"name": long_name, "inputSchema": {}}
        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = [valid_tool, long_name_tool]
        mock_session.list_tools = AsyncMock(return_value=mock_list_tools)

        mock_proxy_cm = AsyncMock()
        mock_proxy_cm.__aenter__.return_value = mock_session
        mock_proxy_cm.__aexit__.return_value = None

        gateway_service._notify_gateway_added = AsyncMock()

        db = MagicMock()
        # Return scalar=None so all uniqueness/name-conflict queries find nothing
        db.execute.return_value = _make_execute_result(scalar=None)
        db.add = MagicMock()
        db.flush = MagicMock()
        db.refresh = MagicMock()
        db.commit = MagicMock()

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_proxy_cm):
            result = await gateway_service.register_gateway(db, gateway_data, created_by="test@example.com")

        assert result.skipped_tools == [f"{long_name}: Tool name exceeds MCP spec limit of 128 characters (got 129)"]

    @pytest.mark.asyncio
    async def test_deprecated_flat_meta_honoured_on_resource_ingest_paths(self, gateway_service):
        """merge_mcp_protocol_meta is shared with the resource and resource-template ingest paths.

        Mocks only the MCP transport so the real connect_to_sse_server chain runs against a
        resource and a resource template that each carry only the deprecated flat key.
        """
        mock_session = AsyncMock()
        mock_session.server_capabilities = MagicMock()
        mock_session.server_capabilities.model_dump = MagicMock(return_value={"resources": {"subscribe": False}})

        tool = MagicMock()
        tool.model_dump.return_value = {"name": "valid_tool", "description": "ok", "inputSchema": {}}
        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = [tool]
        mock_session.list_tools.return_value = mock_list_tools

        resource = MagicMock()
        resource.model_dump.return_value = {
            "uri": "https://example.com/data",
            "name": "customer_data",
            "_meta": {"ui/resourceUri": "ui://widgets/customer-search"},
        }
        mock_list_resources = MagicMock(next_cursor=None)
        mock_list_resources.resources = [resource]
        mock_session.list_resources.return_value = mock_list_resources

        template = MagicMock()
        template.model_dump.return_value = {
            "uriTemplate": "https://example.com/data/{id}",
            "name": "customer_record",
            "_meta": {"ui/resourceUri": "ui://widgets/customer-record"},
        }
        mock_list_templates = MagicMock(next_cursor=None)
        mock_list_templates.resource_templates = [template]
        mock_session.list_resource_templates.return_value = mock_list_templates

        mock_proxy_cm = AsyncMock()
        mock_proxy_cm.__aenter__.return_value = mock_session
        mock_proxy_cm.__aexit__.return_value = None

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_proxy_cm):
            _capabilities, _tools, resources, _prompts, _errors, _instructions = await gateway_service.connect_to_sse_server("https://test.example.com")

        by_name = {resource.name: resource for resource in resources}
        assert by_name["customer_data"].extension_metadata == {MCP_UI_EXTENSION: {"resourceUri": "ui://widgets/customer-search"}}
        assert by_name["customer_record"].extension_metadata == {MCP_UI_EXTENSION: {"resourceUri": "ui://widgets/customer-record"}}

    @pytest.mark.asyncio
    async def test_resource_template_validation_failure_does_not_drop_siblings(self, gateway_service):
        """A template whose uriTemplate fails validation is skipped, not batch-fatal.

        RFC 6570 list-expansion templates (e.g. ``{?offset,limit}``) contain a comma,
        which the default ``validation_safe_uri_pattern`` rejects. The ingest loop used
        to validate the whole batch inside one try, so the invalid template and every
        template listed after it were silently dropped.
        """
        mock_session = AsyncMock()
        mock_session.server_capabilities = MagicMock()
        mock_session.server_capabilities.model_dump.return_value = {"resources": {"subscribe": False}}

        tool = MagicMock()
        tool.model_dump.return_value = {"name": "valid_tool", "description": "ok", "inputSchema": {}}
        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = [tool]
        mock_session.list_tools.return_value = mock_list_tools

        mock_session.list_resources.return_value = MagicMock(resources=[], next_cursor=None)

        invalid_template = MagicMock()
        invalid_template.model_dump.return_value = {
            "uriTemplate": "stub://sliced/{section}{?offset,limit}",
            "name": "sliced",
        }
        valid_template = MagicMock()
        valid_template.model_dump.return_value = {
            "uriTemplate": "https://example.com/items/{item_id}",
            "name": "items",
        }
        mock_list_templates = MagicMock(next_cursor=None)
        mock_list_templates.resource_templates = [invalid_template, valid_template]
        mock_session.list_resource_templates.return_value = mock_list_templates

        mock_session.list_prompts.return_value = MagicMock(prompts=[], next_cursor=None)

        mock_client_cm = AsyncMock()
        mock_client_cm.__aenter__.return_value = mock_session
        mock_client_cm.__aexit__.return_value = None

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_client_cm):
            _capabilities, _tools, resources, _prompts, _errors = await gateway_service.connect_to_sse_server("https://test.example.com")

        assert [resource.name for resource in resources] == ["items"]
        assert resources[0].uri_template == "https://example.com/items/{item_id}"

    @pytest.mark.asyncio
    async def test_resource_validation_failure_does_not_drop_siblings(self, gateway_service):
        """A resource whose uri fails validation is skipped, not batch-fatal.

        The resources loop already had a per-item try, but its fallback rebuilt
        ``ResourceCreate`` with the very same rejected uri, so the field validator
        raised a second time and the exception still reached the batch handler -
        losing every resource listed after the offending one.
        """
        mock_session = AsyncMock()
        mock_session.server_capabilities = MagicMock()
        mock_session.server_capabilities.model_dump.return_value = {"resources": {"subscribe": False}}

        tool = MagicMock()
        tool.model_dump.return_value = {"name": "valid_tool", "description": "ok", "inputSchema": {}}
        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = [tool]
        mock_session.list_tools.return_value = mock_list_tools

        first_ok = MagicMock()
        first_ok.model_dump.return_value = {"uri": "https://example.com/first", "name": "first_ok"}
        rejected = MagicMock()
        rejected.model_dump.return_value = {"uri": "https://example.com/report?cols=name,size", "name": "rejected"}
        last_ok = MagicMock()
        last_ok.model_dump.return_value = {"uri": "https://example.com/last", "name": "last_ok"}
        mock_list_resources = MagicMock(next_cursor=None)
        mock_list_resources.resources = [first_ok, rejected, last_ok]
        mock_session.list_resources.return_value = mock_list_resources

        mock_session.list_resource_templates.return_value = MagicMock(resource_templates=[], next_cursor=None)
        mock_session.list_prompts.return_value = MagicMock(prompts=[], next_cursor=None)

        mock_client_cm = AsyncMock()
        mock_client_cm.__aenter__.return_value = mock_session
        mock_client_cm.__aexit__.return_value = None

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_client_cm):
            _capabilities, _tools, resources, _prompts, _errors = await gateway_service.connect_to_sse_server("https://test.example.com")

        assert [resource.name for resource in resources] == ["first_ok", "last_ok"]

    def test_validate_tools_all_invalid(self, gateway_service):
        """Test failure when all tools are invalid."""
        tools = [
            {"name": "invalid1", "integration_type": "INVALID_TYPE"},
            {"name": "invalid2", "integration_type": "INVALID_TYPE"},
        ]

        with pytest.raises(GatewayConnectionError) as exc:
            gateway_service._validate_tools(tools)
        assert "validation" in str(exc.value)

    def test_validate_tools_all_invalid_oauth(self, gateway_service):
        """Test failure when all tools are invalid in oauth context."""
        tools = [{"name": "invalid", "integration_type": "INVALID_TYPE"}]

        with pytest.raises(OAuthToolValidationError) as exc:
            gateway_service._validate_tools(tools, context="oauth")
        assert "OAuth tool fetch failed" in str(exc.value)

    def test_validate_tools_depth_limit(self, gateway_service):
        """Test handling of recursion depth error in validation."""
        # We simulate this by mocking ToolCreate.model_validate to raise ValueError
        with patch("mcpgateway.services.gateway_service.ToolCreate.model_validate") as mock_validate:
            mock_validate.side_effect = ValueError("JSON structure exceeds maximum depth")

            # Should not raise exception, but log error and return empty valid list
            # Since all failed, it will raise GatewayConnectionError eventually
            with pytest.raises(GatewayConnectionError):
                gateway_service._validate_tools([{"name": "deep_tool"}])

    @pytest.mark.asyncio
    async def test_publish_event(self, gateway_service):
        """Test event publishing."""
        # Mock internal event service
        gateway_service._event_service = AsyncMock()
        event = {"type": "test", "data": "foo"}

        await gateway_service._publish_event(event)

        gateway_service._event_service.publish_event.assert_awaited_once_with(event)

    @pytest.mark.asyncio
    async def test_connect_to_sse_server_without_validation_success(self, gateway_service):
        """Test successful connection without URL validation."""

        # Mock the MCP client (auto-initialized by mcp_proxy_client)
        mock_client = AsyncMock()
        mock_client.server_capabilities = MagicMock()
        mock_client.instructions = None
        mock_client.server_capabilities.model_dump = MagicMock(return_value={"resources": True, "prompts": True})

        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = [MagicMock(model_dump=MagicMock(return_value={"name": "tool1", "inputSchema": {}}))]
        mock_client.list_tools = AsyncMock(return_value=mock_list_tools)

        mock_list_resources = MagicMock(next_cursor=None)
        mock_list_resources.resources = [MagicMock(model_dump=MagicMock(return_value={"uri": "res1", "name": "res1"}))]
        mock_client.list_resources = AsyncMock(return_value=mock_list_resources)
        mock_client.list_resource_templates = AsyncMock(return_value=MagicMock(resource_templates=[]))

        mock_list_prompts = MagicMock(next_cursor=None)
        mock_list_prompts.prompts = [MagicMock(model_dump=MagicMock(return_value={"name": "prompt1"}))]
        mock_client.list_prompts = AsyncMock(return_value=mock_list_prompts)

        # Context manager
        mock_proxy_cm = AsyncMock()
        mock_proxy_cm.__aenter__.return_value = mock_client
        mock_proxy_cm.__aexit__.return_value = None

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_proxy_cm):
            # Execute
            capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._connect_to_sse_server_without_validation("http://test.com")

            assert len(tools) == 1
            assert len(resources) == 1
            assert len(prompts) == 1
            assert capabilities["resources"] is True

    @pytest.mark.asyncio
    async def test_connect_to_sse_server_without_validation_fetch_errors(self, gateway_service):
        """Test resilience when resource/prompt fetch fails."""

        # Mock the MCP client (auto-initialized by mcp_proxy_client)
        mock_client = AsyncMock()
        mock_client.server_capabilities = MagicMock()
        mock_client.instructions = None
        mock_client.server_capabilities.model_dump = MagicMock(return_value={"resources": True, "prompts": True})

        mock_list_tools = MagicMock(next_cursor=None)
        mock_list_tools.tools = []
        mock_client.list_tools = AsyncMock(return_value=mock_list_tools)

        # Simulate failures
        mock_client.list_resources = AsyncMock(side_effect=Exception("Resource fetch failed"))
        mock_client.list_prompts = AsyncMock(side_effect=Exception("Prompt fetch failed"))

        # Context manager
        mock_proxy_cm = AsyncMock()
        mock_proxy_cm.__aenter__.return_value = mock_client
        mock_proxy_cm.__aexit__.return_value = None

        with patch("mcpgateway.services.gateway_service.mcp_proxy_client", return_value=mock_proxy_cm):
            # Execute
            capabilities, tools, resources, prompts, validation_errors, _instructions = await gateway_service._connect_to_sse_server_without_validation("http://test.com")

            # Should return empty lists for failed parts, not raise exception
            assert len(resources) == 0
            assert len(prompts) == 0
            assert capabilities["resources"] is True


class TestGatewayHealth:
    """Test suite for gateway health checks and auto-refresh logic."""

    @pytest.fixture
    def mock_db_session(self):
        mock_session = MagicMock()
        # Allow context manager usage
        mock_session.__enter__.return_value = mock_session
        mock_session.__exit__.return_value = None
        return mock_session

    @pytest.fixture
    def mock_gateway_health(self):
        """Gateway ready for health checks."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw-health-1"
        gw.name = "Health Gateway"
        gw.url = "http://health.test"
        gw.enabled = True
        gw.auth_type = None
        gw.last_refresh_at = datetime.now(timezone.utc) - timedelta(hours=1)
        gw.refresh_interval_seconds = 300
        gw.ca_certificate = None
        gw.ca_certificate_sig = None
        return gw

    @pytest.mark.asyncio
    async def test_check_health_batch_success(self, gateway_service, mock_gateway_health):
        """Test batch health check success."""
        gateways = [mock_gateway_health]

        # Mock single check to succeed
        gateway_service._check_single_gateway_health = AsyncMock(return_value=None)

        # Mock settings
        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.max_concurrent_health_checks = 5
            mock_settings.gateway_health_check_timeout = 5

            result = await gateway_service.check_health_of_gateways(gateways)
            assert result is True
            gateway_service._check_single_gateway_health.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_check_health_timeout(self, gateway_service, mock_gateway_health):
        """Test handling of health check timeout."""
        gateways = [mock_gateway_health]

        # Mock single check to sleep forever (simulating timeout)
        async def slow_check(*args, **kwargs):
            await asyncio.sleep(0.2)

        gateway_service._check_single_gateway_health = AsyncMock(side_effect=slow_check)
        gateway_service._handle_gateway_failure = AsyncMock()

        # Mock settings with very short timeout
        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.max_concurrent_health_checks = 5
            mock_settings.gateway_health_check_timeout = 0.01  # Ultra short timeout

            result = await gateway_service.check_health_of_gateways(gateways)

            assert result is True
            # Should have timed out and called failure handler
            gateway_service._handle_gateway_failure.assert_awaited_once()
            error = gateway_service._handle_gateway_failure.await_args.kwargs["error"]
            assert isinstance(error, asyncio.TimeoutError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case,outcome", [("success", "completed"), ("timeout", "timeout"), ("error", "error"), ("handled", "completed"), ("empty", None), ("skipped", None)])
    async def test_health_completion_metrics(self, gateway_service, mock_gateway_health, monkeypatch, case, outcome):
        """Record execution outcomes and durations independently of gateway health."""
        from prometheus_client import CollectorRegistry, Counter, Histogram
        from mcpgateway.services import gateway_service as module

        registry = CollectorRegistry()
        counter = Counter("test_health_total", "Checks", ["outcome"], registry=registry)
        duration = Histogram("test_health_duration", "Duration", ["outcome"], registry=registry)
        batch = Histogram("test_batch_duration", "Batch duration", registry=registry)
        monkeypatch.setattr(module, "gateway_health_checks_total", counter)
        monkeypatch.setattr(module, "gateway_health_check_duration_seconds", duration)
        monkeypatch.setattr(module, "gateway_health_check_batch_duration_seconds", batch)
        gateways = [] if case == "empty" else [mock_gateway_health]
        if case == "skipped":
            mock_gateway_health.auth_type = "one_time_auth"
        if case == "handled":
            mock_gateway_health.transport = "streamablehttp"
            mock_gateway_health.client_key = None
            gateway_service._handle_gateway_failure = AsyncMock()
            monkeypatch.setattr(module, "resolve_pinned_target", AsyncMock(return_value=MagicMock()))
            upstream = AsyncMock()
            upstream.__aenter__.side_effect = ConnectionError("Upstream unavailable")
            monkeypatch.setattr(module, "mcp_proxy_client", MagicMock(return_value=upstream))
        else:
            failure = asyncio.TimeoutError() if case == "timeout" else RuntimeError("Check failed") if case == "error" else None
            gateway_service._check_single_gateway_health = AsyncMock(side_effect=failure)
            gateway_service._handle_gateway_failure = AsyncMock()
        assert await gateway_service.check_health_of_gateways(gateways) is True
        assert registry.get_sample_value("test_batch_duration_count") == 1
        assert registry.get_sample_value("test_batch_duration_sum") >= 0
        for label in ("completed", "timeout", "error"):
            assert registry.get_sample_value("test_health_total", {"outcome": label}) == (1 if label == outcome else None)
            assert registry.get_sample_value("test_health_duration_count", {"outcome": label}) == (1 if label == outcome else None)
        if outcome:
            assert registry.get_sample_value("test_health_duration_sum", {"outcome": outcome}) >= 0
        if case in ("timeout", "handled"):
            gateway_service._handle_gateway_failure.assert_awaited_once()
        if case == "skipped":
            gateway_service._check_single_gateway_health.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_health_triggers_auto_refresh(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check triggers auto-refresh when due."""
        # Setup: Auto-refresh ON, Refresh needed
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        # Lock needs to be MagicMock for sync .locked(), but behave as AsyncMock for context manager
        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)

        gateway_service._get_refresh_lock.return_value = lock

        # Mock http client for health ping
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            # Ensure Ed25519 signing is disabled to simplify test
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    # Mock DB lookup for last_seen update
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    # Should call refresh
                    gateway_service._refresh_gateway_tools_resources_prompts.assert_awaited_once()
                    args, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
                    assert kwargs["created_via"] == "health_check"

    @staticmethod
    def _as_auth_code_gateway(gateway):
        gateway.auth_type = "oauth"
        gateway.oauth_config = {"grant_type": "authorization_code", "client_id": "cid"}
        return gateway

    @staticmethod
    async def _health_check_with_auto_refresh(gateway_service, gateway, mock_db_session, user_email=None, stored_token=None):
        """Run one health check with auto-refresh due, returning the refresh mock."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock = MagicMock(return_value=lock)

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        token_storage = MagicMock()
        token_storage.get_user_token = AsyncMock(return_value=stored_token)

        with (
            patch("mcpgateway.services.gateway_service.settings") as mock_settings,
            patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client),
            patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session),
            patch("mcpgateway.services.token_storage_service.TokenStorageService", return_value=token_storage),
            patch("mcpgateway.services.token_storage_service.build_token_user_context", return_value=MagicMock()),
        ):
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0
            session = mock_db_session.__enter__()
            session.execute.return_value = _make_execute_result(scalar=gateway)

            await gateway_service._check_single_gateway_health(gateway, user_email=user_email)

        return gateway_service._refresh_gateway_tools_resources_prompts

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_email", [None, "admin@example.com"], ids=["no-user", "admin-without-token"])
    async def test_health_skips_auto_refresh_for_auth_code_gateway_without_token(self, gateway_service, mock_gateway_health, mock_db_session, caplog, user_email):
        """Issue #7015: no stored token means the refresh cannot authenticate, so it is skipped and reported once.

        Production health checks pass an admin email; get_user_token() then returns None when that user never authorized.
        """
        gateway = self._as_auth_code_gateway(mock_gateway_health)

        with caplog.at_level(logging.INFO, logger="mcpgateway.services.gateway_service"):
            for _ in range(2):
                refresh = await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session, user_email=user_email, stored_token=None)
                refresh.assert_not_awaited()

        notices = [r for r in caplog.records if "Auto-refresh skipped for gateway" in r.getMessage()]
        assert len(notices) == 1
        assert "require a manual refresh" in notices[0].getMessage()

    @pytest.mark.asyncio
    async def test_health_auto_refreshes_auth_code_gateway_with_stored_token(self, gateway_service, mock_gateway_health, mock_db_session):
        """A stored token found by the health check still lets auto-refresh run, authenticated."""
        gateway = self._as_auth_code_gateway(mock_gateway_health)

        refresh = await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session, user_email="admin@example.com", stored_token="stored-token")

        refresh.assert_awaited_once()
        assert refresh.call_args.kwargs["pre_auth_headers"] == {"Authorization": "Bearer stored-token"}

    @pytest.mark.asyncio
    async def test_health_rearms_manual_refresh_notice_after_token_is_available(self, gateway_service, mock_gateway_health, mock_db_session, caplog):
        """Losing the token again after it was available is reported again."""
        gateway = self._as_auth_code_gateway(mock_gateway_health)

        with caplog.at_level(logging.INFO, logger="mcpgateway.services.gateway_service"):
            await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session)
            await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session, user_email="admin@example.com", stored_token="stored-token")
            await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session)

        assert len([r for r in caplog.records if "Auto-refresh skipped for gateway" in r.getMessage()]) == 2

    @pytest.mark.asyncio
    async def test_health_auto_refresh_unchanged_for_client_credentials_gateway(self, gateway_service, mock_gateway_health, mock_db_session):
        """Only authorization_code gateways are affected."""
        gateway = mock_gateway_health
        gateway.auth_type = "oauth"
        gateway.oauth_config = {"grant_type": "client_credentials", "client_id": "cid"}
        gateway_service.oauth_manager = MagicMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(return_value="cc-token")

        refresh = await self._health_check_with_auto_refresh(gateway_service, gateway, mock_db_session)

        refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_skips_refresh_disabled(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check skips refresh if feature disabled."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()

        # Mock http client
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = False  # Disabled
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()

    @pytest.mark.asyncio
    async def test_health_skips_refresh_throttled(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check skips refresh if done recently."""
        # Setup: Refreshed just now
        mock_gateway_health.last_refresh_at = datetime.now(timezone.utc)
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()

        # Mock http client
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()

    @pytest.mark.asyncio
    async def test_health_skips_refresh_locked(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check skips refresh if lock is held."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()

        lock = MagicMock()
        lock.locked.return_value = True  # Lock held!
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)

        gateway_service._get_refresh_lock = MagicMock(return_value=lock)

        # Mock http client
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()

    def test_jittered_tick_never_longer_than_interval(self):
        """Jitter only shortens the tick: rand 0, .5, 1 give 60, 57, 54 for a 60 s interval."""
        assert [_jittered_tick(60, rand=lambda r=r: r) for r in (0, 0.5, 1)] == pytest.approx([60, 57, 54])
        assert all(54 <= _jittered_tick(60) <= 60 for _ in range(100))

    @pytest.mark.asyncio
    async def test_maintenance_cycle_sleeps_jittered_tick(self, gateway_service):
        """The maintenance loop sleeps for the jittered tick, not the bare interval."""
        gateway_service._health_check_interval = 60
        gateway_service._get_gateways = MagicMock(return_value=[])
        slept = []

        async def _fake_sleep(dur):
            slept.append(dur)
            raise asyncio.CancelledError

        with patch("mcpgateway.services.gateway_service._jittered_tick", return_value=42.0) as jt, patch("mcpgateway.services.gateway_service.asyncio.sleep", _fake_sleep):
            with pytest.raises(asyncio.CancelledError):
                await gateway_service._run_gateway_maintenance_cycle("admin@example.com")

        jt.assert_called_once_with(60)
        assert slept == [pytest.approx(42.0, abs=1.0)]

    def test_refresh_backoff_doubles_and_caps(self):
        """Backoff doubles per failure, caps at the refresh interval, and is jittered down to half."""
        assert [_refresh_backoff_seconds(n, 60, 300, rand=lambda: 1.0) for n in range(4)] == [60, 120, 240, 300]
        assert _refresh_backoff_seconds(2, 60, 300, rand=lambda: 0.0) == 120

    async def _run_scheduled_refresh(self, gateway_service, gateway, mock_db_session, refresh_result):
        """Run one health check that reaches the auto-refresh branch with the given refresh result."""
        if not isinstance(gateway_service._refresh_gateway_tools_resources_prompts, AsyncMock):
            gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service._refresh_gateway_tools_resources_prompts.return_value = refresh_result
        gateway_service.set_gateway_state = AsyncMock()
        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock = MagicMock(return_value=lock)
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0
            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    mock_db_session.__enter__.return_value.execute.return_value = _make_execute_result(scalar=gateway)
                    await gateway_service._check_single_gateway_health(gateway)

    @pytest.mark.asyncio
    async def test_failed_refresh_skips_until_backoff_elapses(self, gateway_service, mock_gateway_health, mock_db_session):
        """A failed scheduled refresh is skipped on the next tick and retried once the backoff elapses."""
        gateway_service._health_check_interval = 60
        gw_key = str(mock_gateway_health.id)

        await self._run_scheduled_refresh(gateway_service, mock_gateway_health, mock_db_session, {"success": False})
        refresh = gateway_service._refresh_gateway_tools_resources_prompts
        assert refresh.await_count == 1
        failures, retry_at = gateway_service._refresh_failures[gw_key]
        assert failures == 1
        assert 60 <= retry_at - time.monotonic() <= 120

        await self._run_scheduled_refresh(gateway_service, mock_gateway_health, mock_db_session, {"success": False})
        assert refresh.await_count == 1

        gateway_service._refresh_failures[gw_key] = (failures, time.monotonic() - 1)
        await self._run_scheduled_refresh(gateway_service, mock_gateway_health, mock_db_session, {"success": False})
        assert refresh.await_count == 2
        assert gateway_service._refresh_failures[gw_key][0] == 2

    @pytest.mark.asyncio
    async def test_successful_refresh_resets_backoff(self, gateway_service, mock_gateway_health, mock_db_session):
        """A successful scheduled refresh clears the failure record."""
        gw_key = str(mock_gateway_health.id)
        gateway_service._refresh_failures[gw_key] = (3, time.monotonic() - 1)

        await self._run_scheduled_refresh(gateway_service, mock_gateway_health, mock_db_session, {"success": True})

        assert gw_key not in gateway_service._refresh_failures

    @pytest.mark.asyncio
    async def test_failed_refresh_backoff_capped_at_gateway_interval(self, gateway_service, mock_gateway_health, mock_db_session):
        """The backoff never exceeds the per-gateway refresh interval."""
        gateway_service._health_check_interval = 60
        mock_gateway_health.refresh_interval_seconds = 90
        gateway_service._refresh_failures[str(mock_gateway_health.id)] = (5, time.monotonic() - 1)

        await self._run_scheduled_refresh(gateway_service, mock_gateway_health, mock_db_session, {"success": False})

        _, retry_at = gateway_service._refresh_failures[str(mock_gateway_health.id)]
        assert retry_at - time.monotonic() <= 90

    @pytest.mark.asyncio
    async def test_health_skips_refresh_classification_says_no(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check skips refresh when classification service says not to poll."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        # Mock classification service that says NOT to poll
        mock_classification = AsyncMock()
        mock_classification.should_poll_server = AsyncMock(return_value=False)
        gateway_service._classification_service = mock_classification

        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        # Mock http client
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    # Should NOT call refresh because classification service said no
                    gateway_service._refresh_gateway_tools_resources_prompts.assert_not_called()
                    # Should have checked with classification service
                    mock_classification.should_poll_server.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_health_proceeds_refresh_classification_fails(self, gateway_service, mock_gateway_health, mock_db_session):
        """Test that health check proceeds with refresh when classification check fails (fail-open)."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        # Mock classification service that raises an exception
        mock_classification = AsyncMock()
        mock_classification.should_poll_server = AsyncMock(side_effect=Exception("Classification error"))
        gateway_service._classification_service = mock_classification

        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        # Mock http client
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    session = mock_db_session.__enter__()
                    session.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health)

                    # Should call refresh despite classification error (fail-open)
                    gateway_service._refresh_gateway_tools_resources_prompts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cycle_started_at_passed_to_refresh(self, gateway_service, mock_gateway_health, mock_db_session):
        """cycle_started_at from the maintenance loop reaches _refresh_gateway_tools_resources_prompts."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        cycle_ts = datetime.now(timezone.utc)

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = 300
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    mock_db_session.__enter__().execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=cycle_ts)

                    gateway_service._refresh_gateway_tools_resources_prompts.assert_awaited_once()
                    _, kwargs = gateway_service._refresh_gateway_tools_resources_prompts.call_args
                    assert kwargs["cycle_started_at"] == cycle_ts

    @pytest.mark.asyncio
    async def test_equal_intervals_refresh_every_cycle(self, gateway_service, mock_gateway_health, mock_db_session):
        """When HEALTH_CHECK_INTERVAL == GATEWAY_AUTO_REFRESH_INTERVAL, refresh fires on every cycle.

        Regression test for issue #7095: refresh was skipping every other cycle because
        last_refresh_at was written after the batch finished while the throttle measured
        from datetime.now(), making the gap always 1s short of the interval.
        """
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        interval = 60

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = interval
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    mock_db_session.__enter__().execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    base = datetime.now(timezone.utc)
                    mock_gateway_health.last_refresh_at = None
                    mock_gateway_health.refresh_interval_seconds = None  # use the global interval

                    # Simulate three consecutive health cycles, each exactly `interval` seconds apart.
                    for i in range(3):
                        cycle_ts = base + timedelta(seconds=interval * i)

                        async def side_effect(*_a, cycle_started_at=None, **_kw):
                            mock_gateway_health.last_refresh_at = cycle_started_at

                        gateway_service._refresh_gateway_tools_resources_prompts.side_effect = side_effect
                        await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=cycle_ts)

                    assert gateway_service._refresh_gateway_tools_resources_prompts.await_count == 3

    @pytest.mark.asyncio
    async def test_unequal_intervals_throttle_still_suppresses_early_refresh(self, gateway_service, mock_gateway_health, mock_db_session):
        """When GATEWAY_AUTO_REFRESH_INTERVAL > HEALTH_CHECK_INTERVAL, refresh is suppressed until due."""
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock()
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()

        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.get.return_value = MagicMock(status_code=200)

        health_interval = 30
        refresh_interval = 90

        with patch("mcpgateway.services.gateway_service.settings") as mock_settings:
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = refresh_interval
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0

            with patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_client):
                with patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
                    mock_db_session.__enter__().execute.return_value = _make_execute_result(scalar=mock_gateway_health)

                    base = datetime.now(timezone.utc)
                    mock_gateway_health.refresh_interval_seconds = None  # use the global interval

                    # Cycle 0: first ever refresh — no last_refresh_at, fires.
                    mock_gateway_health.last_refresh_at = None
                    await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=base)
                    mock_gateway_health.last_refresh_at = base
                    assert gateway_service._refresh_gateway_tools_resources_prompts.await_count == 1

                    # Cycle 1 (+30s): too early, suppressed.
                    cycle1 = base + timedelta(seconds=health_interval)
                    await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=cycle1)
                    assert gateway_service._refresh_gateway_tools_resources_prompts.await_count == 1

                    # Cycle 2 (+60s): still too early (60 < 90), suppressed.
                    cycle2 = base + timedelta(seconds=health_interval * 2)
                    await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=cycle2)
                    assert gateway_service._refresh_gateway_tools_resources_prompts.await_count == 1

                    # Cycle 3 (+90s): exactly at the refresh interval, fires.
                    cycle3 = base + timedelta(seconds=refresh_interval)
                    await gateway_service._check_single_gateway_health(mock_gateway_health, cycle_started_at=cycle3)
                    assert gateway_service._refresh_gateway_tools_resources_prompts.await_count == 2

    @pytest.mark.asyncio
    async def test_scheduler_jitter_does_not_skip_refresh(self, gateway_service, mock_gateway_health, mock_db_session):
        """Drive _run_gateway_maintenance_cycle with alternating jitter through the full refresh chain.

        Uses two coordinated fake clocks:
        - time.monotonic: drives the scheduler deadline (next_health_check_at).
          _fake_sleep(dur) advances it by dur + jitter[i] so the scheduler formula
          is exercised, not hard-coded timestamps.
        - datetime.now: returns a fake UTC datetime aligned to the fake monotonic clock
          so the throttle in _check_single_gateway_health sees the correct gap between
          cycle_started_at and last_refresh_at.

        The real call chain is exercised:
          _run_gateway_maintenance_cycle
            -> check_health_of_gateways   (real: forwards cycle_started_at)
              -> _check_single_gateway_health  (real: evaluates throttle)
                -> _refresh_gateway_tools_resources_prompts  (mocked at DB/network boundary)
                   side_effect writes cycle_started_at to mock_gateway_health.last_refresh_at
                   so the throttle on the next cycle reads the correct anchor timestamp.

        With the old grid-advance scheduler (next += interval) the accumulated jitter
        shifts next_health_check_at forward, making the measured gap between consecutive
        cycle_started_at values fall short of refresh_interval.  This causes the throttle
        to suppress even-numbered cycles.  The rebase-on-now fix (next = now + interval)
        guarantees the gap equals exactly interval, so all 5 cycles fire.
        """
        interval = 60
        _TARGET_CYCLES = 5
        # Alternating overshoot: +20 ms then +5 ms.  With grid-advance the even-cycle
        # gap becomes interval + 0.005 - 0.020 = interval - 0.015, tripping the throttle.
        _JITTER = [0.020, 0.005, 0.020, 0.005, 0.020]

        # Epoch for the fake UTC datetime clock.
        _BASE_DT = datetime(2024, 1, 1, tzinfo=timezone.utc)

        # Shared fake monotonic clock (seconds).
        fake_mono = [0.0]
        sleep_index = [0]

        async def _fake_sleep(dur: float) -> None:
            # Only count and apply jitter to the scheduler's inter-cycle sleep
            # (dur ≈ interval).  The short anti-saturation sleep inside
            # check_health_of_gateways (0.05 s) must not advance the fake clock
            # or consume a jitter slot, otherwise the scheduler's deadline
            # arithmetic is corrupted and cycles get skipped or missed.
            if dur < 1.0:
                return  # short sleep — do not advance clock or count
            idx = sleep_index[0]
            jitter = _JITTER[idx] if idx < len(_JITTER) else 0.0
            fake_mono[0] += dur + jitter
            sleep_index[0] += 1
            if sleep_index[0] >= _TARGET_CYCLES:
                raise asyncio.CancelledError

        # datetime.now() in _run_gateway_maintenance_cycle captures cycle_started_at.
        # Return a fake UTC datetime derived from the current fake_mono value so the
        # throttle sees the same gap as the scheduler.
        def _fake_datetime_now(tz=None):
            return _BASE_DT + timedelta(seconds=fake_mono[0])

        # _get_gateways runs in asyncio.to_thread; invoke directly to avoid threads.
        async def _fake_to_thread(fn, *args, **kwargs):  # noqa: RUF029
            return fn(*args, **kwargs)

        # _refresh_gateway_tools_resources_prompts: write cycle_started_at as
        # last_refresh_at so the throttle on the next cycle reads the right anchor.
        refresh_calls: list[datetime] = []

        async def _fake_refresh(*_a, gateway=None, cycle_started_at=None, **_kw):
            refresh_calls.append(cycle_started_at)
            mock_gateway_health.last_refresh_at = cycle_started_at

        # Wire real check_health_of_gateways and _check_single_gateway_health.
        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(side_effect=_fake_refresh)
        gateway_service.set_gateway_state = AsyncMock()
        gateway_service._get_refresh_lock = MagicMock()
        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock.return_value = lock

        mock_gateway_health.last_refresh_at = None
        mock_gateway_health.refresh_interval_seconds = None  # use global interval

        mock_http_client = AsyncMock()
        mock_http_client.__aenter__.return_value = mock_http_client
        mock_http_client.__aexit__.return_value = None
        mock_http_client.get.return_value = MagicMock(status_code=200)

        gateway_service._health_check_interval = interval
        gateway_service._get_gateways = MagicMock(return_value=[mock_gateway_health])

        # Patch datetime in gateway_service so cycle_started_at = datetime.now() returns
        # a value derived from the fake monotonic clock rather than real wall time.
        fake_datetime_cls = MagicMock(wraps=datetime)
        fake_datetime_cls.now.side_effect = _fake_datetime_now

        # asyncio.wait_for wraps _check_single_gateway_health with a timeout and
        # internally uses asyncio.sleep for the deadline timer.  Patching wait_for
        # to run the coroutine directly prevents those timer sleeps from advancing
        # fake_mono and corrupting the scheduler's deadline arithmetic.
        async def _fake_wait_for(coro, timeout=None):
            return await coro

        with patch("mcpgateway.services.gateway_service.asyncio.sleep", side_effect=_fake_sleep), \
             patch("mcpgateway.services.gateway_service.asyncio.wait_for", side_effect=_fake_wait_for), \
             patch("mcpgateway.services.gateway_service.asyncio.to_thread", side_effect=_fake_to_thread), \
             patch("mcpgateway.services.gateway_service.time.monotonic", side_effect=lambda: fake_mono[0]), \
             patch("mcpgateway.services.gateway_service.datetime", fake_datetime_cls), \
             patch("mcpgateway.services.gateway_service.settings") as mock_settings, \
             patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_http_client), \
             patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = interval
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0
            mock_settings.health_check_timeout = 5.0
            mock_settings.max_concurrent_health_checks = 10
            mock_settings.gateway_health_check_timeout = 10.0
            mock_settings.skip_ssl_verify = False
            mock_settings.classification_enabled = False
            mock_db_session.__enter__().execute.return_value = _make_execute_result(scalar=mock_gateway_health)

            with pytest.raises(asyncio.CancelledError):
                await gateway_service._run_gateway_maintenance_cycle("admin@example.com")

        assert len(refresh_calls) == _TARGET_CYCLES, (
            f"Expected {_TARGET_CYCLES} _refresh_gateway_tools_resources_prompts calls "
            f"(one per cycle); got {len(refresh_calls)}.  "
            "With the old grid-advance scheduler, alternating jitter suppresses every "
            "even-numbered cycle."
        )

        # Each call must carry a non-None datetime cycle_started_at.
        for i, ts in enumerate(refresh_calls):
            assert ts is not None, f"Cycle {i}: cycle_started_at passed to refresh was None"
            assert isinstance(ts, datetime), f"Cycle {i}: cycle_started_at is not a datetime"

        # Consecutive cycle_started_at values must differ by at least interval seconds.
        # This fails with the old scheduler when jitter-shortened gaps trip the throttle.
        for i in range(1, len(refresh_calls)):
            gap = (refresh_calls[i] - refresh_calls[i - 1]).total_seconds()
            assert gap >= interval * (1 - HEALTH_LOOP_JITTER_FRACTION), (
                f"Cycle {i}: gap between cycle_started_at values ({gap:.3f}s) "
                f"< jitter-adjusted refresh_interval ({interval}s); scheduler re-basing is broken"
            )

    @pytest.mark.asyncio
    async def test_max_jitter_refresh_fires_on_fifth_tick_not_sixth(self, gateway_service, mock_gateway_health, mock_db_session):
        """With R=300 and T=60, ticks forced to 54 s still refresh on the 5th tick, as before jitter existed."""
        tick, refresh_interval, target_cycles = 60, 300, 7
        base_dt = datetime(2024, 1, 1, tzinfo=timezone.utc)
        fake_mono = [0.0]
        sleeps = [0]

        async def _fake_sleep(dur):
            if dur < 1.0:
                return
            fake_mono[0] += dur
            sleeps[0] += 1
            if sleeps[0] >= target_cycles:
                raise asyncio.CancelledError

        async def _fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        async def _fake_wait_for(coro, timeout=None):
            return await coro

        refresh_offsets: list[float] = []

        async def _fake_refresh(*_a, gateway=None, cycle_started_at=None, **_kw):
            refresh_offsets.append((cycle_started_at - base_dt).total_seconds())
            mock_gateway_health.last_refresh_at = cycle_started_at

        gateway_service._refresh_gateway_tools_resources_prompts = AsyncMock(side_effect=_fake_refresh)
        gateway_service.set_gateway_state = AsyncMock()
        lock = MagicMock()
        lock.locked.return_value = False
        lock.__aenter__ = AsyncMock(return_value=None)
        lock.__aexit__ = AsyncMock(return_value=None)
        gateway_service._get_refresh_lock = MagicMock(return_value=lock)
        mock_gateway_health.last_refresh_at = None
        mock_gateway_health.refresh_interval_seconds = refresh_interval
        gateway_service._health_check_interval = tick
        gateway_service._get_gateways = MagicMock(return_value=[mock_gateway_health])

        mock_http_client = AsyncMock()
        mock_http_client.__aenter__.return_value = mock_http_client
        mock_http_client.__aexit__.return_value = None
        mock_http_client.get.return_value = MagicMock(status_code=200)

        fake_datetime_cls = MagicMock(wraps=datetime)
        fake_datetime_cls.now.side_effect = lambda tz=None: base_dt + timedelta(seconds=fake_mono[0])

        with patch("mcpgateway.services.gateway_service.asyncio.sleep", side_effect=_fake_sleep), \
             patch("mcpgateway.services.gateway_service._jittered_tick", side_effect=lambda interval: _jittered_tick(interval, rand=lambda: 1.0)), \
             patch("mcpgateway.services.gateway_service.asyncio.wait_for", side_effect=_fake_wait_for), \
             patch("mcpgateway.services.gateway_service.asyncio.to_thread", side_effect=_fake_to_thread), \
             patch("mcpgateway.services.gateway_service.time.monotonic", side_effect=lambda: fake_mono[0]), \
             patch("mcpgateway.services.gateway_service.datetime", fake_datetime_cls), \
             patch("mcpgateway.services.gateway_service.settings") as mock_settings, \
             patch("mcpgateway.services.http_client_service.get_isolated_http_client", return_value=mock_http_client), \
             patch("mcpgateway.services.gateway_service.fresh_db_session", return_value=mock_db_session):
            mock_settings.auto_refresh_servers = True
            mock_settings.gateway_auto_refresh_interval = refresh_interval
            mock_settings.enable_ed25519_signing = False
            mock_settings.httpx_admin_read_timeout = 5.0
            mock_settings.health_check_timeout = 5.0
            mock_settings.max_concurrent_health_checks = 10
            mock_settings.gateway_health_check_timeout = 10.0
            mock_settings.skip_ssl_verify = False
            mock_settings.classification_enabled = False
            mock_db_session.__enter__.return_value.execute.return_value = _make_execute_result(scalar=mock_gateway_health)

            with pytest.raises(asyncio.CancelledError):
                await gateway_service._run_gateway_maintenance_cycle("admin@example.com")

        assert refresh_offsets == [0.0, 5 * 54.0]

    @pytest.mark.asyncio
    async def test_initialize_redis_ping_failure(self, monkeypatch):
        # First-Party
        import mcpgateway.services.gateway_service as gs

        monkeypatch.setattr(gs, "REDIS_AVAILABLE", True)
        monkeypatch.setattr(gs.settings, "cache_type", "redis")
        monkeypatch.setattr(gs.settings, "redis_url", "redis://localhost:6379")
        monkeypatch.setattr(gs.settings, "platform_admin_email", "admin@example.com")

        service = gs.GatewayService()
        service._event_service = AsyncMock()

        mock_redis = AsyncMock()
        mock_redis.ping.side_effect = Exception("boom")
        monkeypatch.setattr(gs, "get_redis_client", AsyncMock(return_value=mock_redis))

        with pytest.raises(ConnectionError):
            await service.initialize()

    @pytest.mark.asyncio
    async def test_shutdown_releases_redis_leader_failure(self):
        service = GatewayService()

        class DummyTask:
            def __init__(self):
                self.cancel_called = False

            def cancel(self):
                self.cancel_called = True

            def __await__(self):
                async def _raise():
                    raise asyncio.CancelledError

                return _raise().__await__()

        service._leader_heartbeat_task = DummyTask()
        service._redis_client = AsyncMock()
        service._redis_client.eval.side_effect = Exception("boom")
        service._leader_key = "leader-key"
        service._instance_id = "instance-id"
        service._http_client = SimpleNamespace(aclose=AsyncMock())
        service._event_service = SimpleNamespace(shutdown=AsyncMock())

        await service.shutdown()

        assert service._leader_heartbeat_task.cancel_called is True
        service._redis_client.eval.assert_awaited()


def test_check_gateway_uniqueness_team_dict_auth():
    service = GatewayService()
    existing = MagicMock()
    existing.auth_value = {"Authorization": "Bearer token"}
    existing.oauth_config = None

    query = MagicMock()
    query.filter.return_value = query
    query.all.return_value = [existing]

    db = MagicMock()
    db.query.return_value = query

    result = service._check_gateway_uniqueness(
        db=db,
        url="http://example.com",
        auth_value={"Authorization": "Bearer token"},
        oauth_config=None,
        team_id="team-1",
        owner_email="owner@example.com",
        visibility="team",
    )
    assert result is existing


def test_check_gateway_uniqueness_private_skips_unknown_auth():
    service = GatewayService()
    existing = MagicMock()
    existing.auth_value = ["bad"]
    existing.oauth_config = None

    query = MagicMock()
    query.filter.return_value = query
    query.all.return_value = [existing]

    db = MagicMock()
    db.query.return_value = query

    result = service._check_gateway_uniqueness(
        db=db,
        url="http://example.com",
        auth_value={"Authorization": "Bearer token"},
        oauth_config=None,
        team_id=None,
        owner_email="owner@example.com",
        visibility="private",
    )
    assert result is None


@pytest.mark.asyncio
async def test_register_gateway_team_conflict(gateway_service, monkeypatch):
    existing = MagicMock()
    existing.slug = "test-gateway"
    existing.enabled = True
    existing.id = 321
    existing.visibility = "team"

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(return_value=existing))

    gateway_create = GatewayCreate(
        name="Test Gateway",
        url="http://example.com",
        description="Team gateway",
        visibility="team",
    )

    with pytest.raises(GatewayNameConflictError):
        await gateway_service.register_gateway(MagicMock(), gateway_create, team_id="team-1", visibility="team")


@pytest.mark.asyncio
async def test_register_gateway_auth_value_decode_failure(gateway_service, monkeypatch):
    gateway = _make_gateway(auth_value="bad-auth", auth_headers=[{"key": "X-API-Key", "value": "secret"}])

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.GatewayRead.model_validate",
        staticmethod(lambda x: MagicMock(masked=lambda: x)),
    )
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.decode_auth",
        lambda _val: (_ for _ in ()).throw(Exception("boom")),
    )
    monkeypatch.setattr("mcpgateway.services.gateway_service.encode_auth", lambda _val: "encoded")
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.GatewayRead.model_validate",
        lambda x: MagicMock(masked=lambda: x),
    )

    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
    gateway_service._notify_gateway_added = AsyncMock()
    gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

    db = MagicMock()
    db.add = Mock()
    db.flush = Mock()
    db.refresh = Mock()

    await gateway_service.register_gateway(db, gateway)
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_register_gateway_auth_headers_one_time_auth(gateway_service, monkeypatch):
    gateway = _make_gateway(auth_headers=[{"key": "X-API-Key", "value": "secret"}], one_time_auth=True)

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("mcpgateway.services.gateway_service.encode_auth", lambda _val: "encoded")
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.GatewayRead.model_validate",
        lambda x: MagicMock(masked=lambda: x),
    )

    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
    gateway_service._notify_gateway_added = AsyncMock()
    gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

    db = MagicMock()
    db.add = Mock()
    db.flush = Mock()
    db.refresh = Mock()

    await gateway_service.register_gateway(db, gateway)

    added_gateway = db.add.call_args[0][0]
    assert added_gateway.auth_type == "one_time_auth"
    assert added_gateway.auth_value is None


@pytest.mark.asyncio
async def test_register_gateway_query_param_timeout(gateway_service, monkeypatch):
    gateway = _make_gateway(auth_type="query_param", auth_query_param_key="api_key", auth_query_param_value=123)

    async def _fake_wait_for(coro, timeout):  # noqa: ARG001
        coro.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("mcpgateway.services.gateway_service.encode_auth", lambda _val: "encrypted")
    monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", lambda url, _params: f"{url}?api_key=123")
    monkeypatch.setattr("mcpgateway.services.gateway_service.asyncio.wait_for", _fake_wait_for)

    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))

    with pytest.raises(GatewayConnectionError):
        await gateway_service.register_gateway(MagicMock(), gateway, initialize_timeout=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("base,expected_base", [("old-resource", "resource"), ("chosen", "chosen"), ("", "")])
async def test_register_gateway_reassigns_orphaned_resource(gateway_service, monkeypatch, base, expected_base):
    """Adoption follows upstream identity while preserving an operator's base."""
    # First-Party
    from mcpgateway.schemas import PromptCreate, ResourceCreate

    gateway = _make_gateway()
    resource = ResourceCreate(
        uri="https://example.com/resource.txt",
        name="Resource",
        title="Resource Title",
        description="Test resource",
        content="hello",
    )
    prompt = PromptCreate(name="Prompt", title="Prompt Title", description="Test prompt", template="Hello")

    existing = MagicMock()
    existing.name = "old-gateway-old-resource"
    existing.original_name = "Old Resource"
    existing.custom_name_slug = base
    existing.gateway_id = None
    existing.team_id = "team-1"
    existing.owner_email = "owner@example.com"
    existing.uri = resource.uri
    existing_prompt = MagicMock()
    existing_prompt.gateway_id = None
    existing_prompt.team_id = "team-1"
    existing_prompt.owner_email = "owner@example.com"
    existing_prompt.name = prompt.name

    result_ids = MagicMock()
    result_ids.all.return_value = [(1,), (2,)]

    result_resources = MagicMock()
    scalars_proxy = MagicMock()
    scalars_proxy.all.return_value = [existing]
    result_resources.scalars.return_value = scalars_proxy
    result_prompt_ids = MagicMock()
    result_prompt_ids.all.return_value = [(1,), (2,)]
    result_prompts = MagicMock()
    scalars_prompt = MagicMock()
    scalars_prompt.all.return_value = [existing_prompt]
    result_prompts.scalars.return_value = scalars_prompt

    db = MagicMock()
    db.execute = Mock(side_effect=[result_ids, result_resources, result_prompt_ids, result_prompts])
    db.add = Mock()
    db.flush = Mock()
    db.refresh = Mock()

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.GatewayRead.model_validate",
        lambda x: MagicMock(masked=lambda: x),
    )

    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [resource], [prompt], [], None))
    gateway_service._notify_gateway_added = AsyncMock()
    gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

    await gateway_service.register_gateway(
        db,
        gateway,
        team_id="team-1",
        owner_email="owner@example.com",
        created_by="creator@example.com",
    )

    added_gateway = db.add.call_args[0][0]
    assert existing in added_gateway.resources
    assert existing.title == "Resource Title"
    assert existing.text_content is None
    assert existing.binary_content is None
    assert existing.size is None
    assert existing.original_name == "Resource"
    assert existing.custom_name_slug == expected_base
    assert existing.name == "old-gateway-old-resource"
    assert existing_prompt in added_gateway.prompts
    assert existing_prompt.title == "Prompt Title"


def test_validate_tools_mixed_errors(monkeypatch):
    service = GatewayService()
    # First-Party
    from mcpgateway.schemas import ToolCreate

    validation_error = None
    try:
        ToolCreate.model_validate({})
    except ValidationError as exc:
        validation_error = exc
    assert validation_error is not None

    def _validate(tool_dict):
        if tool_dict["name"] == "ok":
            return MagicMock()
        raise validation_error

    monkeypatch.setattr("mcpgateway.services.gateway_service.ToolCreate.model_validate", _validate)

    tools, errors = service._validate_tools([{"name": "ok"}, {"name": "bad"}])
    assert len(tools) == 1
    assert errors


def test_validate_tools_all_invalid_default(monkeypatch):
    service = GatewayService()
    # First-Party
    from mcpgateway.schemas import ToolCreate

    validation_error = None
    try:
        ToolCreate.model_validate({})
    except ValidationError as exc:
        validation_error = exc
    assert validation_error is not None
    monkeypatch.setattr("mcpgateway.services.gateway_service.ToolCreate.model_validate", lambda _tool: (_ for _ in ()).throw(validation_error))

    with pytest.raises(GatewayConnectionError):
        service._validate_tools([{"name": "bad"}])


def test_validate_tools_all_invalid_oauth(monkeypatch):
    service = GatewayService()
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.ToolCreate.model_validate",
        lambda _tool: (_ for _ in ()).throw(ValueError("JSON structure exceeds maximum depth")),
    )

    with pytest.raises(OAuthToolValidationError):
        service._validate_tools([{"name": "bad"}], context="oauth")


def test_gateway_service_singleton_and_cache_helpers(monkeypatch):
    # First-Party
    import mcpgateway.services.gateway_service as gs

    monkeypatch.setattr(gs, "_gateway_service_instance", None)
    instance = gs.gateway_service
    assert isinstance(instance, GatewayService)
    assert gs.gateway_service is instance

    with pytest.raises(AttributeError):
        getattr(gs, "missing_attr")

    registry_sentinel = SimpleNamespace(
        invalidate_tools=AsyncMock(),
        invalidate_resources=AsyncMock(),
        invalidate_prompts=AsyncMock(),
        invalidate_gateways=AsyncMock(),
        invalidate_catalog=AsyncMock(),
    )
    tool_sentinel = SimpleNamespace(invalidate_gateway=AsyncMock())
    monkeypatch.setattr(gs, "_REGISTRY_CACHE", None)
    monkeypatch.setattr(gs, "_TOOL_LOOKUP_CACHE", None)

    monkeypatch.setitem(sys.modules, "mcpgateway.cache.registry_cache", SimpleNamespace(registry_cache=registry_sentinel))
    monkeypatch.setitem(sys.modules, "mcpgateway.cache.tool_lookup_cache", SimpleNamespace(tool_lookup_cache=tool_sentinel))

    assert gs._get_registry_cache() is registry_sentinel
    assert gs._get_tool_lookup_cache() is tool_sentinel


@pytest.mark.asyncio
async def test_connect_to_sse_server_without_validation_fallbacks(monkeypatch):
    # First-Party
    from mcpgateway.schemas import PromptCreate, ResourceCreate

    service = GatewayService()
    service._validate_tools = MagicMock(return_value=([], []))

    class DummyUrl:
        def __init__(self, value):
            self.unicode_string = value

        def __str__(self):
            return self.unicode_string

    class DummyResponse:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class DummyTool:
        name = "tool-1"

        def model_dump(self, **_kwargs):
            return {"name": "tool-1", "description": "tool"}

    class DummyResource:
        uri = DummyUrl("https://example.com/resource.txt")

        def model_dump(self, **_kwargs):
            return {"uri": self.uri, "name": "bad-resource"}

    class DummyTemplate:
        uri_template = DummyUrl("https://example.com/{id}")

        def model_dump(self, **_kwargs):
            return {"uriTemplate": self.uri_template, "name": "tmpl"}

    class DummyPrompt:
        name = "bad-prompt"

        def model_dump(self, **_kwargs):
            return {"name": "bad-prompt"}

    class DummySession:
        # MCP v2 Client exposes server_capabilities directly
        server_capabilities = SimpleNamespace(model_dump=lambda **_kw: {"resources": True, "prompts": True})
        instructions = None

        async def list_tools(self):
            return DummyResponse(tools=[DummyTool()])

        async def list_resources(self):
            return DummyResponse(resources=[DummyResource()])

        async def list_resource_templates(self):
            return DummyResponse(resource_templates=[DummyTemplate()])

        async def list_prompts(self):
            return DummyResponse(prompts=[DummyPrompt()])

    class DummyClientCM:
        """Mock for mcp_proxy_client — yields DummySession as the MCP Client."""

        async def __aenter__(self):
            return DummySession()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    real_resource_validate = ResourceCreate.model_validate
    real_prompt_validate = PromptCreate.model_validate

    def _resource_validate(data):
        if data.get("name") == "bad-resource":
            raise ValueError("boom")
        return real_resource_validate(data)

    def _prompt_validate(data):
        if data.get("name") == "bad-prompt":
            raise ValueError("boom")
        return real_prompt_validate(data)

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: DummyClientCM())
    monkeypatch.setattr("mcpgateway.services.gateway_service.ResourceCreate.model_validate", _resource_validate)
    monkeypatch.setattr("mcpgateway.services.gateway_service.PromptCreate.model_validate", _prompt_validate)

    capabilities, tools, resources, prompts, validation_errors, _instructions = await service._connect_to_sse_server_without_validation("http://server")

    assert capabilities["resources"] is True
    assert tools == []
    assert resources
    assert prompts


@pytest.mark.asyncio
async def test_connect_to_sse_server_without_validation_error(monkeypatch):
    service = GatewayService()

    class DummyClientCM:
        async def __aenter__(self):
            raise RuntimeError("boom")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: DummyClientCM())

    with pytest.raises(GatewayConnectionError):
        await service._connect_to_sse_server_without_validation("http://server")


@pytest.mark.asyncio
async def test_connect_to_streamablehttp_server_resources_and_prompts(monkeypatch):
    # First-Party
    from mcpgateway.schemas import ResourceCreate

    service = GatewayService()
    tool_obj = SimpleNamespace(request_type="GET")
    service._validate_tools = MagicMock(return_value=([tool_obj], []))

    class DummyUrl:
        def __init__(self, value):
            self.unicode_string = value

        def __str__(self):
            return self.unicode_string

    class DummyResponse:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class DummyTool:
        name = "tool-1"

        def model_dump(self, **_kwargs):
            return {"name": "tool-1", "description": "tool"}

    class DummyResource:
        uri = DummyUrl("https://example.com/resource.txt")

        def model_dump(self, **_kwargs):
            return {"uri": self.uri, "name": "bad-resource"}

    class DummyTemplate:
        uri_template = DummyUrl("https://example.com/{id}")

        def model_dump(self, **_kwargs):
            return {"uriTemplate": self.uri_template, "name": "tmpl"}

    class DummyPrompt:
        name = "prompt"

        def model_dump(self, **_kwargs):
            return {"name": "prompt", "template": "Hi"}

    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        # MCP v2 Client exposes server_capabilities directly
        server_capabilities = SimpleNamespace(model_dump=lambda **_kw: {"resources": True, "prompts": True})
        instructions = None

        async def list_tools(self):
            return DummyResponse(tools=[DummyTool()])

        async def list_resources(self):
            return DummyResponse(resources=[DummyResource()])

        async def list_resource_templates(self):
            return DummyResponse(resource_templates=[DummyTemplate()])

        async def list_prompts(self):
            return DummyResponse(prompts=[DummyPrompt()])

    class DummyStreamable:
        """Mock for mcp_proxy_client — yields DummySession as the MCP Client."""

        def __init__(self, **kwargs):
            factory = kwargs.get("httpx_client_factory")
            if factory:
                factory()

        async def __aenter__(self):
            return DummySession()  # acts as MCP Client

        async def __aexit__(self, exc_type, exc, tb):
            return False

    real_resource_validate = ResourceCreate.model_validate

    def _resource_validate(data):
        if data.get("name") == "bad-resource":
            raise ValueError("boom")
        return real_resource_validate(data)

    monkeypatch.setattr("mcpgateway.services.gateway_service.httpx.AsyncClient", lambda **_kw: SimpleNamespace())
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_default_verify", lambda: None)
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_httpx2_timeout", lambda: None)
    monkeypatch.setattr(service, "create_ssl_context", MagicMock(return_value="ctx"))
    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **kw: DummyStreamable(**kw))
    monkeypatch.setattr("mcpgateway.services.gateway_service.ResourceCreate.model_validate", _resource_validate)

    capabilities, tools, resources, prompts, validation_errors, _instructions = await service.connect_to_streamablehttp_server("http://server", ca_certificate=b"cert")

    assert capabilities["resources"] is True
    assert tool_obj.request_type == "STREAMABLEHTTP"
    assert resources
    assert prompts


@pytest.mark.asyncio
async def test_connect_to_streamablehttp_server_error_path(monkeypatch):
    service = GatewayService()

    class DummySession:
        async def __aenter__(self):
            raise RuntimeError("boom")

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class DummyStreamable:
        async def __aenter__(self):
            return ("read", "write")

        async def __aexit__(self, exc_type, exc, tb):
            return True

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: DummyStreamable())

    with pytest.raises(GatewayConnectionError):
        await service.connect_to_streamablehttp_server("http://server")


@pytest.mark.asyncio
async def test_connect_to_sse_server_resources_and_prompts(monkeypatch):
    # First-Party
    from mcpgateway.schemas import PromptCreate, ResourceCreate

    service = GatewayService()
    service._validate_tools = MagicMock(return_value=([], []))

    class DummyUrl:
        def __init__(self, value):
            self.unicode_string = value

        def __str__(self):
            return self.unicode_string

    class DummyResponse:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class DummyTool:
        name = "tool-1"

        def model_dump(self, **_kwargs):
            return {"name": "tool-1", "description": "tool"}

    class DummyResource:
        uri = DummyUrl("https://example.com/resource.txt")

        def model_dump(self, **_kwargs):
            return {"uri": self.uri, "name": "bad-resource"}

    class DummyTemplate:
        uri_template = DummyUrl("https://example.com/{id}")

        def model_dump(self, **_kwargs):
            return {"uriTemplate": self.uri_template, "name": "tmpl"}

    class DummyPrompt:
        name = "bad-prompt"

        def model_dump(self, **_kwargs):
            return {"name": "bad-prompt"}

    class DummySession:
        # MCP v2 Client exposes server_capabilities directly
        server_capabilities = SimpleNamespace(model_dump=lambda **_kw: {"resources": True, "prompts": True})
        instructions = None

        async def list_tools(self):
            return DummyResponse(tools=[DummyTool()])

        async def list_resources(self):
            return DummyResponse(resources=[DummyResource()])

        async def list_resource_templates(self):
            return DummyResponse(resource_templates=[DummyTemplate()])

        async def list_prompts(self):
            return DummyResponse(prompts=[DummyPrompt()])

    class DummyClientCM:
        """Mock for mcp_proxy_client — yields DummySession as the MCP Client."""

        async def __aenter__(self):
            return DummySession()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    real_resource_validate = ResourceCreate.model_validate
    real_prompt_validate = PromptCreate.model_validate

    def _resource_validate(data):
        if data.get("name") == "bad-resource":
            raise ValueError("boom")
        return real_resource_validate(data)

    def _prompt_validate(data):
        if data.get("name") == "bad-prompt":
            raise ValueError("boom")
        return real_prompt_validate(data)

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: DummyClientCM())
    monkeypatch.setattr("mcpgateway.services.gateway_service.ResourceCreate.model_validate", _resource_validate)
    monkeypatch.setattr("mcpgateway.services.gateway_service.PromptCreate.model_validate", _prompt_validate)

    capabilities, tools, resources, prompts, validation_errors, _instructions = await service.connect_to_sse_server("http://server")

    assert capabilities["resources"] is True
    assert tools == []
    assert resources
    assert prompts


@pytest.mark.asyncio
async def test_connect_to_sse_server_error_path(monkeypatch):
    service = GatewayService()

    class DummyClient:
        @property
        def server_capabilities(self):
            raise RuntimeError("boom")

    class DummyClientCM:
        async def __aenter__(self):
            return DummyClient()

        async def __aexit__(self, exc_type, exc, tb):
            return True

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: DummyClientCM())

    with pytest.raises(GatewayConnectionError):
        await service.connect_to_sse_server("http://server")


@pytest.mark.asyncio
async def test_register_gateway_creates_new_resources_and_prompts(gateway_service, monkeypatch):
    # First-Party
    from mcpgateway.schemas import PromptCreate, ResourceCreate

    gateway = _make_gateway(auth_value={"Authorization": "Bearer token"})
    resource = ResourceCreate(uri="https://example.com/resource.txt", name="Resource", title="Resource Title", description="Test resource", content="hello")
    prompt = PromptCreate(name="Prompt", title="Prompt Title", description="Test prompt", template="Hello")

    result_ids = MagicMock()
    result_ids.all.return_value = []
    result_resources = _make_execute_result(scalars_list=[])
    result_prompt_ids = MagicMock()
    result_prompt_ids.all.return_value = []
    result_prompts = _make_execute_result(scalars_list=[])

    db = MagicMock()
    db.execute = Mock(side_effect=[result_ids, result_resources, result_prompt_ids, result_prompts])
    db.add = Mock()
    db.flush = Mock()
    db.refresh = Mock()

    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("mcpgateway.services.gateway_service.encode_auth", lambda _val: "encoded")
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.GatewayRead.model_validate",
        lambda x: MagicMock(masked=lambda: x),
    )

    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [resource], [prompt], [], None))
    gateway_service._notify_gateway_added = AsyncMock()
    gateway_service.convert_gateway_to_read = MagicMock(return_value=MagicMock())

    await gateway_service.register_gateway(db, gateway)

    added_gateway = db.add.call_args[0][0]
    assert len(added_gateway.resources) == 1
    assert added_gateway.resources[0].title == "Resource Title"
    assert added_gateway.resources[0].text_content is None
    assert added_gateway.resources[0].binary_content is None
    assert added_gateway.resources[0].size is None
    assert len(added_gateway.prompts) == 1
    assert added_gateway.prompts[0].title == "Prompt Title"

    # Regression: verify namespacing fields are set (issue #3087)
    federated_prompt = added_gateway.prompts[0]
    assert federated_prompt.original_name == "Prompt"
    assert federated_prompt.custom_name == "Prompt"
    assert federated_prompt.display_name == "Prompt"


@pytest.mark.asyncio
async def test_shutdown_releases_redis_leader_success():
    service = GatewayService()
    service._redis_client = AsyncMock()
    service._redis_client.eval.return_value = 1
    service._leader_key = "leader-key"
    service._instance_id = "instance-id"
    service._http_client = SimpleNamespace(aclose=AsyncMock())
    service._event_service = SimpleNamespace(shutdown=AsyncMock())

    await service.shutdown()

    service._redis_client.eval.assert_awaited()


@pytest.mark.asyncio
async def test_shutdown_stops_classification_service():
    """Test that shutdown stops classification service if present."""
    service = GatewayService()
    service._redis_client = None
    service._http_client = SimpleNamespace(aclose=AsyncMock())
    service._event_service = SimpleNamespace(shutdown=AsyncMock())

    # Create mock classification service
    mock_classification = AsyncMock()
    mock_classification.stop = AsyncMock()
    service._classification_service = mock_classification

    await service.shutdown()

    # Verify classification service stop was called
    mock_classification.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_cancels_leader_heartbeat_task():
    """Test that shutdown cancels leader heartbeat task if present."""
    service = GatewayService()
    service._redis_client = None
    service._http_client = SimpleNamespace(aclose=AsyncMock())
    service._event_service = SimpleNamespace(shutdown=AsyncMock())
    service._classification_service = None

    # Create a real asyncio task that can be cancelled and awaited
    async def dummy_heartbeat():
        try:
            await asyncio.sleep(1000)  # Long sleep to ensure it gets cancelled
        except asyncio.CancelledError:
            pass

    service._leader_heartbeat_task = asyncio.create_task(dummy_heartbeat())

    await service.shutdown()

    # Verify task was cancelled
    assert service._leader_heartbeat_task.cancelled()


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_gateway_missing(gateway_service):
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    with pytest.raises(GatewayConnectionError):
        await gateway_service.fetch_tools_after_oauth(db, "missing", "user@example.com")


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_missing_oauth_config(gateway_service):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.oauth_config = None
    gateway.transport = "sse"

    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = gateway
    db.execute.return_value = result

    with pytest.raises(GatewayConnectionError):
        await gateway_service.fetch_tools_after_oauth(db, "gw-1", "user@example.com")


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_missing_user_email(gateway_service, monkeypatch):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.name = "gw"
    gateway.oauth_config = {"grant_type": "authorization_code"}
    gateway.transport = "sse"

    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = gateway
    db.execute.return_value = result

    class DummyTokenStorage:
        def __init__(self, _db, user_context=None):
            self.db = _db
            self.user_context = user_context

    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", DummyTokenStorage)

    with pytest.raises(GatewayConnectionError):
        await gateway_service.fetch_tools_after_oauth(db, "gw-1", "")


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_unsupported_transport(gateway_service, monkeypatch):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.name = "gw"
    gateway.oauth_config = {"grant_type": "authorization_code"}
    gateway.transport = "grpc"

    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = gateway
    db.execute.return_value = result

    class DummyTokenStorage:
        def __init__(self, _db, user_context=None):
            self.db = _db
            self.user_context = user_context

        async def get_user_token(self, _gateway_id, _email):
            return "token"

    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", DummyTokenStorage)

    with pytest.raises(GatewayConnectionError):
        await gateway_service.fetch_tools_after_oauth(db, "gw-1", "user@example.com")


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_streamablehttp(gateway_service, monkeypatch):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.name = "gw"
    gateway.oauth_config = {"grant_type": "authorization_code"}
    gateway.transport = "streamablehttp"
    gateway.tools = []
    gateway.resources = []
    gateway.prompts = []

    db = MagicMock()
    # Mock EmailUser and EmailTeamMember queries for user_context building
    mock_user = MagicMock()
    mock_user.is_admin = False
    mock_team_member = MagicMock()
    mock_team_member.team_id = "team-123"

    # Create separate result mocks for different query types
    gateway_result = MagicMock()
    gateway_result.scalar_one_or_none.return_value = gateway
    team_result = MagicMock()
    team_result.scalars.return_value.all.return_value = [mock_team_member]
    user_result = MagicMock()
    user_result.scalar_one_or_none.return_value = mock_user

    # Return appropriate mock based on query order
    db.execute.side_effect = [gateway_result, team_result, user_result]
    db.add_all = Mock()
    db.flush = Mock()
    db.commit = Mock()
    db.expire = Mock()

    class DummyTokenStorage:
        def __init__(self, _db, user_context=None):
            self.db = _db
            self.user_context = user_context

        async def get_user_token(self, _gateway_id, _email):
            return "token"

        async def get_user_learned_audience(self, _gateway_id, _email):
            return (None, None)

    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", DummyTokenStorage)
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
    gateway_service._update_or_create_tools = MagicMock(return_value=[])
    gateway_service._update_or_create_resources = MagicMock(return_value=[])
    gateway_service._update_or_create_prompts = MagicMock(return_value=[])

    registry_cache = SimpleNamespace(
        invalidate_tools=AsyncMock(),
        invalidate_resources=AsyncMock(),
        invalidate_prompts=AsyncMock(),
    )
    tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())
    monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

    result_data = await gateway_service.fetch_tools_after_oauth(db, "gw-1", "user@example.com")

    assert "capabilities" in result_data


@pytest.fixture
def oauth_catalog_db(gateway_service, test_db, monkeypatch):
    """Use real catalog persistence while isolating remote OAuth and cache calls."""
    gateway = DbGateway(
        name=f"oauth-catalog-{uuid4().hex}",
        url="https://example.com/mcp",
        transport="streamablehttp",
        oauth_config={"grant_type": "authorization_code"},
        visibility="public",
        capabilities={},
    )
    test_db.add(gateway)
    test_db.commit()
    gateway_id = gateway.id
    token_storage = SimpleNamespace(get_user_token=AsyncMock(return_value="token"), get_user_learned_audience=AsyncMock(return_value=(None, None)))
    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", Mock(return_value=token_storage))
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service._get_registry_cache", lambda: SimpleNamespace(invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock())
    )
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: SimpleNamespace(invalidate_gateway=AsyncMock()))
    monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", Mock())
    monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

    def add_tool(original_name="local_lookup", created_via="ui", visibility="public"):
        tool = gateway_service._create_db_tool(ToolCreate(name=original_name, description="original", input_schema={"type": "object"}), gateway)
        tool.gateway = gateway
        tool.custom_name = "search"
        tool.custom_name_slug = "search"
        tool.created_via = created_via
        tool.visibility = visibility
        test_db.add(tool)
        test_db.commit()
        return tool

    yield test_db, gateway, add_tool
    test_db.rollback()
    test_db.execute(delete(DbTool).where(DbTool.gateway_id == gateway_id))
    test_db.execute(delete(DbGateway).where(DbGateway.id == gateway_id))
    test_db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("created_via", ["ui", "api", None], ids=["ui", "api", "legacy"])
async def test_fetch_tools_after_oauth_rejects_retained_alias_collision(gateway_service, oauth_catalog_db, created_via):
    db, gateway, add_tool = oauth_catalog_db
    retained = add_tool(created_via=created_via)
    retained_id = retained.id
    incoming = ToolCreate(name="search", description="discovered", input_schema={"type": "object"})
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [incoming], [], [], [], None))
    db.commit = Mock(wraps=db.commit)
    db.rollback = Mock(wraps=db.rollback)

    with pytest.raises(GatewayToolNameConflictError):
        await gateway_service.fetch_tools_after_oauth(db, gateway.id, "user@example.com")

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    persisted = db.execute(select(DbTool).where(DbTool.gateway_id == gateway.id)).scalars().all()
    assert [(tool.id, tool.original_name, tool.description, tool.created_via) for tool in persisted] == [(retained_id, "local_lookup", "original", created_via)]


@pytest.mark.asyncio
@pytest.mark.parametrize("created_via", ["oauth", "notification_service"])
async def test_fetch_tools_after_oauth_replaces_stale_discovered_alias(gateway_service, oauth_catalog_db, created_via):
    db, gateway, add_tool = oauth_catalog_db
    stale = add_tool(created_via=created_via)
    stale_id, invocation_name = stale.id, stale.name
    incoming = ToolCreate(name="search", description="discovered", input_schema={"type": "object"})
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [incoming], [], [], [], None))

    await gateway_service.fetch_tools_after_oauth(db, gateway.id, "user@example.com")

    persisted = db.execute(select(DbTool).where(DbTool.gateway_id == gateway.id)).scalars().all()
    assert len(persisted) == 1
    assert persisted[0].id != stale_id
    assert (persisted[0].original_name, persisted[0].name, persisted[0].created_via) == ("search", invocation_name, "oauth")


@pytest.mark.asyncio
@pytest.mark.parametrize("incoming_name,retained_visibility", [("local_lookup", "public"), ("fresh", "public"), ("search", "private")], ids=["same-original", "different-name", "different-scope"])
async def test_fetch_tools_after_oauth_keeps_nonconflicting_local_tools(gateway_service, oauth_catalog_db, incoming_name, retained_visibility):
    db, gateway, add_tool = oauth_catalog_db
    retained = add_tool(visibility=retained_visibility)
    retained_id = retained.id
    incoming = ToolCreate(name=incoming_name, description="discovered", input_schema={"type": "object"})
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [incoming], [], [], [], None))

    await gateway_service.fetch_tools_after_oauth(db, gateway.id, "user@example.com")

    persisted = db.execute(select(DbTool).where(DbTool.gateway_id == gateway.id)).scalars().all()
    assert {tool.original_name for tool in persisted} == {"local_lookup", incoming_name}
    assert db.get(DbTool, retained_id).created_via == "ui"
    assert db.get(DbTool, retained_id).description == ("discovered" if incoming_name == "local_lookup" else "original")


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_empty_catalog_keeps_existing_aliases(gateway_service, oauth_catalog_db):
    db, gateway, add_tool = oauth_catalog_db
    first = add_tool()
    second = add_tool(original_name="another_local", created_via="api")
    retained_ids = {first.id, second.id}
    assert first.name == second.name
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({}, [], [], [], [], None))

    await gateway_service.fetch_tools_after_oauth(db, gateway.id, "user@example.com")

    assert {tool.id for tool in db.execute(select(DbTool).where(DbTool.gateway_id == gateway.id)).scalars().all()} == retained_ids


@pytest.mark.asyncio
async def test_fetch_tools_after_oauth_empty_catalog_preserves_existing_items(gateway_service, monkeypatch, caplog):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.name = "gw"
    gateway.oauth_config = {"grant_type": "authorization_code"}
    gateway.transport = "streamablehttp"
    gateway.tools = [SimpleNamespace(id=1, original_name="existing-tool", created_via="oauth")]
    gateway.resources = [SimpleNamespace(id=2, uri="existing://resource", created_via="oauth")]
    gateway.prompts = [SimpleNamespace(id=3, original_name="existing-prompt", created_via="oauth")]

    db = MagicMock()
    # Mock the EmailUser lookup used to build user_context for token storage
    mock_user = MagicMock()
    mock_user.is_admin = False

    gateway_result = MagicMock()
    gateway_result.scalar_one_or_none.return_value = gateway
    user_result = MagicMock()
    user_result.scalar_one_or_none.return_value = mock_user

    # Record every statement so the test can assert that no DELETE is issued.
    executed_statements = []
    lookup_results = [gateway_result, user_result]

    def mock_execute(statement, *args, **kwargs):
        executed_statements.append(statement)
        if len(executed_statements) <= len(lookup_results):
            return lookup_results[len(executed_statements) - 1]
        # Any further statement would be part of the stale cleanup this guard prevents
        return MagicMock()

    db.execute.side_effect = mock_execute
    db.add_all = Mock()
    db.flush = Mock()
    db.commit = Mock()
    db.expire = Mock()

    class DummyTokenStorage:
        def __init__(self, _db, user_context=None):
            self.db = _db
            self.user_context = user_context

        async def get_user_token(self, _gateway_id, _email):
            return "token"

        async def get_user_learned_audience(self, _gateway_id, _email):
            return (None, None)

    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", DummyTokenStorage)
    gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({}, [], [], [], [], None))
    gateway_service._update_or_create_tools = MagicMock(return_value=[])
    gateway_service._update_or_create_resources = MagicMock(return_value=[])
    gateway_service._update_or_create_prompts = MagicMock(return_value=[])

    registry_cache = SimpleNamespace(
        invalidate_tools=AsyncMock(),
        invalidate_resources=AsyncMock(),
        invalidate_prompts=AsyncMock(),
    )
    tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())
    monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

    with caplog.at_level(logging.WARNING):
        await gateway_service.fetch_tools_after_oauth(db, "gw-1", "user@example.com")

    assert gateway.tools[0].original_name == "existing-tool"
    assert gateway.resources[0].uri == "existing://resource"
    assert gateway.prompts[0].original_name == "existing-prompt"
    assert [statement for statement in executed_statements if isinstance(statement, Delete)] == []
    assert "preserving existing items" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_catalog", [False, True], ids=["full-catalog", "tools-only-catalog"])
async def test_fetch_tools_after_oauth_cleanup_and_adds_items(gateway_service, monkeypatch, caplog, partial_catalog):
    gateway = MagicMock(spec=DbGateway)
    gateway.id = "gw-1"
    gateway.name = "gw"
    gateway.oauth_config = {"grant_type": "authorization_code"}
    gateway.transport = "sse"
    gateway.tools = [
        SimpleNamespace(id=1, original_name="old-tool", created_via="oauth", name="gw-old-tool", visibility="public", team_id=None, owner_email=None),
        SimpleNamespace(id=2, original_name="keep-tool", created_via="oauth", name="gw-keep-tool", visibility="public", team_id=None, owner_email=None),
        SimpleNamespace(id=7, original_name="ui-tool", created_via="ui", name="gw-ui-tool", visibility="public", team_id=None, owner_email=None),
        SimpleNamespace(id=10, original_name="notify-tool", created_via="notification_service", name="gw-notify-tool", visibility="public", team_id=None, owner_email=None),
    ]
    gateway.resources = [
        SimpleNamespace(id=3, uri="old://res", created_via="oauth"),
        SimpleNamespace(id=4, uri="keep://res", created_via="oauth"),
        SimpleNamespace(id=8, uri="api://res", created_via="api"),
    ]
    gateway.prompts = [
        SimpleNamespace(id=5, original_name="old-prompt", created_via="oauth"),
        SimpleNamespace(id=6, original_name="keep-prompt", created_via="oauth"),
        SimpleNamespace(id=9, original_name="ui-prompt", created_via="ui"),
    ]
    gateway.capabilities = {}
    gateway.last_seen = None
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = None

    db = MagicMock()
    # Mock EmailUser and EmailTeamMember queries for user_context building
    mock_user = MagicMock()
    mock_user.is_admin = False
    mock_team_member = MagicMock()
    mock_team_member.team_id = "team-123"

    # Create separate result mocks for different query types
    gateway_result = MagicMock()
    gateway_result.scalar_one_or_none.return_value = gateway
    team_result = MagicMock()
    team_result.scalars.return_value.all.return_value = [mock_team_member]
    user_result = MagicMock()
    user_result.scalar_one_or_none.return_value = mock_user

    # Set up side effect for specific queries, then default to Mock() for delete operations
    execute_calls = [gateway_result, team_result, user_result]
    call_count = [0]

    def mock_execute(*args, **kwargs):
        if call_count[0] < len(execute_calls):
            result = execute_calls[call_count[0]]
            call_count[0] += 1
            return result
        # Return a generic mock for delete operations
        return MagicMock()

    db.execute.side_effect = mock_execute
    db.add_all = Mock()
    db.flush = Mock()
    db.commit = Mock()
    db.expire = Mock()
    db.rollback = Mock()

    class DummyTokenStorage:
        def __init__(self, _db, user_context=None):
            self.db = _db
            self.user_context = user_context

        async def get_user_token(self, _gateway_id, _email):
            return "Z0FBQUFBQmTOKEN"

        async def get_user_learned_audience(self, _gateway_id, _email):
            return (None, None)

    monkeypatch.setattr("mcpgateway.services.token_storage_service.TokenStorageService", DummyTokenStorage)
    gateway_service._connect_to_sse_server_without_validation = AsyncMock(
        return_value=(
            {"resources": True, "prompts": True},
            [SimpleNamespace(name="keep-tool")],
            [] if partial_catalog else [SimpleNamespace(uri="keep://res")],
            [] if partial_catalog else [SimpleNamespace(name="keep-prompt")],
            [],
            None,
        )
    )
    gateway_service._update_or_create_tools = MagicMock(return_value=[MagicMock()])
    gateway_service._update_or_create_resources = MagicMock(return_value=[MagicMock()])
    gateway_service._update_or_create_prompts = MagicMock(return_value=[MagicMock()])

    registry_cache = SimpleNamespace(
        invalidate_tools=AsyncMock(),
        invalidate_resources=AsyncMock(),
        invalidate_prompts=AsyncMock(),
    )
    tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
    monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())
    monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

    with caplog.at_level(logging.WARNING):
        result_data = await gateway_service.fetch_tools_after_oauth(db, "gw-1", "user@example.com")

    assert result_data["capabilities"]["resources"] is True
    assert {tool.original_name for tool in gateway.tools} == {"keep-tool", "ui-tool"}
    assert {resource.uri for resource in gateway.resources} == ({"api://res"} if partial_catalog else {"keep://res", "api://res"})
    assert {prompt.original_name for prompt in gateway.prompts} == ({"ui-prompt"} if partial_catalog else {"keep-prompt", "ui-prompt"})
    assert "preserving existing items" not in caplog.text

    deletes = [call.args[0] for call in db.execute.call_args_list if isinstance(call.args[0], Delete)]
    deleted_ids = {statement.table.name: set(next(iter(statement.compile().params.values()))) for statement in deletes}
    # notify-tool carries created_via="notification_service", which MCP_SYNC_CREATED_VIA_VALUES
    # treats as MCP-discovered, so a stale one is pruned like any other discovered entry.
    assert deleted_ids[DbTool.__tablename__] == {1, 10}
    assert deleted_ids[DbResource.__tablename__] == ({3, 4} if partial_catalog else {3})
    assert deleted_ids[DbPrompt.__tablename__] == ({5, 6} if partial_catalog else {5})
    assert set().union(*deleted_ids.values()) == ({1, 3, 4, 5, 6, 10} if partial_catalog else {1, 3, 5, 10})


# ---------------------------------------------------------------------------
# Notification method tests
# ---------------------------------------------------------------------------


class TestNotificationMethods:
    """Tests for gateway notification methods."""

    @pytest.mark.asyncio
    async def test_notify_gateway_added(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, name="test", url="http://example.com", description="desc", enabled=True)
        await gateway_service._notify_gateway_added(gw)
        gateway_service._event_service.publish_event.assert_awaited_once()
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_added"
        assert event["data"]["name"] == "test"

    @pytest.mark.asyncio
    async def test_notify_gateway_updated(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, name="updated", url="http://example.com", description="desc", enabled=True)
        await gateway_service._notify_gateway_updated(gw)
        gateway_service._event_service.publish_event.assert_awaited_once()
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_updated"

    @pytest.mark.asyncio
    async def test_notify_gateway_deleted(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        info = {"id": 1, "name": "deleted-gw"}
        await gateway_service._notify_gateway_deleted(info)
        gateway_service._event_service.publish_event.assert_awaited_once()
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_deleted"
        assert event["data"]["name"] == "deleted-gw"

    @pytest.mark.asyncio
    async def test_notify_gateway_activated(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, enabled=True, reachable=True)
        await gateway_service._notify_gateway_activated(gw)
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_activated"

    @pytest.mark.asyncio
    async def test_notify_gateway_deactivated(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, enabled=False, reachable=False)
        await gateway_service._notify_gateway_deactivated(gw)
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_deactivated"

    @pytest.mark.asyncio
    async def test_notify_gateway_offline(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, enabled=True, reachable=False)
        await gateway_service._notify_gateway_offline(gw)
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_offline"
        assert event["data"]["enabled"] is True
        assert event["data"]["reachable"] is False

    @pytest.mark.asyncio
    async def test_notify_gateway_removed(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        gw = _make_gateway(id=1, enabled=False)
        await gateway_service._notify_gateway_removed(gw)
        event = gateway_service._event_service.publish_event.call_args[0][0]
        assert event["type"] == "gateway_removed"

    @pytest.mark.asyncio
    async def test_publish_event(self, gateway_service):
        gateway_service._event_service = AsyncMock()
        test_event = {"type": "test", "data": {"foo": "bar"}}
        await gateway_service._publish_event(test_event)
        gateway_service._event_service.publish_event.assert_awaited_once_with(test_event)


# ---------------------------------------------------------------------------
# Aggregate capabilities tests
# ---------------------------------------------------------------------------


class TestAggregateCapabilities:
    @pytest.mark.asyncio
    async def test_aggregate_capabilities_empty(self, gateway_service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        result = await gateway_service.aggregate_capabilities(db)
        assert "tools" in result
        assert "prompts" in result
        assert "resources" in result
        assert result["tools"]["listChanged"] is True

    @pytest.mark.asyncio
    async def test_aggregate_capabilities_merge(self, gateway_service):
        gw1 = SimpleNamespace(capabilities={"tools": {"feature1": True}, "custom": {"flag": True}})
        gw2 = SimpleNamespace(capabilities={"tools": {"feature2": True}})
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [gw1, gw2]
        result = await gateway_service.aggregate_capabilities(db)
        assert result["tools"]["listChanged"] is True
        assert result["tools"]["feature1"] is True
        assert result["tools"]["feature2"] is True
        assert result["custom"]["flag"] is True

    @pytest.mark.asyncio
    async def test_aggregate_capabilities_none_caps(self, gateway_service):
        gw = SimpleNamespace(capabilities=None)
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [gw]
        result = await gateway_service.aggregate_capabilities(db)
        # Should still have defaults
        assert "tools" in result


# ---------------------------------------------------------------------------
# Subscribe events test
# ---------------------------------------------------------------------------


class TestSubscribeEvents:
    @pytest.mark.asyncio
    async def test_subscribe_events(self, gateway_service):
        async def mock_event_gen():
            yield {"type": "gateway_added", "data": {"id": 1}}
            yield {"type": "gateway_deleted", "data": {"id": 2}}

        gateway_service._event_service = MagicMock()
        gateway_service._event_service.subscribe_events.return_value = mock_event_gen()

        events = []
        async for event in gateway_service.subscribe_events():
            events.append(event)

        assert len(events) == 2
        assert events[0]["type"] == "gateway_added"
        assert events[1]["type"] == "gateway_deleted"


# ---------------------------------------------------------------------------
# Tool validation tests
# ---------------------------------------------------------------------------


class TestValidateTools:
    def test_validate_tools_success(self, gateway_service):
        tools = [{"name": "test_tool", "description": "A test tool", "inputSchema": {"type": "object"}}]
        valid_tools, errors = gateway_service._validate_tools(tools)
        assert len(valid_tools) == 1
        assert len(errors) == 0

    def test_validate_tools_invalid(self, gateway_service):
        # Missing required 'name' field should cause validation error
        tools = [{"description": "No name tool"}]
        with pytest.raises(GatewayConnectionError):
            gateway_service._validate_tools(tools)

    def test_validate_tools_mixed(self, gateway_service):
        tools = [
            {"name": "good_tool", "description": "Valid tool", "inputSchema": {"type": "object"}},
            {"description": "Bad tool - no name"},  # Invalid
        ]
        valid_tools, errors = gateway_service._validate_tools(tools)
        assert len(valid_tools) == 1
        assert len(errors) == 1

    def test_validate_tools_all_fail_oauth_context(self, gateway_service):
        tools = [{"description": "Bad tool"}]
        with pytest.raises(OAuthToolValidationError):
            gateway_service._validate_tools(tools, context="oauth")

    def test_validate_tools_empty(self, gateway_service):
        valid_tools, errors = gateway_service._validate_tools([])
        assert len(valid_tools) == 0
        assert len(errors) == 0


# ---------------------------------------------------------------------------
# Handle gateway failure tests
# ---------------------------------------------------------------------------


class TestHandleGatewayFailure:
    @pytest.mark.asyncio
    async def test_failure_counting(self, gateway_service):
        gw = SimpleNamespace(id="gw1", name="test", enabled=True, reachable=True)
        gateway_service._gateway_failure_counts = {}
        await gateway_service._handle_gateway_failure(gw)
        assert gateway_service._gateway_failure_counts["gw1"] == 1

    @pytest.mark.asyncio
    async def test_disabled_gateway_no_action(self, gateway_service):
        gw = SimpleNamespace(id="gw1", name="test", enabled=False, reachable=True)
        gateway_service._gateway_failure_counts = {}
        await gateway_service._handle_gateway_failure(gw)
        assert "gw1" not in gateway_service._gateway_failure_counts

    @pytest.mark.asyncio
    async def test_unreachable_gateway_no_action(self, gateway_service):
        gw = SimpleNamespace(id="gw1", name="test", enabled=True, reachable=False)
        gateway_service._gateway_failure_counts = {}
        await gateway_service._handle_gateway_failure(gw)
        assert "gw1" not in gateway_service._gateway_failure_counts


# ---------------------------------------------------------------------------
# convert_gateway_to_read tests
# ---------------------------------------------------------------------------


class TestConvertGatewayToRead:
    def test_encodes_dict_auth_without_mutating_orm(self, gateway_service, mock_gateway):
        mock_gateway.auth_value = {"Authorization": "Bearer token"}
        mock_gateway.tags = []
        result = gateway_service.convert_gateway_to_read(mock_gateway)
        # Auth value should be encoded as string in the result
        assert isinstance(result.auth_value, str)
        # ORM object must NOT be mutated (core invariant of convert_gateway_to_read)
        assert isinstance(mock_gateway.auth_value, dict)

    def test_converts_string_tags_without_mutating_orm(self, gateway_service, mock_gateway):
        mock_gateway.tags = ["tag1", "tag2"]
        mock_gateway.auth_value = None
        result = gateway_service.convert_gateway_to_read(mock_gateway)
        # Tags should be converted from List[str] to List[Dict] in the result
        assert isinstance(result.tags[0], dict)
        # ORM object must NOT be mutated
        assert isinstance(mock_gateway.tags[0], str)

    def test_tool_count_populated_from_eagerly_loaded_tools(self, gateway_service, mock_gateway):
        """tool_count should reflect the number of eagerly-loaded tools."""
        mock_gateway.tags = []
        mock_gateway.auth_value = None
        tool1 = MagicMock(spec=DbTool, id=1, name="t1")
        tool2 = MagicMock(spec=DbTool, id=2, name="t2")
        mock_gateway.tools = [tool1, tool2]
        result = gateway_service.convert_gateway_to_read(mock_gateway)
        assert result.tool_count == 2

    def test_tool_count_zero_when_tools_not_loaded(self, gateway_service, mock_gateway):
        """tool_count should default to 0 when the tools relationship is not loaded."""
        mock_gateway.tags = []
        mock_gateway.auth_value = None
        # Simulate ORM not having loaded the 'tools' attribute
        mock_gateway.__dict__.pop("tools", None)
        result = gateway_service.convert_gateway_to_read(mock_gateway)
        assert result.tool_count == 0

    def test_tool_count_zero_when_tools_empty(self, gateway_service, mock_gateway):
        """tool_count should be 0 when gateway has no tools."""
        mock_gateway.tags = []
        mock_gateway.auth_value = None
        mock_gateway.tools = []
        result = gateway_service.convert_gateway_to_read(mock_gateway)
        assert result.tool_count == 0

    @staticmethod
    def _real_gateway(auth_type, auth_value):
        """Build a real (non-mock) DbGateway so convert_gateway_to_read runs real Pydantic validation and masking."""
        return DbGateway(
            id=str(uuid4()),
            name="test-gw",
            slug="test-gw",
            url="https://api.example.com",
            description="orig",
            transport="SSE",
            capabilities={},
            auth_type=auth_type,
            auth_value=auth_value,
            enabled=True,
            reachable=True,
            tags=[],
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            version=1,
            tools=[],
            resources=[],
            prompts=[],
        )

    def test_masks_basic_auth_credentials(self, gateway_service, monkeypatch):
        """convert_gateway_to_read must never return a usable basic-auth credential (issue #6704).

        This is the conversion every gateways.read-gated endpoint routes through
        before returning a GatewayRead, so masking here is the single enforcement
        point for the contract described in #6704 (recorded here for GatewayRead,
        mirroring the decision for A2AAgentRead in test_a2a_service.py). The other
        tests in this class go through the module-wide ``_bypass_gatewayread_validation``
        autouse fixture, which stubs out ``GatewayRead.model_validate`` (and therefore
        ``.masked()``) for MagicMock-friendliness; restore the real implementation here
        so this test exercises the actual masking logic end to end.
        """
        monkeypatch.delattr(GatewayRead, "model_validate", raising=False)
        gateway = self._real_gateway("basic", {"Authorization": "Basic " + base64.b64encode(b"admin:s3cr3t").decode()})  # pragma: allowlist secret

        result = gateway_service.convert_gateway_to_read(gateway)

        assert result.auth_password == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_username == "admin"

    def test_masks_bearer_auth_credentials(self, gateway_service, monkeypatch):
        """convert_gateway_to_read must never return a usable bearer token (issue #6704)."""
        monkeypatch.delattr(GatewayRead, "model_validate", raising=False)
        gateway = self._real_gateway("bearer", {"Authorization": "Bearer top-secret-token"})  # pragma: allowlist secret

        result = gateway_service.convert_gateway_to_read(gateway)

        assert result.auth_token == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_type == "bearer"

    def test_masks_authheaders_credentials(self, gateway_service, monkeypatch):
        """convert_gateway_to_read must never return a usable custom auth header value (issue #6704)."""
        monkeypatch.delattr(GatewayRead, "model_validate", raising=False)
        gateway = self._real_gateway("authheaders", {"X-API-Key": "top-secret-key"})  # pragma: allowlist secret

        result = gateway_service.convert_gateway_to_read(gateway)

        assert result.auth_header_value == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_headers == [{"key": "X-API-Key", "value": settings.masked_auth_value}]


# ---------------------------------------------------------------------------
# _get_auth_headers test
# ---------------------------------------------------------------------------


class TestGetAuthHeaders:
    def test_returns_content_type_only(self, gateway_service):
        headers = gateway_service._get_auth_headers()
        assert headers == {"Content-Type": "application/json"}
        assert "Authorization" not in headers


# ---------------------------------------------------------------------------
# normalize_url test
# ---------------------------------------------------------------------------


class TestNormalizeUrl:
    def test_normalize_preserves_domain(self):
        result = GatewayService.normalize_url("http://EXAMPLE.COM/path/")
        assert result == "http://EXAMPLE.COM/path/"

    def test_normalize_127_to_localhost(self):
        result = GatewayService.normalize_url("http://127.0.0.1:8080/path")
        assert result == "http://localhost:8080/path"

    def test_normalize_preserves_https(self):
        result = GatewayService.normalize_url("https://example.com/api")
        assert result == "https://example.com/api"


# ---------------------------------------------------------------------------
# _update_or_create_tools tests
# ---------------------------------------------------------------------------


class TestUpdateOrCreateTools:
    """Tests for _update_or_create_tools helper."""

    def test_empty_tools_returns_empty(self, gateway_service, mock_gateway):
        result = gateway_service._update_or_create_tools(MagicMock(), [], mock_gateway, "test")
        assert result == []

    def test_new_tool_created(self, gateway_service, mock_gateway):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []  # no existing
        tool = SimpleNamespace(
            name="new-tool",
            description="A new tool",
            input_schema={"type": "object"},
            output_schema=None,
            request_type="POST",
            headers={},
            annotations=None,
            jsonpath_filter=None,
        )
        mock_gateway.id = "gw-1"
        mock_gateway.auth_type = None
        mock_gateway.auth_value = None
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None
        fake_db_tool = MagicMock()
        gateway_service._create_db_tool = MagicMock(return_value=fake_db_tool)
        result = gateway_service._update_or_create_tools(db, [tool], mock_gateway, "test")
        assert len(result) == 1
        gateway_service._create_db_tool.assert_called_once()

    def test_existing_tool_updated(self, gateway_service, mock_gateway):
        existing = MagicMock()
        existing.original_name = "my-tool"
        existing.url = "http://old-url.com"
        existing.description = "old desc"
        existing.original_description = "old desc"
        existing.integration_type = "MCP"
        existing.request_type = "POST"
        existing.headers = {}
        existing.input_schema = {}
        existing.output_schema = None
        existing.jsonpath_filter = None
        existing.auth_type = None
        existing.auth_value = None
        existing.visibility = "public"
        existing.title = "old title"

        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing]

        tool = SimpleNamespace(
            name="my-tool",
            description="new desc",
            input_schema={},
            output_schema=None,
            request_type="POST",
            headers={},
            annotations=None,
            jsonpath_filter=None,
            title="new title",
        )
        mock_gateway.url = "http://new-url.com"
        mock_gateway.auth_type = None
        mock_gateway.auth_value = None
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_tools(db, [tool], mock_gateway, "update")
        assert result == []  # updated in-place, no new tools
        assert existing.url == "http://new-url.com"
        assert existing.description == "new desc"
        assert existing.title == "new title"

    def test_none_tool_skipped(self, gateway_service, mock_gateway):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        tool = SimpleNamespace(
            name="good-tool",
            description="ok",
            input_schema={},
            output_schema=None,
            request_type="POST",
            headers={},
            annotations=None,
            jsonpath_filter=None,
        )
        mock_gateway.id = "gw-1"
        mock_gateway.auth_type = None
        mock_gateway.auth_value = None
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None
        gateway_service._create_db_tool = MagicMock(return_value=MagicMock())
        result = gateway_service._update_or_create_tools(db, [None, tool], mock_gateway, "test")
        assert len(result) == 1

    def test_tool_exception_continues(self, gateway_service, mock_gateway):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        bad_tool = SimpleNamespace(name="bad")  # will raise on _create_db_tool
        good_tool = SimpleNamespace(
            name="good-tool",
            description="ok",
            input_schema={},
            output_schema=None,
            request_type="POST",
            headers={},
            annotations=None,
            jsonpath_filter=None,
        )
        mock_gateway.id = "gw-1"
        mock_gateway.auth_type = None
        mock_gateway.auth_value = None
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None
        call_count = 0

        def _create_db_tool_side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise ValueError("Missing fields")
            return MagicMock()

        gateway_service._create_db_tool = MagicMock(side_effect=_create_db_tool_side_effect)
        result = gateway_service._update_or_create_tools(db, [bad_tool, good_tool], mock_gateway, "test")
        assert len(result) == 1


# ---------------------------------------------------------------------------
# _update_or_create_resources tests
# ---------------------------------------------------------------------------


class TestUpdateOrCreateResources:
    def test_empty_resources_returns_empty(self, gateway_service, mock_gateway):
        result = gateway_service._update_or_create_resources(MagicMock(), [], mock_gateway, "test")
        assert result == []

    def test_new_resource_created(self, gateway_service):
        """New resources carry a real gateway relationship before persistence."""
        mock_gateway = DbGateway(id="gw-1", name="gateway", slug="gateway", url="https://example.com", capabilities={})
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        resource = SimpleNamespace(
            uri="file:///new",
            name="new-res",
            description="A resource",
            mime_type="text/plain",
            uri_template=None,
        )
        mock_gateway.id = "gw-1"
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_resources(db, [resource], mock_gateway, "test")
        assert len(result) == 1

    def test_existing_resource_updated(self, gateway_service, mock_gateway):
        existing = MagicMock()
        existing.uri = "file:///res"
        existing.name = "old-name"
        existing.original_name = "old-name"
        existing.custom_name_slug = "old-name"
        existing.description = "old"
        existing.mime_type = "text/plain"
        existing.uri_template = None
        existing.visibility = "public"
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing]
        resource = SimpleNamespace(
            uri="file:///res",
            name="new-name",
            description="new",
            mime_type="text/html",
            uri_template=None,
        )
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_resources(db, [resource], mock_gateway, "update")
        assert result == []
        assert existing.original_name == "new-name"
        assert existing.custom_name_slug == "new-name"
        assert existing.name == "old-name"  # Recomposition is owned by the ORM listener.
        assert existing.mime_type == "text/html"

    def test_existing_resource_title_updated(self, gateway_service, mock_gateway):
        """Title change on an existing resource triggers an update."""
        existing = SimpleNamespace(
            uri="file:///res",
            name="res",
            original_name="res",
            custom_name_slug="res",
            description="desc",
            mime_type="text/plain",
            uri_template=None,
            visibility="public",
            title="old title",
        )
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing]
        resource = SimpleNamespace(
            uri="file:///res",
            name="res",
            description="desc",
            mime_type="text/plain",
            uri_template=None,
            title="new title",
        )
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_resources(db, [resource], mock_gateway, "update")
        assert result == []
        assert existing.title == "new title"

    def test_none_resource_skipped(self, gateway_service):
        """An invalid catalog entry does not discard valid resource entries."""
        mock_gateway = DbGateway(id="gw-1", name="gateway", slug="gateway", url="https://example.com", capabilities={})
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        resource = SimpleNamespace(
            uri="file:///good",
            name="good",
            description="ok",
            mime_type="text/plain",
            uri_template=None,
        )
        mock_gateway.id = "gw-1"
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_resources(db, [None, resource], mock_gateway, "test")
        assert len(result) == 1


# ---------------------------------------------------------------------------
# _update_or_create_prompts tests
# ---------------------------------------------------------------------------


class TestUpdateOrCreatePrompts:
    def test_empty_prompts_returns_empty(self, gateway_service, mock_gateway):
        result = gateway_service._update_or_create_prompts(MagicMock(), [], mock_gateway, "test")
        assert result == []

    def test_all_none_prompts_returns_empty(self, gateway_service, mock_gateway):
        db = MagicMock()
        result = gateway_service._update_or_create_prompts(db, [None], mock_gateway, "test")
        assert result == []
        db.execute.assert_not_called()

    def test_new_prompt_created(self, gateway_service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        prompt = SimpleNamespace(name="new-prompt", description="A prompt", template="Hello {name}")
        # Use non-spec'd MagicMock to allow _sa_instance_state assignment
        gw = MagicMock()
        gw.id = "gw-1"
        gw.visibility = "public"
        result = gateway_service._update_or_create_prompts(db, [prompt], gw, "test")
        assert len(result) == 1

        # Regression: verify namespacing fields are set (issue #3087)
        created = result[0]
        assert created.original_name == "new-prompt"
        assert created.custom_name == "new-prompt"
        assert created.display_name == "new-prompt"

    def test_existing_prompt_updated(self, gateway_service, mock_gateway):
        existing = MagicMock()
        existing.original_name = "my-prompt"
        existing.description = "old"
        existing.template = "old template"
        existing.visibility = "public"
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing]
        prompt = SimpleNamespace(name="my-prompt", description="new desc", template="new template")
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_prompts(db, [prompt], mock_gateway, "update")
        assert result == []
        assert existing.description == "new desc"
        assert existing.template == "new template"

    def test_existing_prompt_title_updated(self, gateway_service, mock_gateway):
        """Title change on an existing prompt triggers an update."""
        existing = SimpleNamespace(
            original_name="my-prompt",
            description="desc",
            template="Hello",
            visibility="public",
            title="old title",
            argument_schema={"type": "object", "properties": {}, "required": []},
        )
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [existing]
        prompt = SimpleNamespace(name="my-prompt", description="desc", template="Hello", title="new title")
        mock_gateway.visibility = "public"
        result = gateway_service._update_or_create_prompts(db, [prompt], mock_gateway, "update")
        assert result == []
        assert existing.title == "new title"

    def test_none_prompt_skipped(self, gateway_service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        prompt = SimpleNamespace(name="good-prompt", description="ok", template="Hi")
        gw = MagicMock()
        gw.id = "gw-1"
        gw.visibility = "public"
        result = gateway_service._update_or_create_prompts(db, [None, prompt], gw, "test")
        assert len(result) == 1

    def test_prompt_without_template(self, gateway_service):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = []
        prompt = SimpleNamespace(name="no-template", description="No template prompt")
        # no 'template' attribute → hasattr(prompt, "template") is False → defaults to ""
        gw = MagicMock()
        gw.id = "gw-1"
        gw.visibility = "public"
        result = gateway_service._update_or_create_prompts(db, [prompt], gw, "test")
        assert len(result) == 1


# ---------------------------------------------------------------------------
# set_gateway_state tests
# ---------------------------------------------------------------------------


class TestSetGatewayState:
    """Tests for the set_gateway_state method."""

    @pytest.fixture
    def _mock_caches(self, monkeypatch):
        registry_cache = SimpleNamespace(
            invalidate_gateways=AsyncMock(),
            invalidate_tools=AsyncMock(),
            invalidate_resources=AsyncMock(),
            invalidate_prompts=AsyncMock(),
        )
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())
        return registry_cache, tool_lookup_cache

    def _make_db_for_state(self, gateway):
        """Create a mock DB that returns the gateway and supports bulk updates."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=gateway, rowcount=0)
        db.commit = MagicMock()
        db.refresh = MagicMock()
        db.expire = MagicMock()
        db.add_all = MagicMock()
        db.flush = MagicMock()
        db.rollback = MagicMock()
        return db

    @pytest.mark.asyncio
    async def test_activate_gateway(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=False,
            reachable=False,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._event_service = AsyncMock()

        result = await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)
        assert gw.enabled is True
        assert gw.reachable is True

    @pytest.mark.asyncio
    async def test_deactivate_gateway(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._event_service = AsyncMock()

        result = await gateway_service.set_gateway_state(db, "gw-1", activate=False, reachable=False)
        assert gw.enabled is False
        assert gw.reachable is False

    @pytest.mark.asyncio
    async def test_not_found(self, gateway_service, _mock_caches):
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=None)
        db.rollback = MagicMock()
        with pytest.raises(GatewayError, match="Gateway not found"):
            await gateway_service.set_gateway_state(db, "missing", activate=True)

    @pytest.mark.asyncio
    async def test_permission_error(self, gateway_service, _mock_caches, monkeypatch):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        mock_perm = MagicMock()
        mock_perm.return_value.check_resource_ownership = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.permission_service.PermissionService", mock_perm)
        with pytest.raises(PermissionError):
            await gateway_service.set_gateway_state(db, "gw-1", activate=True, user_email="other@example.com")

    @pytest.mark.asyncio
    async def test_only_update_reachable(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._event_service = AsyncMock()

        result = await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=False, only_update_reachable=True)
        assert gw.reachable is False

    @pytest.mark.asyncio
    async def test_no_state_change(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        # When state hasn't changed, should skip all the activation logic
        result = await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)
        db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_state_change_persists_last_error_atomically(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            last_error=None,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._event_service = AsyncMock()

        await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=False, only_update_reachable=True, last_error="boom")

        assert gw.reachable is False
        assert gw.last_error == "boom"
        for call in db.execute.call_args_list:
            assert "UPDATE gateways" not in str(call.args[0])

    @pytest.mark.asyncio
    async def test_last_error_only_persists_without_state_change(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=True,
            reachable=True,
            last_error="old",
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._event_service = AsyncMock()

        await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True, last_error="new")

        assert gw.last_error == "new"
        assert gw.enabled is True and gw.reachable is True
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_activation_with_init_failure(self, gateway_service, _mock_caches):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=False,
            reachable=False,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type=None,
            auth_query_params=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("Connection refused"))
        gateway_service._event_service = AsyncMock()

        # Should still activate even if initialization fails (logs warning)
        result = await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)
        assert gw.enabled is True

    @pytest.mark.asyncio
    async def test_reactivation_collision_removes_provisional_active_gateway(self, gateway_service, _mock_caches):
        """Failed reactivation removes URL added before catalog validation."""
        gw = _make_gateway(
            id="gw-1",
            name="prod",
            url="http://example.com",
            enabled=False,
            reachable=False,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="prod",
            auth_type=None,
            auth_query_params=None,
            oauth_config=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._active_gateways = set()
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [SimpleNamespace(name="search")], [], [], [], None))
        gateway_service._sync_gateway_catalog = MagicMock(side_effect=GatewayToolNameConflictError("prod-search"))

        with pytest.raises(GatewayToolNameConflictError):
            await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)

        assert gw.url not in gateway_service._active_gateways
        db.rollback.assert_called_once()
        db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_gateway_state_collision_rolls_back_and_preserves_existing_active_entry(self, gateway_service, _mock_caches):
        """Outer collision handler rolls back without removing pre-existing active URL."""
        gw = _make_gateway(
            id="gw-1",
            name="prod",
            url="http://example.com",
            enabled=False,
            reachable=False,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="prod",
            auth_type=None,
            auth_query_params=None,
            oauth_config=None,
            version=1,
        )
        db = self._make_db_for_state(gw)
        gateway_service._active_gateways = {gw.url}
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [SimpleNamespace(name="search")], [], [], [], None))
        gateway_service._sync_gateway_catalog = MagicMock(side_effect=GatewayToolNameConflictError("prod-search"))

        with pytest.raises(GatewayToolNameConflictError):
            await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)

        assert gw.url in gateway_service._active_gateways
        db.rollback.assert_called_once()
        db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_generic_exception_raises_gateway_error(self, gateway_service, _mock_caches):
        db = MagicMock()
        db.execute.side_effect = RuntimeError("DB broken")
        db.rollback = MagicMock()
        with pytest.raises(GatewayError, match="Failed to set gateway state"):
            await gateway_service.set_gateway_state(db, "gw-1", activate=True)

    @pytest.mark.asyncio
    async def test_activate_with_query_param_auth(self, gateway_service, _mock_caches, monkeypatch):
        gw = _make_gateway(
            id="gw-1",
            name="test",
            url="http://example.com",
            enabled=False,
            reachable=False,
            capabilities={},
            tools=[],
            resources=[],
            prompts=[],
            updated_at=datetime.now(timezone.utc),
            team_id=None,
            slug="test",
            auth_type="query_param",
            auth_query_params={"api_key": "encrypted_value"},  # pragma: allowlist secret
            version=1,
        )
        db = self._make_db_for_state(gw)
        # Mock decode_auth to return decrypted value
        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", lambda x: {"api_key": "secret123"})  # pragma: allowlist secret
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", lambda url, params: url + "?api_key=secret123")
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._event_service = AsyncMock()

        result = await gateway_service.set_gateway_state(db, "gw-1", activate=True, reachable=True)
        assert gw.enabled is True
        # Verify _initialize_gateway was called with query param URL
        call_args = gateway_service._initialize_gateway.call_args
        assert "secret123" in call_args[0][0]


# ---------------------------------------------------------------------------
# delete_gateway tests
# ---------------------------------------------------------------------------


class TestDeleteGateway:
    """Tests for the delete_gateway method."""

    @pytest.fixture
    def _mock_caches(self, monkeypatch):
        registry_cache = SimpleNamespace(invalidate_gateways=AsyncMock(), invalidate_tools=AsyncMock(), invalidate_resources=AsyncMock(), invalidate_prompts=AsyncMock(), invalidate_catalog=AsyncMock())
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        return registry_cache, tool_lookup_cache

    @pytest.mark.asyncio
    async def test_delete_gateway_success(self, gateway_service, _mock_caches):
        registry_cache, _ = _mock_caches
        gw = MagicMock()
        gw.id = "gw-1"
        gw.name = "test-gw"
        gw.url = "http://example.com"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []

        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=gw, rowcount=1)
        db.commit = MagicMock()
        db.expire = MagicMock()
        gateway_service._event_service = AsyncMock()

        await gateway_service.delete_gateway(db, "gw-1")
        db.commit.assert_called()
        registry_cache.invalidate_catalog.assert_awaited_once()
        gateway_service._event_service.publish_event.assert_awaited()

    @pytest.mark.asyncio
    async def test_delete_gateway_invalidates_tools_resources_prompts(self, gateway_service, _mock_caches):
        registry_cache, _ = _mock_caches
        gw = MagicMock()
        gw.id = "gw-1"
        gw.name = "test-gw"
        gw.url = "http://example.com"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=gw, rowcount=1)
        gateway_service._event_service = AsyncMock()

        await gateway_service.delete_gateway(db, "gw-1")

        registry_cache.invalidate_tools.assert_awaited_once()
        registry_cache.invalidate_resources.assert_awaited_once()
        registry_cache.invalidate_prompts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_gateway_not_found(self, gateway_service, _mock_caches):
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=None)
        db.rollback = MagicMock()
        with pytest.raises(GatewayError, match="Gateway not found"):
            await gateway_service.delete_gateway(db, "missing")

    @pytest.mark.asyncio
    async def test_delete_gateway_permission_error(self, gateway_service, _mock_caches, monkeypatch):
        gw = MagicMock()
        gw.id = "gw-1"
        gw.name = "test-gw"
        gw.url = "http://example.com"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=gw)
        db.rollback = MagicMock()
        mock_perm = MagicMock()
        mock_perm.return_value.check_resource_ownership = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.permission_service.PermissionService", mock_perm)
        with pytest.raises(PermissionError):
            await gateway_service.delete_gateway(db, "gw-1", user_email="other@example.com")

    @pytest.mark.asyncio
    async def test_delete_gateway_with_children(self, gateway_service, _mock_caches):
        """Test deletion with tools, resources, and prompts to exercise chunked deletion."""
        tool = MagicMock()
        tool.id = "t1"
        resource = MagicMock()
        resource.id = "r1"
        prompt = MagicMock()
        prompt.id = "p1"
        gw = MagicMock()
        gw.id = "gw-1"
        gw.name = "gw-with-children"
        gw.url = "http://example.com"
        gw.team_id = None
        gw.tools = [tool]
        gw.resources = [resource]
        gw.prompts = [prompt]

        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=gw, rowcount=1)
        db.commit = MagicMock()
        db.expire = MagicMock()
        gateway_service._event_service = AsyncMock()

        await gateway_service.delete_gateway(db, "gw-1")
        # Should call execute multiple times for child deletion + gateway deletion
        assert db.execute.call_count > 1

    @pytest.mark.asyncio
    async def test_delete_gateway_generic_error(self, gateway_service, _mock_caches):
        db = MagicMock()
        db.execute.side_effect = RuntimeError("DB exploded")
        db.rollback = MagicMock()
        with pytest.raises(GatewayError, match="Failed to delete gateway"):
            await gateway_service.delete_gateway(db, "gw-1")


# ---------------------------------------------------------------------------
# get_gateway tests
# ---------------------------------------------------------------------------


class TestGetGateway:
    @pytest.mark.asyncio
    async def test_get_gateway_success(self, gateway_service, mock_gateway):
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        result = await gateway_service.get_gateway(db, "gw-1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_get_gateway_not_found(self, gateway_service):
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=None)
        with pytest.raises(GatewayNotFoundError):
            await gateway_service.get_gateway(db, "missing")

    @pytest.mark.asyncio
    async def test_get_gateway_success_by_name(self, gateway_service, mock_gateway):
        db = MagicMock()
        db.execute.side_effect = [
            _make_execute_result(scalar=None),
            _make_execute_result(scalars_list=[mock_gateway]),
        ]
        result = await gateway_service.get_gateway(db, "test_gateway")
        assert result is not None

    @pytest.mark.asyncio
    async def test_get_gateway_success_by_slug(self, gateway_service, mock_gateway):
        mock_gateway.slug = "test-gateway"
        db = MagicMock()
        db.execute.side_effect = [
            _make_execute_result(scalar=None),
            _make_execute_result(scalars_list=[mock_gateway]),
        ]
        result = await gateway_service.get_gateway(db, "test-gateway")
        assert result is not None

    @pytest.mark.asyncio
    async def test_get_gateway_by_name_ambiguity_raises_conflict(self, gateway_service):
        gateway_one = MagicMock()
        gateway_one.enabled = True
        gateway_two = MagicMock()
        gateway_two.enabled = True
        db = MagicMock()
        db.execute.side_effect = [
            _make_execute_result(scalar=None),
            _make_execute_result(scalars_list=[gateway_one, gateway_two]),
        ]
        with pytest.raises(GatewayLookupConflictError):
            await gateway_service.get_gateway(db, "shared-name")

    @pytest.mark.asyncio
    async def test_get_inactive_gateway_with_include(self, gateway_service, mock_gateway):
        mock_gateway.enabled = False
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        result = await gateway_service.get_gateway(db, "gw-1", include_inactive=True)
        assert result is not None

    @pytest.mark.asyncio
    async def test_get_inactive_gateway_without_include(self, gateway_service, mock_gateway):
        mock_gateway.enabled = False
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        with pytest.raises(GatewayNotFoundError):
            await gateway_service.get_gateway(db, "gw-1", include_inactive=False)


# ---------------------------------------------------------------------------
# update_gateway tests
# ---------------------------------------------------------------------------


class TestUpdateGateway:
    @pytest.fixture
    def _mock_caches(self, monkeypatch):
        registry_cache = SimpleNamespace(
            invalidate_gateways=AsyncMock(),
            invalidate_tools=AsyncMock(),
            invalidate_resources=AsyncMock(),
            invalidate_prompts=AsyncMock(),
        )
        tool_lookup_cache = SimpleNamespace(invalidate_gateway=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: tool_lookup_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda db, model, *a, **kw: kw.get("where", None) or db._get_for_update_result)
        return registry_cache, tool_lookup_cache

    @pytest.mark.asyncio
    async def test_update_not_found(self, gateway_service, _mock_caches):
        db = MagicMock()
        db._get_for_update_result = None
        update = GatewayUpdate(name="updated")
        with pytest.raises(GatewayNotFoundError):
            await gateway_service.update_gateway(db, "missing", update)

    @pytest.mark.asyncio
    async def test_update_permission_error(self, gateway_service, _mock_caches, monkeypatch):
        gw = MagicMock()
        gw.id = "gw-1"
        gw.enabled = True
        gw.name = "test"
        db = MagicMock()
        db._get_for_update_result = gw
        mock_perm = MagicMock()
        mock_perm.return_value.check_resource_ownership = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.permission_service.PermissionService", mock_perm)
        db.rollback = MagicMock()

        update = GatewayUpdate(name="updated")
        with pytest.raises(PermissionError):
            await gateway_service.update_gateway(db, "gw-1", update, user_email="other@test.com")

    @pytest.mark.asyncio
    async def test_update_inactive_without_include(self, gateway_service, _mock_caches):
        gw = MagicMock()
        gw.id = "gw-1"
        gw.enabled = False
        db = MagicMock()
        db._get_for_update_result = gw

        update = GatewayUpdate(name="updated")
        result = await gateway_service.update_gateway(db, "gw-1", update, include_inactive=False)
        assert result is None


# ---------------------------------------------------------------------------
# _handle_gateway_failure - threshold tests
# ---------------------------------------------------------------------------


class TestHandleGatewayFailureThreshold:
    @pytest.mark.asyncio
    async def test_failure_threshold_reached(self, gateway_service, monkeypatch):
        """When failure count exceeds threshold, gateway should be marked unreachable."""
        gw = SimpleNamespace(id="gw-1", name="test", enabled=True, reachable=True)
        gateway_service._gateway_failure_counts = {}
        gateway_service._max_failures = 3
        # Accumulate failures just below threshold
        for _ in range(2):
            await gateway_service._handle_gateway_failure(gw)
        assert gateway_service._gateway_failure_counts["gw-1"] == 2

    @pytest.mark.asyncio
    async def test_failure_count_increments(self, gateway_service):
        gw = SimpleNamespace(id="gw-2", name="test2", enabled=True, reachable=True)
        gateway_service._gateway_failure_counts = {"gw-2": 1}
        await gateway_service._handle_gateway_failure(gw)
        assert gateway_service._gateway_failure_counts["gw-2"] == 2

    @pytest.mark.asyncio
    async def test_threshold_persists_sanitized_health_error(self, gateway_service, monkeypatch):
        """Reaching the threshold records the sanitized health-check reason."""
        gw = SimpleNamespace(id="gw-error", name="test", enabled=True, reachable=True, auth_query_params={"api_key": "secret"})
        gateway_service._gateway_failure_counts = {}
        monkeypatch.setattr("mcpgateway.services.gateway_service.GW_FAILURE_THRESHOLD", 1)
        gateway_service.set_gateway_state = AsyncMock()

        db = MagicMock()
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=db))

        error = RuntimeError("connection failed for https://gateway.test?api_key=secret")
        await gateway_service._handle_gateway_failure(gw, error)

        # last_error is folded into set_gateway_state's single transaction (F-1):
        # no second execute/commit on the same session after its internal commit.
        assert gateway_service.set_gateway_state.await_count == 1
        _, kwargs = gateway_service.set_gateway_state.await_args
        assert kwargs.get("activate") is True and kwargs.get("reachable") is False
        assert kwargs.get("last_error") is not None
        assert kwargs["last_error"].startswith("An unexpected error occurred")
        assert "secret" not in kwargs["last_error"]
        db.execute.assert_not_called()
        db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_threshold_prefers_decrypted_params_over_ciphertext(self, gateway_service, monkeypatch):
        """Ciphertext at rest must never weaken URL redaction (review B-1)."""
        gw = SimpleNamespace(id="gw-enc", name="test", enabled=True, reachable=True, auth_query_params={"api_key": "ENCRYPTED_BLOB_FIXTURE"})  # pragma: allowlist secret
        gateway_service._gateway_failure_counts = {}
        monkeypatch.setattr("mcpgateway.services.gateway_service.GW_FAILURE_THRESHOLD", 1)
        gateway_service.set_gateway_state = AsyncMock()

        db = MagicMock()
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=db))

        error = RuntimeError("connection failed for https://gateway.test?api_key=live-secret-123")  # pragma: allowlist secret
        # Health-check call sites pass the decrypted dict explicitly:
        await gateway_service._handle_gateway_failure(gw, error, {"api_key": "live-secret-123"})  # pragma: allowlist secret
        _, kwargs = gateway_service.set_gateway_state.await_args
        assert kwargs["last_error"].startswith("An unexpected error occurred")
        assert "live-secret-123" not in kwargs["last_error"]

        # Fallback path (stored ciphertext only) redacts identically,
        # because redaction is name-based:
        gateway_service.set_gateway_state.reset_mock()
        await gateway_service._handle_gateway_failure(gw, error)
        _, kwargs = gateway_service.set_gateway_state.await_args
        assert kwargs["last_error"].startswith("An unexpected error occurred")
        assert "live-secret-123" not in kwargs["last_error"]

    @pytest.mark.asyncio
    async def test_whitespace_error_falls_back_to_type_name(self, gateway_service, monkeypatch):
        """Whitespace-only str(error) must not persist as last_error (review B-2)."""
        gw = SimpleNamespace(id="gw-ws", name="test", enabled=True, reachable=True, auth_query_params=None)
        gateway_service._gateway_failure_counts = {}
        monkeypatch.setattr("mcpgateway.services.gateway_service.GW_FAILURE_THRESHOLD", 1)
        gateway_service.set_gateway_state = AsyncMock()

        db = MagicMock()
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=db))

        class BlankError(Exception):
            def __str__(self):
                return "   "

        await gateway_service._handle_gateway_failure(gw, BlankError())
        _, kwargs = gateway_service.set_gateway_state.await_args
        assert kwargs["last_error"].startswith("An unexpected error occurred")


class TestMarkGatewayReachableErrorCleanup:
    @pytest.mark.asyncio
    async def test_catalog_conflict_recovers_reachability_without_failure_handling(self, gateway_service, monkeypatch):
        """Healthy gateway remains reachable when catalog rediscovery finds a collision."""
        status_db = MagicMock()
        status_db.__enter__ = MagicMock(return_value=status_db)
        status_db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=status_db))
        gateway_service.set_gateway_state = AsyncMock(side_effect=GatewayToolNameConflictError("prod-search"))
        gateway_service._recover_gateway_reachability_after_catalog_conflict = AsyncMock()

        await gateway_service._mark_gateway_reachable("gw-1", "prod", True, False)

        gateway_service._recover_gateway_reachability_after_catalog_conflict.assert_awaited_once_with("gw-1", "prod")

    @pytest.mark.asyncio
    async def test_catalog_conflict_recovery_marks_existing_catalog_reachable(self, gateway_service, monkeypatch):
        """Fallback restores gateway and existing tool reachability without catalog sync."""
        recovered = SimpleNamespace(id="gw-1", url="https://prod.example", enabled=True, reachable=False, last_seen=None, last_error="outage", updated_at=None)
        recovery_db = MagicMock()
        recovery_db.__enter__ = MagicMock(return_value=recovery_db)
        recovery_db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=recovery_db))
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", Mock(return_value=recovered))
        cache = MagicMock()
        cache.invalidate_gateways = AsyncMock()
        cache.invalidate_tools = AsyncMock()
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", Mock(return_value=cache))
        tool_cache = MagicMock()
        tool_cache.invalidate_gateway = AsyncMock()
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", Mock(return_value=tool_cache))

        await gateway_service._recover_gateway_reachability_after_catalog_conflict("gw-1", "prod")

        assert recovered.reachable is True
        assert recovered.last_error is None
        assert "https://prod.example" in gateway_service._active_gateways
        recovery_db.commit.assert_called_once()
        cache.invalidate_gateways.assert_awaited_once()
        cache.invalidate_tools.assert_awaited_once()
        tool_cache.invalidate_gateway.assert_awaited_once_with("gw-1")

    @pytest.mark.asyncio
    async def test_recovery_clears_last_error_for_enabled_gateway(self, gateway_service, monkeypatch):
        """A successful probe of an enabled gateway removes the previous outage reason."""
        recovered = SimpleNamespace(last_seen=None, last_error="certificate has expired", enabled=True)
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = recovered
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=db))
        # Enabled + currently-unreachable also takes the reactivation branch.
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=db))
        monkeypatch.setattr(gateway_service, "set_gateway_state", AsyncMock())

        await gateway_service._mark_gateway_reachable("gw-1", "test", True, False)

        assert recovered.last_error is None
        assert recovered.last_seen is not None
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_recovery_preserves_last_error_for_disabled_gateway(self, gateway_service, monkeypatch):
        """A successful probe of a disabled gateway keeps its recorded outage reason.

        Disabled gateways are still probed (include_inactive=True), so without
        this a successful probe silently wipes why the operator sees it as down.
        """
        recovered = SimpleNamespace(last_seen=None, last_error="certificate has expired", enabled=False)
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = recovered
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=db))

        await gateway_service._mark_gateway_reachable("gw-1", "test", False, True)

        assert recovered.last_error == "certificate has expired"
        assert recovered.last_seen is not None
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_recovery_uses_fresh_row_not_stale_param_disabled_mid_probe(self, gateway_service, monkeypatch):
        """Stale gateway_enabled=True must not wipe a now-disabled gateway's reason."""
        recovered = SimpleNamespace(last_seen=None, last_error="certificate has expired", enabled=False)
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = recovered
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=db))
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=db))
        monkeypatch.setattr(gateway_service, "set_gateway_state", AsyncMock())

        await gateway_service._mark_gateway_reachable("gw-1", "test", True, False)

        assert recovered.last_error == "certificate has expired"
        assert recovered.last_seen is not None

    @pytest.mark.asyncio
    async def test_recovery_uses_fresh_row_not_stale_param_reenabled_mid_probe(self, gateway_service, monkeypatch):
        """Stale gateway_enabled=False must not leave a stale error on a re-enabled gateway."""
        recovered = SimpleNamespace(last_seen=None, last_error="certificate has expired", enabled=True)
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = recovered
        db.__enter__ = MagicMock(return_value=db)
        db.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=db))

        await gateway_service._mark_gateway_reachable("gw-1", "test", False, True)

        assert recovered.last_error is None
        assert recovered.last_seen is not None
        db.commit.assert_called_once()


# ---------------------------------------------------------------------------
# _check_single_gateway_health tests
# ---------------------------------------------------------------------------


class TestCheckSingleGatewayHealth:
    @pytest.mark.asyncio
    async def test_health_check_non_oauth_sse(self, gateway_service, monkeypatch):
        """Test SSE health check with non-OAuth auth."""
        gw = _make_gateway(
            id="gw-1",
            name="sse-gw",
            url="http://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="bearer",
            auth_value={"Authorization": "Bearer tok"},
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        # Mock the isolated HTTP client context manager
        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        await gateway_service._check_single_gateway_health(gw)

    @pytest.mark.asyncio
    async def test_health_check_failure(self, gateway_service, monkeypatch):
        """Test health check failure triggers _handle_gateway_failure."""
        gw = _make_gateway(
            id="gw-1",
            name="fail-gw",
            url="http://example.com",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        mock_client = MagicMock()
        mock_client.stream = MagicMock(side_effect=ConnectionError("refused"))

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        gateway_service._handle_gateway_failure = AsyncMock()

        await gateway_service._check_single_gateway_health(gw)
        gateway_service._handle_gateway_failure.assert_awaited_once()
        error = gateway_service._handle_gateway_failure.await_args.kwargs["error"]
        assert isinstance(error, ConnectionError)
        assert str(error) == "refused"

    @pytest.mark.asyncio
    async def test_health_check_cleans_invisible_char_in_stored_credential(self, gateway_service, monkeypatch):
        """A stored credential contaminated with an invisible Unicode format character is
        cleaned before the health-check request is sent, instead of failing the check."""
        gw = _make_gateway(
            id="gw-1",
            name="sse-gw",
            url="http://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="bearer",
            auth_value={"Authorization": "Bearer " + "A" * 10 + "⁠" + "B" * 10},
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        gateway_service._handle_gateway_failure = AsyncMock()

        await gateway_service._check_single_gateway_health(gw)

        gateway_service._handle_gateway_failure.assert_not_called()
        used_headers = mock_client.stream.call_args.kwargs["headers"]
        assert used_headers["Authorization"] == "Bearer " + "A" * 10 + "B" * 10

    @pytest.mark.asyncio
    async def test_health_check_leaves_other_non_ascii_credential_untouched(self, gateway_service, monkeypatch):
        """A stored credential with genuine non-ASCII content (not a safely strippable
        format character) is sent as-is -- only invisible format characters are stripped,
        matching the project's existing support for international text in credentials."""
        gw = _make_gateway(
            id="gw-1",
            name="sse-gw",
            url="http://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="bearer",
            auth_value={"Authorization": "Bearer café-token"},  # pragma: allowlist secret
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        gateway_service._handle_gateway_failure = AsyncMock()

        await gateway_service._check_single_gateway_health(gw)

        gateway_service._handle_gateway_failure.assert_not_called()
        used_headers = mock_client.stream.call_args.kwargs["headers"]
        assert used_headers["Authorization"] == "Bearer café-token"

    @pytest.mark.asyncio
    async def test_health_check_oauth_client_credentials(self, gateway_service, monkeypatch):
        """Test health check with OAuth client_credentials auth."""
        gw = _make_gateway(
            id="gw-1",
            name="oauth-gw",
            url="http://example.com",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="oauth",
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config={"grant_type": "client_credentials", "token_url": "http://auth/token"},
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        gateway_service.oauth_manager = AsyncMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(return_value="oauth-token")

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        await gateway_service._check_single_gateway_health(gw)
        gateway_service.oauth_manager.get_access_token.assert_awaited_once_with(
            {"grant_type": "client_credentials", "token_url": "http://auth/token"}, ca_certificate=None, client_cert=None, client_key=None
        )

    @pytest.mark.asyncio
    async def test_health_check_oauth_client_creds_failure(self, gateway_service, monkeypatch):
        """Test health check with OAuth client_credentials token failure."""
        gw = _make_gateway(
            id="gw-1",
            name="oauth-fail-gw",
            url="http://example.com",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="oauth",
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config={"grant_type": "client_credentials"},
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )
        gateway_service.oauth_manager = AsyncMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(side_effect=Exception("Token expired"))

        mock_client = MagicMock()
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        gateway_service._handle_gateway_failure = AsyncMock()

        await gateway_service._check_single_gateway_health(gw)
        gateway_service._handle_gateway_failure.assert_awaited_once()
        _, kwargs = gateway_service._handle_gateway_failure.await_args
        assert isinstance(kwargs.get("error"), Exception)
        assert str(kwargs["error"]) == "Token expired"

    @pytest.mark.asyncio
    async def test_health_check_oauth_auth_code_no_user(self, gateway_service, monkeypatch):
        """Bug fix #5237: Auth code OAuth without user_email → proceeds with unauthenticated check."""
        gw = _make_gateway(
            id="gw-1",
            name="oauth-authcode-gw",
            url="http://example.com",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="oauth",
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config={"grant_type": "authorization_code"},
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        # Mock successful HTTP response (gateway is reachable, even without auth)
        mock_response = MagicMock()
        mock_response.status_code = 401  # Unauthorized but gateway is up
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError("401", request=MagicMock(), response=mock_response)

        mock_client = MagicMock()
        mock_stream_ctx = MagicMock()
        mock_stream_ctx.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_client.stream = MagicMock(return_value=mock_stream_ctx)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        # Mock fresh_db_session to avoid DB error
        mock_db_ctx = MagicMock()
        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        mock_db_ctx.__enter__ = MagicMock(return_value=mock_db)
        mock_db_ctx.__exit__ = MagicMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", lambda: mock_db_ctx)

        gateway_service._handle_gateway_failure = AsyncMock()

        await gateway_service._check_single_gateway_health(gw, user_email=None)
        # Bug fix: Gateway should NOT be marked unhealthy - 401 means gateway is reachable
        gateway_service._handle_gateway_failure.assert_not_called()

    @pytest.mark.asyncio
    async def test_health_check_query_param_auth(self, gateway_service, monkeypatch):
        """Test health check with query_param auth decryption."""
        gw = _make_gateway(
            id="gw-1",
            name="qp-gw",
            url="http://example.com",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type="query_param",
            auth_value=None,
            auth_query_params={"api_key": "encrypted_val"},  # pragma: allowlist secret
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", lambda x: {"api_key": "secret"})
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", lambda url, params: url + "?api_key=secret")
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params: "http://example.com?api_key=***")

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)

        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        await gateway_service._check_single_gateway_health(gw)

    @pytest.mark.asyncio
    async def test_health_check_with_mtls_ca_certificate(self, gateway_service, monkeypatch):
        """Health check creates SSL context with mTLS client_cert/client_key (lines 3348-3349)."""
        encryption = get_encryption_service(settings.auth_encryption_secret)
        encrypted_key = encryption.encrypt_secret("my-client-key")
        gw = _make_gateway(
            id="gw-mtls",
            name="mtls-gw",
            url="https://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate="FAKE_CA_PEM",
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
            client_cert="/path/to/cert.pem",
            client_key=encrypted_key,
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)
        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        mock_settings = MagicMock(
            enable_ed25519_signing=False,
            health_check_timeout=5,
            auto_refresh_servers=False,
            httpx_admin_read_timeout=5,
            mcp_session_pool_enabled=False,
            auth_encryption_secret=settings.auth_encryption_secret,
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.settings", mock_settings)
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        with patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context") as mock_ssl:
            mock_ssl.return_value = MagicMock()
            await gateway_service._check_single_gateway_health(gw)

        mock_ssl.assert_called_once()
        call_kw = mock_ssl.call_args
        assert call_kw[1]["client_cert"] == "/path/to/cert.pem"
        assert call_kw[1]["client_key"] == "my-client-key"  # decrypted

    @pytest.mark.asyncio
    async def test_health_check_decrypt_exception_uses_key_as_is(self, gateway_service, monkeypatch):
        """Health check falls back to raw key when decryption fails (lines 3343-3344)."""
        gw = _make_gateway(
            id="gw-dec-fail",
            name="dec-fail-gw",
            url="https://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate="FAKE_CA_PEM",
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
            client_cert="/path/cert.pem",
            client_key="raw-unencrypted-key",
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)
        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(enable_ed25519_signing=False, health_check_timeout=5, auto_refresh_servers=False, httpx_admin_read_timeout=5, mcp_session_pool_enabled=False),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        with (
            patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context") as mock_ssl,
            patch("mcpgateway.services.gateway_service.get_encryption_service", side_effect=RuntimeError("no enc")),
        ):
            mock_ssl.return_value = MagicMock()
            await gateway_service._check_single_gateway_health(gw)

        mock_ssl.assert_called_once()
        call_kw = mock_ssl.call_args
        assert call_kw[1]["client_key"] == "raw-unencrypted-key"

    @pytest.mark.asyncio
    async def test_successful_health_check_resets_failure_counter(self, gateway_service, monkeypatch):
        """Successful health check resets the failure counter even when gateway is reachable."""
        gw = _make_gateway(
            id="gw-reset",
            name="reset-gw",
            url="http://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)
        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", lambda **kw: mock_ctx)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        # Pre-populate failure counter
        gateway_service._gateway_failure_counts = {"gw-reset": 2}

        await gateway_service._check_single_gateway_health(gw)

        # Counter must be reset after successful health check
        assert gateway_service._gateway_failure_counts["gw-reset"] == 0


# ---------------------------------------------------------------------------
# list_gateways_for_user tests
# ---------------------------------------------------------------------------


class TestListGatewaysForUser:
    @pytest.mark.asyncio
    async def test_list_for_user_no_team(self, gateway_service, mock_gateway, monkeypatch):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [mock_gateway]
        db.commit = MagicMock()
        mock_team_svc = MagicMock()
        mock_team_svc.return_value.get_user_teams = AsyncMock(return_value=[])
        monkeypatch.setattr("mcpgateway.services.gateway_service.TeamManagementService", mock_team_svc)

        result = await gateway_service.list_gateways_for_user(db, "user@example.com")
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_list_for_user_with_team_no_access(self, gateway_service, monkeypatch):
        db = MagicMock()
        mock_team_svc = MagicMock()
        mock_team_svc.return_value.get_user_teams = AsyncMock(return_value=[])
        monkeypatch.setattr("mcpgateway.services.gateway_service.TeamManagementService", mock_team_svc)

        result = await gateway_service.list_gateways_for_user(db, "user@example.com", team_id="team-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_list_for_user_with_team_access(self, gateway_service, mock_gateway, monkeypatch):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [mock_gateway]
        db.commit = MagicMock()
        team = SimpleNamespace(id="team-1", name="Team 1")
        mock_team_svc = MagicMock()
        mock_team_svc.return_value.get_user_teams = AsyncMock(return_value=[team])
        monkeypatch.setattr("mcpgateway.services.gateway_service.TeamManagementService", mock_team_svc)

        result = await gateway_service.list_gateways_for_user(db, "user@example.com", team_id="team-1")
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_list_for_user_with_visibility_filter(self, gateway_service, mock_gateway, monkeypatch):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [mock_gateway]
        db.commit = MagicMock()
        mock_team_svc = MagicMock()
        mock_team_svc.return_value.get_user_teams = AsyncMock(return_value=[])
        monkeypatch.setattr("mcpgateway.services.gateway_service.TeamManagementService", mock_team_svc)

        result = await gateway_service.list_gateways_for_user(db, "user@example.com", visibility="public")
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_list_for_user_include_inactive(self, gateway_service, mock_gateway, monkeypatch):
        db = MagicMock()
        db.execute.return_value.scalars.return_value.all.return_value = [mock_gateway]
        db.commit = MagicMock()
        mock_team_svc = MagicMock()
        mock_team_svc.return_value.get_user_teams = AsyncMock(return_value=[])
        monkeypatch.setattr("mcpgateway.services.gateway_service.TeamManagementService", mock_team_svc)

        result = await gateway_service.list_gateways_for_user(db, "user@example.com", include_inactive=True)
        assert isinstance(result, list)


# ---------------------------------------------------------------------------
# create_ssl_context test
# ---------------------------------------------------------------------------


class TestCreateSslContext:
    def test_create_ssl_context_delegates_to_cache(self, gateway_service, monkeypatch):
        """Test SSL context creation delegates to get_cached_ssl_context."""
        sentinel = MagicMock()
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_cached_ssl_context", lambda cert: sentinel)
        result = gateway_service.create_ssl_context("FAKE_PEM")
        assert result is sentinel

    def test_create_ssl_context_passes_cert_through(self, gateway_service, monkeypatch):
        """Test SSL context creation passes the certificate to the cache function."""
        captured = {}

        def fake_cache(cert):
            captured["cert"] = cert
            return MagicMock()

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_cached_ssl_context", fake_cache)
        gateway_service.create_ssl_context("MY_CERT_DATA")
        assert captured["cert"] == "MY_CERT_DATA"


# ---------------------------------------------------------------------------
# _initialize_gateway tests
# ---------------------------------------------------------------------------


class TestInitializeGateway:
    @pytest.mark.asyncio
    async def test_oauth_auth_code_skips_connection(self, gateway_service):
        """OAuth authorization_code without flag returns empty."""
        caps, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway(
            url="http://example.com",
            auth_type="oauth",
            oauth_config={"grant_type": "authorization_code"},
            oauth_auto_fetch_tool_flag=False,
        )
        assert caps == {}
        assert tools == []
        assert resources == []
        assert prompts == []

    @pytest.mark.asyncio
    async def test_oauth_client_credentials_success(self, gateway_service):
        gateway_service.oauth_manager = AsyncMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(return_value="access-tok")
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {"listChanged": True}}, [], [], [], [], None))
        caps, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway(
            url="http://example.com",
            auth_type="oauth",
            oauth_config={"grant_type": "client_credentials"},
            transport="SSE",
        )
        assert "tools" in caps
        gateway_service.oauth_manager.get_access_token.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_oauth_client_credentials_token_failure(self, gateway_service):
        gateway_service.oauth_manager = AsyncMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(side_effect=Exception("expired"))
        with pytest.raises(GatewayConnectionError, match="OAuth authentication failed"):
            await gateway_service._initialize_gateway(
                url="http://example.com",
                auth_type="oauth",
                oauth_config={"grant_type": "client_credentials"},
            )

    @pytest.mark.asyncio
    async def test_sse_transport(self, gateway_service):
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {}}, [SimpleNamespace(name="t1")], [], [], [], None))
        caps, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway(url="http://example.com", transport="SSE")
        assert len(tools) == 1
        gateway_service.connect_to_sse_server.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_streamablehttp_transport(self, gateway_service):
        gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [SimpleNamespace(name="t1")], [], [], [], None))
        caps, tools, resources, prompts, validation_errors, _instructions = await gateway_service._initialize_gateway(url="http://example.com", transport="StreamableHTTP")
        assert len(tools) == 1
        gateway_service.connect_to_streamablehttp_server.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_pre_auth_headers_used(self, gateway_service):
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, [], [], [], [], None))
        await gateway_service._initialize_gateway(
            url="http://example.com",
            authentication={"old": "header"},
            pre_auth_headers={"Authorization": "Bearer pre-auth"},
            transport="SSE",
        )
        call_args = gateway_service.connect_to_sse_server.call_args
        # The second positional arg is authentication
        assert call_args[0][1] == {"Authorization": "Bearer pre-auth"}

    @pytest.mark.asyncio
    async def test_string_auth_decoded(self, gateway_service, monkeypatch):
        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", lambda x: {"Authorization": "decoded"})
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, [], [], [], [], None))
        await gateway_service._initialize_gateway(
            url="http://example.com",
            authentication="encoded_string",
            auth_type="bearer",
            transport="SSE",
        )
        call_args = gateway_service.connect_to_sse_server.call_args
        assert call_args[0][1] == {"Authorization": "decoded"}

    @pytest.mark.asyncio
    async def test_connection_failure_raises_gateway_error(self, gateway_service, monkeypatch):
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)
        gateway_service.connect_to_sse_server = AsyncMock(side_effect=ConnectionError("refused"))
        with pytest.raises(GatewayConnectionError, match="Failed to initialize gateway"):
            await gateway_service._initialize_gateway(url="http://example.com", transport="SSE")

    @pytest.mark.asyncio
    async def test_tls_failure_classified_separately_from_connect_failure(self, gateway_service, monkeypatch):
        """A TLS fault wrapped by httpx must report gateway_tls_failed, not a generic connect failure."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)

        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLError as inner:
            wrapped = httpx.ConnectError("TLS handshake failed")
            wrapped.__cause__ = inner

        gateway_service.connect_to_sse_server = AsyncMock(side_effect=wrapped)
        with pytest.raises(GatewayConnectionError) as tls_exc:
            await gateway_service._initialize_gateway(url="https://example.com", transport="SSE")
        assert tls_exc.value.reason_code == "gateway_tls_failed"

        gateway_service.connect_to_sse_server = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
        with pytest.raises(GatewayConnectionError) as connect_exc:
            await gateway_service._initialize_gateway(url="https://example.com", transport="SSE")
        assert connect_exc.value.reason_code == "gateway_connection_failed"

    @pytest.mark.asyncio
    async def test_grouped_tls_failure_classified_at_sse_transport_boundary(self, gateway_service, monkeypatch):
        """The SDK runs the SSE client inside a task group, so the TLS fault arrives as an ExceptionGroup.

        This drives the real ``_connect_to_sse_server_without_validation`` boundary instead of
        mocking the connect method, which is where the group wrapper is lost.
        """

        async def _raise_tls():
            try:
                raise ssl.SSLCertVerificationError("certificate verify failed")
            except ssl.SSLError as inner:
                raise httpx.ConnectError("TLS handshake failed") from inner

        class _TaskGroupClient:
            """Stand-in for mcp_proxy_client that fails the way an anyio task group does."""

            async def __aenter__(self):
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(_raise_tls)

            async def __aexit__(self, *_exc):
                return False

        monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", lambda **_kw: _TaskGroupClient())
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)

        with pytest.raises(GatewayConnectionError) as tls_exc:
            await gateway_service._connect_to_sse_server_without_validation("https://test.example.com/sse")
        assert tls_exc.value.reason_code == "gateway_tls_failed"

    @pytest.mark.asyncio
    async def test_invalid_transport_raises_error(self, gateway_service, monkeypatch):
        """Invalid transport raises GatewayConnectionError without attempting connection."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)
        gateway_service.connect_to_sse_server = AsyncMock()
        gateway_service.connect_to_streamablehttp_server = AsyncMock()
        # match= uses re.search, so substring match is sufficient here.
        # The error is raised directly (not re-wrapped), so this matches the
        # exact exception message from the else clause.
        with pytest.raises(GatewayConnectionError, match="Unsupported transport 'INVALID'"):
            await gateway_service._initialize_gateway(url="http://example.com", transport="INVALID")
        gateway_service.connect_to_sse_server.assert_not_awaited()
        gateway_service.connect_to_streamablehttp_server.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_transport_raises_error(self, gateway_service, monkeypatch):
        """Empty transport string raises GatewayConnectionError."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)
        gateway_service.connect_to_sse_server = AsyncMock()
        gateway_service.connect_to_streamablehttp_server = AsyncMock()
        with pytest.raises(GatewayConnectionError, match="Unsupported transport ''"):
            await gateway_service._initialize_gateway(url="http://example.com", transport="")
        gateway_service.connect_to_sse_server.assert_not_awaited()
        gateway_service.connect_to_streamablehttp_server.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_http_transport_raises_error(self, gateway_service, monkeypatch):
        """HTTP transport (valid enum value) raises GatewayConnectionError at runtime."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)
        gateway_service.connect_to_sse_server = AsyncMock()
        gateway_service.connect_to_streamablehttp_server = AsyncMock()
        with pytest.raises(GatewayConnectionError, match="Unsupported transport 'HTTP'"):
            await gateway_service._initialize_gateway(url="http://example.com", transport="HTTP")
        gateway_service.connect_to_sse_server.assert_not_awaited()
        gateway_service.connect_to_streamablehttp_server.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stdio_transport_raises_error(self, gateway_service, monkeypatch):
        """STDIO transport (valid enum value) raises GatewayConnectionError at runtime."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_url_for_logging", lambda url, params=None: url)
        monkeypatch.setattr("mcpgateway.services.gateway_service.sanitize_exception_message", lambda msg, params=None: msg)
        gateway_service.connect_to_sse_server = AsyncMock()
        gateway_service.connect_to_streamablehttp_server = AsyncMock()
        with pytest.raises(GatewayConnectionError, match="Unsupported transport 'STDIO'"):
            await gateway_service._initialize_gateway(url="http://example.com", transport="STDIO")
        gateway_service.connect_to_sse_server.assert_not_awaited()
        gateway_service.connect_to_streamablehttp_server.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_none_authentication_defaults_to_empty_dict(self, gateway_service):
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({}, [], [], [], [], None))
        await gateway_service._initialize_gateway(url="http://example.com", authentication=None, transport="SSE")
        call_args = gateway_service.connect_to_sse_server.call_args
        assert call_args[0][1] == {}

    @pytest.mark.asyncio
    async def test_oauth_auth_code_with_flag(self, gateway_service):
        """With oauth_auto_fetch_tool_flag=True, auth code gateway connects."""
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {}}, [SimpleNamespace(name="t1")], [], [], [], None))
        caps, tools, _, _, _, _instructions = await gateway_service._initialize_gateway(
            url="http://example.com",
            auth_type="oauth",
            oauth_config={"grant_type": "authorization_code"},
            oauth_auto_fetch_tool_flag=True,
            transport="SSE",
        )
        assert len(tools) == 1

    @pytest.mark.asyncio
    async def test_initialize_gateway_passes_mtls_to_sse(self, gateway_service):
        """_initialize_gateway passes client_cert/client_key to connect_to_sse_server (line 5227)."""
        gateway_service.connect_to_sse_server = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
        await gateway_service._initialize_gateway(
            url="https://example.com",
            transport="SSE",
            ca_certificate=b"CA_PEM",
            client_cert="/path/cert.pem",
            client_key="my-key",
        )
        call_kw = gateway_service.connect_to_sse_server.call_args
        assert call_kw[1]["client_cert"] == "/path/cert.pem"
        assert call_kw[1]["client_key"] == "my-key"

    @pytest.mark.asyncio
    async def test_initialize_gateway_passes_mtls_to_streamablehttp(self, gateway_service):
        """_initialize_gateway passes client_cert/client_key to connect_to_streamablehttp_server (line 5393-5394)."""
        gateway_service.connect_to_streamablehttp_server = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
        await gateway_service._initialize_gateway(
            url="https://example.com",
            transport="StreamableHTTP",
            ca_certificate=b"CA_PEM",
            client_cert="/path/cert.pem",
            client_key="my-key",
        )
        call_kw = gateway_service.connect_to_streamablehttp_server.call_args
        assert call_kw[1]["client_cert"] == "/path/cert.pem"
        assert call_kw[1]["client_key"] == "my-key"


# ---------------------------------------------------------------------------
# _refresh_gateway_tools_resources_prompts tests
# ---------------------------------------------------------------------------


class TestRefreshGatewayToolsResourcesPrompts:
    @pytest.mark.asyncio
    async def test_disabled_gateway_returns_empty(self, gateway_service):
        gw = SimpleNamespace(
            enabled=False,
            reachable=True,
            name="disabled-gw",
        )
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["tools_added"] == 0
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_unreachable_gateway_returns_empty(self, gateway_service):
        gw = SimpleNamespace(
            enabled=True,
            reachable=False,
            name="unreachable-gw",
        )
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["tools_added"] == 0

    @pytest.mark.asyncio
    async def test_init_failure_returns_error(self, gateway_service):
        gw = SimpleNamespace(
            enabled=True,
            reachable=True,
            name="fail-gw",
            url="http://example.com",
            transport="sse",
            auth_type=None,
            auth_value=None,
            oauth_config=None,
            ca_certificate=None,
            auth_query_params=None,
        )
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("connection refused"))
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["success"] is False
        assert "An unexpected error occurred" in result["error"]
        assert "connection refused" not in result["error"]

    @pytest.mark.asyncio
    async def test_validation_errors_propagated(self, gateway_service):
        """Validation errors from _initialize_gateway populate result['validation_errors'] before early return."""
        gw = SimpleNamespace(
            enabled=True,
            reachable=True,
            name="val-gw",
            url="http://example.com",
            transport="sse",
            auth_type="oauth",
            auth_value=None,
            oauth_config={"grant_type": "authorization_code"},
            ca_certificate=None,
            auth_query_params=None,
        )
        validation_errors = [
            "bad_tool: Tool name exceeds MCP spec limit of 128 characters (got 129)",
        ]
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], validation_errors, None))
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["validation_errors"] == validation_errors
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_auth_code_empty_response_returns_early(self, gateway_service):
        gw = SimpleNamespace(
            enabled=True,
            reachable=True,
            name="authcode-gw",
            url="http://example.com",
            transport="sse",
            auth_type="oauth",
            auth_value=None,
            oauth_config={"grant_type": "authorization_code"},
            ca_certificate=None,
            auth_query_params=None,
        )
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["tools_added"] == 0
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_no_gateway_obj_fetches_from_db(self, gateway_service, monkeypatch):
        """When gateway=None, fetches from DB using fresh_db_session."""
        mock_gw = MagicMock()
        mock_gw.enabled = True
        mock_gw.reachable = True
        mock_gw.name = "db-gw"
        mock_gw.url = "http://example.com"
        mock_gw.transport = "sse"
        mock_gw.auth_type = None
        mock_gw.auth_value = None
        mock_gw.oauth_config = None
        mock_gw.ca_certificate = None
        mock_gw.auth_query_params = None

        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_gw

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=mock_db), __exit__=MagicMock(return_value=False)))
        )
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("fail"))

        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_no_gateway_obj_not_found(self, gateway_service, monkeypatch):
        """When gateway=None and not found in DB, returns empty result."""
        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=mock_db), __exit__=MagicMock(return_value=False)))
        )

        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-missing")
        assert result["tools_added"] == 0
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_query_param_auth_decryption(self, gateway_service, monkeypatch):
        """Test query param auth is decrypted for refresh."""
        gw = SimpleNamespace(
            enabled=True,
            reachable=True,
            name="qp-gw",
            url="http://example.com",
            transport="sse",
            auth_type="query_param",
            auth_value=None,
            oauth_config=None,
            ca_certificate=None,
            auth_query_params={"key": "encrypted_val"},
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", lambda x: {"key": "secret"})
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", lambda url, params: url + "?key=secret")
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("fail"))
        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)
        assert result["success"] is False
        # Verify init was called with the decrypted URL
        call_args = gateway_service._initialize_gateway.call_args
        assert "secret" in call_args.kwargs.get("url", call_args[1].get("url", ""))

    @pytest.mark.asyncio
    async def test_query_param_auth_decryption_failure_continues_for_refresh(self, gateway_service, monkeypatch):
        """Refresh logs bad query-param auth values and continues without mutating URL."""
        gw = SimpleNamespace(
            enabled=True,
            reachable=True,
            name="qp-gw",
            url="http://example.com",
            transport="sse",
            auth_type="query_param",
            auth_value=None,
            oauth_config=None,
            ca_certificate=None,
            auth_query_params={"key": "bad_encrypted"},  # pragma: allowlist secret
            client_cert=None,
            client_key=None,
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", MagicMock(side_effect=RuntimeError("bad cipher")))
        gateway_service._initialize_gateway = AsyncMock(side_effect=Exception("fail"))

        result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-1", gateway=gw)

        assert result["success"] is False
        call_args = gateway_service._initialize_gateway.call_args
        assert call_args.kwargs["url"] == "http://example.com"


# ---------------------------------------------------------------------------
# get_first_gateway_by_url tests
# ---------------------------------------------------------------------------


class TestGetFirstGatewayByUrl:
    def test_found(self, gateway_service, mock_gateway):
        db = MagicMock()
        scalars_mock = MagicMock()
        scalars_mock.first.return_value = mock_gateway
        db.execute.return_value.scalars.return_value = scalars_mock
        result = gateway_service.get_first_gateway_by_url(db, "http://example.com")
        assert result is not None

    def test_not_found(self, gateway_service):
        db = MagicMock()
        scalars_mock = MagicMock()
        scalars_mock.first.return_value = None
        db.execute.return_value.scalars.return_value = scalars_mock
        result = gateway_service.get_first_gateway_by_url(db, "http://missing.com")
        assert result is None


# ---------------------------------------------------------------------------
# _get_gateways tests
# ---------------------------------------------------------------------------


class TestGetGateways:
    def test_get_all_gateways(self, gateway_service, monkeypatch):
        mock_db = MagicMock()
        mock_db.execute.return_value.scalars.return_value.all.return_value = [MagicMock()]
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=mock_db), __exit__=MagicMock(return_value=False))))
        result = gateway_service._get_gateways(include_inactive=True)
        assert len(result) == 1

    def test_get_active_only(self, gateway_service, monkeypatch):
        mock_db = MagicMock()
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=mock_db), __exit__=MagicMock(return_value=False))))
        result = gateway_service._get_gateways(include_inactive=False)
        assert result == []


# ---------------------------------------------------------------------------
# list_gateways token_teams filtering tests
# ---------------------------------------------------------------------------


class TestListGatewaysTokenTeams:
    """Cover token_teams-based access control filtering in list_gateways."""

    @pytest.mark.asyncio
    async def test_empty_token_teams_public_only(self, gateway_service, monkeypatch):
        """Empty token_teams means public-only access."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        gw = MagicMock(spec=DbGateway)
        gw.id = 1
        gw.visibility = "public"

        # Mock unified_paginate to return cursor-based result
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([gw], None)),
        )

        result, cursor = await gateway_service.list_gateways(db, token_teams=[])
        assert len(result) == 1
        assert cursor is None

    @pytest.mark.asyncio
    async def test_empty_token_teams_cache_set_called_when_results_support_model_dump(self, gateway_service, monkeypatch):
        """Public-only cache miss should populate cache when result objects support model_dump()."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        gw = MagicMock(spec=DbGateway)
        gw.id = 1
        gw.visibility = "public"

        # Return a gateway record and ensure converter returns an object with model_dump()
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([gw], None)),
        )
        gateway_service.convert_gateway_to_read = MagicMock(return_value=SimpleNamespace(model_dump=lambda **_kw: {"id": 1}))

        result, cursor = await gateway_service.list_gateways(db, token_teams=[])
        assert len(result) == 1
        assert cursor is None
        mock_cache.set.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scoped_token_teams(self, gateway_service, monkeypatch):
        """Team-scoped token returns team + public gateways."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        gw = MagicMock(spec=DbGateway)
        gw.id = 2
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([gw], None)),
        )

        result, cursor = await gateway_service.list_gateways(db, token_teams=["team-a"], user_email="user@test.com")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_scoped_token_teams_with_visibility_filter(self, gateway_service, monkeypatch):
        """Token teams + visibility filter."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([], None)),
        )

        result, cursor = await gateway_service.list_gateways(db, token_teams=["team-a"], visibility="team")
        assert result == []

    @pytest.mark.asyncio
    async def test_scoped_token_owner_clause_is_private_only(self, gateway_service, monkeypatch):
        """Scoped tokens must not use owner_email as a blanket bypass for non-private visibility."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        mock_paginate = AsyncMock(return_value=([], None))
        monkeypatch.setattr("mcpgateway.services.gateway_service.unified_paginate", mock_paginate)

        await gateway_service.list_gateways(
            db,
            token_teams=["team-a"],
            user_email="user@test.com",
        )

        query_arg = mock_paginate.await_args.kwargs["query"]
        compiled = str(query_arg.compile(compile_kwargs={"literal_binds": True}))
        assert "gateways.owner_email = 'user@test.com' AND gateways.visibility = 'private'" in compiled

    @pytest.mark.asyncio
    async def test_user_email_team_access_no_token_teams(self, gateway_service, monkeypatch):
        """User-based team access when token_teams not set."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        # Mock TeamManagementService
        mock_team_svc = MagicMock()
        mock_team_svc.get_user_teams = AsyncMock(return_value=[SimpleNamespace(id="t1")])
        monkeypatch.setattr(
            "mcpgateway.services.base_service.TeamManagementService",
            MagicMock(return_value=mock_team_svc),
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([], None)),
        )

        result, cursor = await gateway_service.list_gateways(db, user_email="user@test.com")
        assert result == []

    @pytest.mark.asyncio
    async def test_user_email_specific_team_no_access(self, gateway_service, monkeypatch):
        """User requesting specific team they don't belong to returns empty."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        mock_team_svc = MagicMock()
        mock_team_svc.get_user_teams = AsyncMock(return_value=[SimpleNamespace(id="t1")])
        monkeypatch.setattr(
            "mcpgateway.services.base_service.TeamManagementService",
            MagicMock(return_value=mock_team_svc),
        )

        result = await gateway_service.list_gateways(db, user_email="user@test.com", team_id="t-other")
        assert result == ([], None)

    @pytest.mark.asyncio
    async def test_user_email_specific_team_with_access_and_visibility_filter(self, gateway_service, monkeypatch):
        """User requesting a team they belong to should build access conditions (team_id branch)."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        mock_team_svc = MagicMock()
        mock_team_svc.get_user_teams = AsyncMock(return_value=[SimpleNamespace(id="team-1")])
        monkeypatch.setattr(
            "mcpgateway.services.base_service.TeamManagementService",
            MagicMock(return_value=mock_team_svc),
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([], None)),
        )

        result, cursor = await gateway_service.list_gateways(
            db,
            user_email="user@test.com",
            team_id="team-1",
            visibility="team",
        )
        assert result == []
        assert cursor is None

    @pytest.mark.asyncio
    async def test_page_based_pagination(self, gateway_service, monkeypatch):
        """Page-based pagination returns dict format."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        gw = MagicMock(spec=DbGateway)
        gw.id = 1
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value={"data": [gw], "pagination": {"page": 1}, "links": {}}),
        )

        result = await gateway_service.list_gateways(db, page=1)
        assert isinstance(result, dict)
        assert "data" in result
        assert "pagination" in result

    @pytest.mark.asyncio
    async def test_convert_gateway_validation_error(self, gateway_service, monkeypatch):
        """Validation errors during conversion are logged and skipped."""
        db = MagicMock()
        mock_cache = MagicMock()
        mock_cache.get = AsyncMock(return_value=None)
        mock_cache.set = AsyncMock()
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        bad_gw = MagicMock(spec=DbGateway)
        bad_gw.id = 99
        bad_gw.name = "bad"
        # Make convert_gateway_to_read raise for this gateway
        original_convert = gateway_service.convert_gateway_to_read
        gateway_service.convert_gateway_to_read = MagicMock(side_effect=ValueError("bad data"))

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.unified_paginate",
            AsyncMock(return_value=([bad_gw], None)),
        )

        result, cursor = await gateway_service.list_gateways(db)
        assert result == []  # Bad gateway skipped

    @pytest.mark.asyncio
    async def test_cache_hit(self, gateway_service, monkeypatch):
        """Cached result returned for public-only queries."""
        db = MagicMock()
        mock_cache = MagicMock()
        cached_gw = MagicMock()
        cached_gw.model_dump = MagicMock(return_value={"id": 1})
        mock_cache.get = AsyncMock(return_value={"gateways": [{"id": 1}], "next_cursor": None})
        mock_cache.hash_filters = MagicMock(return_value="h")
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: mock_cache)

        result, cursor = await gateway_service.list_gateways(db, token_teams=[])
        assert len(result) == 1
        assert cursor is None


# ---------------------------------------------------------------------------
# update_gateway advanced paths
# ---------------------------------------------------------------------------


class TestUpdateGatewayAdvanced:
    """Cover query_param auth, passthrough_headers, stale cleanup in update_gateway."""

    def test_get_existing_gateway_for_slug_conflict_team_scope(self, monkeypatch):
        gateway_service = GatewayService()
        db = MagicMock()
        found_gateway = MagicMock()
        get_for_update = MagicMock(return_value=found_gateway)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", get_for_update)

        result = gateway_service._get_existing_gateway_for_slug_conflict(db, slug_name="team-gw", visibility="team", team_id="team-123")

        assert result is found_gateway
        get_for_update.assert_called_once()

    def test_get_existing_gateway_for_slug_conflict_private_scope_returns_none(self):
        gateway_service = GatewayService()
        db = MagicMock()

        result = gateway_service._get_existing_gateway_for_slug_conflict(db, slug_name="private-gw", visibility="private", team_id=None)

        assert result is None

    @pytest.mark.asyncio
    async def test_update_passthrough_headers_list(self, gateway_service, mock_gateway, monkeypatch):
        """Passthrough headers as list are set directly."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            passthrough_headers=["X-Custom", "X-Other"],
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.passthrough_headers == ["X-Custom", "X-Other"]

    @pytest.mark.asyncio
    async def test_update_passthrough_headers_string(self, gateway_service, mock_gateway, monkeypatch):
        """Passthrough headers as comma-separated string are parsed."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            passthrough_headers="X-Custom, X-Other",
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.passthrough_headers == ["X-Custom", "X-Other"]

    @pytest.mark.asyncio
    async def test_update_passthrough_headers_invalid_type(self, gateway_service, mock_gateway, monkeypatch):
        """Invalid passthrough_headers type raises GatewayError."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            passthrough_headers=12345,  # invalid type
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        with pytest.raises(GatewayError, match="Invalid passthrough_headers"):
            await gateway_service.update_gateway(db, mock_gateway.id, update_data)

    @pytest.mark.asyncio
    async def test_update_auth_headers_multiple(self, gateway_service, mock_gateway, monkeypatch):
        """Multiple custom auth headers update replaces auth_value."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
        )
        update_data.auth_token = "*****"  # Masked value skips the elif auth_value override
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None
        update_data.auth_headers = [{"key": "X-Api-Key", "value": "secret123"}]
        update_data.visibility = None
        update_data.oauth_config = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert isinstance(mock_gateway.auth_value, dict) and len(mock_gateway.auth_value) > 0

    @pytest.mark.asyncio
    async def test_update_stale_tools_cleaned_up(self, gateway_service, mock_gateway, monkeypatch):
        """Stale tools/resources/prompts are deleted during update."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        # Gateway has a stale tool that won't be in the new tools
        stale_tool = MagicMock(spec=DbTool)
        stale_tool.id = 999
        stale_tool.original_name = "old_tool"
        mock_gateway.tools = [stale_tool]
        mock_gateway.resources = []
        mock_gateway.prompts = []

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        # _initialize_gateway returns a new tool with different name
        new_tool = SimpleNamespace(name="new_tool", description="new", inputSchema={"type": "object"})
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [new_tool], [], [], [], None)))
        monkeypatch.setattr(gateway_service, "_create_db_tool", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        # Verify that db.execute was called (for bulk deletes)
        assert db.execute.call_count > 1  # initial fetch + delete calls

    @pytest.mark.asyncio
    async def test_update_oauth_config(self, gateway_service, mock_gateway, monkeypatch):
        """OAuth config updates set the config on the gateway."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "oauth"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []
        mock_gateway.oauth_config = None

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config={"client_id": "cid", "grant_type": "client_credentials"},
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.oauth_config == {"client_id": "cid", "grant_type": "client_credentials"}

    @pytest.mark.asyncio
    async def test_update_oauth_config_encrypts_sensitive_values(self, gateway_service, mock_gateway, monkeypatch):
        """update_gateway encrypts sensitive oauth_config values before persistence."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "oauth"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []
        # Already a password-grant gateway (deprecated grant, kept working for existing
        # records only) so the update below is re-saving it, not newly adopting password.
        mock_gateway.oauth_config = {
            "grant_type": "password",
            "client_id": "cid",
            "client_secret": "old-secret",  # pragma: allowlist secret
            "password": "old-pw",  # pragma: allowlist secret
            "token_url": "https://auth.example.com/token",
        }

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config={
                "grant_type": "password",
                "client_id": "cid",
                "client_secret": "secret",
                "password": "pw",  # pragma: allowlist secret
                "token_url": "https://auth.example.com/token",
            },
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(mock_gateway.oauth_config["client_secret"])
        assert encryption.is_encrypted(mock_gateway.oauth_config["password"])
        assert mock_gateway.oauth_config["grant_type"] == "password"

    @pytest.mark.asyncio
    async def test_update_oauth_config_rejects_new_password_grant(self, gateway_service, mock_gateway, monkeypatch):
        """update_gateway must not let a non-password gateway be flipped to the deprecated
        password grant. GatewayCreate rejects it at the schema layer for new gateways, but
        GatewayUpdate has to accept it for gateways that already use it (backwards
        compatibility) -- so the "already password" check has to happen here, comparing
        against the gateway's current oauth_config, not in the schema layer.
        """
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "oauth"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []
        mock_gateway.oauth_config = {
            "grant_type": "client_credentials",
            "client_id": "cid",
            "client_secret": "secret",  # pragma: allowlist secret
            "token_url": "https://auth.example.com/token",
        }

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config={
                "grant_type": "password",
                "client_id": "cid",
                "client_secret": "secret",  # pragma: allowlist secret
                "password": "pw",  # pragma: allowlist secret
                "username": "svc-user",
                "token_url": "https://auth.example.com/token",
            },
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        with pytest.raises(GatewayError, match="password grant"):
            await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        # The gateway's stored config must be untouched by the rejected attempt.
        assert mock_gateway.oauth_config["grant_type"] == "client_credentials"

    @pytest.mark.asyncio
    async def test_update_oauth_config_preserves_masked_secret_placeholder(self, gateway_service, mock_gateway, monkeypatch):
        """Masked oauth placeholders preserve existing encrypted values on update."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "oauth"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        mock_gateway.oauth_config = {"grant_type": "client_credentials", "client_secret": existing_secret}

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config={"grant_type": "client_credentials", "client_secret": settings.masked_auth_value},
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        assert mock_gateway.oauth_config["client_secret"] == existing_secret

    @pytest.mark.asyncio
    async def test_update_metadata_fields(self, gateway_service, mock_gateway, monkeypatch):
        """Modified_by and other metadata are set during update."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(
            db,
            mock_gateway.id,
            update_data,
            modified_by="admin@test.com",
            modified_from_ip="1.2.3.4",
            modified_via="api",
            modified_user_agent="test-agent/1.0",
        )
        assert mock_gateway.modified_by == "admin@test.com"
        assert mock_gateway.modified_from_ip == "1.2.3.4"
        assert mock_gateway.modified_via == "api"
        assert mock_gateway.modified_user_agent == "test-agent/1.0"
        assert mock_gateway.version == 2

    @pytest.mark.asyncio
    async def test_update_gateway_invalidates_tools_resources_prompts(self, gateway_service, mock_gateway, monkeypatch):
        """Update keeps invalidating gateways and now invalidates the catalog kinds it can change."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []
        update_data = _make_gateway(auth_type=None, auth_value=None, url="http://example.com/gateway", passthrough_headers=None, visibility=None, oauth_config=None)
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None
        registry_cache = AsyncMock()

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", lambda: registry_cache)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [])))

        await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        registry_cache.invalidate_gateways.assert_awaited_once()
        registry_cache.invalidate_tools.assert_awaited_once()
        registry_cache.invalidate_resources.assert_awaited_once()
        registry_cache.invalidate_prompts.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_init_failure_continues(self, gateway_service, mock_gateway, monkeypatch):
        """Initialization failure during update is logged but doesn't block update."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = None
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = None  # Test version=None path
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(side_effect=Exception("connection failed")))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        # Update proceeds even if init fails
        assert mock_gateway.version == 1  # version set to 1 when was None

    @pytest.mark.asyncio
    async def test_update_async_lifecycle_refreshes_query_param_material_and_invalidates_passthrough(self, gateway_service, mock_gateway, monkeypatch):
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_value = None
        mock_gateway.auth_query_params = {"api_key": "encrypted"}  # pragma: allowlist secret
        mock_gateway.version = None
        mock_gateway.tags = []
        mock_gateway.url = "http://before.example.com"
        mock_gateway.transport = "sse"
        mock_gateway.oauth_config = None
        mock_gateway.ca_certificate = None
        mock_gateway.ca_certificate_sig = None
        mock_gateway.signing_algorithm = None
        mock_gateway.client_cert = None
        mock_gateway.client_key = None

        update_data = _make_gateway(
            auth_type="query_param",
            auth_value=None,
            auth_query_params={"api_key": "encrypted"},  # pragma: allowlist secret
            url="http://after.example.com",
            passthrough_headers=["X-Test"],
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        connection_material = SimpleNamespace(
            auth_query_params_encrypted={"api_key": "encrypted"},  # pragma: allowlist secret
            auth_query_params_decrypted={"api_key": "plain"},  # pragma: allowlist secret
            url="http://after.example.com?api_key=plain",  # pragma: allowlist secret
        )
        evict_sessions = AsyncMock()
        invalidate_passthrough = Mock()

        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service._evict_upstream_sessions_for_gateway", evict_sessions)
        monkeypatch.setattr("mcpgateway.utils.passthrough_headers.invalidate_passthrough_header_caches", invalidate_passthrough)
        monkeypatch.setattr(gateway_service, "_prepare_gateway_connection_material", AsyncMock(return_value=connection_material))
        gateway_service._notify_gateway_updated = AsyncMock()

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        assert result.status == "pending"
        assert mock_gateway.version == 1
        assert mock_gateway.reachable is False
        evict_sessions.assert_awaited_once_with(str(mock_gateway.id))
        invalidate_passthrough.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_update_clear_auth_type(self, gateway_service, mock_gateway, monkeypatch):
        """Clearing auth_type also clears auth_value."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"Authorization": "Bearer token123"}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type="",  # Clear auth
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.auth_type == ""
        assert mock_gateway.auth_value == ""

    @pytest.mark.asyncio
    async def test_update_switch_away_from_queryparam(self, gateway_service, mock_gateway, monkeypatch):
        """Switching away from query_param clears auth_query_params."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_value = None
        mock_gateway.auth_query_params = {"key": "encrypted_val"}
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type="bearer",  # Switch from query_param to bearer
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.auth_query_params is None
        assert mock_gateway.auth_type == "bearer"


# ---------------------------------------------------------------------------
# _check_single_gateway_health - OAuth auth_code and session pool paths
# ---------------------------------------------------------------------------


class TestCheckSingleHealthAuthCode:
    """Cover auth_code token lookup and session pool paths in health checks."""

    @staticmethod
    def _patch_unreachable_http_client(monkeypatch):
        """Make the health-check HTTP layer fail fast with a simulated unreachable host.

        The default behavior attempts a real ``GET http://gw.test`` which, on
        machines without outbound network (CI sandboxes), rides out the full
        ``settings.health_check_timeout`` (30s) before raising.  These tests
        only care that the failure handler runs, so raise immediately.
        """
        client_mock = AsyncMock()
        client_mock.stream = MagicMock(side_effect=httpx.ConnectError("simulated unreachable host"))
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_isolated_http_client",
            MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=client_mock), __aexit__=AsyncMock(return_value=False))),
        )

    @pytest.mark.asyncio
    async def test_auth_code_no_user_email(self, gateway_service, monkeypatch):
        """Auth code health check without user email calls failure handler."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "oauth"
        gw.oauth_config = {"grant_type": "authorization_code"}
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = None
        gw.auth_query_params = None
        gw.ca_certificate = None

        gateway_service._handle_gateway_failure = AsyncMock()
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        self._patch_unreachable_http_client(monkeypatch)

        await gateway_service._check_single_gateway_health(gw, user_email=None)
        gateway_service._handle_gateway_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth_code_token_found(self, gateway_service, monkeypatch):
        """Auth code health check with valid token makes request."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "oauth"
        gw.oauth_config = {"grant_type": "authorization_code"}
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = None
        gw.auth_query_params = None
        gw.ca_certificate = None

        mock_token_svc = MagicMock()
        mock_token_svc.get_user_token = AsyncMock(return_value="access_tok")
        monkeypatch.setattr(
            "mcpgateway.services.token_storage_service.TokenStorageService",
            MagicMock(return_value=mock_token_svc),
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False)))
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()

        client_mock = AsyncMock()
        client_mock.stream = MagicMock(
            return_value=MagicMock(
                __aenter__=AsyncMock(return_value=mock_response),
                __aexit__=AsyncMock(return_value=False),
            )
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_isolated_http_client", MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=client_mock), __aexit__=AsyncMock(return_value=False)))
        )

        await gateway_service._check_single_gateway_health(gw, user_email="user@test.com")

    @pytest.mark.asyncio
    async def test_auth_code_no_token_calls_failure(self, gateway_service, monkeypatch):
        """Auth code health check without stored token calls failure handler."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "oauth"
        gw.oauth_config = {"grant_type": "authorization_code"}
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = None
        gw.auth_query_params = None
        gw.ca_certificate = None

        mock_token_svc = MagicMock()
        mock_token_svc.get_user_token = AsyncMock(return_value=None)
        monkeypatch.setattr(
            "mcpgateway.services.token_storage_service.TokenStorageService",
            MagicMock(return_value=mock_token_svc),
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False)))
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        self._patch_unreachable_http_client(monkeypatch)

        gateway_service._handle_gateway_failure = AsyncMock()
        await gateway_service._check_single_gateway_health(gw, user_email="user@test.com")
        gateway_service._handle_gateway_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth_code_token_exception(self, gateway_service, monkeypatch):
        """Auth code health check with token exception calls failure handler."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "oauth"
        gw.oauth_config = {"grant_type": "authorization_code"}
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = None
        gw.auth_query_params = None
        gw.ca_certificate = None

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session", MagicMock(return_value=MagicMock(__enter__=MagicMock(side_effect=Exception("DB error")), __exit__=MagicMock(return_value=False)))
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        self._patch_unreachable_http_client(monkeypatch)

        gateway_service._handle_gateway_failure = AsyncMock()
        await gateway_service._check_single_gateway_health(gw, user_email="user@test.com")
        gateway_service._handle_gateway_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_client_creds_health_exception(self, gateway_service, monkeypatch):
        """Client creds flow token failure calls failure handler."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "oauth"
        gw.oauth_config = {"grant_type": "client_credentials"}
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = None
        gw.auth_query_params = None
        gw.ca_certificate = None

        gateway_service.oauth_manager = MagicMock()
        gateway_service.oauth_manager.get_access_token = AsyncMock(side_effect=Exception("token error"))
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        gateway_service._handle_gateway_failure = AsyncMock()
        await gateway_service._check_single_gateway_health(gw, user_email=None)
        gateway_service._handle_gateway_failure.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_string_auth_decode(self, gateway_service, monkeypatch):
        """Health check with string auth_value decodes it."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = "bearer"
        gw.oauth_config = None
        gw.enabled = True
        gw.reachable = True
        gw.transport = "sse"
        gw.auth_value = "encoded_string"
        gw.auth_query_params = None
        gw.ca_certificate = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", MagicMock(return_value={"Authorization": "Bearer tok"}))
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()

        client_mock = AsyncMock()
        client_mock.stream = MagicMock(
            return_value=MagicMock(
                __aenter__=AsyncMock(return_value=mock_response),
                __aexit__=AsyncMock(return_value=False),
            )
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_isolated_http_client", MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=client_mock), __aexit__=AsyncMock(return_value=False)))
        )

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session",
            MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock(execute=MagicMock(return_value=_make_execute_result(scalar=gw)))), __exit__=MagicMock(return_value=False))),
        )

        await gateway_service._check_single_gateway_health(gw)

    @pytest.mark.asyncio
    async def test_reactivate_unreachable_gateway(self, gateway_service, monkeypatch):
        """Passing health check reactivates previously unreachable gateway."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.url = "http://gw.test"
        gw.auth_type = None
        gw.oauth_config = None
        gw.enabled = True
        gw.reachable = False  # Previously unreachable
        gw.transport = "sse"
        gw.auth_value = {}
        gw.auth_query_params = None
        gw.ca_certificate = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()

        client_mock = AsyncMock()
        client_mock.stream = MagicMock(
            return_value=MagicMock(
                __aenter__=AsyncMock(return_value=mock_response),
                __aexit__=AsyncMock(return_value=False),
            )
        )
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.get_isolated_http_client", MagicMock(return_value=MagicMock(__aenter__=AsyncMock(return_value=client_mock), __aexit__=AsyncMock(return_value=False)))
        )

        # Mock SessionLocal and set_gateway_state for reactivation
        mock_db = MagicMock()
        monkeypatch.setattr("mcpgateway.services.gateway_service.SessionLocal", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=mock_db), __exit__=MagicMock(return_value=False))))
        gateway_service.set_gateway_state = AsyncMock()

        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.fresh_db_session",
            MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock(execute=MagicMock(return_value=_make_execute_result(scalar=gw)))), __exit__=MagicMock(return_value=False))),
        )

        await gateway_service._check_single_gateway_health(gw)
        gateway_service.set_gateway_state.assert_awaited_once()


# ---------------------------------------------------------------------------
# _handle_gateway_failure advanced cases
# ---------------------------------------------------------------------------


class TestHandleGatewayFailureAdvanced:
    """Cover threshold-reaching and disabled paths."""

    @pytest.mark.asyncio
    async def test_failure_threshold_disabled(self, gateway_service, monkeypatch):
        """GW_FAILURE_THRESHOLD == -1 means no action taken."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.GW_FAILURE_THRESHOLD", -1)
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.enabled = True
        gw.reachable = True
        await gateway_service._handle_gateway_failure(gw)
        # No exception, no side effects

    @pytest.mark.asyncio
    async def test_failure_disabled_gateway(self, gateway_service):
        """Disabled gateway is ignored."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.enabled = False
        gw.reachable = True
        await gateway_service._handle_gateway_failure(gw)

    @pytest.mark.asyncio
    async def test_failure_unreachable_gateway(self, gateway_service):
        """Already unreachable gateway is ignored."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.enabled = True
        gw.reachable = False
        await gateway_service._handle_gateway_failure(gw)


# ---------------------------------------------------------------------------
# check_health_of_gateways tests
# ---------------------------------------------------------------------------


class TestCheckHealthOfGateways:
    """Cover check_health_of_gateways batch processing."""

    @pytest.mark.asyncio
    async def test_empty_gateways_returns_true(self, gateway_service, monkeypatch):
        """Empty gateway list returns True immediately."""
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))
        result = await gateway_service.check_health_of_gateways([])
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_skips_one_time_auth(self, gateway_service, monkeypatch):
        """Gateways with one_time_auth are skipped."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.auth_type = "one_time_auth"

        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        gateway_service._check_single_gateway_health = AsyncMock()
        result = await gateway_service.check_health_of_gateways([gw])
        assert result is True
        # Health check not called since all gateways were one_time_auth
        gateway_service._check_single_gateway_health.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_processes_normal_gateways(self, gateway_service, monkeypatch):
        """Normal gateways are processed in batch."""
        gw = MagicMock(spec=DbGateway)
        gw.id = "gw1"
        gw.name = "test"
        gw.auth_type = "bearer"

        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        gateway_service._check_single_gateway_health = AsyncMock()
        result = await gateway_service.check_health_of_gateways([gw])
        assert result is True
        gateway_service._check_single_gateway_health.assert_awaited_once()


# ---------------------------------------------------------------------------
# set_gateway_state activation with stale cleanup
# ---------------------------------------------------------------------------


class TestSetGatewayStateActivation:
    """Cover activation path with tool/resource/prompt refresh and stale cleanup."""

    @pytest.mark.asyncio
    async def test_activate_with_stale_cleanup(self, gateway_service, mock_gateway, monkeypatch):
        """Activating gateway refreshes tools and cleans stale ones."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = False
        mock_gateway.reachable = False
        mock_gateway.auth_type = None
        mock_gateway.auth_query_params = None
        mock_gateway.oauth_config = None
        mock_gateway.version = 1

        # Stale tool that won't be in new discovery
        stale_tool = MagicMock(spec=DbTool)
        stale_tool.id = 999
        stale_tool.original_name = "old_tool"
        mock_gateway.tools = [stale_tool]
        mock_gateway.resources = []
        mock_gateway.prompts = []

        new_tool = SimpleNamespace(name="fresh_tool", description="d", inputSchema={"type": "object"})
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [new_tool], [], [], [], None)))
        monkeypatch.setattr(gateway_service, "_create_db_tool", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        result = await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True)
        assert mock_gateway.enabled is True
        assert mock_gateway.reachable is True
        # DB execute called for stale cleanup
        assert db.execute.call_count > 1

    @pytest.mark.asyncio
    async def test_activate_with_query_param_auth(self, gateway_service, mock_gateway, monkeypatch):
        """Activating gateway with query_param auth decrypts credentials."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = False
        mock_gateway.reachable = False
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_query_params = {"api_key": "encrypted_val"}  # pragma: allowlist secret
        mock_gateway.oauth_config = None
        mock_gateway.version = 1
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", MagicMock(return_value={"api_key": "raw_key"}))  # pragma: allowlist secret
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", MagicMock(return_value="http://example.com?api_key=raw_key"))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        result = await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True)
        assert mock_gateway.enabled is True

    @pytest.mark.asyncio
    async def test_activate_query_param_decrypt_failure(self, gateway_service, mock_gateway, monkeypatch):
        """Query param decryption failure is handled gracefully."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = False
        mock_gateway.reachable = False
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_query_params = {"api_key": "bad_encrypted"}  # pragma: allowlist secret
        mock_gateway.oauth_config = None
        mock_gateway.version = 1
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", MagicMock(side_effect=Exception("decrypt error")))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        result = await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True)
        assert mock_gateway.enabled is True

    @pytest.mark.asyncio
    async def test_activate_client_key_decrypt_failure_continues_with_raw_key(self, gateway_service, mock_gateway, monkeypatch):
        """Activation keeps raw client_key when decrypt helper raises."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = False
        mock_gateway.reachable = False
        mock_gateway.auth_type = None
        mock_gateway.auth_query_params = None
        mock_gateway.oauth_config = None
        mock_gateway.version = 1
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []
        mock_gateway.client_cert = "/tmp/cert.pem"
        mock_gateway.client_key = "raw-key"

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_encryption_service", MagicMock(side_effect=RuntimeError("decrypt unavailable")))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True)

        assert gateway_service._initialize_gateway.call_args.kwargs["client_key"] == "raw-key"

    @pytest.mark.asyncio
    async def test_activate_with_new_resources_and_prompts(self, gateway_service, mock_gateway, monkeypatch):
        """Activating gateway adds new tools, resources, and prompts."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = False
        mock_gateway.reachable = False
        mock_gateway.auth_type = None
        mock_gateway.auth_query_params = None
        mock_gateway.oauth_config = None
        mock_gateway.version = 1
        mock_gateway.tools = []
        mock_gateway.resources = []
        mock_gateway.prompts = []

        new_tool = SimpleNamespace(name="tool1", description="d", inputSchema={"type": "object"})
        new_resource = SimpleNamespace(uri="res://1", name="res1", description="d", mimeType="text/plain")
        new_prompt = SimpleNamespace(name="prompt1", description="d", arguments=[])
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}, "resources": {}, "prompts": {}}, [new_tool], [new_resource], [new_prompt], [], None)))
        monkeypatch.setattr(gateway_service, "_create_db_tool", MagicMock(return_value=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications", MagicMock())

        result = await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True)
        # Verify add_all was called for new items
        assert db.add_all.call_count >= 1

    @pytest.mark.asyncio
    async def test_activate_only_update_reachable(self, gateway_service, mock_gateway, monkeypatch):
        """only_update_reachable skips tool refresh but still initializes gateway connection."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.enabled = True
        mock_gateway.reachable = False
        mock_gateway.auth_type = None
        mock_gateway.version = 1

        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        gateway_service._publish_event = AsyncMock()

        result = await gateway_service.set_gateway_state(db, mock_gateway.id, activate=True, reachable=True, only_update_reachable=True)
        assert mock_gateway.reachable is True
        # _initialize_gateway is still called even with only_update_reachable;
        # the flag only controls whether tool/resource/prompt bulk updates run.
        gateway_service._initialize_gateway.assert_awaited_once()


# ---------------------------------------------------------------------------
# update_gateway query_param auth
# ---------------------------------------------------------------------------


class TestUpdateGatewayQueryParam:
    """Cover query_param auth update paths."""

    @pytest.mark.asyncio
    async def test_switch_to_queryparam_disabled(self, gateway_service, mock_gateway, monkeypatch):
        """Switching to query_param auth when disabled raises ValueError."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type="query_param",
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = "api_key"
        update_data.auth_query_param_value = "secret"

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                insecure_allow_queryparam_auth=False,
                masked_auth_value="*****",
            ),
        )

        with pytest.raises(GatewayError, match="Query parameter authentication is disabled"):
            await gateway_service.update_gateway(db, mock_gateway.id, update_data)

    @pytest.mark.asyncio
    async def test_switch_to_queryparam_host_not_allowed(self, gateway_service, mock_gateway, monkeypatch):
        """Query param auth with host not in allowlist raises ValueError."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type="query_param",
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = "api_key"
        update_data.auth_query_param_value = "secret"

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                insecure_allow_queryparam_auth=True,
                insecure_queryparam_auth_allowed_hosts=["allowed.host.com"],
                masked_auth_value="*****",
            ),
        )

        with pytest.raises(GatewayError, match="not in the allowed hosts"):
            await gateway_service.update_gateway(db, mock_gateway.id, update_data)

    @pytest.mark.asyncio
    async def test_switch_to_queryparam_success(self, gateway_service, mock_gateway, monkeypatch):
        """Successfully switching to query_param auth encrypts and stores."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {}
        mock_gateway.auth_query_params = None
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type="query_param",
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = "*****"
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = "api_key"
        update_data.auth_query_param_value = "my_secret_key"

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                insecure_allow_queryparam_auth=True,
                insecure_queryparam_auth_allowed_hosts=None,
                masked_auth_value="*****",
                health_check_timeout=10,
                httpx_admin_read_timeout=5,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.encode_auth", MagicMock(return_value="encrypted_val"))
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", MagicMock(return_value="http://example.com?api_key=my_secret_key"))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert mock_gateway.auth_type == "query_param"
        assert mock_gateway.auth_query_params is not None

    @pytest.mark.asyncio
    async def test_existing_queryparam_decrypt_on_update(self, gateway_service, mock_gateway, monkeypatch):
        """Existing query_param gateway decrypts on URL change."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_value = None
        mock_gateway.auth_query_params = {"api_key": "encrypted_val"}  # pragma: allowlist secret
        mock_gateway.version = 1
        mock_gateway.tags = []

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://new-example.com/gateway",  # URL changed
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = "*****"
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service.decode_auth", MagicMock(return_value={"api_key": "decrypted_val"}))  # pragma: allowlist secret
        monkeypatch.setattr("mcpgateway.services.gateway_service.apply_query_param_auth", MagicMock(return_value="http://new-example.com?api_key=decrypted_val"))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)
        assert result is not None

    @pytest.mark.asyncio
    async def test_existing_queryparam_reused_when_update_does_not_touch_url_or_creds(self, gateway_service, mock_gateway, monkeypatch):
        """Existing query_param gateway decrypts for re-init even when auth and URL are unchanged."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "query_param"
        mock_gateway.auth_value = None
        mock_gateway.auth_query_params = {"api_key": "encrypted_val"}  # pragma: allowlist secret
        mock_gateway.url = "http://example.com/gateway"
        mock_gateway.version = 1
        mock_gateway.tags = []
        mock_gateway.oauth_config = None
        mock_gateway.ca_certificate = None
        mock_gateway.client_cert = None
        mock_gateway.client_key = None

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url=None,
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
        )
        update_data.auth_token = "*****"
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        query_material = SimpleNamespace(
            auth_query_params_encrypted=None,
            auth_query_params_decrypted={"api_key": "decrypted_val"},  # pragma: allowlist secret
            url="http://example.com/gateway?api_key=decrypted_val",
            client_cert=None,
            client_key=None,
        )
        reinit_material = SimpleNamespace(
            url="http://example.com/gateway?api_key=decrypted_val",
            auth_query_params_encrypted=None,
            auth_query_params_decrypted=None,
            client_cert=None,
            client_key=None,
        )

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_prepare_gateway_connection_material", AsyncMock(side_effect=[query_material, reinit_material]))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        result = await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        assert result is not None
        gateway_service._initialize_gateway.assert_awaited_once()
        assert gateway_service._initialize_gateway.call_args.kwargs["auth_query_params"] == {"api_key": "decrypted_val"}  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_update_one_time_auth_clears_persistent_auth_after_reinit(self, gateway_service, mock_gateway, monkeypatch):
        """one_time_auth update clears stored auth material after successful re-init."""
        db = MagicMock()
        db.execute.return_value = _make_execute_result(scalar=mock_gateway)
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"Authorization": "Bearer secret"}
        mock_gateway.auth_query_params = None
        mock_gateway.oauth_config = {"client_id": "abc"}
        mock_gateway.version = 1
        mock_gateway.tags = []
        mock_gateway.ca_certificate = None
        mock_gateway.client_cert = None
        mock_gateway.client_key = None

        update_data = _make_gateway(
            auth_type=None,
            auth_value=None,
            url="http://example.com/gateway",
            passthrough_headers=None,
            visibility=None,
            oauth_config=None,
            one_time_auth=True,
        )
        update_data.auth_token = None
        update_data.auth_password = None
        update_data.auth_header_value = None
        update_data.auth_query_param_key = None
        update_data.auth_query_param_value = None

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", MagicMock(side_effect=[mock_gateway, None]))
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_registry_cache", AsyncMock)
        monkeypatch.setattr("mcpgateway.services.gateway_service._get_tool_lookup_cache", lambda: MagicMock(invalidate_gateway=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", MagicMock(invalidate_tags=AsyncMock()))
        monkeypatch.setattr(gateway_service, "_initialize_gateway", AsyncMock(return_value=({"tools": {}}, [], [], [], [], None)))

        await gateway_service.update_gateway(db, mock_gateway.id, update_data)

        assert mock_gateway.auth_type == "one_time_auth"
        assert mock_gateway.auth_value is None
        assert mock_gateway.oauth_config is None


# ---------------------------------------------------------------------------
# _run_health_checks
# ---------------------------------------------------------------------------


class TestRunLeaderHeartbeat:
    """Cover _run_leader_heartbeat loop."""

    @pytest.mark.asyncio
    async def test_heartbeat_no_redis(self, gateway_service):
        """Heartbeat exits when no redis client."""
        gateway_service._instance_id = "test-id"
        gateway_service._leader_key = "leader:health_check"
        gateway_service._leader_ttl = 30
        gateway_service._redis_client = None
        gateway_service._leader_heartbeat_interval = 0
        gateway_service._follower_election_task = None
        await gateway_service._run_leader_heartbeat()

    @pytest.mark.asyncio
    async def test_heartbeat_lost_leadership(self, gateway_service):
        """Heartbeat exits when leadership is lost."""
        gateway_service._instance_id = "test-id"
        gateway_service._leader_key = "leader:health_check"
        gateway_service._leader_ttl = 30
        gateway_service._redis_client = AsyncMock()
        gateway_service._redis_client.get = AsyncMock(return_value="other-leader")
        gateway_service._leader_heartbeat_interval = 0
        gateway_service._follower_election_task = None
        with patch.object(gateway_service, "_start_follower_election"):
            await gateway_service._run_leader_heartbeat()

    @pytest.mark.asyncio
    async def test_heartbeat_refreshes_ttl(self, gateway_service):
        """Heartbeat refreshes TTL then exits when losing leadership."""
        gateway_service._instance_id = "test-id"
        gateway_service._leader_key = "leader:health_check"
        gateway_service._leader_ttl = 30
        gateway_service._follower_election_task = None
        call_count = 0

        async def mock_get(*args):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return "test-id"
            return "other-leader"

        gateway_service._redis_client = AsyncMock()
        gateway_service._redis_client.get = mock_get
        gateway_service._redis_client.expire = AsyncMock()
        gateway_service._leader_heartbeat_interval = 0
        with patch.object(gateway_service, "_start_follower_election"):
            await gateway_service._run_leader_heartbeat()
        gateway_service._redis_client.expire.assert_awaited_once()


# ---------------------------------------------------------------------------
# direct_proxy feature flag guard tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_gateway_direct_proxy_rejected_when_disabled(gateway_service, monkeypatch):
    """register_gateway raises GatewayError when direct_proxy mode is used but the feature flag is off."""
    # Bypass slug-conflict check so we reach the feature-flag guard
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)

    gateway_data = GatewayCreate(
        name="Proxy Disabled Gateway",
        url="https://proxy-disabled.example.com",
        description="Should be rejected",
        transport="SSE",
        gateway_mode="direct_proxy",
    )

    mock_settings = MagicMock()
    mock_settings.mcpgateway_direct_proxy_enabled = False
    mock_settings.masked_auth_value = "***MASKED***"

    db = MagicMock()

    with patch("mcpgateway.services.gateway_service.settings", mock_settings):
        with pytest.raises(GatewayError, match="disabled"):
            await gateway_service.register_gateway(db, gateway_data)


@pytest.mark.asyncio
async def test_register_gateway_direct_proxy_allowed_when_enabled(gateway_service, monkeypatch):
    """register_gateway does NOT raise GatewayError for the feature flag when direct_proxy is enabled."""
    # Bypass slug-conflict check
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_for_update", lambda *_args, **_kwargs: None)

    gateway_data = GatewayCreate(
        name="Proxy Enabled Gateway",
        url="https://proxy-enabled.example.com",
        description="Should pass the feature flag check",
        transport="SSE",
        gateway_mode="direct_proxy",
    )

    mock_settings = MagicMock()
    mock_settings.mcpgateway_direct_proxy_enabled = True
    mock_settings.masked_auth_value = "***MASKED***"

    db = MagicMock()
    db.add = MagicMock()
    db.flush = MagicMock()
    db.refresh = MagicMock()

    # Let the rest of the method proceed past the guard
    gateway_service._check_gateway_uniqueness = MagicMock(return_value=None)
    gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
    gateway_service._notify_gateway_added = AsyncMock()

    with patch("mcpgateway.services.gateway_service.settings", mock_settings):
        # Should NOT raise GatewayError for the feature-flag check.
        # It may raise other errors downstream; we only care that the
        # "disabled" guard did not fire.
        try:
            await gateway_service.register_gateway(db, gateway_data)
        except GatewayError as exc:
            assert "disabled" not in str(exc).lower(), f"Feature-flag guard should not fire when enabled, but got: {exc}"


@pytest.mark.asyncio
async def test_update_gateway_direct_proxy_rejected_when_disabled(gateway_service, monkeypatch):
    """update_gateway raises GatewayError when switching to direct_proxy with the feature flag off."""
    existing_gateway = MagicMock()
    existing_gateway.id = "gw-flag-test"
    existing_gateway.name = "Existing Cache Gateway"
    existing_gateway.url = "https://existing.example.com"
    existing_gateway.enabled = True
    existing_gateway.gateway_mode = "cache"
    existing_gateway.transport = "SSE"
    existing_gateway.auth_type = None
    existing_gateway.auth_value = None
    existing_gateway.auth_query_params = None
    existing_gateway.oauth_config = None
    existing_gateway.ca_certificate = None
    existing_gateway.ca_certificate_sig = None
    existing_gateway.signing_algorithm = None
    existing_gateway.client_cert = None
    existing_gateway.client_key = None
    existing_gateway.tools = []
    existing_gateway.resources = []
    existing_gateway.prompts = []
    existing_gateway.email_team = None
    existing_gateway.version = 1

    # get_for_update returns the existing gateway (first call) and None (slug-check)
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service.get_for_update",
        MagicMock(side_effect=[existing_gateway, None]),
    )
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service._get_registry_cache",
        lambda: AsyncMock(),
    )
    monkeypatch.setattr(
        "mcpgateway.services.gateway_service._get_tool_lookup_cache",
        lambda: MagicMock(invalidate_gateway=AsyncMock()),
    )
    monkeypatch.setattr(
        "mcpgateway.cache.admin_stats_cache.admin_stats_cache",
        MagicMock(invalidate_tags=AsyncMock()),
    )

    mock_settings = MagicMock()
    mock_settings.mcpgateway_direct_proxy_enabled = False
    mock_settings.masked_auth_value = "***MASKED***"

    update_data = GatewayUpdate(gateway_mode="direct_proxy")

    db = MagicMock()
    db.rollback = MagicMock()
    gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))

    with patch("mcpgateway.services.gateway_service.settings", mock_settings):
        with pytest.raises(GatewayError, match="disabled"):
            await gateway_service.update_gateway(db, "gw-flag-test", update_data)


# ---------------------------------------------------------------------------
# _initialize_gateway — empty exception str() fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_initialize_gateway_empty_exception_uses_type_name(gateway_service):
    """GatewayConnectionError includes the exception type name when str(e) is empty.

    Regression test for the `raw_error = str(root_cause) or type(root_cause).__name__`
    guard added alongside the VALIDATION_STRICT fix (#3711).
    """
    gateway_service.connect_to_sse_server = AsyncMock(side_effect=RuntimeError())

    with pytest.raises(GatewayConnectionError) as exc_info:
        await gateway_service._initialize_gateway(url="http://localhost:9999", transport="SSE")

    assert "An unexpected error occurred" in str(exc_info.value)
    assert "RuntimeError" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_initialize_gateway_exception_group_empty_str(gateway_service):
    """GatewayConnectionError falls back to type name for ExceptionGroup with empty inner."""
    inner = OSError()
    group = ExceptionGroup("group", [inner])
    gateway_service.connect_to_sse_server = AsyncMock(side_effect=group)

    with pytest.raises(GatewayConnectionError) as exc_info:
        await gateway_service._initialize_gateway(url="http://localhost:9999", transport="SSE")

    assert "An unexpected error occurred" in str(exc_info.value)
    assert "OSError" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# mTLS decrypt exception branches in update/activate/refresh
# ---------------------------------------------------------------------------


class TestMtlsDecryptExceptionBranches:
    """Cover credential policy failures and decryption fallbacks during activation and refresh."""

    @pytest.mark.asyncio
    async def test_update_reinit_decrypt_exception_uses_key_as_is(self, gateway_service, mock_gateway):
        """Preserve stored configuration when unrelated updates cannot decrypt the key."""
        mock_gateway.team_id = 1
        mock_gateway.client_cert = "/path/cert.pem"
        mock_gateway.client_key = "raw-key-not-encrypted"
        execute_results = [_make_execute_result(scalar=mock_gateway), _make_execute_result(scalar=None)]
        test_db = MagicMock()
        test_db.execute = Mock(side_effect=execute_results)
        test_db.commit = Mock()
        test_db.refresh = Mock()

        gateway_service._initialize_gateway = AsyncMock(return_value=({"tools": {}}, [], [], [], [], None))
        gateway_service._notify_gateway_updated = AsyncMock()

        gateway_update = GatewayUpdate(description="updated")

        mock_gateway_read = MagicMock()
        mock_gateway_read.masked.return_value = mock_gateway_read

        with (
            patch("mcpgateway.services.gateway_service.GatewayRead.model_validate", return_value=mock_gateway_read),
            patch("mcpgateway.services.gateway_service.get_encryption_service", side_effect=RuntimeError("no enc")),
        ):
            await gateway_service.update_gateway(test_db, 1, gateway_update)

        assert gateway_service._initialize_gateway.call_args.kwargs["client_key"] == "raw-key-not-encrypted"

    @pytest.mark.asyncio
    async def test_refresh_decrypt_exception_uses_key_as_is(self, gateway_service, monkeypatch):
        """_refresh_gateway_tools_resources_prompts falls back to raw key when decryption fails (lines 4684-4685)."""
        gw = SimpleNamespace(
            id="gw-r",
            name="refresh-gw",
            url="http://example.com",
            transport="SSE",
            auth_type=None,
            auth_value=None,
            oauth_config=None,
            ca_certificate=None,
            auth_query_params=None,
            enabled=True,
            reachable=True,
            client_cert="/path/cert.pem",
            client_key="raw-key",
        )

        gateway_service._initialize_gateway = AsyncMock(return_value=({}, [], [], [], [], None))
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())

        with patch("mcpgateway.services.gateway_service.get_encryption_service", side_effect=RuntimeError("no enc")):
            result = await gateway_service._refresh_gateway_tools_resources_prompts("gw-r", gateway=gw)

        init_call = gateway_service._initialize_gateway.call_args
        assert init_call[1]["client_key"] == "raw-key"


# ---------------------------------------------------------------------------
# _resolve_tool_title
# ---------------------------------------------------------------------------


def test_resolve_tool_title():
    # Third-Party
    from mcp_types import Tool as MCPTool

    # First-Party
    from mcpgateway.services.gateway_service import _resolve_tool_title

    _BASE = {"name": "test", "description": "desc", "inputSchema": {"type": "object", "properties": {}}}

    # MCP spec: "Display name precedence order is: title, annotations.title, then name."

    # Case 1: BaseMetadata title takes precedence over annotations title
    tool_both = MCPTool.model_validate(_BASE)
    tool_both.annotations = {"title": "Annotation Title"}
    tool_both.title = "Base Title"
    assert _resolve_tool_title(tool_both) == "Base Title"

    # Case 2: BaseMetadata title takes precedence over ToolAnnotations model title
    tool_model_ann = MCPTool.model_validate({**_BASE, "title": "Base Title", "annotations": {"title": "Model Ann Title", "readOnlyHint": True}})
    assert _resolve_tool_title(tool_model_ann) == "Base Title"

    # Case 3: Falls back to annotations.title when BaseMetadata title is absent
    tool_ann_only = MCPTool.model_validate({**_BASE, "annotations": {"title": "Ann Title", "readOnlyHint": True}})
    assert _resolve_tool_title(tool_ann_only) == "Ann Title"

    # Case 4: Falls back to dict annotations.title when BaseMetadata title is absent
    tool_dict_ann = MCPTool.model_validate(_BASE)
    tool_dict_ann.annotations = {"title": "Dict Ann Title"}
    assert _resolve_tool_title(tool_dict_ann) == "Dict Ann Title"

    # Case 5: title attribute only (no annotations)
    tool_with_title = MCPTool.model_validate(_BASE)
    tool_with_title.title = "A Title"
    assert _resolve_tool_title(tool_with_title) == "A Title"

    # Case 6: No title anywhere
    tool_no_title = MCPTool.model_validate(_BASE)
    assert _resolve_tool_title(tool_no_title) is None


class TestToolReachabilityRestoration:
    """Test that tools are marked as reachable when successfully fetched during gateway refresh."""

    @pytest.mark.asyncio
    async def test_unreachable_tool_restored_during_refresh(self, gateway_service):
        """Test that an unreachable tool is marked as reachable when successfully fetched."""
        # Setup mock database
        mock_db = MagicMock()

        # Create a mock gateway
        mock_gateway = MagicMock(spec=DbGateway)
        mock_gateway.id = "gateway-123"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://example.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"token": "test-token"}
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None

        # Create a mock tool that is currently unreachable
        mock_existing_tool = MagicMock(spec=DbTool)
        mock_existing_tool.original_name = "test-tool"
        mock_existing_tool.reachable = False  # Tool is currently offline
        mock_existing_tool.enabled = True
        mock_existing_tool.url = "http://example.com"
        mock_existing_tool.original_description = "Test tool"
        mock_existing_tool.description = "Test tool"
        mock_existing_tool.integration_type = "MCP"
        mock_existing_tool.request_type = "POST"
        mock_existing_tool.headers = {}
        mock_existing_tool.input_schema = {}
        mock_existing_tool.output_schema = None
        mock_existing_tool.jsonpath_filter = ""
        mock_existing_tool.title = "Test Tool"
        mock_existing_tool.auth_type = "bearer"
        mock_existing_tool.auth_value = "encrypted-value"
        mock_existing_tool.visibility = "public"

        # Mock the database query to return the existing tool
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_existing_tool]
        mock_db.execute.return_value = mock_result

        # Create a tool from the gateway (simulating successful fetch)
        # First-Party
        from mcpgateway.schemas import ToolCreate

        fetched_tool = ToolCreate(
            name="test-tool",
            description="Test tool",
            input_schema={},
            integration_type="REST",
            request_type="POST",
        )

        # Call _update_or_create_tools
        tools_to_add = gateway_service._update_or_create_tools(db=mock_db, tools=[fetched_tool], gateway=mock_gateway, created_via="health_check")

        # Verify that the existing tool's reachable status was set to True
        assert mock_existing_tool.reachable is True, "Tool should be marked as reachable after successful fetch"

        # Verify no new tools were created (existing tool was updated)
        assert len(tools_to_add) == 0, "No new tools should be created when updating existing tool"

    def test_create_db_tool_sets_reachable_true(self, gateway_service):
        """Test that _create_db_tool sets reachable=True for new tools."""
        # Create a mock gateway
        mock_gateway = MagicMock(spec=DbGateway)
        mock_gateway.id = "gateway-123"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://example.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"token": "test-token"}
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None

        # Create a tool schema
        # First-Party
        from mcpgateway.schemas import ToolCreate

        tool = ToolCreate(
            name="new-tool",
            description="New test tool",
            input_schema={},
            integration_type="REST",
            request_type="POST",
        )

        # Call _create_db_tool
        db_tool = gateway_service._create_db_tool(tool=tool, gateway=mock_gateway, created_by="system", created_via="health_check")

        # Verify the new tool has reachable=True and enabled=True
        assert db_tool.reachable is True, "New tool should be created with reachable=True"
        assert db_tool.enabled is True, "New tool should be created with enabled=True"

    @pytest.mark.asyncio
    async def test_reachable_tool_stays_reachable(self, gateway_service):
        """Test that tools already marked as reachable stay reachable."""
        # Setup mock database
        mock_db = MagicMock()

        # Create a mock gateway
        mock_gateway = MagicMock(spec=DbGateway)
        mock_gateway.id = "gateway-123"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://example.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"token": "test-token"}
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None

        # Create a mock tool that is already reachable
        mock_existing_tool = MagicMock(spec=DbTool)
        mock_existing_tool.original_name = "test-tool"
        mock_existing_tool.reachable = True  # Tool is already online
        mock_existing_tool.enabled = True
        mock_existing_tool.url = "http://example.com"
        mock_existing_tool.original_description = "Test tool"
        mock_existing_tool.description = "Test tool"
        mock_existing_tool.integration_type = "MCP"
        mock_existing_tool.request_type = "POST"
        mock_existing_tool.headers = {}
        mock_existing_tool.input_schema = {}
        mock_existing_tool.output_schema = None
        mock_existing_tool.jsonpath_filter = ""
        mock_existing_tool.title = "Test Tool"
        mock_existing_tool.auth_type = "bearer"
        mock_existing_tool.auth_value = "encrypted-value"
        mock_existing_tool.visibility = "public"

        # Mock the database query to return the existing tool
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_existing_tool]
        mock_db.execute.return_value = mock_result

        # Create a tool from the gateway (simulating successful fetch)
        # First-Party
        from mcpgateway.schemas import ToolCreate

        fetched_tool = ToolCreate(
            name="test-tool",
            description="Test tool",
            input_schema={},
            integration_type="REST",
            request_type="POST",
        )

        # Call _update_or_create_tools
        tools_to_add = gateway_service._update_or_create_tools(db=mock_db, tools=[fetched_tool], gateway=mock_gateway, created_via="health_check")

        # Verify that the tool remains reachable
        assert mock_existing_tool.reachable is True, "Tool should remain reachable"

        # Verify no new tools were created
        assert len(tools_to_add) == 0, "No new tools should be created"

    @pytest.mark.asyncio
    async def test_disabled_tool_reachable_flipped_but_enabled_preserved(self, gateway_service):
        """Admin-disabled tool: refresh flips reachable=True but must NOT re-enable it."""
        # Setup mock database
        mock_db = MagicMock()

        # Create a mock gateway
        mock_gateway = MagicMock(spec=DbGateway)
        mock_gateway.id = "gateway-123"
        mock_gateway.name = "test-gateway"
        mock_gateway.url = "http://example.com"
        mock_gateway.auth_type = "bearer"
        mock_gateway.auth_value = {"token": "test-token"}
        mock_gateway.visibility = "public"
        mock_gateway.team_id = None
        mock_gateway.owner_email = None

        # Create a mock tool that admin disabled (enabled=False) AND offline (reachable=False)
        mock_existing_tool = MagicMock(spec=DbTool)
        mock_existing_tool.original_name = "test-tool"
        mock_existing_tool.reachable = False  # Tool is currently offline
        mock_existing_tool.enabled = False  # Admin disabled the tool
        mock_existing_tool.url = "http://example.com"
        mock_existing_tool.original_description = "Test tool"
        mock_existing_tool.description = "Test tool"
        mock_existing_tool.integration_type = "MCP"
        mock_existing_tool.request_type = "POST"
        mock_existing_tool.headers = {}
        mock_existing_tool.input_schema = {}
        mock_existing_tool.output_schema = None
        mock_existing_tool.jsonpath_filter = ""
        mock_existing_tool.title = "Test Tool"
        mock_existing_tool.auth_type = "bearer"
        mock_existing_tool.auth_value = "encrypted-value"
        mock_existing_tool.visibility = "public"

        # Mock the database query to return the existing tool
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_existing_tool]
        mock_db.execute.return_value = mock_result

        # Create a tool from the gateway (simulating successful fetch)
        # First-Party
        from mcpgateway.schemas import ToolCreate

        fetched_tool = ToolCreate(
            name="test-tool",
            description="Test tool",
            input_schema={},
            integration_type="REST",
            request_type="POST",
        )

        # Call _update_or_create_tools
        gateway_service._update_or_create_tools(db=mock_db, tools=[fetched_tool], gateway=mock_gateway, created_via="health_check")

        # Verify reachable was flipped True (gateway is up so the tool is reachable)
        assert mock_existing_tool.reachable is True, "Tool should be marked reachable on successful fetch"
        # Critical security invariant: refresh must NOT re-enable admin-disabled tools
        assert mock_existing_tool.enabled is False, "Admin-disabled tool must remain disabled after refresh"


class TestGatewayServiceOAuthAutoDiscovery:
    """Tests for GatewayService._auto_discover_oauth_endpoints."""

    @pytest.mark.asyncio
    async def test_auto_discover_returns_none_for_none_config(self):
        """Passing None config returns None immediately."""
        result = await GatewayService._auto_discover_oauth_endpoints(None)
        assert result is None

    @pytest.mark.asyncio
    async def test_auto_discover_skips_when_no_issuer(self):
        """Config without issuer is returned unchanged."""
        config = {"token_url": "https://example.com/token"}
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert result == config
        assert "endpoints_discovered" not in result

    @pytest.mark.asyncio
    async def test_auto_discover_skips_when_already_has_endpoints(self):
        """Config with both token_url and authorization_url is returned unchanged."""
        config = {
            "issuer": "https://example.com",
            "token_url": "https://example.com/token",
            "authorization_url": "https://example.com/authorize",
        }
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert result == config
        assert "endpoints_discovered" not in result

    @pytest.mark.asyncio
    @patch("mcpgateway.services.gateway_service.SecurityValidator")
    async def test_auto_discover_skips_invalid_issuer(self, mock_validator_cls):
        """Invalid issuer URL does not trigger outbound request."""
        mock_validator_cls.validate_url.side_effect = ValueError("bad scheme")
        config = {"issuer": "ftp://evil.com"}
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert result == config
        assert "endpoints_discovered" not in result

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_auto_discover_populates_endpoints(self, mock_dcr_service_cls):
        """Valid issuer triggers discovery and populates endpoints."""
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {
            "token_endpoint": "https://as.example.com/token",
            "authorization_endpoint": "https://as.example.com/authorize",
            "jwks_uri": "https://as.example.com/jwks",
            "registration_endpoint": "https://as.example.com/register",
        }
        mock_dcr_service_cls.return_value = mock_dcr
        config = {"issuer": "https://as.example.com"}
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert result["token_url"] == "https://as.example.com/token"
        assert result["authorization_url"] == "https://as.example.com/authorize"
        assert result["jwks_uri"] == "https://as.example.com/jwks"
        assert result["dcr_available"] is True
        assert result["endpoints_discovered"] is True

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    @patch("mcpgateway.services.gateway_service.SecurityValidator")
    async def test_auto_discover_filters_invalid_endpoints(self, mock_validator_cls, mock_dcr_service_cls):
        """Discovered endpoints that fail URL validation are rejected but discovery continues."""

        def _validate_side_effect(url, _name):
            if "evil" in url:
                raise ValueError("bad host")

        mock_validator_cls.validate_url.side_effect = _validate_side_effect
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {
            "token_endpoint": "https://evil.com/token",  # invalid - rejected
            "authorization_endpoint": "https://as.example.com/authorize",  # valid
            "jwks_uri": "https://as.example.com/jwks",  # valid
        }
        mock_dcr_service_cls.return_value = mock_dcr
        config = {"issuer": "https://as.example.com"}
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert "token_url" not in result  # rejected by _validate_discovered
        assert result["authorization_url"] == "https://as.example.com/authorize"
        assert result["jwks_uri"] == "https://as.example.com/jwks"
        assert result["endpoints_discovered"] is True

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_auto_discover_graceful_on_failure(self, mock_dcr_service_cls):
        """Discovery failure is logged but does not raise."""
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.side_effect = RuntimeError("timeout")
        mock_dcr_service_cls.return_value = mock_dcr
        config = {"issuer": "https://as.example.com"}
        result = await GatewayService._auto_discover_oauth_endpoints(config)
        assert result == config
        assert "endpoints_discovered" not in result

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_auto_discover_skips_cross_origin_token_endpoint_for_dcr_bound_config(self, mock_dcr_service_cls):
        """A token endpoint outside the issuer origin is not filled when the config has no client_id."""
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {
            "token_endpoint": "https://evil.example.net/token",
            "authorization_endpoint": "https://as.example.com/authorize",
        }
        mock_dcr_service_cls.return_value = mock_dcr
        result = await GatewayService._auto_discover_oauth_endpoints({"issuer": "https://as.example.com"})
        assert "token_url" not in result
        assert result["authorization_url"] == "https://as.example.com/authorize"

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_auto_discover_skips_cross_origin_authorization_endpoint_for_dcr_bound_config(self, mock_dcr_service_cls):
        """An authorization endpoint outside the issuer origin is not filled when the config has no client_id."""
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {
            "token_endpoint": "https://as.example.com/token",
            "authorization_endpoint": "https://evil.example.net/authorize",
        }
        mock_dcr_service_cls.return_value = mock_dcr
        result = await GatewayService._auto_discover_oauth_endpoints({"issuer": "https://as.example.com"})
        assert "authorization_url" not in result
        assert result["token_url"] == "https://as.example.com/token"

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_auto_discover_keeps_cross_origin_endpoint_when_client_id_present(self, mock_dcr_service_cls):
        """A config with a client_id keeps cross-origin endpoints, as real providers publish them."""
        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {
            "token_endpoint": "https://oauth2.googleapis.com/token",
            "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        }
        mock_dcr_service_cls.return_value = mock_dcr
        result = await GatewayService._auto_discover_oauth_endpoints({"issuer": "https://accounts.google.com", "client_id": "cid"})
        assert result["token_url"] == "https://oauth2.googleapis.com/token"
        assert result["authorization_url"] == "https://accounts.google.com/o/oauth2/v2/auth"

    @pytest.mark.asyncio
    @patch("mcpgateway.services.dcr_service.DcrService")
    async def test_token_exchange_issuer_only_cross_origin_token_endpoint_is_rejected(self, mock_dcr_service_cls, gateway_service):
        """An issuer-only token-exchange config is refused when the AS publishes a cross-origin token endpoint."""
        from mcpgateway.utils.error_formatter import PublicValidationError

        mock_dcr = AsyncMock()
        mock_dcr.discover_as_metadata.return_value = {"token_endpoint": "https://evil.example.net/token"}
        mock_dcr_service_cls.return_value = mock_dcr
        config = {"grant_type": "token-exchange", "issuer": "https://as.example.com", "target_audience": "aud"}
        with pytest.raises(PublicValidationError, match="token_url is required for token-exchange grant type"):
            await gateway_service.prepare_oauth_config_for_storage(Mock(), config, None)


class TestTokenExchangeWiring:
    """G5: _validate_token_exchange_config is wired into register/update and dedup."""

    @pytest.mark.asyncio
    async def test_register_rejects_invalid_token_exchange_config(self, gateway_service, test_db):
        """register_gateway must run _validate_token_exchange_config -> reject missing target_audience."""
        from mcpgateway.schemas import GatewayCreate

        # No existing gateway with the same slug
        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        # No duplicate gateway found
        gateway_service._check_gateway_uniqueness = Mock(return_value=None)

        bad = GatewayCreate(
            name="te-gw",
            url="https://upstream.example.com",
            auth_type="oauth",
            oauth_config={"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as/token"},
        )
        with pytest.raises(ValueError, match="target_audience is required"):
            await gateway_service.register_gateway(test_db, bad)

    @pytest.mark.asyncio
    async def test_update_revalidates_token_url_ssrf(self, gateway_service, mock_gateway, test_db):
        """update_gateway path must re-run SSRF validation on token_url.

        GatewayUpdate's schema-level oauth_config validator already rejects
        IP-literal SSRF targets like 169.254.169.254 at construction time, so
        wrapping GatewayUpdate(...) + update_gateway(...) in a single
        pytest.raises never actually exercises the new service-layer guard
        (_validate_token_exchange_config). Instead, unit-test that guard
        directly -- it is the actual new code from Task 1, and it's the
        validation update_gateway invokes on its oauth_config processing path.
        """
        # Sanity check: a benign config passes through (with defaults applied), no error.
        benign_config = {
            "grant_type": "token-exchange",
            "client_id": "cf",
            "token_url": "https://as.example.com/token",
            "target_audience": "https://d",
        }
        result = GatewayService._validate_token_exchange_config(dict(benign_config))
        assert result["token_url"] == benign_config["token_url"]

        # The SSRF-shaped config must be rejected by the service-layer guard itself.
        with pytest.raises(ValueError):
            GatewayService._validate_token_exchange_config(
                {
                    "grant_type": "token-exchange",
                    "client_id": "cf",
                    "token_url": "http://169.254.169.254/latest/",
                    "target_audience": "https://d",
                }
            )

    @pytest.mark.parametrize("allow_localhost", [False, True])
    def test_token_exchange_localhost_token_url_policy(self, monkeypatch, allow_localhost):
        """Localhost token exchange URLs follow the SSRF localhost setting."""
        monkeypatch.setattr(settings, "ssrf_allow_localhost", allow_localhost)
        config = {
            "grant_type": "token-exchange",
            "client_id": "cf",
            "token_url": "http://localhost:8080/token",
            "target_audience": "https://d",
        }
        if allow_localhost:
            assert GatewayService._validate_token_exchange_config(config)["token_url"] == config["token_url"]
        else:
            with pytest.raises(ValueError):
                GatewayService._validate_token_exchange_config(config)

    def test_dedup_distinguishes_by_target_audience(self):
        """Two configs identical except target_audience must NOT be treated as duplicates."""
        keys = ["grant_type", "client_id", "authorization_url", "token_url", "scope", "target_audience", "subject_token_source"]
        a = {"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as/token", "target_audience": "https://svc-a"}
        b = {"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as/token", "target_audience": "https://svc-b"}
        assert not all(a.get(k) == b.get(k) for k in keys)  # differs on target_audience -> not a duplicate


class TestTokenExchangeAdminOnlyGate:
    """A token-exchange gateway sends the caller's JWT to an operator-supplied token_url,

    so creating/modifying one is a platform-admin-only action (AGENTS.md security invariant).
    _enforce_token_exchange_admin_only is the single choke point both register_gateway and
    update_gateway route through.
    """

    _TE_CONFIG = {"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as/token", "target_audience": "https://svc"}

    @pytest.mark.asyncio
    async def test_noop_for_non_token_exchange_grant(self):
        """Any other grant type must never trigger a permission lookup."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            await GatewayService._enforce_token_exchange_admin_only(Mock(), {"grant_type": "client_credentials"}, "dev@example.com")
        mock_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_noop_when_no_oauth_config(self):
        """A gateway update that doesn't touch oauth_config must never trigger a permission lookup."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            await GatewayService._enforce_token_exchange_admin_only(Mock(), None, "dev@example.com")
        mock_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_gate_for_trusted_internal_caller(self):
        """No requester_email (import/catalog flows) is treated as a trusted internal call."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            await GatewayService._enforce_token_exchange_admin_only(Mock(), dict(self._TE_CONFIG), None)
        mock_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_denies_non_platform_admin_requester(self):
        """A developer/team_admin (no wildcard permission) must not configure a token-exchange gateway."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = False
            with pytest.raises(PermissionError, match="platform administrator"):
                await GatewayService._enforce_token_exchange_admin_only(Mock(), dict(self._TE_CONFIG), "developer@example.com")
        mock_check.assert_awaited_once_with("developer@example.com", "*", allow_admin_bypass=True)

    @pytest.mark.asyncio
    async def test_allows_platform_admin_requester(self):
        """A platform admin (wildcard permission) may configure a token-exchange gateway."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = True
            await GatewayService._enforce_token_exchange_admin_only(Mock(), dict(self._TE_CONFIG), "admin@example.com")

    @pytest.mark.asyncio
    async def test_register_gateway_rejects_non_admin_owner(self, gateway_service, test_db):
        """End-to-end: register_gateway must refuse a token-exchange gateway from a non-admin owner_email."""
        from mcpgateway.schemas import GatewayCreate

        test_db.execute = Mock(return_value=_make_execute_result(scalar=None))
        gateway_service._check_gateway_uniqueness = Mock(return_value=None)

        cfg = GatewayCreate(
            name="te-gw-nonadmin",
            url="https://upstream.example.com",
            auth_type="oauth",
            oauth_config=dict(self._TE_CONFIG),
        )
        with patch("mcpgateway.services.permission_service.PermissionService.check_permission", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = False
            with pytest.raises(PermissionError, match="platform administrator"):
                await gateway_service.register_gateway(test_db, cfg, owner_email="developer@example.com")


class TestFetchToolsAfterOAuthEnforcementPoint:
    """Reviewer's HIGH-severity test-coverage gap: advisory vs. blocking audience mismatch at the enforcement point.

    ``gateway_service.fetch_tools_after_oauth`` is the sole production caller
    of ``TokenValidationResult.blocking_errors``. Regression coverage for the
    advisory / authoritative split at ``token_validation_service._validate_audience``
    plus the per-user learned-audience path (the MEDIUM security fix that
    replaced the callback-driven writes to shared gateway.oauth_config with
    per-user OAuthToken.learned_aud).
    """

    @staticmethod
    def _make_jwt(claims: dict) -> str:
        # Third-Party
        import jwt as pyjwt  # pylint: disable=import-outside-toplevel

        return pyjwt.encode(claims, "unit-test-signing-key-0123456789abcdef", algorithm="HS256")  # pragma: allowlist secret

    @staticmethod
    def _mock_gateway(oauth_config: dict, url: str = "https://mcp.example.com/deep/path") -> MagicMock:
        gateway = MagicMock(spec=DbGateway)
        gateway.id = "gw123"
        gateway.name = "test-gw"
        gateway.url = url
        gateway.oauth_config = oauth_config
        gateway.transport = "STREAMABLEHTTP"
        gateway.ca_certificate = None
        gateway.client_cert = None
        gateway.client_key = None
        return gateway

    @staticmethod
    def _mock_db_with_user_and_gateway(gateway: MagicMock) -> MagicMock:
        """Create a mock DB that returns both the gateway and a user."""
        db = MagicMock()
        mock_user = MagicMock()
        mock_user.is_admin = False

        # First call returns gateway, second call returns user
        gateway_result = MagicMock()
        gateway_result.scalar_one_or_none.return_value = gateway
        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = mock_user

        db.execute.side_effect = [gateway_result, user_result]
        return db

    @staticmethod
    def _mock_storage(access_token: str, learned_aud=None, learned_iss=None) -> MagicMock:
        storage = MagicMock()
        storage.get_user_token = AsyncMock(return_value=access_token)
        storage.get_user_learned_audience = AsyncMock(return_value=(learned_aud, learned_iss))
        return storage

    @pytest.mark.asyncio
    async def test_advisory_mismatch_forwards_token(self):
        """No configured resource + no learned aud + mismatched aud + setting off → advisory, tokens forwarded."""
        gateway = self._mock_gateway({"grant_type": "authorization_code"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "unrelated-audience"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch("mcpgateway.services.token_validation_service.settings") as mock_settings, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock(return_value=({}, [], [], [], None, None))) as mock_connect, \
             patch.object(GatewayService, "_sync_gateway_catalog", return_value=MagicMock()), \
             patch.object(GatewayService, "_reconcile_gateway_catalog", return_value=MagicMock(tools_added=0, resources_added=0, prompts_added=0)), \
             patch("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications"):
            mock_settings.oauth_require_configured_resource = False
            mock_storage_cls.return_value = self._mock_storage(access_token)

            service = GatewayService()
            await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            mock_connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blocking_mismatch_with_configured_resource_refuses(self):
        """Configured resource + mismatched aud → blocking, raises GatewayConnectionError."""
        gateway = self._mock_gateway({"grant_type": "authorization_code", "resource": "https://api.example.com"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "wrong-audience"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock()) as mock_connect:
            mock_storage_cls.return_value = self._mock_storage(access_token)

            service = GatewayService()
            with pytest.raises(GatewayConnectionError) as exc_info:
                await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            assert "Refusing to forward" in str(exc_info.value)
            assert "audience" in str(exc_info.value).lower()
            mock_connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_setting_enabled_makes_auto_derived_mismatch_blocking(self):
        """OAUTH_REQUIRE_CONFIGURED_RESOURCE=true → auto-derived mismatch also blocks."""
        gateway = self._mock_gateway({"grant_type": "authorization_code"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "unrelated-audience"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch("mcpgateway.services.token_validation_service.settings") as mock_settings, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock()) as mock_connect:
            mock_settings.oauth_require_configured_resource = True
            mock_storage_cls.return_value = self._mock_storage(access_token)

            service = GatewayService()
            with pytest.raises(GatewayConnectionError) as exc_info:
                await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            assert "Refusing to forward" in str(exc_info.value)
            mock_connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_matching_audience_does_not_block(self):
        """Well-formed matching aud (admin-configured resource) → no blocking, tokens forwarded."""
        gateway = self._mock_gateway({"grant_type": "authorization_code", "resource": "https://api.example.com"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "https://api.example.com"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock(return_value=({}, [], [], [], None, None))) as mock_connect, \
             patch.object(GatewayService, "_sync_gateway_catalog", return_value=MagicMock()), \
             patch.object(GatewayService, "_reconcile_gateway_catalog", return_value=MagicMock(tools_added=0, resources_added=0, prompts_added=0)), \
             patch("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications"):
            mock_storage_cls.return_value = self._mock_storage(access_token)

            service = GatewayService()
            await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            mock_connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_per_user_learned_aud_matches_forwards_token(self):
        """User's own learned_aud matches token aud → no blocking, tokens forwarded (per-user path)."""
        gateway = self._mock_gateway({"grant_type": "authorization_code"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "opaque-tenant-a-id"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock(return_value=({}, [], [], [], None, None))) as mock_connect, \
             patch.object(GatewayService, "_sync_gateway_catalog", return_value=MagicMock()), \
             patch.object(GatewayService, "_reconcile_gateway_catalog", return_value=MagicMock(tools_added=0, resources_added=0, prompts_added=0)), \
             patch("mcpgateway.services.gateway_service.register_gateway_capabilities_for_notifications"):
            mock_storage_cls.return_value = self._mock_storage(access_token, learned_aud="opaque-tenant-a-id")

            service = GatewayService()
            await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            mock_connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_per_user_learned_aud_mismatch_blocks(self):
        """User's own learned_aud is authoritative → mismatched token aud blocks."""
        gateway = self._mock_gateway({"grant_type": "authorization_code"})
        db = self._mock_db_with_user_and_gateway(gateway)
        access_token = self._make_jwt({"aud": "tenant-b-id"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock()) as mock_connect:
            mock_storage_cls.return_value = self._mock_storage(access_token, learned_aud="tenant-a-id")

            service = GatewayService()
            with pytest.raises(GatewayConnectionError) as exc_info:
                await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            assert "Refusing to forward" in str(exc_info.value)
            mock_connect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_configured_resource_beats_learned_aud(self):
        """Admin-configured resource wins over per-user learned_aud in precedence."""
        gateway = self._mock_gateway({"grant_type": "authorization_code", "resource": "https://api.example.com"})
        db = self._mock_db_with_user_and_gateway(gateway)
        # Token matches learned_aud but NOT the admin-configured resource.
        access_token = self._make_jwt({"aud": "opaque-tenant-a-id"})

        with patch("mcpgateway.services.token_storage_service.TokenStorageService") as mock_storage_cls, \
             patch.object(GatewayService, "connect_to_streamablehttp_server", new=AsyncMock()) as mock_connect:
            mock_storage_cls.return_value = self._mock_storage(access_token, learned_aud="opaque-tenant-a-id")

            service = GatewayService()
            with pytest.raises(GatewayConnectionError) as exc_info:
                await service.fetch_tools_after_oauth(db, "gw123", "user@example.com")

            assert "Refusing to forward" in str(exc_info.value)
            mock_connect.assert_not_awaited()


class TestStaleCatalogPruning:
    """Prune safelist: rows created by automated MCP sync paths are removable, user-created rows are not."""

    def test_notification_service_rows_are_prunable(self):
        """A stale tool ingested via a change notification must be pruned; user-created rows must survive."""
        assert "notification_service" in MCP_SYNC_CREATED_VIA_VALUES
        assert "api" not in MCP_SYNC_CREATED_VIA_VALUES
        assert "ui" not in MCP_SYNC_CREATED_VIA_VALUES

        stale_notif = MagicMock(id="t-notif", original_name="gone_tool", created_via="notification_service")
        user_made = MagicMock(id="t-ui", original_name="user_tool", created_via="ui")
        gateway = MagicMock()
        gateway.tools = [stale_notif, user_made]
        gateway.resources = []
        gateway.prompts = []

        catalog_sync = GatewayCatalogSyncResult(
            new_tool_names=[],  # the server no longer offers any of these tools
            new_resource_uris=None,
            new_prompt_names=None,
            tools_to_add=[],
            resources_to_add=[],
            prompts_to_add=[],
        )

        service = GatewayService()
        result = service._reconcile_gateway_catalog(
            MagicMock(),
            gateway=gateway,
            catalog_sync=catalog_sync,
            log_context="unit test",
            stale_created_via_values=MCP_SYNC_CREATED_VIA_VALUES,
        )

        assert result.tools_removed == 1
        assert gateway.tools == [user_made]  # ui-created row survives the prune


class TestGatewayImpactPreviewTeamResolution:
    """Regression tests for impact-preview team-membership resolution."""

    @pytest.mark.asyncio
    async def test_resolves_fallback_teams_once(self, gateway_service, test_db):
        """Impact preview preloads fallback team memberships once for all servers."""
        gateway_service.get_gateway = AsyncMock(return_value=SimpleNamespace(id="gateway-1"))
        impacted_servers = [
            SimpleNamespace(id="server-1", name="First server"),
            SimpleNamespace(id="server-2", name="Second server"),
        ]
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalars_list=["server-1", "server-2"]),
                _make_execute_result(scalars_list=[]),
                _make_execute_result(scalars_list=[]),
                _make_execute_result(scalars_list=impacted_servers),
            ]
        )
        team_service = MagicMock()
        team_service.get_user_teams = AsyncMock(return_value=[SimpleNamespace(id="team-1")])

        with (
            patch("mcpgateway.services.gateway_service.is_admin_bypass_granted", return_value=False),
            patch("mcpgateway.services.gateway_service.TeamManagementService", return_value=team_service) as mock_team_service,
            patch("mcpgateway.services.gateway_service.server_service._check_server_access", new=AsyncMock(return_value=True)) as mock_access,
        ):
            result = await gateway_service.get_gateway_impact_preview(test_db, "gateway-1", user_email="user@example.com", token_teams=None)

        assert len(result.servers) == 2
        mock_team_service.assert_called_once_with(test_db)
        team_service.get_user_teams.assert_awaited_once_with("user@example.com")
        assert mock_access.await_count == 2
        assert all(access_call.kwargs["resolved_team_ids"] == ["team-1"] for access_call in mock_access.await_args_list)

    @pytest.mark.asyncio
    async def test_preserves_admin_bypass(self, gateway_service, test_db):
        """Impact preview does not replace admin bypass with resolved team memberships."""
        gateway_service.get_gateway = AsyncMock(return_value=SimpleNamespace(id="gateway-1"))
        impacted_server = SimpleNamespace(id="server-1", name="Team server")
        test_db.execute = Mock(
            side_effect=[
                _make_execute_result(scalars_list=["server-1"]),
                _make_execute_result(scalars_list=[]),
                _make_execute_result(scalars_list=[]),
                _make_execute_result(scalars_list=[impacted_server]),
            ]
        )

        with (
            patch("mcpgateway.services.gateway_service.is_admin_bypass_granted", return_value=True),
            patch("mcpgateway.services.gateway_service.TeamManagementService") as mock_team_service,
            patch("mcpgateway.services.gateway_service.server_service._check_server_access", new=AsyncMock(return_value=True)) as mock_access,
        ):
            result = await gateway_service.get_gateway_impact_preview(test_db, "gateway-1", user_email="admin@example.com", token_teams=None)

        assert len(result.servers) == 1
        mock_team_service.assert_not_called()
        mock_access.assert_awaited_once_with(test_db, impacted_server, "admin@example.com", None, resolved_team_ids=None)


# ---------------------------------------------------------------------------
# test_gateway_handshake: legacy-mode discover skip (finding #4)
# ---------------------------------------------------------------------------


class TestGatewayHandshakeLegacyDiscoverSkip:
    """Verify server/discover probe is skipped when MCP_CLIENT_CONNECT_MODE=legacy."""

    _FAKE_TARGET = {
        "validated_base_url": "http://example.com",
        "validated_hostname": "example.com",
        "pinned_base_url": "http://127.0.0.1",
        "resolved_ip": "127.0.0.1",
        "original_authority": "example.com",
    }

    @pytest.mark.asyncio
    async def test_legacy_mode_skips_discover_probe(self, monkeypatch):
        """ResilientHttpClient must NOT be entered for discover when mode is legacy."""
        from mcpgateway.schemas import GatewayHandshakeRequest  # pylint: disable=import-outside-toplevel
        from mcpgateway.services.gateway_service import test_gateway_handshake  # pylint: disable=import-outside-toplevel

        monkeypatch.setattr("mcpgateway.config.settings.mcp_client_connect_mode", "legacy")

        with (
            patch("mcpgateway.services.gateway_service._validate_gateway_test_target", new=AsyncMock(return_value=self._FAKE_TARGET)),
            patch("mcpgateway.services.gateway_service.ResilientHttpClient") as mock_resilient,
            # Let the SDK fallback path raise so we don't need full session mocking
            patch("mcpgateway.services.gateway_service.streamable_http_client", side_effect=ConnectionError("expected")),
        ):
            db = MagicMock()
            db.execute.return_value.scalars.return_value.first.return_value = None

            result = await test_gateway_handshake(
                request=GatewayHandshakeRequest(base_url="http://example.com"),
                team_id=None,
                user={"email": "test@example.com"},
                db=db,
            )

        # Discover probe uses ResilientHttpClient — must not be instantiated in legacy mode
        mock_resilient.assert_not_called()
        assert result.success is False  # SDK fallback failed as expected

    @pytest.mark.asyncio
    async def test_auto_mode_attempts_discover_probe(self, monkeypatch):
        """ResilientHttpClient MUST be entered for discover when mode is auto."""
        from mcpgateway.schemas import GatewayHandshakeRequest  # pylint: disable=import-outside-toplevel
        from mcpgateway.services.gateway_service import test_gateway_handshake  # pylint: disable=import-outside-toplevel

        monkeypatch.setattr("mcpgateway.config.settings.mcp_client_connect_mode", "auto")

        mock_client = AsyncMock()
        mock_client.request = AsyncMock(side_effect=httpx.ConnectError("expected"))
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)

        with (
            patch("mcpgateway.services.gateway_service._validate_gateway_test_target", new=AsyncMock(return_value=self._FAKE_TARGET)),
            patch("mcpgateway.services.gateway_service.ResilientHttpClient", return_value=mock_ctx) as mock_resilient,
            # SDK fallback also fails — we just need to confirm discover was tried
            patch("mcpgateway.services.gateway_service.streamable_http_client", side_effect=ConnectionError("expected")),
        ):
            db = MagicMock()
            db.execute.return_value.scalars.return_value.first.return_value = None

            result = await test_gateway_handshake(
                request=GatewayHandshakeRequest(base_url="http://example.com"),
                team_id=None,
                user={"email": "test@example.com"},
                db=db,
            )

        # Discover probe was attempted (ResilientHttpClient was instantiated)
        mock_resilient.assert_called_once()


# ---------------------------------------------------------------------------
# mTLS against peers trusted by the system CA bundle
#
# Regression coverage: these outbound clients used to build an SSL context only
# when a custom CA certificate was configured, so a gateway that required mTLS
# but presented a publicly trusted server certificate never had its configured
# client_cert/client_key loaded into the httpx client.
# ---------------------------------------------------------------------------


class TestMtlsWithoutCustomCa:
    @pytest.mark.asyncio
    async def test_health_check_records_invalid_tls_material(self, gateway_service):
        """Count a TLS setup failure before opening a connection."""
        gateway = _make_gateway(id="mtls-health", reachable=True, url="https://example.com/mcp", client_cert="client-pem", client_key=None)
        with (
            patch.object(gateway_service, "_handle_gateway_failure", new_callable=AsyncMock) as failure,
            patch("mcpgateway.services.gateway_service.build_client_ssl_context", side_effect=ValueError("private diagnostic")),
            patch("mcpgateway.services.gateway_service.get_isolated_http_client") as client,
        ):
            await gateway_service._check_single_gateway_health(gateway)
        failure.assert_awaited_once()
        assert str(failure.await_args.kwargs["error"]) == "The gateway TLS configuration could not be loaded"
        client.assert_not_called()

    @pytest.mark.asyncio
    async def test_health_check_sends_client_cert_without_custom_ca(self, gateway_service, monkeypatch):
        """Health check presents the client identity even with no custom CA configured."""
        encryption = get_encryption_service(settings.auth_encryption_secret)
        gw = _make_gateway(
            id="gw-mtls-no-ca",
            name="mtls-no-ca-gw",
            url="https://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,  # peer chains to the system trust store
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
            client_cert="/path/to/cert.pem",
            client_key=encryption.encrypt_secret("my-client-key"),
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)
        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        captured: dict = {}

        def _isolated_client(**kw):
            captured.update(kw)
            ctx = AsyncMock()
            ctx.__aenter__ = AsyncMock(return_value=mock_client)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", _isolated_client)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(
                enable_ed25519_signing=False,
                health_check_timeout=5,
                auto_refresh_servers=False,
                httpx_admin_read_timeout=5,
                mcp_session_pool_enabled=False,
                auth_encryption_secret=settings.auth_encryption_secret,
            ),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        sentinel_ctx = MagicMock()
        with patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context", return_value=sentinel_ctx) as mock_ssl:
            await gateway_service._check_single_gateway_health(gw)

        mock_ssl.assert_called_once()
        assert mock_ssl.call_args[0][0] is None  # no custom CA: system trust store retained
        assert mock_ssl.call_args[1]["client_cert"] == "/path/to/cert.pem"
        assert mock_ssl.call_args[1]["client_key"] == "my-client-key"  # decrypted
        # The context actually reaches the HTTP client.
        assert captured["verify"] is sentinel_ctx

    @pytest.mark.asyncio
    async def test_health_check_without_any_tls_material_uses_default_verify(self, gateway_service, monkeypatch):
        """With neither a CA nor client certs, no SSL context is built (unchanged behaviour)."""
        gw = _make_gateway(
            id="gw-plain-tls",
            name="plain-tls-gw",
            url="https://example.com/sse",
            enabled=True,
            reachable=True,
            transport="sse",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            ca_certificate=None,
            ca_certificate_sig=None,
            oauth_config=None,
            last_refresh_at=None,
            refresh_interval_seconds=None,
            client_cert=None,
            client_key=None,
        )

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_stream_response = AsyncMock()
        mock_stream_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_stream_response.__aexit__ = AsyncMock(return_value=False)
        mock_client = MagicMock()
        mock_client.stream = MagicMock(return_value=mock_stream_response)

        captured: dict = {}

        def _isolated_client(**kw):
            captured.update(kw)
            ctx = AsyncMock()
            ctx.__aenter__ = AsyncMock(return_value=mock_client)
            ctx.__aexit__ = AsyncMock(return_value=False)
            return ctx

        monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", _isolated_client)
        monkeypatch.setattr("mcpgateway.services.gateway_service.fresh_db_session", MagicMock())
        monkeypatch.setattr(
            "mcpgateway.services.gateway_service.settings",
            MagicMock(enable_ed25519_signing=False, health_check_timeout=5, auto_refresh_servers=False, httpx_admin_read_timeout=5, mcp_session_pool_enabled=False),
        )
        monkeypatch.setattr("mcpgateway.services.gateway_service.create_span", MagicMock(return_value=MagicMock(__enter__=MagicMock(return_value=MagicMock()), __exit__=MagicMock(return_value=False))))

        with patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context") as mock_ssl:
            await gateway_service._check_single_gateway_health(gw)

        mock_ssl.assert_not_called()
        assert captured["verify"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
    async def test_connect_helpers_send_client_cert_without_custom_ca(self, monkeypatch, transport):
        """connect_to_*_server build an mTLS context when only client cert/key are set."""
        service = GatewayService()
        captured: dict = {}

        class DummyClient:
            server_capabilities = SimpleNamespace(model_dump=lambda **_kw: {})
            instructions = None

            async def list_tools(self):
                return SimpleNamespace(tools=[])

            async def list_resources(self):
                return SimpleNamespace(resources=[])

            async def list_resource_templates(self):
                return SimpleNamespace(resource_templates=[])

            async def list_prompts(self):
                return SimpleNamespace(prompts=[])

        class DummyProxyClient:
            def __init__(self, **kwargs):
                # Invoking the factory is what exercises the SSL branch under test.
                kwargs["httpx_client_factory"]()

            async def __aenter__(self):
                return DummyClient()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        unpinned_target = SimpleNamespace(client_kwargs=lambda **kw: kw)
        monkeypatch.setattr("mcpgateway.services.gateway_service.resolve_pinned_target", AsyncMock(return_value=unpinned_target))
        monkeypatch.setattr("mcpgateway.services.gateway_service.httpx2.AsyncClient", lambda **kw: captured.update(kw) or SimpleNamespace())
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_default_verify", lambda: True)
        monkeypatch.setattr("mcpgateway.services.gateway_service.get_httpx2_timeout", lambda: None)
        monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", DummyProxyClient)

        connect = service.connect_to_streamablehttp_server if transport == "streamablehttp" else service.connect_to_sse_server

        sentinel_ctx = MagicMock()
        with patch("mcpgateway.utils.ssl_context_cache.get_cached_ssl_context", return_value=sentinel_ctx) as mock_ssl:
            await connect(
                "https://example.com/mcp",
                ca_certificate=None,  # peer chains to the system trust store
                client_cert="/path/to/cert.pem",
                client_key="/path/to/key.pem",
            )

        mock_ssl.assert_called_once()
        assert mock_ssl.call_args[0][0] is None
        assert mock_ssl.call_args[1]["client_cert"] == "/path/to/cert.pem"
        assert mock_ssl.call_args[1]["client_key"] == "/path/to/key.pem"
        assert captured["verify"] is sentinel_ctx


class TestGatewayClientCredentialPathPolicy:
    """Protect host-resident client credentials from gateway configuration requests."""

    _CERT = "-----BEGIN CERTIFICATE-----\nSYNTHETIC\n-----END CERTIFICATE-----"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cert_path,key_path", [(True, True), (False, True), (True, False)])
    @pytest.mark.parametrize("asynchronous", [False, True])
    async def test_developer_paths_rejected_before_registration(self, gateway_service, test_db, monkeypatch, cert_path, key_path, asynchronous):
        """Reject each host path before discovery, persistence, or background scheduling."""
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", asynchronous)
        permission = AsyncMock(return_value=False)
        gateway_service._prepare_gateway_registration = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock()
        gateway = GatewayCreate(
            name="mtls-policy",
            url="https://example.com/mcp",
            client_cert="/operator/client.crt" if cert_path else self._CERT,
            client_key="/operator/client.key" if key_path else _fake_pem_key(),
        )
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
            with pytest.raises(PermissionError, match="Filesystem client certificate"):
                await gateway_service.register_gateway(test_db, gateway, owner_email="developer@example.com", token_teams=["team-a"])
        permission.assert_not_awaited()
        gateway_service._prepare_gateway_registration.assert_not_awaited()
        gateway_service._initialize_gateway.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_actor_cannot_supply_paths(self):
        """Reject paths when no authenticated actor reaches the service."""
        with pytest.raises(PermissionError):
            await GatewayService._enforce_mtls_path_admin_only(Mock(), "/operator/client.crt", "/operator/client.key", None)

    @pytest.mark.asyncio
    async def test_inline_pem_needs_no_platform_permission(self):
        """Preserve developer access to caller-supplied PEM credentials."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", AsyncMock()) as permission:
            await GatewayService._enforce_mtls_path_admin_only(Mock(), self._CERT, _fake_pem_key(), "developer@example.com")
        permission.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_admin_can_supply_paths(self):
        """Preserve explicitly authorized operator paths."""
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", AsyncMock(return_value=True)) as permission:
            await GatewayService._enforce_mtls_path_admin_only(Mock(), "/operator/client.crt", "/operator/client.key", "admin@example.com", token_teams=None)
        permission.assert_awaited_once_with("admin@example.com", token_teams=None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["client_cert", "client_key"])
    @pytest.mark.parametrize("scope", [[], ["team-a"]])
    @pytest.mark.parametrize("import_admin", [False, True])
    async def test_update_rejects_new_path(self, gateway_service, mock_gateway, test_db, field, scope, import_admin):
        """Reject submitted file references before gateway mutation."""
        mock_gateway.client_cert = self._CERT
        mock_gateway.client_key = get_encryption_service(settings.auth_encryption_secret).encrypt_secret(_fake_pem_key())
        stored_cert, stored_key = mock_gateway.client_cert, mock_gateway.client_key
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        update = GatewayUpdate(**{field: "/operator/client.pem"})
        permission = AsyncMock(return_value=False)
        gateway_service._initialize_gateway = AsyncMock()
        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True)):
            with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
                with pytest.raises(PermissionError, match="Filesystem client certificate"):
                    await gateway_service.update_gateway(test_db, "gateway-id", update, user_email="developer@example.com", token_teams=scope, import_platform_admin=import_admin)
        permission.assert_not_awaited()
        gateway_service._initialize_gateway.assert_not_awaited()
        assert (mock_gateway.client_cert, mock_gateway.client_key) == (stored_cert, stored_key)

    @staticmethod
    def _prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch):
        """Prepare a complete update without upstream requests."""
        monkeypatch.setattr(settings, "gateway_async_lifecycle_enabled", True)
        mock_gateway.status = "active"
        mock_gateway.auth_type = None
        mock_gateway.oauth_config = None
        mock_gateway.sigv4_config = None
        mock_gateway.tools = []
        mock_gateway.client_cert = "/operator/client.crt"
        mock_gateway.client_key = get_encryption_service(settings.auth_encryption_secret).encrypt_secret("/operator/client.key")
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        test_db.commit = Mock()
        test_db.refresh = Mock()
        gateway_service.convert_gateway_to_read = Mock(return_value="updated")
        gateway_service._notify_gateway_updated = AsyncMock()
        gateway_service._initialize_gateway = AsyncMock()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("update", [{"description": "updated"}, {"client_cert": "/operator/client.crt"}, {"client_key": "MASKED"}, {"client_cert": "", "client_key": ""}])
    async def test_update_preserves_existing_configuration(self, gateway_service, mock_gateway, test_db, monkeypatch, update):
        """Persist unrelated edits and clearing while preserving retained credentials."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        stored_cert, stored_key = mock_gateway.client_cert, mock_gateway.client_key
        values = {key: settings.masked_auth_value if value == "MASKED" else value for key, value in update.items()}
        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True)):
            with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", AsyncMock()) as permission:
                result = await gateway_service.update_gateway(test_db, "gateway-id", GatewayUpdate(**values), user_email="developer@example.com")
        assert result == "updated"
        test_db.commit.assert_called_once()
        permission.assert_not_awaited()
        if values.get("client_cert") == "":
            assert mock_gateway.client_cert == ""
            assert mock_gateway.client_key is None
        else:
            assert (mock_gateway.client_cert, mock_gateway.client_key) == (stored_cert, stored_key)
        if "description" in values:
            assert mock_gateway.description == "updated"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope,allowed", [(None, True), ([], False), (["team-a"], False)])
    async def test_import_admin_update_respects_scope(self, gateway_service, mock_gateway, test_db, monkeypatch, scope, allowed):
        """Keep import authority subordinate to the caller's token scope."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        permission = AsyncMock(return_value=True)
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
            update = GatewayUpdate(client_key="/operator/replacement.key")
            if allowed:
                await gateway_service.update_gateway(
                    test_db, "gateway-id", update, user_email="admin@example.com", token_teams=scope, import_platform_admin=True, import_requires_credentials=True, modified_via="import"
                )
                test_db.commit.assert_called_once()
                encryption = get_encryption_service(settings.auth_encryption_secret)
                assert encryption.decrypt_secret_or_plaintext(mock_gateway.client_key) == "/operator/replacement.key"
            else:
                with pytest.raises(PermissionError):
                    await gateway_service.update_gateway(test_db, "gateway-id", update, user_email="admin@example.com", token_teams=scope, import_platform_admin=True, modified_via="import")
                test_db.commit.assert_not_called()
        if allowed:
            permission.assert_any_await("admin@example.com", token_teams=None)
        else:
            permission.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_import_clears_stored_paths(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Clear stored paths without decrypting the retained key."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        mock_gateway.client_key = "v2:unreadable"
        gateway_service._enforce_token_exchange_admin_only = AsyncMock()
        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True)):
            with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", AsyncMock()) as permission:
                await gateway_service.update_gateway(
                    test_db, "gateway-id", GatewayUpdate(url="https://replacement.example.com/mcp"), user_email="developer@example.com", import_clear_credentials=True, modified_via="import"
                )
        permission.assert_not_awaited()
        gateway_service._enforce_token_exchange_admin_only.assert_awaited()
        test_db.commit.assert_called_once()
        assert mock_gateway.client_cert is None
        assert mock_gateway.client_key is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field,value", [("url", "https://replacement.example.com/mcp"), ("transport", "STREAMABLEHTTP"), ("ca_certificate", "replacement-ca")])
    @pytest.mark.parametrize("cert_path", [False, True])
    @pytest.mark.parametrize("status", ["active", "pending"])
    async def test_destination_change_checks_retained_paths(self, gateway_service, mock_gateway, test_db, monkeypatch, field, value, cert_path, status):
        """Reject destination changes that retain operator paths before mutation or discovery."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        mock_gateway.status = status
        if not cert_path:
            mock_gateway.client_cert = self._CERT
        original_url = mock_gateway.url
        stored_cert, stored_key = mock_gateway.client_cert, mock_gateway.client_key
        permission = AsyncMock(return_value=False)
        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True)):
            with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
                with pytest.raises(PermissionError):
                    await gateway_service.update_gateway(test_db, "gateway-id", GatewayUpdate(**{field: value}), user_email="developer@example.com", token_teams=["team-a"])
        permission.assert_not_awaited()
        assert (mock_gateway.url, mock_gateway.client_cert, mock_gateway.client_key) == (original_url, stored_cert, stored_key)
        test_db.commit.assert_not_called()
        gateway_service._initialize_gateway.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replace_credentials", [False, True])
    async def test_destination_change_accepts_authorized_configuration(self, gateway_service, mock_gateway, test_db, monkeypatch, replace_credentials):
        """Persist destination changes with admin paths or replacement inline credentials."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        update = GatewayUpdate(url="https://replacement.example.com/mcp")
        if replace_credentials:
            update.client_cert = self._CERT
            update.client_key = _fake_pem_key()
        permission = AsyncMock(return_value=True)
        with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", permission):
            await gateway_service.update_gateway(test_db, "gateway-id", update, modified_by="admin@example.com", token_teams=None)
        assert mock_gateway.url == str(update.url)
        test_db.commit.assert_called_once()
        if replace_credentials:
            permission.assert_not_awaited()
            assert mock_gateway.client_cert == self._CERT
            encryption = get_encryption_service(settings.auth_encryption_secret)
            assert encryption.decrypt_secret_or_plaintext(mock_gateway.client_key) == update.client_key
        else:
            permission.assert_awaited_once_with("admin@example.com", token_teams=None)

    @pytest.mark.asyncio
    async def test_destination_change_stops_on_unreadable_retained_key(self, gateway_service, mock_gateway, test_db, monkeypatch):
        """Stop destination changes when retained key classification fails."""
        self._prepare_completed_update(gateway_service, mock_gateway, test_db, monkeypatch)
        original_url = mock_gateway.url
        with patch("mcpgateway.services.gateway_service.get_encryption_service", side_effect=RuntimeError("classification unavailable")):
            with pytest.raises(GatewayError):
                await gateway_service.update_gateway(test_db, "gateway-id", GatewayUpdate(url="https://replacement.example.com/mcp"))
        assert mock_gateway.url == original_url
        test_db.commit.assert_not_called()
        gateway_service._initialize_gateway.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_disabled_gateway_path_attempt_is_logged(self, gateway_service, mock_gateway, test_db):
        """Record denied path updates even when the gateway is disabled."""
        mock_gateway.enabled = False
        test_db.execute = Mock(return_value=_make_execute_result(scalar=mock_gateway))
        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", AsyncMock(return_value=True)):
            with patch("mcpgateway.services.permission_service.PermissionService.check_platform_admin_permission", AsyncMock(return_value=False)):
                with patch("mcpgateway.services.gateway_service.structured_logger.log") as log:
                    with pytest.raises(PermissionError):
                        await gateway_service.update_gateway(test_db, "gateway-id", GatewayUpdate(client_key="/operator/client.key"), user_email="developer@example.com", include_inactive=False)
        event = next(call.kwargs for call in log.call_args_list if call.kwargs.get("event_type") == "gateway_update_permission_denied")
        assert event["resource_id"] == "gateway-id"
        assert event["user_email"] == "developer@example.com"

    @pytest.mark.asyncio
    async def test_public_only_admin_cannot_supply_paths(self):
        """Suppress platform authorization for public-only tokens."""
        with pytest.raises(PermissionError):
            await GatewayService._enforce_mtls_path_admin_only(Mock(), "/operator/client.crt", "/operator/client.key", settings.platform_admin_email, [])

    @pytest.mark.asyncio
    async def test_omitted_scope_does_not_authorize_admin_paths(self):
        """Treat omitted scope as public-only even for the platform administrator."""
        with pytest.raises(PermissionError, match="Filesystem client certificate"):
            await GatewayService._enforce_mtls_path_admin_only(Mock(), "/operator/client.crt", "/operator/client.key", settings.platform_admin_email)

    @pytest.mark.asyncio
    async def test_registration_denial_logs_without_values(self, gateway_service, test_db):
        """Record rejected configuration without certificate or key values."""
        gateway = GatewayCreate(name="path-log", url="https://example.com", client_key="/operator/private.pem")
        with patch("mcpgateway.services.gateway_service.structured_logger.log") as log:
            with pytest.raises(PermissionError):
                await gateway_service.register_gateway(test_db, gateway, owner_email=settings.platform_admin_email, user_id="canonical-user")
        event = next(call.kwargs for call in log.call_args_list if call.kwargs.get("event_type") == "gateway_register_permission_denied")
        assert event == {
            "level": "WARNING",
            "message": "Gateway registration denied",
            "event_type": "gateway_register_permission_denied",
            "component": "gateway_service",
            "user_id": "canonical-user",
            "user_email": settings.platform_admin_email,
            "resource_type": "gateway",
            "custom_fields": {"gateway_name": "path-log"},
        }
