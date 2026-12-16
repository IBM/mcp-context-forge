# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for A2A Agent Service functionality.
"""

# Standard
import asyncio
import base64
from datetime import datetime, timezone
import gc
import inspect
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch
import uuid

# Third-Party
import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.cache.a2a_stats_cache import a2a_stats_cache
from mcpgateway.config import settings
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import A2ATask, Base
from mcpgateway.services.a2a_protocol import SENSITIVE_INPUT_EXTENSION_URI
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import A2AAgentCreate, A2AAgentRead, A2AAgentUpdate
from mcpgateway.services.a2a_service import (
    A2AAgentError,
    A2AAgentNameConflictError,
    A2AAgentNotFoundError,
    A2AAgentService,
    A2AAgentToolSyncError,
    A2ARegistrationCleanupError,
    A2ARegistrationToolConflictError,
    A2ARegistrationToolError,
    A2ATaskOwnerError,
)
from mcpgateway.services.encryption_service import get_encryption_service
from mcpgateway.services.tool_service import ToolNameConflictError

from mcpgateway.utils.services_auth import decode_auth, encode_auth

# Local
from tests.helpers.admin_mocks import install_admin_user


pytestmark = pytest.mark.usefixtures("stub_a2a_tool_sync")


@pytest.fixture(autouse=True)
def mock_logging_services():
    """Mock structured_logger and audit_trail to prevent database writes during tests."""
    with (
        patch("mcpgateway.services.a2a_service.structured_logger") as mock_a2a_logger,
        patch("mcpgateway.services.tool_service.structured_logger") as mock_tool_logger,
        patch("mcpgateway.services.tool_service.audit_trail") as mock_tool_audit,
    ):
        mock_a2a_logger.log = MagicMock(return_value=None)
        mock_a2a_logger.info = MagicMock(return_value=None)
        mock_tool_logger.log = MagicMock(return_value=None)
        mock_tool_logger.info = MagicMock(return_value=None)
        mock_tool_audit.log_action = MagicMock(return_value=None)
        yield {"structured_logger": mock_a2a_logger, "tool_logger": mock_tool_logger, "tool_audit": mock_tool_audit}


@pytest.fixture(autouse=True)
def bypass_uaid_security_for_tests(monkeypatch):
    """Bypass UAID security validation for non-security tests.

    This fixture uses autouse=True to globally disable UAID security checks
    for all tests in this file. This is necessary because most tests focus on
    A2A agent functionality rather than security validation, and the fail-closed
    default (empty UAID_ALLOWED_DOMAINS) would cause all tests to fail.

    Security-focused tests (e.g., TestCrossGatewayRoutingCoverage) override
    this fixture to re-enable security validation and test allowlist behavior.

    Uses monkeypatch instead of patch() to allow individual tests to override
    specific settings without conflicts.
    """
    # Use monkeypatch to allow individual test overrides
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allow_all_domains", True)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_forward_auth", True)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_max_federation_hops", 5)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.mcpgateway_a2a_default_timeout", 30)


@pytest.fixture(autouse=True)
def mock_local_a2a_pinning_for_existing_tests(monkeypatch):
    """Route isolated local A2A clients through existing shared-client mocks."""

    async def passthrough_pinning(prepared, *_args, **_kwargs):
        return SimpleNamespace(endpoint_url=prepared.endpoint_url, headers=dict(prepared.headers), extensions={})

    class ClientAdapter:
        def __init__(self, client):
            self._client = client

        def __getattr__(self, name):
            return getattr(self._client, name)

        async def post(self, url, **kwargs):
            try:
                return await self._client.post(url, **kwargs)
            except TypeError as exc:
                if "extensions" not in str(exc):
                    raise
                kwargs.pop("extensions", None)
                return await self._client.post(url, **kwargs)

    class IsolatedClientCtx:
        async def __aenter__(self):
            # First-Party
            from mcpgateway.services.http_client_service import get_http_client

            return ClientAdapter(await get_http_client())

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr("mcpgateway.services.a2a_service.prepare_pinned_a2a_invocation", passthrough_pinning)
    monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", lambda **_kwargs: IsolatedClientCtx())


SECRET_ANSWER = "FAKE-TOKEN-not-a-real-secret-0000"  # pragma: allowlist secret


def _task_reply_echoing(echo: str) -> dict:
    """Return an agent reply that repeats ``echo`` in status.message, an artifact and history."""
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "result": {
            "id": "t1",
            "contextId": "ctx-1",
            "status": {"state": "completed", "message": {"role": "agent", "parts": [{"text": echo}, {"text": "Done."}]}},
            "artifacts": [{"artifactId": "a1", "parts": [{"text": echo}]}],
            "history": [{"role": "agent", "parts": [{"text": "Thanks, the agent kept the rest of the text."}, {"text": f"Stored {echo} for you"}]}],
        },
    }


class TestA2AAgentService:
    """Test suite for A2A Agent Service."""

    def setup_method(self):
        """Clear the A2A stats cache before each test to ensure isolation."""
        a2a_stats_cache.invalidate()

    @pytest.fixture
    def service(self):
        """Create A2A agent service instance."""
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def sample_agent_create(self):
        """Sample A2A agent creation data."""
        return A2AAgentCreate(
            name="test-agent",
            description="Test agent for unit tests",
            endpoint_url="https://api.example.com/agent",
            agent_type="custom",
            auth_username="user",
            auth_password="dummy_pass",  # pragma: allowlist secret
            protocol_version="1.0",
            capabilities={"chat": True, "tools": False},
            config={"max_tokens": 1000},
            auth_type="basic",
            auth_value="encode-auth-value",
            tags=["test", "ai"],
        )

    @pytest.fixture
    def sample_db_agent(self):
        """Sample database A2A agent."""
        agent_id = uuid.uuid4().hex
        return DbA2AAgent(
            id=agent_id,
            name="test-agent",
            slug="test-agent",
            description="Test agent for unit tests",
            endpoint_url="https://api.example.com/agent",
            agent_type="custom",
            protocol_version="1.0",
            capabilities={"chat": True, "tools": False},
            config={"max_tokens": 1000},
            auth_type="basic",
            auth_value="encoded-auth-value",
            enabled=True,
            reachable=True,
            tags=[{"id": "test", "label": "test"}, {"id": "ai", "label": "ai"}],
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            version=1,
            metrics=[],
        )

    async def test_initialize(self, service):
        """Test service initialization."""
        assert not service._initialized
        await service.initialize()
        assert service._initialized

    async def test_shutdown(self, service):
        """Test service shutdown."""
        await service.initialize()
        assert service._initialized
        await service.shutdown()
        assert not service._initialized

    async def test_register_agent_success(self, service, mock_db, sample_agent_create):
        """Test successful agent registration."""
        # Mock database queries
        mock_db.execute.return_value.scalar_one_or_none.return_value = None  # No existing agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        mock_db.get.side_effect = lambda model, _id, **kwargs: next(entry.args[0] for entry in mock_db.add.call_args_list if isinstance(entry.args[0], model))

        # Mock service method to return a MagicMock (simulate ToolRead)
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Patch ToolRead.model_validate to accept the dict without error
        # First-Party
        import mcpgateway.schemas

        if hasattr(mcpgateway.schemas.ToolRead, "model_validate"):
            # Standard
            from unittest.mock import patch

            with patch.object(mcpgateway.schemas.ToolRead, "model_validate", return_value=MagicMock()):
                await service.register_agent(mock_db, sample_agent_create)
        else:
            await service.register_agent(mock_db, sample_agent_create)

        # Verify
        # The stubbed tool creation adds and commits nothing, so only the agent is written here.
        assert mock_db.add.call_count == 1
        assert mock_db.commit.call_count == 1
        assert service.convert_agent_to_read.called

    async def test_register_agent_removes_agent_and_unfinished_tool_after_tool_failure(self, service, monkeypatch):
        """Roll back an unfinished tool write, remove the committed agent, and fail the registration."""
        async def failed_tool_creation(db, **_kwargs):
            tool = DbTool(original_name="pending-tool", url="https://agent.example.com", integration_type="A2A", request_type="POST", input_schema={})
            db.add(tool)
            db.flush()
            raise RuntimeError("Tool step failed")

        monkeypatch.setattr("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", failed_tool_creation)
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", MagicMock)
        agent = A2AAgentCreate(name="Agent", endpoint_url="https://agent.example.com")
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                with pytest.raises(A2ARegistrationToolError, match="could not create its tool") as raised:
                    await service.register_agent(db, agent, created_by="owner@example.com")
                assert not isinstance(raised.value, A2ARegistrationCleanupError)
            with Session(engine) as db:
                assert db.scalar(select(DbA2AAgent.id)) is None
                assert db.scalar(select(DbTool.id)) is None
        finally:
            engine.dispose()

    async def test_register_agent_encrypts_oauth_sensitive_values(self, service, mock_db):
        """register_agent encrypts oauth_config secret values before persistence."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        captured_agent = None

        def _capture_add(obj):
            nonlocal captured_agent
            if isinstance(obj, DbA2AAgent):
                captured_agent = obj

        mock_db.add = MagicMock(side_effect=_capture_add)
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        agent_data = A2AAgentCreate(
            name="oauth-agent",
            description="oauth",
            endpoint_url="https://api.example.com/agent",
            agent_type="custom",
            protocol_version="1.0",
            capabilities={},
            config={},
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "cid",
                "client_secret": "super-secret",  # pragma: allowlist secret
                "password": "pw",  # pragma: allowlist secret
                "token_url": "https://auth.example.com/token",
                "username": "svc-user",
            },
            tags=[],
        )

        with patch("mcpgateway.schemas.ToolRead.model_validate", return_value=MagicMock()):
            await service.register_agent(mock_db, agent_data)

        assert captured_agent is not None
        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(captured_agent.oauth_config["client_secret"])
        assert encryption.is_encrypted(captured_agent.oauth_config["password"])
        assert captured_agent.oauth_config["grant_type"] == "client_credentials"

    async def test_register_agent_name_conflict(self, service, mock_db, sample_agent_create):
        """Test agent registration with name conflict."""
        # Mock existing agent
        existing_agent = MagicMock()
        existing_agent.enabled = True
        existing_agent.id = uuid.uuid4().hex
        mock_db.execute.return_value.scalar_one_or_none.return_value = existing_agent

        # Execute and verify exception
        with pytest.raises(A2AAgentNameConflictError):
            await service.register_agent(mock_db, sample_agent_create)

    async def test_list_agents_all_active(self, service, mock_db, sample_db_agent):
        """Test listing all active agents."""
        # Mock database query
        mock_db.execute.return_value.scalars.return_value.all.return_value = [sample_db_agent]
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Execute
        result = await service.list_agents(mock_db, include_inactive=False)

        # Verify
        assert service.convert_agent_to_read.called
        assert len(result) >= 0  # Should return mocked results

    async def test_list_agents_with_tags(self, service, mock_db, sample_db_agent):
        """Test listing agents filtered by tags."""
        # Mock database query and dialect for json_contains_expr
        mock_db.execute.return_value.scalars.return_value.all.return_value = [sample_db_agent]
        mock_db.get_bind.return_value.dialect.name = "sqlite"
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Execute
        await service.list_agents(mock_db, tags=["test"])

        # Verify
        assert service.convert_agent_to_read.called

    async def test_get_agent_success(self, service, mock_db, sample_db_agent):
        """Test successful agent retrieval by ID."""
        # Mock database query
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Execute
        await service.get_agent(mock_db, sample_db_agent.id)

        # Verify
        assert service.convert_agent_to_read.called

    async def test_get_agent_not_found(self, service, mock_db):
        """Test agent retrieval with non-existent ID."""
        # Mock database query returning None
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        # Execute and verify exception
        with pytest.raises(A2AAgentNotFoundError):
            await service.get_agent(mock_db, "non-existent-id")

    async def test_get_agent_by_name_success(self, service, mock_db, sample_db_agent):
        """Test successful agent retrieval by name."""
        # Mock database query
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Execute
        await service.get_agent_by_name(mock_db, sample_db_agent.name)

        # Verify
        assert service.convert_agent_to_read.called

    async def test_update_agent_success(self, service, mock_db, sample_db_agent):
        """Test successful agent update."""
        # Set version attribute to avoid TypeError
        sample_db_agent.version = 1

        # Mock get_for_update to return the agent
        with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get_for_update:
            mock_get_for_update.return_value = sample_db_agent

            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()

            # Mock the convert_agent_to_read method properly
            with patch.object(service, "convert_agent_to_read") as mock_schema:
                mock_schema.return_value = MagicMock()

                # Create update data
                update_data = A2AAgentUpdate(description="Updated description")

                # Execute (keep mock active during call)
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

                # Verify
                mock_db.commit.assert_called_once()
                assert mock_schema.called
                assert sample_db_agent.version == 2  # Should be incremented

    async def test_update_agent_skills_only_preserves_capabilities(self, service, mock_db, sample_db_agent):
        """A request that sends only skills stores them as dicts and leaves capabilities intact."""
        sample_db_agent.version = 1
        sample_db_agent.capabilities = {"streaming": True, "pushNotifications": True}
        skill = {"id": "summarize", "name": "Summarize", "description": "Summarize text", "tags": ["text"]}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(skills=[skill]))

        assert sample_db_agent.skills == [skill]
        assert sample_db_agent.capabilities == {"streaming": True, "pushNotifications": True}

    async def test_update_agent_empty_skills_blocks_capabilities_fallback(self, service, mock_db, sample_db_agent):
        """An explicit empty skills list is stored and wins over legacy capabilities skills."""
        from mcpgateway.services.a2a_protocol import get_agent_skills

        sample_db_agent.version = 1
        sample_db_agent.capabilities = {"skills": [{"id": "legacy"}]}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(skills=[]))

        assert sample_db_agent.skills == []
        assert get_agent_skills(sample_db_agent) == []

    def test_get_agent_skills_logs_malformed_value(self, caplog):
        """A non-list skills value yields an empty list and a warning naming the agent."""
        from types import SimpleNamespace

        from mcpgateway.services.a2a_protocol import get_agent_skills

        with caplog.at_level("WARNING"):
            assert get_agent_skills(SimpleNamespace(id="agent-1", skills=None, capabilities={"skills": "oops"})) == []
        assert "agent-1" in caplog.text

    async def test_update_agent_team_id_rejects_nonexistent_team(self, service, mock_db, sample_db_agent):
        """Reassigning an agent to a non-existent team must raise A2AAgentError."""
        sample_db_agent.version = 1
        sample_db_agent.team_id = "00000000-0000-0000-0000-000000000001"

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_query = MagicMock()
            mock_query.filter.return_value = mock_query
            mock_query.first.return_value = None  # team not found
            mock_db.query.return_value = mock_query

            update_data = A2AAgentUpdate(team_id="00000000-0000-0000-0000-000000000099")

            with pytest.raises(A2AAgentError, match="not found"):
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

    async def test_update_agent_visibility_team_without_team_id_rejects(self, service, mock_db, sample_db_agent):
        """Setting visibility to 'team' without any team_id must raise A2AAgentError."""
        sample_db_agent.version = 1
        sample_db_agent.team_id = None

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_query = MagicMock()
            mock_query.filter.return_value = mock_query
            mock_query.first.return_value = None
            mock_db.query.return_value = mock_query

            update_data = A2AAgentUpdate(visibility="team")

            with pytest.raises(A2AAgentError, match="without a team_id"):
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

    async def test_update_agent_team_id_rejects_non_owner(self, service, mock_db, sample_db_agent):
        """Reassigning an agent to a team where user is not owner must raise."""
        # First-Party
        from mcpgateway.services.a2a_service import _validate_a2a_team_assignment

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        # Team exists but membership check returns None
        mock_query.first.side_effect = [MagicMock(), None]

        mock_session = MagicMock()
        mock_session.query.return_value = mock_query

        with pytest.raises(ValueError, match="membership"):
            _validate_a2a_team_assignment(mock_session, "user@example.com", "00000000-0000-0000-0000-000000000099")

    async def test_update_agent_team_id_skips_ownership_without_user_email(self, service, mock_db, sample_db_agent):
        """System updates without user_email skip ownership checks and persist team_id."""
        sample_db_agent.version = 1
        sample_db_agent.team_id = "00000000-0000-0000-0000-000000000001"

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            mock_query = MagicMock()
            mock_query.filter.return_value = mock_query
            mock_query.first.return_value = MagicMock()  # Team exists
            mock_db.query.return_value = mock_query

            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(team_id="00000000-0000-0000-0000-000000000099")
                await service.update_agent(mock_db, sample_db_agent.id, update_data, user_email=None)

        # UUID is normalized by schema
        assert sample_db_agent.team_id == "00000000000000000000000000000099"

    async def test_update_agent_encrypts_oauth_sensitive_values(self, service, mock_db, sample_db_agent):
        """update_agent encrypts oauth_config secrets before saving."""
        sample_db_agent.version = 1
        sample_db_agent.oauth_config = None

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(
                    oauth_config={
                        "grant_type": "client_credentials",
                        "client_id": "cid",
                        "client_secret": "new-secret",  # pragma: allowlist secret
                        "password": "new-pw",  # pragma: allowlist secret
                        "token_url": "https://auth.example.com/token",
                    }
                )
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        encryption = get_encryption_service(settings.auth_encryption_secret)
        assert encryption.is_encrypted(sample_db_agent.oauth_config["client_secret"])
        assert encryption.is_encrypted(sample_db_agent.oauth_config["password"])
        assert sample_db_agent.oauth_config["grant_type"] == "client_credentials"

    async def test_update_agent_oauth_masked_placeholder_preserves_existing_secret(self, service, mock_db, sample_db_agent):
        """Masked oauth secret placeholders preserve existing encrypted values."""
        sample_db_agent.version = 1
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_secret": existing_secret}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(
                    oauth_config={
                        "grant_type": "client_credentials",
                        "client_secret": settings.masked_auth_value,
                    }
                )
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.oauth_config["client_secret"] == existing_secret

    async def test_update_agent_masked_secret_with_changed_token_url_is_refused(self, service, mock_db, sample_db_agent):
        """A masked secret cannot follow a changed token URL, so the stored secret never reaches a new host."""
        sample_db_agent.version = 1
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_secret": existing_secret, "token_url": "https://idp.example.com/token"}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_secret": settings.masked_auth_value, "token_url": "https://attacker.example.com/token"})
            with pytest.raises(A2AAgentError, match="client secret again"):
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.oauth_config["token_url"] == "https://idp.example.com/token"
        assert sample_db_agent.oauth_config["client_secret"] == existing_secret
        mock_db.commit.assert_not_called()

    async def _update_oauth_agent(self, service, mock_db, agent, update_data):
        """Run update_agent on ``agent`` with the row lookup and commit stubbed."""
        agent.version = 1
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                await service.update_agent(mock_db, agent.id, update_data)

    @pytest.mark.parametrize(
        "update_kwargs,stored_auth_type,missing",
        [
            ({"oauth_config": {"grant_type": "client_credentials", "client_id": "cid"}}, "oauth", "client_secret"),
            ({"oauth_config": {"grant_type": "client_credentials", "client_secret": "s"}}, "oauth", "client_id"),  # pragma: allowlist secret
            ({"auth_type": "oauth"}, "bearer", "client_id"),
            ({"auth_type": "oauth", "oauth_config": {"grant_type": "client_credentials", "token_url": "https://idp.example.com/token"}}, "bearer", "client_id"),
        ],
        ids=["drops-secret", "drops-client-id", "switch-without-config", "switch-with-partial-config"],
    )
    async def test_update_agent_refuses_oauth_state_without_credentials(self, service, mock_db, sample_db_agent, update_kwargs, stored_auth_type, missing):
        """An update cannot leave an OAuth agent without the credentials its token method needs."""
        sample_db_agent.auth_type = stored_auth_type
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "enc"} if stored_auth_type == "oauth" else None  # pragma: allowlist secret

        with pytest.raises(A2AAgentError, match=f"oauth_config.{missing} is required"):
            await self._update_oauth_agent(service, mock_db, sample_db_agent, A2AAgentUpdate(**update_kwargs))

        mock_db.commit.assert_not_called()

    async def test_update_agent_keeps_stored_secret_when_oauth_config_is_resent_masked(self, service, mock_db, sample_db_agent):
        """A masked secret keeps the stored one, so the merged config still has both credentials."""
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        sample_db_agent.auth_type = "oauth"
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_id": "cid", "client_secret": existing_secret}

        update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_id": "cid", "client_secret": settings.masked_auth_value})
        await self._update_oauth_agent(service, mock_db, sample_db_agent, update_data)

        assert sample_db_agent.oauth_config["client_secret"] == existing_secret

    async def test_update_agent_unrelated_edit_does_not_check_oauth_credentials(self, service, mock_db, sample_db_agent):
        """An update that touches neither auth_type nor oauth_config leaves a legacy credential-less agent editable."""
        sample_db_agent.auth_type = "oauth"
        sample_db_agent.oauth_config = {"grant_type": "client_credentials"}

        await self._update_oauth_agent(service, mock_db, sample_db_agent, A2AAgentUpdate(description="new text"))

        assert sample_db_agent.description == "new text"

    async def test_update_agent_oauth_method_none_needs_no_credentials(self, service, mock_db, sample_db_agent):
        """The none token method switches to OAuth without a client_id or client_secret."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.oauth_config = None
        config = {"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "token_endpoint_auth_method": "none"}

        await self._update_oauth_agent(service, mock_db, sample_db_agent, A2AAgentUpdate(auth_type="oauth", oauth_config=config))

        assert sample_db_agent.auth_type == "oauth"

    @pytest.mark.parametrize(
        "stored_discovery,new_discovery",
        [
            (
                {"grant_type": "client_credentials", "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"},
                {"grant_type": "client_credentials", "openIdConnectUrl": "https://attacker.example.com/.well-known/openid-configuration"},
            ),
            (None, {"grant_type": "client_credentials", "openIdConnectUrl": "https://attacker.example.com/.well-known/openid-configuration"}),
            ({"grant_type": "client_credentials", "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"}, None),
        ],
    )
    async def test_update_agent_masked_secret_with_changed_discovery_url_is_refused(self, service, mock_db, sample_db_agent, stored_discovery, new_discovery):
        """A discovery URL change cannot redirect a preserved client secret to another host."""
        sample_db_agent.version = 1
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_secret": existing_secret, "discovery": stored_discovery}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_secret": settings.masked_auth_value, "discovery": new_discovery})
            with pytest.raises(A2AAgentError, match="discovery URL"):
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.oauth_config["discovery"] == stored_discovery
        assert sample_db_agent.oauth_config["client_secret"] == existing_secret
        mock_db.commit.assert_not_called()

    @pytest.mark.parametrize("reenter_secret", [False, True])
    async def test_update_agent_discovery_url_with_secret_is_accepted(self, service, mock_db, sample_db_agent, reenter_secret):
        """An unchanged discovery URL preserves secrets; a new URL requires re-entry."""
        sample_db_agent.version = 1
        encryption = get_encryption_service(settings.auth_encryption_secret)
        existing_secret = await encryption.encrypt_secret_async("existing-secret")
        stored_discovery = {"grant_type": "client_credentials", "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"}
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_secret": existing_secret, "discovery": stored_discovery}
        new_discovery = {"grant_type": "client_credentials", "openIdConnectUrl": "https://idp2.example.com/.well-known/openid-configuration"} if reenter_secret else dict(stored_discovery)
        secret = "brand-new" if reenter_secret else settings.masked_auth_value  # pragma: allowlist secret

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_secret": secret, "discovery": new_discovery})
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.oauth_config["discovery"] == new_discovery
        if reenter_secret:
            assert await encryption.decrypt_secret_async(sample_db_agent.oauth_config["client_secret"]) == secret
        else:
            assert sample_db_agent.oauth_config["client_secret"] == existing_secret

    async def test_update_agent_new_secret_with_changed_token_url_is_accepted(self, service, mock_db, sample_db_agent):
        """Sending the secret again lets the token URL change."""
        sample_db_agent.version = 1
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_secret": "old", "token_url": "https://idp.example.com/token"}  # pragma: allowlist secret

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_secret": "brand-new", "token_url": "https://idp2.example.com/token"})  # pragma: allowlist secret
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.oauth_config["token_url"] == "https://idp2.example.com/token"

    async def test_update_agent_oauth_clearing_resource_removes_stored_value(self, service, mock_db, sample_db_agent):
        """An update without Resource removes the stored resource, so the audience is derived again."""
        sample_db_agent.version = 1
        sample_db_agent.oauth_config = {"grant_type": "client_credentials", "client_id": "cid", "resource": "https://api.example.com"}

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "client_id": "cid"})
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert "resource" not in sample_db_agent.oauth_config

    async def test_update_agent_non_auth_preserves_verified(self, service, mock_db, sample_db_agent):
        """A save that keeps the credential leaves ``unverified`` False although the ciphertext changes."""
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-API-Key": "real-secret-123"})  # pragma: allowlist secret
        sample_db_agent.unverified = False

        await self._run_update(service, mock_db, sample_db_agent, auth_type="authheaders", auth_header_key="X-API-Key", auth_header_value=settings.masked_auth_value)

        assert sample_db_agent.unverified is False

    async def test_update_agent_credentials_resets_unverified(self, service, mock_db, sample_db_agent):
        """A new credential value marks the agent as unverified."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Bearer old"})  # pragma: allowlist secret
        sample_db_agent.unverified = False

        await self._run_update(service, mock_db, sample_db_agent, auth_type="bearer", auth_token="new-token")  # pragma: allowlist secret

        assert sample_db_agent.unverified is True

    async def test_update_agent_remove_credentials_clears_unverified(self, service, mock_db, sample_db_agent):
        """Removing the credential leaves nothing to verify."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Bearer old"})  # pragma: allowlist secret
        sample_db_agent.unverified = True

        await self._run_update(service, mock_db, sample_db_agent, auth_type=None)

        assert sample_db_agent.unverified is False

    async def test_update_agent_masked_auth_headers_preserves_existing_values(self, service, mock_db, sample_db_agent):
        """Masked auth_headers placeholders preserve existing encrypted header values (issue #3637)."""
        sample_db_agent.version = 1
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-API-Key": "real-secret-123", "X-Client-ID": "real-client-456"})  # pragma: allowlist secret

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                # Simulate what the UI sends: masked values for unchanged headers
                update_data = A2AAgentUpdate(
                    auth_type="authheaders",
                    auth_headers=[
                        {"key": "X-API-Key", "value": settings.masked_auth_value},
                        {"key": "X-Client-ID", "value": settings.masked_auth_value},
                    ],
                )
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        # First-Party
        from mcpgateway.utils.services_auth import decode_auth

        persisted = decode_auth(sample_db_agent.auth_value)
        assert persisted["X-API-Key"] == "real-secret-123", "Masked placeholder must not overwrite real credential"
        assert persisted["X-Client-ID"] == "real-client-456", "Masked placeholder must not overwrite real credential"

    async def test_update_agent_mixed_masked_and_new_auth_headers(self, service, mock_db, sample_db_agent):
        """When some headers are masked and one is changed, only the changed header is updated."""
        sample_db_agent.version = 1
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-API-Key": "original-secret", "X-Client-ID": "original-client"})  # pragma: allowlist secret

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate(
                    auth_type="authheaders",
                    auth_headers=[
                        {"key": "X-API-Key", "value": settings.masked_auth_value},  # unchanged
                        {"key": "X-Client-ID", "value": "new-client-value"},  # user changed this
                    ],
                )
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        # First-Party
        from mcpgateway.utils.services_auth import decode_auth

        persisted = decode_auth(sample_db_agent.auth_value)
        assert persisted["X-API-Key"] == "original-secret", "Unchanged masked header must be preserved"
        assert persisted["X-Client-ID"] == "new-client-value", "Changed header must be updated"

    async def _run_update(self, service, mock_db, agent, **fields):
        """Run update_agent with the Admin UI form shape (auth_value submitted as an empty string)."""
        agent.version = 1
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                await service.update_agent(mock_db, agent.id, A2AAgentUpdate(auth_value="", **fields))

    @staticmethod
    def _basic(user, pw):
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}

    async def test_update_agent_admin_form_masked_basic_preserves_credential(self, service, mock_db, sample_db_agent):
        """Admin form resubmits the mask for an unchanged basic credential; the stored value stays."""
        sample_db_agent.auth_type = "basic"
        stored = encode_auth(self._basic("real", "pw"))  # pragma: allowlist secret
        sample_db_agent.auth_value = stored

        await self._run_update(service, mock_db, sample_db_agent, auth_type="basic", auth_username="real", auth_password=settings.masked_auth_value)

        assert sample_db_agent.auth_value == stored

    async def test_update_agent_admin_form_masked_bearer_preserves_credential(self, service, mock_db, sample_db_agent):
        """Admin form resubmits the mask for an unchanged bearer token; the stored value stays."""
        sample_db_agent.auth_type = "bearer"
        stored = encode_auth({"Authorization": "Bearer real-token"})  # pragma: allowlist secret
        sample_db_agent.auth_value = stored

        await self._run_update(service, mock_db, sample_db_agent, auth_type="bearer", auth_token=settings.masked_auth_value)

        assert sample_db_agent.auth_value == stored

    async def test_update_agent_admin_form_masked_authheader_preserves_credential(self, service, mock_db, sample_db_agent):
        """Admin form resubmits the mask for an unchanged custom header; the stored value stays."""
        sample_db_agent.auth_type = "authheaders"
        stored = encode_auth({"X-A": "real-a"})  # pragma: allowlist secret
        sample_db_agent.auth_value = stored

        await self._run_update(service, mock_db, sample_db_agent, auth_type="authheaders", auth_header_key="X-A", auth_header_value=settings.masked_auth_value)

        assert sample_db_agent.auth_value == stored

    async def test_update_agent_admin_form_masked_multi_header_preserves_credential(self, service, mock_db, sample_db_agent):
        """Admin form resubmits masks for multi-header auth; the stored values stay (issue #3637)."""
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-A": "real-a", "X-B": "real-b"})  # pragma: allowlist secret

        await self._run_update(
            service,
            mock_db,
            sample_db_agent,
            auth_type="authheaders",
            auth_headers=[{"key": "X-A", "value": settings.masked_auth_value}, {"key": "X-B", "value": settings.masked_auth_value}],
        )

        assert decode_auth(sample_db_agent.auth_value) == {"X-A": "real-a", "X-B": "real-b"}

    async def test_update_agent_rotates_basic_credential(self, service, mock_db, sample_db_agent):
        """A new basic password replaces the stored credential."""
        sample_db_agent.auth_type = "basic"
        sample_db_agent.auth_value = encode_auth(self._basic("real", "old"))  # pragma: allowlist secret

        await self._run_update(service, mock_db, sample_db_agent, auth_type="basic", auth_username="real", auth_password="new")  # pragma: allowlist secret

        assert decode_auth(sample_db_agent.auth_value) == self._basic("real", "new")

    async def test_update_agent_rotates_bearer_credential(self, service, mock_db, sample_db_agent):
        """A new bearer token replaces the stored credential."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Bearer old"})  # pragma: allowlist secret

        await self._run_update(service, mock_db, sample_db_agent, auth_type="bearer", auth_token="new-token")  # pragma: allowlist secret

        assert decode_auth(sample_db_agent.auth_value) == {"Authorization": "Bearer new-token"}

    async def test_update_agent_rotates_authheaders_credential(self, service, mock_db, sample_db_agent):
        """A new custom header value replaces the stored credential."""
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-A": "old"})  # pragma: allowlist secret

        await self._run_update(service, mock_db, sample_db_agent, auth_type="authheaders", auth_header_key="X-A", auth_header_value="new-value")  # pragma: allowlist secret

        assert decode_auth(sample_db_agent.auth_value) == {"X-A": "new-value"}

    async def test_update_agent_new_username_with_masked_password_keeps_stored_password(self, service, mock_db, sample_db_agent):
        """A new username with a masked password pairs the new username with the stored password."""
        sample_db_agent.auth_type = "basic"
        sample_db_agent.auth_value = encode_auth(self._basic("old-user", "stored-pw"))  # pragma: allowlist secret

        await self._run_update(service, mock_db, sample_db_agent, auth_type="basic", auth_username="new-user", auth_password=settings.masked_auth_value)

        assert decode_auth(sample_db_agent.auth_value) == self._basic("new-user", "stored-pw")  # pragma: allowlist secret

    async def test_update_agent_new_username_with_masked_password_without_stored_basic_rejected(self, service, mock_db, sample_db_agent):
        """A masked password without stored basic credentials returns a validation error."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Bearer x"})  # pragma: allowlist secret

        with pytest.raises(A2AAgentError, match="auth_password"):
            await self._run_update(service, mock_db, sample_db_agent, auth_type="basic", auth_username="new-user", auth_password=settings.masked_auth_value)

    async def test_update_agent_not_found(self, service, mock_db):
        """Test updating non-existent agent."""
        # Mock get_for_update to return None (agent not found)
        with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get_for_update:
            mock_get_for_update.return_value = None
            update_data = A2AAgentUpdate(description="Updated description")

            # Execute and verify exception
            with pytest.raises(A2AAgentNotFoundError):
                await service.update_agent(mock_db, "non-existent-id", update_data)

    async def test_update_agent_owner_email_not_overwritten(self, service, mock_db, sample_db_agent):
        """owner_email submitted in an update payload must be silently ignored."""
        sample_db_agent.version = 1
        sample_db_agent.owner_email = "original@example.com"

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()

            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                update_data = A2AAgentUpdate.model_construct(owner_email="attacker@example.com")
                await service.update_agent(mock_db, sample_db_agent.id, update_data)

        assert sample_db_agent.owner_email == "original@example.com"

    async def test_set_agent_state_success(self, service, mock_db, sample_db_agent):
        """Test successful agent state change."""
        # Mock database query
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Execute
        await service.set_agent_state(mock_db, sample_db_agent.id, False)

        # Verify
        assert sample_db_agent.enabled is False
        mock_db.commit.assert_called_once()
        assert service.convert_agent_to_read.called

    async def test_set_agent_state_deactivate_clears_reachability(self, service, mock_db, sample_db_agent):
        """A disabled agent reports no observation."""
        sample_db_agent.reachable = True
        sample_db_agent.last_seen = datetime.now(timezone.utc)
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        await service.set_agent_state(mock_db, sample_db_agent.id, False)

        assert sample_db_agent.reachable is None
        assert sample_db_agent.last_seen is None

    async def test_set_agent_state_activate_does_not_invent_observation(self, service, mock_db, sample_db_agent):
        """Activation without an explicit reachable value leaves the status unobserved."""
        sample_db_agent.reachable = None
        sample_db_agent.last_seen = None
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        await service.set_agent_state(mock_db, sample_db_agent.id, True)

        assert sample_db_agent.reachable is None
        assert sample_db_agent.last_seen is None

    async def test_delete_agent_success(self, service, mock_db, sample_db_agent):
        """Test successful agent deletion."""
        # Mock database query
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()

        # Execute
        await service.delete_agent(mock_db, sample_db_agent.id)

        # Verify
        mock_db.delete.assert_called_once_with(sample_db_agent)
        mock_db.commit.assert_called_once()

    @pytest.mark.parametrize("operation", ["update", "state", "delete"])
    async def test_mutation_denied_when_agent_outside_token_team_scope(self, service, mock_db, sample_db_agent, operation):
        """A token scoped to Team A must not mutate a Team B agent, even for its owner."""
        sample_db_agent.visibility = "team"
        sample_db_agent.team_id = "team-b"
        sample_db_agent.owner_email = "owner@example.com"
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with pytest.raises(PermissionError, match="token's team scope"):
                if operation == "update":
                    await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(visibility="public"), user_email="owner@example.com", token_teams=["team-a"])
                elif operation == "state":
                    await service.set_agent_state(mock_db, sample_db_agent.id, False, user_email="owner@example.com", token_teams=["team-a"])
                else:
                    await service.delete_agent(mock_db, sample_db_agent.id, user_email="owner@example.com", token_teams=["team-a"])

        mock_db.commit.assert_not_called()
        mock_db.delete.assert_not_called()
        assert sample_db_agent.visibility == "team"
        assert sample_db_agent.enabled is True

    @pytest.mark.parametrize("operation", ["update", "state", "delete"])
    async def test_mutation_denied_for_public_only_token_on_team_agent(self, service, mock_db, sample_db_agent, operation):
        """A public-only token (empty teams) must not mutate a non-public agent."""
        sample_db_agent.visibility = "team"
        sample_db_agent.team_id = "team-b"
        sample_db_agent.owner_email = "owner@example.com"
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with pytest.raises(PermissionError, match="token's team scope"):
                if operation == "update":
                    await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(description="x"), user_email="owner@example.com", token_teams=[])
                elif operation == "state":
                    await service.set_agent_state(mock_db, sample_db_agent.id, False, user_email="owner@example.com", token_teams=[])
                else:
                    await service.delete_agent(mock_db, sample_db_agent.id, user_email="owner@example.com", token_teams=[])

    async def test_mutation_allowed_when_agent_inside_token_team_scope(self, service, mock_db, sample_db_agent):
        """A token scoped to the agent's team passes the token team check."""
        sample_db_agent.visibility = "team"
        sample_db_agent.team_id = "team-b"
        sample_db_agent.owner_email = "owner@example.com"
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.permission_service.PermissionService.check_resource_ownership", new=AsyncMock(return_value=True)):
            await service.delete_agent(mock_db, sample_db_agent.id, user_email="owner@example.com", token_teams=["team-b"])

        mock_db.delete.assert_called_once_with(sample_db_agent)

    async def test_delete_agent_evicts_cached_oauth_token(self, service, mock_db, sample_db_agent):
        """Deleting an agent removes its cached OAuth token."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        cache = MagicMock()
        cache.invalidate = AsyncMock()
        with patch("mcpgateway.services.a2a_service.get_service_token_cache", return_value=cache), patch("mcpgateway.services.a2a_service.forget_a2a_oauth_failures") as forget:
            await service.delete_agent(mock_db, sample_db_agent.id)
        cache.invalidate.assert_awaited_once_with(sample_db_agent.id, "a2a")
        forget.assert_called_once_with(sample_db_agent.id)

    async def test_set_agent_state_evicts_cached_oauth_token(self, service, mock_db, sample_db_agent):
        """Disabling or enabling an agent removes its cached OAuth token."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())
        cache = MagicMock()
        cache.invalidate = AsyncMock()
        with patch("mcpgateway.services.a2a_service.get_service_token_cache", return_value=cache), patch("mcpgateway.services.a2a_service.forget_a2a_oauth_failures") as forget:
            await service.set_agent_state(mock_db, sample_db_agent.id, False)
        cache.invalidate.assert_awaited_once_with(sample_db_agent.id, "a2a")
        forget.assert_called_once_with(sample_db_agent.id)

    async def test_delete_agent_purge_metrics(self, service, mock_db, sample_db_agent):
        """Test agent deletion with metric purge."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()

        await service.delete_agent(mock_db, sample_db_agent.id, purge_metrics=True)

        assert mock_db.execute.call_count == 3
        mock_db.delete.assert_called_once_with(sample_db_agent)
        mock_db.commit.assert_called_once()

    async def test_delete_agent_not_found(self, service, mock_db):
        """Test deleting non-existent agent."""
        # Mock database query returning None
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        # Execute and verify exception
        with pytest.raises(A2AAgentNotFoundError):
            await service.delete_agent(mock_db, "non-existent-id")

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_success(self, mock_get_for_update, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent):
        """Test successful agent invocation."""
        # Mock HTTP client (shared client pattern)
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": "Test response", "status": "success"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        # Mock database operations - agent lookup by name returns ID
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        # Mock get_for_update to return agent with proper attributes
        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.last_seen = None
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        # Mock fresh_db_session for last_interaction update
        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        # Mock metrics buffer service
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        def inject_active_trace(headers):
            assert mock_span_context.__enter__.called
            return {**headers, "traceparent": "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"}  # pragma: allowlist secret

        # Execute
        with (
            patch("mcpgateway.services.a2a_service.create_span") as mock_create_span,
            patch("mcpgateway.services.a2a_service.inject_trace_context_headers", side_effect=inject_active_trace) as mock_inject,
        ):
            mock_span_context = mock_create_span.return_value
            result = await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        # Verify
        assert result["response"] == "Test response"
        mock_client.post.assert_called_once()
        outbound_headers = mock_client.post.call_args.kwargs["headers"]
        assert outbound_headers["traceparent"].endswith("-00f067aa0ba902b7-01")
        assert outbound_headers["Content-Type"] == "application/json"
        mock_inject.assert_called_once()
        # Metrics recorded via buffer service
        mock_metrics_buffer.record_a2a_agent_metric_with_duration.assert_called_once()
        # last_interaction updated via fresh_db_session
        mock_ts_db.commit.assert_called()

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_jsonrpc_error_body_is_recorded_as_failure(self, mock_get_for_update, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent):
        """A JSON-RPC error delivered over HTTP 200 is a failed invocation.

        A2A carries JSON-RPC over the wire, so an agent can reject a call while
        the transport still answers 200. The metric must follow the agent's
        verdict so ``a2aAgents.successRate`` does not count it as a success.
        """
        jsonrpc_error = {
            "jsonrpc": "2.0",
            "id": "req-1",
            "error": {"code": -32000, "message": "agent rejected the task"},
        }
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = jsonrpc_error
        mock_response.text = '{"jsonrpc": "2.0", "id": "req-1", "error": {"code": -32000, "message": "agent rejected the task"}}'
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        result = await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        # The caller still receives the JSON-RPC envelope exactly as the agent sent it.
        assert result == jsonrpc_error
        mock_metrics_buffer.record_a2a_agent_metric_with_duration.assert_called_once()
        metric_kwargs = mock_metrics_buffer.record_a2a_agent_metric_with_duration.call_args.kwargs
        assert metric_kwargs["success"] is False, "a JSON-RPC error response is a failed invocation"
        assert "agent rejected the task" in (metric_kwargs["error_message"] or ""), "the metric must carry the JSON-RPC error message"

    @pytest.mark.asyncio
    async def _invoke_with_task_reply(self, service, mock_db, sample_db_agent, reply, stored, parameters=None, *, manages=False, user_email="caller@test.com"):
        """Invoke an agent whose reply is ``reply`` while the gateway finds ``stored`` as the task row.

        Returns the outcome (a result or the raised error) and the metrics buffer mock.
        """
        mock_client = AsyncMock()
        mock_client.post.return_value = MagicMock(status_code=200, text=json.dumps(reply), json=MagicMock(return_value=reply))
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id
        mock_agent = MagicMock(
            id=sample_db_agent.id,
            enabled=True,
            endpoint_url=sample_db_agent.endpoint_url,
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            protocol_version=sample_db_agent.protocol_version,
            agent_type="generic",
            visibility="public",
            team_id=None,
            owner_email=None,
        )
        mock_agent.name = sample_db_agent.name
        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.query.return_value.filter.return_value.first.return_value = stored
        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service") as metrics_buffer,
            patch("mcpgateway.services.a2a_service.fresh_db_session") as mock_fresh_db,
            patch("mcpgateway.services.http_client_service.get_http_client", return_value=mock_client),
            patch("mcpgateway.services.a2a_service.get_for_update", return_value=mock_agent),
            patch.object(service, "check_agent_manage_access", AsyncMock(return_value=manages)) as manage_check,
        ):
            mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
            mock_fresh_db.return_value.__exit__.return_value = None
            try:
                outcome = await service.invoke_agent(mock_db, sample_db_agent.name, parameters if parameters is not None else {"query": "hi"}, user_email=user_email)
            except A2AAgentError as error:
                outcome = error
        return outcome, metrics_buffer.return_value.record_a2a_agent_metric_with_duration, manage_check

    @staticmethod
    def _task_reply(state="working", task_id="task-1"):
        return {"jsonrpc": "2.0", "id": "1", "result": {"id": task_id, "status": {"state": state, "message": {"parts": [{"text": "from the agent"}]}}}}

    @staticmethod
    def _stored(owner):
        return SimpleNamespace(task_id="task-1", context_id=None, state="working", latest_message=None, last_error=None, payload=None, owner_email=owner, completed_at=None)

    async def test_invoke_agent_records_the_caller_as_the_task_owner(self, service, mock_db, sample_db_agent):
        """The task row that a send call creates takes the caller as its owner."""
        outcome, _, manage_check = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply(), None)

        assert not isinstance(outcome, Exception)
        created = mock_db.add.call_args.args[0]
        assert (created.task_id, created.owner_email) == ("task-1", "caller@test.com")
        manage_check.assert_not_awaited()

    async def test_invoke_agent_lets_a_manager_update_another_callers_task(self, service, mock_db, sample_db_agent):
        """A manager's call updates the row, and the row keeps its owner."""
        stored = self._stored("creator@test.com")

        outcome, _, manage_check = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply("completed"), stored, manages=True)

        assert not isinstance(outcome, Exception)
        assert (stored.state, stored.owner_email) == ("completed", "creator@test.com")
        manage_check.assert_awaited_once()

    async def test_invoke_agent_fails_when_the_reply_names_another_callers_task(self, service, mock_db, sample_db_agent):
        """An agent that returns the ID of a task another caller created fails the call. The row stays unchanged, the session rolls back and the metric records a failure."""
        stored = self._stored("creator@test.com")

        outcome, metric, _ = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply("failed"), stored, user_email="other@test.com")

        assert isinstance(outcome, A2ATaskOwnerError) and "another caller created" in str(outcome)
        assert (stored.state, stored.latest_message, stored.payload) == ("working", None, None)
        mock_db.rollback.assert_called_once()
        kwargs = metric.call_args.kwargs
        assert kwargs["success"] is False
        assert "another caller created" in kwargs["error_message"]

    @pytest.mark.parametrize("email", ["other@test.com", None], ids=["other-email", "no-email"])
    async def test_invoke_agent_refuses_an_ownerless_task_unless_the_caller_manages_it(self, service, mock_db, sample_db_agent, email):
        """A row stored before the owner column counts as owned by nobody, also for a caller with no email."""
        stored = self._stored(None)

        outcome, _, manage_check = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply("failed"), stored, user_email=email)

        assert isinstance(outcome, A2ATaskOwnerError)
        assert stored.state == "working"
        manage_check.assert_awaited_once()

    @pytest.mark.parametrize(
        "parameters",
        [
            {"jsonrpc": "2.0", "method": "tasks/get", "params": {"id": "task-1"}},
            {"jsonrpc": "2.0", "method": "GetTask", "params": {"id": "task-1"}},
            {"jsonrpc": "2.0", "method": "message/send", "params": {"message": {"taskId": "task-1", "parts": []}}},
            {"message": {"parts": []}, "taskId": "task-1"},
        ],
        ids=["tasks-get", "GetTask", "send-with-task-id", "task-id-beside-message"],
    )
    async def test_a_request_that_does_not_create_a_task_cannot_claim_an_unstored_task_id(self, service, mock_db, sample_db_agent, parameters):
        """The reply of a read or a continuation names a task. The gateway stores no row for an ID it never stored."""
        outcome, _, _ = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply(), None, parameters=parameters)

        assert not isinstance(outcome, Exception), "the caller still gets the agent reply"
        mock_db.add.assert_not_called()

    async def test_a_request_that_does_not_create_a_task_still_updates_a_task_the_caller_owns(self, service, mock_db, sample_db_agent):
        """The owner's tasks/get refreshes the row of the owner's own task."""
        stored = self._stored("caller@test.com")

        outcome, _, _ = await self._invoke_with_task_reply(service, mock_db, sample_db_agent, self._task_reply("completed"), stored, parameters={"jsonrpc": "2.0", "method": "tasks/get", "params": {"id": "task-1"}})

        assert not isinstance(outcome, Exception) and stored.state == "completed"

    async def _invoke_capturing_task_save(self, service, mock_db, sample_db_agent, reply, *, stored_task=None, parameters=None, status_code=200, text=None, fail_with=None, saved_task=True):
        """Invoke an agent whose HTTP reply is ``reply``.

        ``stored_task`` is the task row the gateway finds for ``taskId``. Return the result or the raised error,
        and a ``Seen`` object with the ``upsert_task`` mock, the span attributes and every telemetry call.
        """
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=status_code, text=text if text is not None else json.dumps(reply))
        mock_response.json.return_value = reply
        if fail_with is not None:
            mock_client.post.side_effect = fail_with
        else:
            mock_client.post.return_value = mock_response
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id
        mock_db.query.return_value.filter.return_value.first.return_value = stored_task

        mock_agent = MagicMock(
            id=sample_db_agent.id,
            enabled=True,
            endpoint_url=sample_db_agent.endpoint_url,
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            protocol_version=sample_db_agent.protocol_version,
            agent_type="generic",
            visibility="public",
            team_id=None,
            owner_email=None,
            last_seen=None,
        )
        mock_agent.name = sample_db_agent.name
        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        span_attributes = {}

        def capture_span(_name, attributes=None):
            span_attributes.update(attributes or {})
            return MagicMock()

        seen = SimpleNamespace(span_attributes=span_attributes)
        parameters = parameters if parameters is not None else {"message": {"parts": [{"text": SECRET_ANSWER}], "taskId": "t1"}}
        with (
            patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service") as metrics_buffer,
            patch("mcpgateway.services.a2a_service.fresh_db_session") as mock_fresh_db,
            patch("mcpgateway.services.http_client_service.get_http_client", return_value=mock_client),
            patch("mcpgateway.services.a2a_service.get_for_update", return_value=mock_agent),
            patch("mcpgateway.services.a2a_service.create_span", side_effect=capture_span),
            patch("mcpgateway.services.a2a_service.is_input_capture_enabled", return_value=True),
            patch("mcpgateway.services.a2a_service.is_output_capture_enabled", return_value=True),
            patch("mcpgateway.services.a2a_service.set_span_attribute", side_effect=lambda _span, key, value: span_attributes.__setitem__(key, value)),
            patch("mcpgateway.services.a2a_service.set_span_error") as span_error,
            patch("mcpgateway.services.a2a_service.structured_logger") as structured_logger,
            patch("mcpgateway.services.a2a_service.logger") as logger,
            patch.object(service, "upsert_task", **({} if saved_task else {"new": AsyncMock(return_value=None)})) as upsert_task,
            patch.object(service, "_record_task_event") as record_event,
        ):
            mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
            mock_fresh_db.return_value.__exit__.return_value = None
            try:
                outcome = await service.invoke_agent(mock_db, sample_db_agent.name, parameters)
            except A2AAgentError as error:
                outcome = error
            seen.upsert_task = upsert_task
            seen.record_event = record_event
            seen.telemetry = repr([span_error.mock_calls, structured_logger.mock_calls, logger.mock_calls, metrics_buffer.mock_calls, span_attributes])
        return outcome, seen

    @staticmethod
    def _waiting(state="auth-required", auth_sensitive=False):
        """Return the stored task row for a task in ``state``."""
        return SimpleNamespace(state=state, auth_sensitive=auth_sensitive, payload=None, owner_email=None)

    async def test_auth_required_answer_saves_only_the_state_and_the_context(self, service, mock_db, sample_db_agent):
        """An answer to an auth-required task is a credential turn: no message, history or artifacts go to the save, and the context ID does."""
        reply = _task_reply_echoing(SECRET_ANSWER)

        result, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=self._waiting())

        seen.upsert_task.assert_called_once_with(
            mock_db, sample_db_agent.id, "t1", "completed", context_id="ctx-1", latest_message=None, payload=None, owner_email=None, token_teams=None, create=False, credential_turn=True
        )
        assert result == reply, "the caller still receives the full reply"
        assert SECRET_ANSWER in json.dumps(result)

    @pytest.mark.parametrize(
        "parameters",
        [
            {"message": {"parts": [{"text": SECRET_ANSWER}], "taskId": "t1"}},
            {"message": {"parts": [{"text": SECRET_ANSWER}]}, "taskId": "t1"},
            {"jsonrpc": "2.0", "method": "message/send", "params": {"message": {"parts": [{"text": SECRET_ANSWER}], "taskId": "t1"}}},
            {"jsonrpc": "2.0", "method": "message/send", "params": {"message": {"parts": [{"text": SECRET_ANSWER}]}, "taskId": "t1"}},
            {"query": SECRET_ANSWER, "taskId": "t1"},
        ],
        ids=["message.taskId", "taskId", "jsonrpc-message.taskId", "jsonrpc-params.taskId", "query-shorthand"],
    )
    async def test_every_request_shape_that_names_an_auth_task_is_a_credential_turn(self, service, mock_db, sample_db_agent, parameters):
        """/invoke and /jsonrpc callers get the same protection as continue_task, with no flag from the caller."""
        reply = _task_reply_echoing(SECRET_ANSWER)

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=self._waiting(), parameters=parameters)

        assert seen.upsert_task.call_args.kwargs["credential_turn"] is True
        assert SECRET_ANSWER not in repr(seen.span_attributes)

    async def test_a_turn_after_authentication_on_the_same_task_saves_normally(self, service, mock_db, sample_db_agent):
        """The auth_sensitive flag records a withheld turn. It does not withhold the next turn."""
        reply = _task_reply_echoing("The report is ready")

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=self._waiting("input-required", auth_sensitive=True))

        saved = seen.upsert_task.call_args.kwargs
        assert saved["credential_turn"] is False
        assert saved["latest_message"] == reply["result"]["status"]["message"]
        assert saved["payload"]["history"] == reply["result"]["history"] and saved["payload"]["artifacts"] == reply["result"]["artifacts"]
        seen.record_event.assert_not_called()

    @pytest.mark.parametrize("stored", [None, "working"], ids=["no-task", "task-not-auth-required"])
    async def test_a_part_marked_sensitive_is_a_credential_turn_without_the_auth_required_state(self, service, mock_db, sample_db_agent, stored):
        """The Try it screen has no task state. A part with the sensitive-input mark in its metadata withholds the turn."""
        message = {"messageId": "m-1", "parts": [{"text": SECRET_ANSWER, "metadata": {SENSITIVE_INPUT_EXTENSION_URI: {"sensitive": True}}}]}
        reply = _task_reply_echoing(SECRET_ANSWER)

        _, seen = await self._invoke_capturing_task_save(
            service, mock_db, sample_db_agent, reply, stored_task=self._waiting(stored) if stored else None, parameters={"message": message}
        )

        assert seen.upsert_task.call_args.kwargs["credential_turn"] is True
        assert seen.upsert_task.call_args.kwargs["latest_message"] is None and seen.upsert_task.call_args.kwargs["payload"] is None
        assert SECRET_ANSWER not in seen.telemetry

    async def test_a_message_without_the_mark_or_the_state_is_not_a_credential_turn(self, service, mock_db, sample_db_agent):
        """A mark set to false or in another namespace does not withhold the turn."""
        message = {"parts": [{"text": SECRET_ANSWER, "metadata": {SENSITIVE_INPUT_EXTENSION_URI: {"sensitive": False}, "other": {"sensitive": True}, "contextforge": {"sensitive": True}}}]}

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, _task_reply_echoing("ok"), stored_task=None, parameters={"message": message})

        assert seen.upsert_task.call_args.kwargs["credential_turn"] is False

    async def test_a_withheld_turn_is_written_to_the_event_log_without_its_content(self, service, mock_db, sample_db_agent):
        """The log gets the message ID and the kind and size of each part, so a reader sees the gap in order."""
        message = {"messageId": "m-9", "taskId": "t1", "parts": [{"text": SECRET_ANSWER}, {"kind": "data", "data": {"otp": "482915"}}]}

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, _task_reply_echoing("ok"), stored_task=self._waiting(), parameters={"message": message})

        seen.record_event.assert_called_once_with(
            mock_db, sample_db_agent.id, "t1", "task_content_withheld", {"message_id": "m-9", "parts": [{"kind": "text", "length": len(SECRET_ANSWER)}, {"kind": "data", "length": len("{'otp': '482915'}")}]}
        )
        assert SECRET_ANSWER not in repr(seen.record_event.call_args) and "482915" not in repr(seen.record_event.call_args)

    async def test_no_event_is_written_when_the_gateway_stores_no_task(self, service, mock_db, sample_db_agent):
        """A credential turn that creates no row has no task to attach an event to."""
        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, _task_reply_echoing("ok"), stored_task=self._waiting(), saved_task=False)

        seen.record_event.assert_not_called()

    async def test_auth_required_answer_stays_out_of_the_trace(self, service, mock_db, sample_db_agent):
        """The trace holds the kind and size of each part, never message fields such as metadata, and no reply text."""
        message = {"parts": [{"text": SECRET_ANSWER}], "taskId": "t1", "metadata": {"otp": "482915"}, "extensions": ["urn:otp:482915"]}
        reply = _task_reply_echoing("Code 482913 accepted")

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=self._waiting(), parameters={"message": message})

        attributes = seen.span_attributes
        for secret in (SECRET_ANSWER, "482915", "482913"):
            assert secret not in attributes["langfuse.observation.input"] + attributes["langfuse.observation.output"]
        assert '"kind":"text"' in attributes["langfuse.observation.input"], "the trace keeps the kind and size of each part"

    @pytest.mark.parametrize(
        "kind,kwargs",
        [
            ("http-error", {"status_code": 500, "text": f"bad token {SECRET_ANSWER}"}),
            ("jsonrpc-error", {"reply": {"jsonrpc": "2.0", "id": "1", "error": {"code": -32000, "message": f"bad token {SECRET_ANSWER}"}}}),
            ("exception", {"fail_with": RuntimeError(f"bad token {SECRET_ANSWER}")}),
        ],
    )
    async def test_agent_error_that_repeats_the_answer_reaches_no_telemetry_sink(self, service, mock_db, sample_db_agent, kind, kwargs):
        """The span, structured logs, logs, metrics and the raised error carry no error text from the agent."""
        kwargs = {"reply": {}, **kwargs}

        outcome, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, kwargs.pop("reply"), stored_task=self._waiting(), **kwargs)

        assert SECRET_ANSWER not in seen.telemetry, kind
        if isinstance(outcome, A2AAgentError):
            assert SECRET_ANSWER not in str(outcome)
        else:
            assert SECRET_ANSWER in json.dumps(outcome), "a JSON-RPC error still reaches the caller in full"

    async def test_an_echoed_multi_word_prompt_is_kept_in_the_saved_task(self, service, mock_db, sample_db_agent):
        """The agent echo is the only record of what the user sent, so a reply to an input-required task saves it in full."""
        prompt = "Summarize the Q3 revenue report"
        reply = _task_reply_echoing(prompt)

        result, seen = await self._invoke_capturing_task_save(
            service, mock_db, sample_db_agent, reply, stored_task=self._waiting("input-required"), parameters={"message": {"taskId": "t1", "parts": [{"text": prompt}]}}
        )

        saved = seen.upsert_task.call_args.kwargs
        assert saved["credential_turn"] is False
        assert saved["latest_message"]["parts"][0]["text"] == prompt
        assert saved["payload"]["artifacts"][0]["parts"][0]["text"] == prompt
        assert saved["payload"]["history"][0]["parts"][1]["text"] == f"Stored {prompt} for you"
        assert result == reply

    async def test_saved_data_and_metadata_hide_secret_fields_and_keep_their_keys(self, service, mock_db, sample_db_agent):
        """A data part with api_key or password is saved with the value replaced. Keys, text and protocol fields stay."""
        reply = _task_reply_echoing("ok")
        task = reply["result"]
        task["history"][0]["parts"].append({"kind": "data", "data": {"api_key": "abc123", "city": "Paris"}, "metadata": {"password": "hunter2"}})  # pragma: allowlist secret
        task["contextId"] = "order-1"

        result, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=self._waiting("input-required"), parameters={"message": {"taskId": "t1", "parts": [{"text": "hi"}]}})

        saved = seen.upsert_task.call_args.kwargs
        assert saved["payload"]["history"][0]["parts"][2] == {"kind": "data", "data": {"api_key": "***", "city": "Paris"}, "metadata": {"password": "***"}}  # pragma: allowlist secret
        assert saved["context_id"] == "order-1" and saved["payload"]["history"][0]["role"] == "agent"
        assert "abc123" in json.dumps(result), "the caller still receives the full reply"

    async def test_a_reply_that_asks_for_authentication_is_saved_with_its_prompt(self, service, mock_db, sample_db_agent):
        """The turn that asks for the credential carries no credential, so the prompt is saved and the flag stays unset."""
        reply = {"jsonrpc": "2.0", "id": "1", "result": {"id": "t1", "status": {"state": "auth-required", "message": {"role": "agent", "parts": [{"text": "Send your token"}]}}}}

        _, seen = await self._invoke_capturing_task_save(service, mock_db, sample_db_agent, reply, stored_task=None, parameters={"message": {"parts": [{"text": "hi"}]}})

        saved = seen.upsert_task.call_args.kwargs
        assert saved["credential_turn"] is False and saved["latest_message"]["parts"][0]["text"] == "Send your token"

    async def test_upsert_credential_turn_clears_stale_details_keeps_the_context_and_sets_the_flag(self, service, mock_db):
        """A credential turn leaves no older prompt, history, artifacts or error, and sets auth_sensitive."""
        task = SimpleNamespace(
            a2a_agent_id="a1",
            task_id="t1",
            state="auth-required",
            context_id="ctx",
            latest_message={"parts": [{"text": "Send token"}]},
            payload={"history": [1], "artifacts": [2]},
            last_error="old",
            completed_at=None,
            owner_email="creator@test.com",
            auth_sensitive=False,
        )
        mock_db.query.return_value.filter.return_value.first.return_value = task

        wire = await service.upsert_task(mock_db, "a1", "t1", "completed", context_id="ctx-2", latest_message={"parts": [{"text": "leak"}]}, payload={"history": ["leak"]}, owner_email="creator@test.com", credential_turn=True)

        assert (task.latest_message, task.payload, task.last_error, task.context_id, task.auth_sensitive) == (None, None, None, "ctx-2", True)
        assert "message" not in wire["status"] and "history" not in wire and "artifacts" not in wire
        assert "auth_sensitive" not in json.dumps(wire)

    async def test_upsert_normal_turn_saves_the_content_and_keeps_the_flag(self, service, mock_db):
        """A turn after a withheld turn saves its content. Assigning payload does not drop the flag, because it is a column."""
        task = SimpleNamespace(
            a2a_agent_id="a1", task_id="t1", state="input-required", context_id=None, latest_message=None, payload=None, last_error=None, completed_at=None, owner_email="creator@test.com", auth_sensitive=True
        )
        mock_db.query.return_value.filter.return_value.first.return_value = task

        await service.upsert_task(mock_db, "a1", "t1", "working", payload={"history": [1]}, latest_message={"parts": [{"text": "ok"}]}, owner_email="creator@test.com", credential_turn=False)

        assert task.payload == {"history": [1]} and task.latest_message == {"parts": [{"text": "ok"}]}
        assert task.auth_sensitive is True

    async def test_upsert_requires_the_credential_turn_argument(self, service, mock_db):
        """No default: a new call site cannot omit the classification."""
        with pytest.raises(TypeError, match="credential_turn"):
            await service.upsert_task(mock_db, "a1", "t1", "working")

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_jsonrpc_error_sanitization_and_truncation(
        self, mock_get_for_update, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent
    ):
        """JSON-RPC error messages in metrics are sanitized and truncated to max length."""
        # First-Party
        from mcpgateway.config import settings

        long_tail = "x" * (settings.rest_response_text_max_length + 200)
        sensitive_url = f"https://api.example.com/endpoint?secret=supersecret123&data={long_tail}"
        jsonrpc_error = {
            "jsonrpc": "2.0",
            "id": "req-2",
            "error": {"code": -32001, "message": f"Failed contacting {sensitive_url}"},
        }
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = jsonrpc_error
        mock_response.text = json.dumps(jsonrpc_error)
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        metric_kwargs = mock_metrics_buffer.record_a2a_agent_metric_with_duration.call_args.kwargs
        assert metric_kwargs["success"] is False
        recorded_error = metric_kwargs["error_message"]
        assert len(recorded_error) <= settings.rest_response_text_max_length
        assert "supersecret123" not in recorded_error
        assert "secret=REDACTED" in recorded_error

    @pytest.mark.parametrize(
        "success_body",
        [
            {"jsonrpc": "2.0", "id": "1", "result": {"output": "ok"}},
            {"jsonrpc": "2.0", "id": "1", "result": {"output": "ok"}, "error": None},
        ],
    )
    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_jsonrpc_success_is_recorded_as_success(
        self, mock_get_for_update, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent, success_body
    ):
        """A JSON-RPC result or error:null is recorded with success=True and error_message=None."""
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = success_body
        mock_response.text = json.dumps(success_body)
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        result = await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        assert result == success_body
        mock_metrics_buffer.record_a2a_agent_metric_with_duration.assert_called_once()
        metric_kwargs = mock_metrics_buffer.record_a2a_agent_metric_with_duration.call_args.kwargs
        assert metric_kwargs["success"] is True
        assert metric_kwargs["error_message"] is None

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_uses_pinned_target_and_isolated_client(
        self,
        mock_get_for_update,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        sample_db_agent,
        monkeypatch,
    ):
        """Direct A2A invocation posts only to the pinned outbound target."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.endpoint_url = "https://agent.example.com/a2a"
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer_fn.return_value = MagicMock()

        pinned = SimpleNamespace(endpoint_url="https://203.0.113.10/a2a", headers={"Host": "agent.example.com"}, extensions={"sni_hostname": "agent.example.com"})
        pinning = AsyncMock(return_value=pinned)
        factory_kwargs = {}
        post_kwargs = {}

        class Client:
            async def post(self, url, **kwargs):
                post_kwargs["url"] = url
                post_kwargs.update(kwargs)
                response = MagicMock()
                response.status_code = 200
                response.json.return_value = {"response": "Pinned response"}
                response.text = '{"response":"Pinned response"}'
                return response

        class IsolatedClientCtx:
            async def __aenter__(self):
                return Client()

            async def __aexit__(self, *_exc):
                return None

        def isolated_client_factory(**kwargs):
            factory_kwargs.update(kwargs)
            return IsolatedClientCtx()

        monkeypatch.setattr("mcpgateway.services.a2a_service.prepare_pinned_a2a_invocation", pinning)
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", isolated_client_factory)

        result = await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        assert result["response"] == "Pinned response"
        pinning.assert_awaited_once()
        assert factory_kwargs == {"follow_redirects": False}
        assert "verify" not in factory_kwargs
        assert post_kwargs["url"] == "https://203.0.113.10/a2a"
        assert post_kwargs["headers"] == {"Host": "agent.example.com"}
        assert post_kwargs["extensions"] == {"sni_hostname": "agent.example.com"}

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client", new_callable=AsyncMock)
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_blocks_when_pinning_fails(
        self,
        mock_get_for_update,
        mock_get_client,
        mock_fresh_db,
        mock_metrics_buffer_fn,
        service,
        mock_db,
        sample_db_agent,
        monkeypatch,
    ):
        """Invocation-time URL policy failures happen before HTTP I/O."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        pinning = AsyncMock(side_effect=ValueError("private address"))
        monkeypatch.setattr("mcpgateway.services.a2a_service.prepare_pinned_a2a_invocation", pinning)

        with pytest.raises(A2AAgentError, match="Outbound A2A URL blocked by URL policy"):
            await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        pinning.assert_awaited_once()
        mock_get_client.assert_not_awaited()
        mock_metrics_buffer.record_a2a_agent_metric_with_duration.assert_called_once()

    async def test_invoke_agent_disabled(self, service, mock_db, sample_db_agent):
        """Test invoking disabled agent."""
        # Mock disabled agent
        disabled_agent = MagicMock()
        disabled_agent.enabled = False
        disabled_agent.name = sample_db_agent.name
        disabled_agent.id = sample_db_agent.id

        # Mock the database query to return agent ID
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        # Mock get_for_update to return the disabled agent
        with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get_for_update:
            mock_get_for_update.return_value = disabled_agent
            mock_db.commit = MagicMock()
            mock_db.close = MagicMock()

            # Execute and verify exception
            with pytest.raises(A2AAgentError, match="disabled"):
                await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @patch("mcpgateway.services.a2a_service.get_for_update")
    async def test_invoke_agent_http_error(self, mock_get_for_update, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent):
        """Test agent invocation with HTTP error."""
        # Mock HTTP client with error response (shared client pattern)
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        # Mock database operations - agent lookup by name returns ID
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent.id

        # Mock get_for_update to return agent with proper attributes
        mock_agent = MagicMock()
        mock_agent.id = sample_db_agent.id
        mock_agent.name = sample_db_agent.name
        mock_agent.enabled = True
        mock_agent.last_seen = None
        mock_agent.endpoint_url = sample_db_agent.endpoint_url
        mock_agent.auth_type = None
        mock_agent.auth_value = None
        mock_agent.auth_query_params = None
        mock_agent.protocol_version = sample_db_agent.protocol_version
        mock_agent.agent_type = "generic"
        mock_agent.visibility = "public"
        mock_agent.team_id = None
        mock_agent.owner_email = None
        mock_get_for_update.return_value = mock_agent

        # Mock fresh_db_session for last_interaction update
        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        # Mock metrics buffer service
        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        # Execute and verify exception
        with pytest.raises(A2AAgentError, match="HTTP 500"):
            await service.invoke_agent(mock_db, sample_db_agent.name, {"test": "data"})

        # Verify metrics were still recorded via buffer service
        mock_metrics_buffer.record_a2a_agent_metric_with_duration.assert_called_once()
        # last_interaction updated via fresh_db_session
        mock_ts_db.commit.assert_called()

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    @pytest.mark.parametrize(
        ("agent_name", "auth_type", "auth_headers"),
        [
            ("basic-auth-agent", "basic", {"Authorization": "Basic dXNlcm5hbWU6cGFzc3dvcmQ="}),
            ("bearer-auth-agent", "bearer", {"Authorization": "Bearer my-secret-jwt-token-12345"}),
            ("apikey-auth-agent", "authheaders", {"X-API-Key": "test-key-for-unit-test", "X-Custom-Header": "custom-value"}),  # pragma: allowlist secret
        ],
    )
    async def test_invoke_agent_forwards_decoded_auth_headers(self, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent, agent_name, auth_type, auth_headers):
        """Agent invocation forwards decrypted auth headers to the upstream HTTP call.

        Regression test for issue #2002: A2A agents with Basic, Bearer, or
        custom-header credentials must reach the upstream call with the
        decrypted header values.
        """
        with patch("mcpgateway.utils.services_auth.settings") as mock_settings:
            mock_settings.auth_encryption_secret = "test-secret-key-for-encryption"  # pragma: allowlist secret
            encrypted_auth_value = encode_auth(auth_headers)

        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": "Auth success", "status": "success"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent_with_auth = MagicMock(
            id=sample_db_agent.id,
            name=agent_name,
            enabled=True,
            endpoint_url="https://api.example.com/secure-agent",
            auth_type=auth_type,
            auth_value=encrypted_auth_value,
            protocol_version="1.0",
            agent_type="generic",
        )
        service.get_agent_by_name = AsyncMock(return_value=agent_with_auth)

        mock_db_row = MagicMock()
        mock_db_row.auth_value = encrypted_auth_value
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_db_row

        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = agent_with_auth
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        mock_metrics_buffer = MagicMock()
        mock_metrics_buffer_fn.return_value = mock_metrics_buffer

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent_with_auth):
            with patch("mcpgateway.services.a2a_protocol.decode_auth", return_value=auth_headers):
                result = await service.invoke_agent(mock_db, agent_name, {"test": "data"})

        assert result["response"] == "Auth success"

        mock_client.post.assert_called_once()
        headers_used = mock_client.post.call_args.kwargs.get("headers", {})
        for header_name, header_value in auth_headers.items():
            assert headers_used[header_name] == header_value

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_agent_oauth_sends_bearer_token(self, mock_get_client, mock_fresh_db, mock_metrics_buffer_fn, service, mock_db, sample_db_agent):
        """An agent with auth_type oauth is invoked with the token the gateway resolves for it."""
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": "ok", "status": "success"}
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        oauth_config = {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "s", "token_url": "https://idp.example.com/token"}  # pragma: allowlist secret
        agent = MagicMock(
            id=sample_db_agent.id,
            name="oauth-agent",
            enabled=True,
            endpoint_url="https://api.example.com/secure-agent",
            auth_type="oauth",
            auth_value=None,
            oauth_config=oauth_config,
            protocol_version="1.0",
            agent_type="generic",
        )
        service.get_agent_by_name = AsyncMock(return_value=agent)
        mock_ts_db = MagicMock()
        mock_ts_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_buffer_fn.return_value = MagicMock()

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            with patch("mcpgateway.services.a2a_oauth.resolve_a2a_oauth_headers", AsyncMock(return_value={"Authorization": "Bearer tok-123"})) as resolve:
                result = await service.invoke_agent(mock_db, "oauth-agent", {"test": "data"}, request_headers={"Authorization": "Bearer caller-token"})

        assert result["response"] == "ok"
        resolve.assert_awaited_once_with(sample_db_agent.id, ANY, "https://api.example.com/secure-agent", oauth_config)
        assert mock_client.post.call_args.kwargs["headers"]["Authorization"] == "Bearer tok-123"

    @pytest.mark.parametrize(
        "agent_overrides, user_email, token_teams, error",
        [
            ({"visibility": "private", "team_id": "t1", "owner_email": "other@x.com"}, "me@x.com", [], A2AAgentNotFoundError),
            ({"visibility": "team", "team_id": "t1", "owner_email": "other@x.com"}, "me@x.com", ["other-team"], A2AAgentNotFoundError),
            ({"visibility": "public", "team_id": "t1", "owner_email": "other@x.com", "enabled": False}, "me@x.com", [], A2AAgentError),
        ],
    )
    async def test_invoke_oauth_agent_denied_acquires_no_token_and_sends_no_request(self, service, mock_db, monkeypatch, agent_overrides, user_email, token_teams, error):
        """A caller who cannot see or use an OAuth agent triggers neither token acquisition nor a downstream call."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        fields = {
            "id": "a1",
            "name": "oauth-agent",
            "enabled": True,
            "endpoint_url": "https://x.com",
            "auth_type": "oauth",
            "auth_value": None,
            "auth_query_params": None,
            "oauth_config": {"grant_type": "client_credentials", "token_url": "https://idp.example.com/token"},
            "agent_type": "generic",
            "protocol_version": "1.0",
            "visibility": "public",
            "team_id": None,
            "owner_email": None,
            **agent_overrides,
        }
        agent = SimpleNamespace(**fields)
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)

        with patch("mcpgateway.services.a2a_oauth.resolve_a2a_oauth_headers", AsyncMock()) as resolve, patch("mcpgateway.services.http_client_service.get_http_client") as mock_get_client:
            with pytest.raises(error):
                await service.invoke_agent(mock_db, "oauth-agent", {}, user_email=user_email, token_teams=token_teams)

        resolve.assert_not_awaited()
        mock_get_client.assert_not_called()

    async def test_aggregate_metrics(self, service, mock_db):
        """Test metrics aggregation."""
        # Mock aggregate_metrics_combined to return a proper AggregatedMetrics result
        # First-Party
        from mcpgateway.schemas import A2AAgentAggregateMetrics
        from mcpgateway.services.metrics_query_service import AggregatedMetrics

        mock_metrics = AggregatedMetrics(
            total_executions=100,
            successful_executions=90,
            failed_executions=10,
            failure_rate=0.1,
            min_response_time=0.5,
            max_response_time=3.0,
            avg_response_time=1.5,
            last_execution_time="2025-01-01T00:00:00+00:00",
            raw_count=60,
            rollup_count=40,
        )

        # Mock agent counts via a2a_stats_cache (avoids singleton cache interference)
        with (
            patch("mcpgateway.cache.a2a_stats_cache.a2a_stats_cache.get_counts", return_value={"total": 5, "active": 3}),
            patch("mcpgateway.services.metrics_query_service.aggregate_metrics_combined", return_value=mock_metrics),
        ):
            result = await service.aggregate_metrics(mock_db)

        # Verify result is an A2AAgentAggregateMetrics instance
        assert isinstance(result, A2AAgentAggregateMetrics)
        assert result.total_agents == 5
        assert result.active_agents == 3
        assert result.total_interactions == 100
        assert result.successful_interactions == 90
        assert result.failed_interactions == 10
        assert result.success_rate == 90.0
        assert result.avg_response_time == 1.5
        assert result.min_response_time == 0.5
        assert result.max_response_time == 3.0

        # Verify camelCase serialization
        result_dict = result.model_dump(by_alias=True)
        assert "totalAgents" in result_dict
        assert "activeAgents" in result_dict
        assert "totalInteractions" in result_dict
        assert "successfulInteractions" in result_dict
        assert "failedInteractions" in result_dict
        assert "successRate" in result_dict
        assert "avgResponseTime" in result_dict
        assert "minResponseTime" in result_dict
        assert "maxResponseTime" in result_dict

    async def test_reset_metrics_all(self, service, mock_db):
        """Test resetting all metrics."""
        mock_db.execute = MagicMock()
        mock_db.commit = MagicMock()

        # Execute
        await service.reset_metrics(mock_db)

        # Verify
        assert mock_db.execute.call_count == 2
        mock_db.commit.assert_called_once()

    async def test_reset_metrics_specific_agent(self, service, mock_db):
        """Test resetting metrics for specific agent."""
        agent_id = uuid.uuid4().hex
        mock_db.execute = MagicMock()
        mock_db.commit = MagicMock()

        # Execute
        await service.reset_metrics(mock_db, agent_id)

        # Verify
        assert mock_db.execute.call_count == 2
        mock_db.commit.assert_called_once()

    def testconvert_agent_to_read_conversion(self, service, sample_db_agent):
        """
        Test database model to schema conversion with db parameter.
        """

        mock_db = MagicMock()
        service._get_team_name = MagicMock(return_value="Test Team")

        # Add some mock metrics
        metric1 = MagicMock()
        metric1.is_success = True
        metric1.response_time = 1.0
        metric1.timestamp = datetime.now(timezone.utc)

        metric2 = MagicMock()
        metric2.is_success = False
        metric2.response_time = 2.0
        metric2.timestamp = datetime.now(timezone.utc)

        sample_db_agent.metrics = [metric1, metric2]

        # Add dummy auth_value (doesn't matter since we'll patch decode_auth)
        sample_db_agent.auth_value = "fake_encrypted_auth"

        # Set all required attributes
        sample_db_agent.created_by = "test_user"
        sample_db_agent.created_from_ip = "127.0.0.1"
        sample_db_agent.created_via = "test"
        sample_db_agent.created_user_agent = "test"
        sample_db_agent.modified_by = None
        sample_db_agent.modified_from_ip = None
        sample_db_agent.modified_via = None
        sample_db_agent.modified_user_agent = None
        sample_db_agent.import_batch_id = None
        sample_db_agent.federation_source = None
        sample_db_agent.version = 1
        sample_db_agent.visibility = "private"
        sample_db_agent.auth_type = "none"
        sample_db_agent.auth_header_key = "Authorization"
        sample_db_agent.auth_header_value = "Basic dGVzdDp2YWx1ZQ=="  # base64 for "test:value"
        print(f"sample_db_agent: {sample_db_agent}")
        # Patch decode_auth to return a dummy decoded dict
        with patch("mcpgateway.schemas.decode_auth", return_value={"user": "decoded"}):
            result = service.convert_agent_to_read(mock_db, sample_db_agent, include_metrics=True)

        # Verify
        assert result.id == sample_db_agent.id
        assert result.name == sample_db_agent.name
        assert result.metrics.total_executions == 2
        assert result.metrics.successful_executions == 1
        assert result.metrics.failed_executions == 1
        assert result.metrics.failure_rate == 50.0
        assert result.metrics.avg_response_time == 1.5
        assert result.team == "Test Team"

    def test_convert_agent_to_read_masks_basic_auth_credentials(self, service, sample_db_agent):
        """convert_agent_to_read must never return a usable basic-auth credential (issue #6704).

        This is the conversion every a2a.read-gated endpoint (get_agent, list_agents,
        register_agent, update_agent, set_agent_state) routes through before returning
        an A2AAgentRead, so masking here is the single enforcement point for the
        contract described in #6704.
        """
        sample_db_agent.auth_type = "basic"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Basic " + base64.b64encode(b"admin:s3cr3t").decode()})  # pragma: allowlist secret

        result = service.convert_agent_to_read(sample_db_agent)

        assert result.auth_password == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_username == "admin"

    def test_convert_agent_to_read_reports_drift_and_unverified(self, service, sample_db_agent):
        """The agent read says whether the agent drifted and whether its credential is unchecked (#7661)."""
        sample_db_agent.auth_type, sample_db_agent.auth_value = None, None
        sample_db_agent.drifted, sample_db_agent.unverified = True, True
        result = service.convert_agent_to_read(sample_db_agent)
        assert (result.drifted, result.unverified) == (True, True)

    @pytest.mark.parametrize("tool_id", ["tool-123", None])
    def test_convert_agent_to_read_includes_tool_id(self, service, sample_db_agent, tool_id):
        """The A2A read schema exposes the associated tool ID, or None."""
        sample_db_agent.tool_id = tool_id
        sample_db_agent.auth_type = None
        sample_db_agent.auth_value = None

        result = service.convert_agent_to_read(sample_db_agent)

        assert result.tool_id == tool_id

    def test_convert_agent_to_read_masks_bearer_auth_credentials(self, service, sample_db_agent):
        """convert_agent_to_read must never return a usable bearer token (issue #6704)."""
        sample_db_agent.auth_type = "bearer"
        sample_db_agent.auth_value = encode_auth({"Authorization": "Bearer top-secret-token"})  # pragma: allowlist secret

        result = service.convert_agent_to_read(sample_db_agent)

        assert result.auth_token == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_type == "bearer"

    def test_convert_agent_to_read_masks_authheaders_credentials(self, service, sample_db_agent):
        """convert_agent_to_read must never return a usable custom auth header value (issue #6704)."""
        sample_db_agent.auth_type = "authheaders"
        sample_db_agent.auth_value = encode_auth({"X-API-Key": "top-secret-key"})  # pragma: allowlist secret

        result = service.convert_agent_to_read(sample_db_agent)

        assert result.auth_header_value == settings.masked_auth_value
        assert result.auth_value == settings.masked_auth_value
        assert result.auth_headers == [{"key": "X-API-Key", "value": settings.masked_auth_value}]

    def test_get_team_name_and_batch(self, service, mock_db):
        """Test team name lookup helpers."""
        team = SimpleNamespace(name="Team A")
        query = MagicMock()
        query.filter.return_value = query
        query.first.return_value = team
        mock_db.query.return_value = query
        mock_db.commit = MagicMock()

        assert service._get_team_name(mock_db, "team-1") == "Team A"
        mock_db.commit.assert_called_once()

        # No team_id returns None without querying
        assert service._get_team_name(mock_db, None) is None

        team_rows = [SimpleNamespace(id="t1", name="One"), SimpleNamespace(id="t2", name="Two")]
        query_all = MagicMock()
        query_all.filter.return_value = query_all
        query_all.all.return_value = team_rows
        mock_db.query.return_value = query_all

        result = service._batch_get_team_names(mock_db, ["t1", "t2"])
        assert result == {"t1": "One", "t2": "Two"}
        assert service._batch_get_team_names(mock_db, []) == {}

    @pytest.mark.asyncio
    async def test_check_agent_access_variants(self, service):
        """Test access control logic for agent visibility."""
        mock_db = MagicMock()
        agent = SimpleNamespace(visibility="public", team_id="team-1", owner_email="owner@example.com")

        assert await service._check_agent_access(mock_db, agent, user_email=None, token_teams=None) is True
        assert await service._check_agent_access(mock_db, agent, user_email=None, token_teams=["x"]) is True

        agent.visibility = "team"
        # Full admin bypass (both None) grants access to team agents
        assert await service._check_agent_access(mock_db, agent, user_email=None, token_teams=None) is True
        # No user context (user_email=None) denies access to non-public agents
        assert await service._check_agent_access(mock_db, agent, user_email=None, token_teams=["team-1"]) is False
        # Admin with token_teams=None gets access to team agents
        assert await service._check_agent_access(mock_db, agent, user_email="admin@example.com", token_teams=None) is True
        # With user context, team membership grants access
        assert await service._check_agent_access(mock_db, agent, user_email="someone@example.com", token_teams=["team-1"]) is True
        assert await service._check_agent_access(mock_db, agent, user_email="someone@example.com", token_teams=["other"]) is False

        agent.visibility = "private"
        # Public-only tokens (token_teams=[]) cannot access private agents even as owner
        assert await service._check_agent_access(mock_db, agent, user_email="owner@example.com", token_teams=[]) is False
        # Team-scoped tokens: owner can access their own private agents
        assert await service._check_agent_access(mock_db, agent, user_email="owner@example.com", token_teams=["team-1"]) is True
        assert await service._check_agent_access(mock_db, agent, user_email="other@example.com", token_teams=["team-1"]) is False

    @pytest.mark.asyncio
    async def test_check_agent_access_db_admin_bypass_only_with_unrestricted_token(self, service):
        """DB admin bypass with token_teams=None: own private allowed, other user's private denied (PR #4341)."""
        other_users_private = SimpleNamespace(visibility="private", team_id="secret", owner_email="other@example.com")
        own_private = SimpleNamespace(visibility="private", team_id="secret", owner_email="admin@example.com")
        mock_db = MagicMock()
        mock_db.info = {}
        install_admin_user(mock_db, email="admin@example.com")

        # token_teams=None + admin viewing OWN private → allowed (PR #4341 carve-out for self-access)
        assert await service._check_agent_access(mock_db, own_private, user_email="admin@example.com", token_teams=None) is True
        # token_teams=None + admin viewing OTHER user's private → denied (PR #4341 invariant)
        assert await service._check_agent_access(mock_db, other_users_private, user_email="admin@example.com", token_teams=None) is False
        # token_teams=["x"] → admin narrowed to team scope, cannot see non-team private
        assert await service._check_agent_access(mock_db, other_users_private, user_email="admin@example.com", token_teams=["some-team"]) is False
        # token_teams=[] → admin is public-only, cannot see private
        assert await service._check_agent_access(mock_db, other_users_private, user_email="admin@example.com", token_teams=[]) is False

    def test_apply_visibility_filter(self, service):
        """Test visibility filter branches."""
        query = MagicMock()
        query.where.return_value = "filtered"

        result = service._apply_visibility_filter(query, user_email="user@example.com", token_teams=["team-1"], team_id="team-2")
        assert result == "filtered"
        query.where.assert_called()

        query.where.reset_mock()
        result = service._apply_visibility_filter(query, user_email="user@example.com", token_teams=["team-1"], team_id="team-1")
        assert result == "filtered"
        query.where.assert_called()

        query.where.reset_mock()
        result = service._apply_visibility_filter(query, user_email=None, token_teams=[])
        assert result == "filtered"
        query.where.assert_called()

        # team_id path where owner access is NOT added (no user_email)
        query.where.reset_mock()
        result = service._apply_visibility_filter(query, user_email=None, token_teams=["team-1"], team_id="team-1")
        assert result == "filtered"
        query.where.assert_called()

    async def test_list_agents_cache_hit(self, service, mock_db, monkeypatch):
        """Test cached list_agents response."""
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="hash"),
            get=AsyncMock(return_value={"agents": [{"id": "a1"}], "next_cursor": "next"}),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        # First-Party
        from mcpgateway.schemas import A2AAgentRead

        monkeypatch.setattr(A2AAgentRead, "model_validate", MagicMock(return_value=MagicMock()))

        agents, cursor = await service.list_agents(mock_db)
        assert cursor == "next"
        assert len(agents) == 1

    async def test_register_agent_team_conflict(self, service, mock_db, sample_agent_create):
        """Test team visibility name conflict."""
        conflict = MagicMock()
        conflict.enabled = True
        conflict.id = "agent-1"
        conflict.visibility = "team"

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=conflict):
            with pytest.raises(A2AAgentNameConflictError):
                await service.register_agent(mock_db, sample_agent_create, visibility="team", team_id="team-1")

    async def test_register_agent_team_success_no_conflict(self, service, mock_db, sample_agent_create, monkeypatch):
        """Team visibility registration succeeds when no conflict exists."""
        agent_data = sample_agent_create.model_copy()

        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.add = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=None):
            with patch("mcpgateway.services.tool_service.tool_service") as tool_service:
                tool_service.create_tool_from_a2a_agent = AsyncMock(return_value=MagicMock(id="tool-1"))
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data, visibility="team", team_id="team-1")

        added_agent = mock_db.add.call_args_list[0][0][0]
        assert added_agent.visibility == "team"
        assert added_agent.team_id == "team-1"

    async def test_register_agent_private_visibility_skips_conflict_checks(self, service, mock_db, sample_agent_create, monkeypatch):
        """Private visibility skips public/team conflict checks."""
        agent_data = sample_agent_create.model_copy()

        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.add = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))

        with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get:
            with patch("mcpgateway.services.tool_service.tool_service") as tool_service:
                tool_service.create_tool_from_a2a_agent = AsyncMock(return_value=MagicMock(id="tool-1"))
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data, visibility="private")

        mock_get.assert_not_called()

    async def test_register_agent_auth_headers_encoded(self, service, mock_db, sample_agent_create, monkeypatch):
        """Test auth_headers encoding and cache handling."""
        agent_data = sample_agent_create.model_copy()
        agent_data.auth_headers = [{"key": "X-API-Key", "value": "secret"}]
        agent_data.auth_value = None

        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.add = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.a2a_service.encode_auth", lambda _val: "encoded")

        tool = SimpleNamespace(id="tool-1")
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=None):
            with patch("mcpgateway.services.tool_service.tool_service") as tool_service:
                tool_service.create_tool_from_a2a_agent = AsyncMock(return_value=tool)
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data)

        added_agent = mock_db.add.call_args_list[0][0][0]
        assert added_agent.auth_value == "encoded"

    async def test_update_agent_invalid_passthrough_headers(self, service, mock_db, sample_db_agent):
        """Test invalid passthrough_headers format raises error."""
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            update = A2AAgentUpdate.model_construct(passthrough_headers=123)
            with pytest.raises(A2AAgentError):
                await service.update_agent(mock_db, sample_db_agent.id, update)

    async def test_update_agent_permission_denied(self, service, mock_db, sample_db_agent):
        """Test update denied when user is not owner."""
        sample_db_agent.owner_email = "owner@example.com"
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
                perm = perm_cls.return_value
                perm.check_resource_ownership = AsyncMock(return_value=False)
                with pytest.raises(PermissionError):
                    await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(description="x"), user_email="user@example.com")

    async def test_update_agent_null_owner_non_owner_denied(self, service, mock_db, sample_db_agent):
        """NULL-owner agent must not bypass ownership check for non-owner callers."""
        sample_db_agent.owner_email = None
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
                perm = perm_cls.return_value
                perm.check_resource_ownership = AsyncMock(return_value=False)
                with pytest.raises(PermissionError):
                    await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(description="x"), user_email="attacker@example.com")

    async def test_update_agent_permission_allowed(self, service, mock_db, sample_db_agent, monkeypatch):
        """Owner passes PermissionService check and update proceeds."""
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
                perm_cls.return_value.check_resource_ownership = AsyncMock(return_value=True)

                mock_db.commit = MagicMock()
                mock_db.refresh = MagicMock()

                dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
                monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
                monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

                with patch("mcpgateway.services.tool_service.tool_service") as ts:
                    ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)
                    service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                    await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(description="x"), user_email="user@example.com")

    def test_prepare_agent_for_read_encodes_auth(self, service):
        agent = SimpleNamespace(auth_value={"Authorization": "Bearer token"})
        with patch("mcpgateway.services.a2a_service.encode_auth", return_value="encoded") as enc:
            result = service._prepare_a2a_agent_for_read(agent)
        assert result.auth_value == "encoded"
        enc.assert_called_once()

    def test_prepare_agent_for_read_noop_for_string_auth(self, service):
        agent = SimpleNamespace(auth_value="already-encoded")
        with patch("mcpgateway.services.a2a_service.encode_auth") as enc:
            result = service._prepare_a2a_agent_for_read(agent)
        assert result.auth_value == "already-encoded"
        enc.assert_not_called()


# ---------------------------------------------------------------------------
# Batch 2: Edge-case and branch-coverage tests
# ---------------------------------------------------------------------------


class TestNameConflictErrorBranches:
    """Cover the inactive-conflict message branch in A2AAgentNameConflictError."""

    def test_inactive_conflict_message(self):
        err = A2AAgentNameConflictError("slug", is_active=False, agent_id="a-1")
        assert "inactive" in str(err)
        assert "a-1" in str(err)

    def test_active_conflict_message(self):
        err = A2AAgentNameConflictError("slug", is_active=True)
        assert "inactive" not in str(err)

    def test_team_visibility_conflict_message(self):
        err = A2AAgentNameConflictError("slug", visibility="team")
        assert "Team" in str(err)


class TestInitializeShutdownBranches:
    """Cover already-initialized / already-shutdown branches."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    async def test_double_initialize(self, service):
        await service.initialize()
        assert service._initialized
        await service.initialize()  # no-op second call
        assert service._initialized

    async def test_shutdown_when_not_initialized(self, service):
        assert not service._initialized
        await service.shutdown()  # no-op
        assert not service._initialized


class TestGetAgentEdgeCases:
    """Cover inactive-agent filter and access check branches in get_agent."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_get_agent_inactive_excluded(self, service, mock_db):
        """Inactive agent with include_inactive=False raises NotFound."""
        agent = SimpleNamespace(id="a1", enabled=False, visibility="public", team_id=None, owner_email=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        with pytest.raises(A2AAgentNotFoundError):
            await service.get_agent(mock_db, "a1", include_inactive=False)

    async def test_get_agent_access_denied(self, service, mock_db):
        """Private agent not accessible with wrong teams → NotFound (not 403)."""
        agent = SimpleNamespace(id="a1", enabled=True, visibility="private", team_id="t1", owner_email="other@x.com")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        with pytest.raises(A2AAgentNotFoundError):
            await service.get_agent(mock_db, "a1", user_email="me@x.com", token_teams=[])

    async def test_get_agent_by_name_not_found(self, service, mock_db):
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        with pytest.raises(A2AAgentNotFoundError, match="not found with name"):
            await service.get_agent_by_name(mock_db, "no-such-agent")


class TestSetAgentStateEdgeCases:
    """Cover set_agent_state not-found and permission-denied branches."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_set_state_not_found(self, service, mock_db):
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        with pytest.raises(A2AAgentNotFoundError):
            await service.set_agent_state(mock_db, "no-id", activate=True)

    async def test_set_state_permission_denied(self, service, mock_db):
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, owner_email="owner@x.com")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
            perm_cls.return_value.check_resource_ownership = AsyncMock(return_value=False)
            with pytest.raises(PermissionError):
                await service.set_agent_state(mock_db, "a1", activate=False, user_email="hacker@x.com")

    async def test_set_state_permission_allowed(self, service, mock_db, monkeypatch):
        """Owner can toggle activation when PermissionService allows it."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, owner_email="owner@x.com", tool_id=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
            perm_cls.return_value.check_resource_ownership = AsyncMock(return_value=True)
            await service.set_agent_state(mock_db, "a1", activate=False, user_email="owner@x.com")

        assert agent.enabled is False

    async def test_set_state_with_reachable(self, service, mock_db):
        """Setting reachable flag together with activation."""
        agent = SimpleNamespace(id="a1", enabled=False, name="ag", reachable=False, last_seen=None, tool_id=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        await service.set_agent_state(mock_db, "a1", activate=True, reachable=True)
        assert agent.enabled is True
        assert agent.reachable is True
        assert agent.last_seen is not None

    @pytest.mark.parametrize(("activate", "reachable", "expected_reachable", "has_last_seen"), [(True, False, False, True), (False, True, None, False)])
    async def test_set_state_explicit_reachable_follows_activation(self, service, mock_db, activate, reachable, expected_reachable, has_last_seen):
        """An explicit reachable value is recorded with last_seen on activation. Deactivation ignores it and clears both fields."""
        agent = SimpleNamespace(id="a1", enabled=not activate, name="ag", reachable=True, last_seen=datetime(2026, 1, 1, tzinfo=timezone.utc), tool_id=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        await service.set_agent_state(mock_db, "a1", activate=activate, reachable=reachable)

        assert agent.reachable is expected_reachable
        assert (agent.last_seen is not None) is has_last_seen


class TestDeleteAgentEdgeCases:
    """Cover permission-denied branch in delete_agent."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_delete_permission_denied(self, service, mock_db):
        agent = SimpleNamespace(id="a1", name="ag", enabled=True, owner_email="owner@x.com")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
            perm_cls.return_value.check_resource_ownership = AsyncMock(return_value=False)
            with pytest.raises(PermissionError):
                await service.delete_agent(mock_db, "a1", user_email="hacker@x.com")

    async def test_delete_permission_allowed(self, service, mock_db, monkeypatch):
        """Owner can delete agent when PermissionService allows it."""
        agent = SimpleNamespace(id="a1", name="ag", enabled=True, owner_email="owner@x.com")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

        with patch("mcpgateway.services.permission_service.PermissionService") as perm_cls:
            perm_cls.return_value.check_resource_ownership = AsyncMock(return_value=True)
            with patch("mcpgateway.services.tool_service.tool_service") as tool_service:
                tool_service.delete_tool_from_a2a_agent = AsyncMock(return_value=None)
                await service.delete_agent(mock_db, "a1", user_email="owner@x.com")

        mock_db.delete.assert_called_once_with(agent)


class TestRegisterAgentEdgeCases:
    """Cover exception handling and cache error branches in register_agent."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    @pytest.fixture
    def agent_data(self):
        return A2AAgentCreate(
            name="test-agent",
            endpoint_url="https://api.example.com/agent",
            agent_type="custom",
            protocol_version="1.0",
            capabilities={},
            config={},
        )

    async def test_register_integrity_error(self, service, mock_db, agent_data, monkeypatch):
        """IntegrityError from DB is re-raised."""
        # Third-Party
        from sqlalchemy.exc import IntegrityError as IE

        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock(side_effect=IE("dup", None, Exception()))
        mock_db.rollback = MagicMock()

        with pytest.raises(IE):
            await service.register_agent(mock_db, agent_data)

    async def test_register_generic_exception(self, service, mock_db, agent_data, monkeypatch):
        """Generic exception wraps in A2AAgentError."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock(side_effect=RuntimeError("boom"))
        mock_db.rollback = MagicMock()

        with pytest.raises(A2AAgentError, match="Failed to register"):
            await service.register_agent(mock_db, agent_data)

    async def test_register_cache_invalidation_failure(self, service, mock_db, agent_data, monkeypatch):
        """Cache error after successful commit doesn't fail registration."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        # Cache invalidation raises
        monkeypatch.setattr("mcpgateway.services.a2a_service.a2a_stats_cache", SimpleNamespace(invalidate=MagicMock(side_effect=Exception("cache down"))))

        service.convert_agent_to_read = MagicMock(return_value=MagicMock())
        # Should succeed despite cache error
        await service.register_agent(mock_db, agent_data)
        service.convert_agent_to_read.assert_called_once()

    async def test_register_tool_creation_fails(self, service, mock_db, agent_data, monkeypatch):
        """A tool failure fails the registration, removes the agent, and writes the audit trail."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        stored_agent = MagicMock()
        mock_db.get.return_value = stored_agent

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        audit = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", lambda: audit)
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        with patch("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", AsyncMock(side_effect=Exception("tool fail"))):
            with pytest.raises(A2ARegistrationToolError, match="could not create its tool") as raised:
                await service.register_agent(mock_db, agent_data, created_by="alice")

        assert not isinstance(raised.value, A2ARegistrationCleanupError)
        assert "tool fail" not in str(raised.value)
        mock_db.delete.assert_called_once_with(stored_agent)
        service.convert_agent_to_read.assert_not_called()
        audit.log_action.assert_called_once()
        kwargs = audit.log_action.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["resource_type"] == "a2a_agent"
        assert kwargs["user_id"] == "alice"
        assert "tool fail" in kwargs["error_message"]
        assert "db" not in kwargs

    async def test_abort_registration_survives_cleanup_and_cache_failures(self, service, mock_db, monkeypatch):
        """A failed removal or cache invalidation does not stop the audit entry."""
        agent = SimpleNamespace(id="a1", name="ag", team_id="team-1", owner_email="owner@example.com")
        mock_db.get.return_value = MagicMock()
        mock_db.commit.side_effect = Exception("db down")
        monkeypatch.setattr("mcpgateway.services.a2a_service.a2a_stats_cache", SimpleNamespace(invalidate=MagicMock(side_effect=Exception("cache down"))))
        monkeypatch.setattr("mcpgateway.services.a2a_service._schedule_a2a_invalidation", MagicMock())
        audit = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", lambda: audit)

        removed = await service._abort_registration_without_tool(mock_db, agent, "a1", "ag", Exception("tool fail"), created_by=None, created_from_ip=None, created_user_agent=None)

        assert removed is False
        audit.log_action.assert_called_once()
        assert "stays registered without a tool" in audit.log_action.call_args.kwargs["error_message"]
        assert audit.log_action.call_args.kwargs["user_id"] == "system"
        assert audit.log_action.call_args.kwargs["team_id"] == "team-1"

    @pytest.mark.parametrize(
        ("enabled", "visibility"),
        [(False, "team"), (True, "team"), (False, "private"), (True, "public")],
        ids=["inactive-team", "active-team", "inactive-private", "active-public"],
    )
    async def test_register_tool_failure_never_leaks_another_teams_tool(self, service, mock_db, agent_data, monkeypatch, enabled, visibility):
        """A name conflict with a tool of another team returns one fixed message, and the audit entry keeps the detail."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.get.return_value = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: SimpleNamespace(invalidate_agents=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        audit = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", lambda: audit)
        conflict = ToolNameConflictError("a2a_agent", enabled=enabled, tool_id="secret-tool-id", visibility=visibility)

        with patch("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", AsyncMock(side_effect=conflict)):
            with pytest.raises(A2ARegistrationToolConflictError) as raised:
                await service.register_agent(mock_db, agent_data, created_by="alice")

        assert not isinstance(raised.value, A2ARegistrationCleanupError)
        assert str(raised.value) == f"Agent '{agent_data.name}' was not registered because its tool name conflicts with an existing tool. Change the agent name."
        assert "Tool already exists with name" in audit.log_action.call_args.kwargs["error_message"]

    async def test_register_other_tool_failure_is_not_a_name_conflict(self, service, mock_db, agent_data, monkeypatch):
        """A tool failure that is not a name conflict does not tell the caller to rename the agent."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.get.return_value = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: SimpleNamespace(invalidate_agents=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", MagicMock)

        with patch("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", AsyncMock(side_effect=RuntimeError("db outage"))):
            with pytest.raises(A2ARegistrationToolError) as raised:
                await service.register_agent(mock_db, agent_data, created_by="alice")

        assert not isinstance(raised.value, (A2ARegistrationToolConflictError, A2ARegistrationCleanupError))
        assert "name" not in str(raised.value).lower().replace(agent_data.name.lower(), "")

    async def test_register_reports_a_failed_cleanup_to_the_caller(self, service, mock_db, agent_data, monkeypatch):
        """When the agent cannot be removed, the caller gets its ID and the way to repair it."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.commit = MagicMock(side_effect=[None, Exception("db down")])
        mock_db.get.return_value = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: SimpleNamespace(invalidate_agents=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        audit = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_audit_trail_service", lambda: audit)
        added = []
        mock_db.add = MagicMock(side_effect=added.append)

        with patch("mcpgateway.services.tool_service.tool_service.create_tool_from_a2a_agent", AsyncMock(side_effect=Exception("tool fail"))):
            with pytest.raises(A2ARegistrationCleanupError, match="could not remove it") as raised:
                await service.register_agent(mock_db, agent_data, created_by="alice")

        assert f"(ID: {added[0].id})" in str(raised.value)
        audit.log_action.assert_called_once()
        assert audit.log_action.call_args.kwargs["success"] is False
        assert "stays registered without a tool" in audit.log_action.call_args.kwargs["error_message"]

    async def test_register_query_param_disabled(self, service, mock_db, monkeypatch):
        """Query param auth disabled raises ValueError."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)

        with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = False
            agent_data = A2AAgentCreate.model_construct(
                name="qp-agent",
                slug="qp-agent",
                endpoint_url="https://api.example.com/agent",
                agent_type="custom",
                protocol_version="1.0",
                capabilities={},
                config={},
                tags=[],
                auth_type="query_param",
                auth_query_param_key="key",
                auth_query_param_value="val",
            )
            with pytest.raises(ValueError, match="disabled"):
                await service.register_agent(mock_db, agent_data)

    async def test_register_query_param_host_not_allowed(self, service, mock_db, monkeypatch):
        """Query param auth host not in allowlist raises ValueError."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)

        with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True
            mock_settings.insecure_queryparam_auth_allowed_hosts = ["safe.host.com"]
            agent_data = A2AAgentCreate.model_construct(
                name="qp-agent",
                slug="qp-agent",
                endpoint_url="https://bad.host.com/agent",
                agent_type="custom",
                protocol_version="1.0",
                capabilities={},
                config={},
                tags=[],
                auth_type="query_param",
                auth_query_param_key="key",
                auth_query_param_value="val",
            )
            with pytest.raises(ValueError, match="not in the allowed"):
                await service.register_agent(mock_db, agent_data)

    async def test_register_query_param_secretstr_value(self, service, mock_db, monkeypatch):
        """Query param with SecretStr-typed value correctly extracts via get_secret_value."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        # Cache and tool mocks
        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))

        # SecretStr mock
        secret_val = MagicMock()
        secret_val.get_secret_value.return_value = "the-secret"

        with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True
            mock_settings.insecure_queryparam_auth_allowed_hosts = []

            agent_data = A2AAgentCreate.model_construct(
                name="qp-agent",
                slug="qp-agent",
                endpoint_url="https://api.example.com/agent",
                agent_type="custom",
                protocol_version="1.0",
                capabilities={},
                config={},
                tags=[],
                auth_type="query_param",
                auth_query_param_key="api_key",
                auth_query_param_value=secret_val,
            )
            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.create_tool_from_a2a_agent = AsyncMock(return_value=MagicMock(id="tool-1"))
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data)

        added_agent = mock_db.add.call_args[0][0]
        assert added_agent.auth_type == "query_param"
        assert added_agent.auth_query_params is not None
        assert added_agent.auth_value is None

    async def test_register_query_param_non_secret_value_uses_str(self, service, mock_db, monkeypatch):
        """Query param with non-SecretStr value uses str() conversion."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))
        monkeypatch.setattr("mcpgateway.services.a2a_service.encode_auth", lambda _val: "encrypted")

        with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True
            mock_settings.insecure_queryparam_auth_allowed_hosts = []

            agent_data = A2AAgentCreate.model_construct(
                name="qp-agent",
                slug="qp-agent",
                endpoint_url="https://api.example.com/agent",
                agent_type="custom",
                protocol_version="1.0",
                capabilities={},
                config={},
                tags=[],
                auth_type="query_param",
                auth_query_param_key="api_key",
                auth_query_param_value=123,
            )
            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.create_tool_from_a2a_agent = AsyncMock(return_value=MagicMock(id="tool-1"))
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data)

        added_agent = mock_db.add.call_args[0][0]
        assert added_agent.auth_query_params == {"api_key": "encrypted"}  # pragma: allowlist secret

    async def test_register_query_param_missing_key_or_value_skips_encryption(self, service, mock_db, monkeypatch):
        """Missing key/value skips auth_query_params encryption and continues."""
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
        monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", SimpleNamespace(invalidate=MagicMock()))

        with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True
            mock_settings.insecure_queryparam_auth_allowed_hosts = []

            agent_data = A2AAgentCreate.model_construct(
                name="qp-agent",
                slug="qp-agent",
                endpoint_url="https://api.example.com/agent",
                agent_type="custom",
                protocol_version="1.0",
                capabilities={},
                config={},
                tags=[],
                auth_type="query_param",
                auth_query_param_key=None,
                auth_query_param_value=None,
            )
            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.create_tool_from_a2a_agent = AsyncMock(return_value=MagicMock(id="tool-1"))
                service.convert_agent_to_read = MagicMock(return_value=MagicMock())
                await service.register_agent(mock_db, agent_data)

        added_agent = mock_db.add.call_args[0][0]
        assert added_agent.auth_query_params is None


class TestListAgentsAdvanced:
    """Cover list_agents branches: user_email DB lookup, page-based, cache write, validation skip."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_list_with_user_email_db_lookup(self, service, mock_db, monkeypatch):
        """user_email provided without token_teams triggers DB team lookup."""
        agent = SimpleNamespace(id="a1", team_id=None, visibility="public")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.base_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            # Cache miss
            cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

            result, cursor = await service.list_agents(mock_db, user_email="user@x.com")
            tm_cls.return_value.get_user_teams.assert_awaited_once()

    async def test_list_with_token_teams(self, service, mock_db, monkeypatch):
        """token_teams provided directly — no DB team lookup."""
        agent = SimpleNamespace(id="a1", team_id="t1", visibility="team")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        service.convert_agent_to_read = MagicMock(return_value=MagicMock())
        cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        result, cursor = await service.list_agents(mock_db, token_teams=["t1"])
        assert len(result) == 1

    async def test_list_page_based_pagination(self, service, mock_db, monkeypatch):
        """Page-based pagination returns dict format."""
        agent = SimpleNamespace(id="a1", team_id=None, visibility="public")

        # Mock unified_paginate to return page-based format
        monkeypatch.setattr(
            "mcpgateway.services.a2a_service.unified_paginate",
            AsyncMock(
                return_value={
                    "data": [agent],
                    "pagination": {"page": 1, "total": 1},
                    "links": {},
                }
            ),
        )
        mock_db.execute.return_value.all.return_value = []
        mock_db.commit = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        result = await service.list_agents(mock_db, page=1, per_page=10)
        assert isinstance(result, dict)
        assert "data" in result
        assert "pagination" in result

    async def test_list_validation_error_skips_agent(self, service, mock_db, monkeypatch):
        """ValidationError during conversion skips agent instead of failing."""
        # Third-Party
        from pydantic import ValidationError

        agent = SimpleNamespace(id="bad", team_id=None, name="bad-agent", visibility="public")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        service.convert_agent_to_read = MagicMock(side_effect=ValidationError.from_exception_data("test", []))
        cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        result, cursor = await service.list_agents(mock_db)
        assert result == []  # skipped bad agent

    async def test_list_with_visibility_filter(self, service, mock_db, monkeypatch):
        """Visibility filter is applied."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        result, cursor = await service.list_agents(mock_db, visibility="private", user_email="u@x.com", token_teams=["t1"])
        assert result == []

    async def test_list_with_team_names(self, service, mock_db, monkeypatch):
        """Team names are fetched for agents with team_id."""
        team_row = SimpleNamespace(id="t1", name="Alpha")
        agent = SimpleNamespace(id="a1", team_id="t1", visibility="team")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        # For team lookup: second execute call returns team rows
        mock_db.execute.return_value.all.return_value = [team_row]
        mock_db.commit = MagicMock()

        service.convert_agent_to_read = MagicMock(return_value=MagicMock())
        cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        result, cursor = await service.list_agents(mock_db)
        assert len(result) == 1

    async def test_list_cache_write(self, service, mock_db, monkeypatch):
        """Cache write occurs for admin-level (no user/token) cursor-based results."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        mock_db.execute.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        cache = SimpleNamespace(hash_filters=MagicMock(return_value="h"), get=AsyncMock(return_value=None), set=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        await service.list_agents(mock_db)
        cache.set.assert_awaited_once()

    async def test_list_cache_read_reconstructs_and_masks(self, service, mock_db, monkeypatch):
        """Cached A2A entries are reconstructed and re-masked before returning."""
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="h"),
            get=AsyncMock(return_value={"agents": [{"id": "a1"}], "next_cursor": "cursor-1"}),
            set=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        class CachedAgentRead:
            def __init__(self):
                self.masked_called = False

            def masked(self):
                self.masked_called = True
                return self

        cached_agent_read = CachedAgentRead()
        with patch("mcpgateway.services.a2a_service.A2AAgentRead.model_validate", return_value=cached_agent_read):
            result, cursor = await service.list_agents(mock_db)

        assert result == [cached_agent_read]
        assert result[0].masked_called is True
        assert cursor == "cursor-1"


class TestListAgentsForUser:
    """Cover the deprecated list_agents_for_user method."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_string_user_info(self, service, mock_db):
        """String user_info is treated as email directly."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            result = await service.list_agents_for_user(mock_db, "user@x.com")

        assert result == []

    async def test_dict_user_info(self, service, mock_db):
        """Dict user_info extracts email from 'email' key."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            result = await service.list_agents_for_user(mock_db, {"email": "user@x.com"})

        assert result == []

    async def test_with_accessible_teams_filters_team_agents(self, service, mock_db):
        """When user has teams, team visibility agents are included in access conditions."""
        team = SimpleNamespace(id="t1", name="Alpha")
        agent = SimpleNamespace(id="a1", team_id="t1", name="ag", visibility="team", owner_email="user@x.com")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[team])
            service._batch_get_team_names = MagicMock(return_value={"t1": "Alpha"})
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            result = await service.list_agents_for_user(mock_db, {"email": "user@x.com"})

        assert len(result) == 1

    async def test_with_team_id_no_access(self, service, mock_db):
        """Requesting team user doesn't belong to returns empty."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            result = await service.list_agents_for_user(mock_db, {"email": "user@x.com"}, team_id="other-team")

        assert result == []

    async def test_with_team_id_has_access(self, service, mock_db):
        """Requesting team user belongs to returns filtered agents."""
        team = SimpleNamespace(id="t1", name="Alpha")
        agent = SimpleNamespace(id="a1", team_id="t1", name="ag", visibility="team", owner_email="user@x.com")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[team])
            service._batch_get_team_names = MagicMock(return_value={"t1": "Alpha"})
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            result = await service.list_agents_for_user(mock_db, {"email": "user@x.com"}, team_id="t1")

        assert len(result) == 1

    async def test_with_visibility_filter(self, service, mock_db):
        """Visibility parameter further filters results."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            result = await service.list_agents_for_user(mock_db, {"email": "u@x.com"}, visibility="private")

        assert result == []

    async def test_validation_error_skips_agent(self, service, mock_db):
        """ValidationError during conversion skips agent in list."""
        # Third-Party
        from pydantic import ValidationError

        agent = SimpleNamespace(id="bad", team_id=None, name="bad", visibility="public", owner_email="u@x.com")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.commit = MagicMock()

        with patch("mcpgateway.services.a2a_service.TeamManagementService") as tm_cls:
            tm_cls.return_value.get_user_teams = AsyncMock(return_value=[])
            service._batch_get_team_names = MagicMock(return_value={})
            service.convert_agent_to_read = MagicMock(side_effect=ValidationError.from_exception_data("test", []))
            result = await service.list_agents_for_user(mock_db, "u@x.com")

        assert result == []


class TestUpdateAgentAdvanced:
    """Cover update_agent branches: name conflict, passthrough, query_param, metadata."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _make_agent(self, **overrides):
        defaults = dict(
            id="a1",
            name="ag",
            slug="ag",
            endpoint_url="https://example.com",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            enabled=True,
            version=1,
            visibility="public",
            team_id=None,
            owner_email=None,
            passthrough_headers=None,
            oauth_config=None,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    async def test_name_conflict_public(self, service, mock_db, monkeypatch):
        """Renaming to existing public slug raises NameConflictError."""
        agent = self._make_agent()
        conflict = SimpleNamespace(enabled=True, id="other", visibility="public")

        with patch("mcpgateway.services.a2a_service.get_for_update", side_effect=[agent, conflict]):
            update = A2AAgentUpdate(name="new-name")
            with pytest.raises(A2AAgentNameConflictError):
                await service.update_agent(mock_db, "a1", update)

    async def test_name_conflict_team(self, service, mock_db, monkeypatch):
        """Renaming to existing team slug raises NameConflictError."""
        agent = self._make_agent(visibility="team", team_id="t1")
        conflict = SimpleNamespace(enabled=True, id="other", visibility="team")

        with patch("mcpgateway.services.a2a_service.get_for_update", side_effect=[agent, conflict]):
            update = A2AAgentUpdate(name="new-name")
            with pytest.raises(A2AAgentNameConflictError):
                await service.update_agent(mock_db, "a1", update)

    async def test_rename_success_updates_slug(self, service, mock_db, monkeypatch):
        """Successful rename updates slug when no conflict exists."""
        agent = self._make_agent(name="old", slug="old", visibility="public")

        # First get_for_update returns the agent row; second returns no conflict
        with patch("mcpgateway.services.a2a_service.get_for_update", side_effect=[agent, None]):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)
                await service.update_agent(mock_db, "a1", A2AAgentUpdate(name="new-name"))

        assert agent.slug == "new-name"

    async def test_passthrough_headers_list(self, service, mock_db, monkeypatch):
        """List passthrough_headers is cleaned and set."""
        agent = self._make_agent()
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            update = A2AAgentUpdate.model_construct(passthrough_headers=["X-Foo", " ", "X-Bar"])
            await service.update_agent(mock_db, "a1", update)
        assert agent.passthrough_headers == ["X-Foo", "X-Bar"]

    async def test_passthrough_headers_string(self, service, mock_db, monkeypatch):
        """Comma-separated string passthrough_headers is parsed."""
        agent = self._make_agent()
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            update = A2AAgentUpdate.model_construct(passthrough_headers="X-Foo, X-Bar")
            await service.update_agent(mock_db, "a1", update)
        assert agent.passthrough_headers == ["X-Foo", "X-Bar"]

    async def test_passthrough_headers_none(self, service, mock_db, monkeypatch):
        """None passthrough_headers clears it."""
        agent = self._make_agent(passthrough_headers=["X-Old"])
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            update = A2AAgentUpdate.model_construct(passthrough_headers=None)
            await service.update_agent(mock_db, "a1", update)
        assert agent.passthrough_headers is None

    async def test_metadata_updates(self, service, mock_db, monkeypatch):
        """Modified metadata fields are set on agent."""
        agent = self._make_agent()
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())
            update = A2AAgentUpdate(description="new desc")
            await service.update_agent(
                mock_db,
                "a1",
                update,
                modified_by="user",
                modified_from_ip="1.2.3.4",
                modified_via="api",
                modified_user_agent="test/1.0",
            )
        assert agent.modified_by == "user"
        assert agent.modified_from_ip == "1.2.3.4"
        assert agent.modified_via == "api"
        assert agent.modified_user_agent == "test/1.0"

    async def test_tool_sync_error_doesnt_fail(self, service, mock_db, monkeypatch):
        """A failure to sync the existing tool of an agent logs a warning, and the agent update succeeds."""
        agent = self._make_agent()
        agent.tool_id = "tool-1"
        mock_db.get.return_value = MagicMock()
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.update_tool_from_a2a_agent = AsyncMock(side_effect=Exception("sync fail"))
                update = A2AAgentUpdate(description="updated")
                result = await service.update_agent(mock_db, "a1", update)

        assert result is not None

    async def test_tool_creation_failure_reaches_the_caller_of_an_agent_without_a_tool(self, service, mock_db, monkeypatch):
        """An agent without a tool gets an error when the update cannot create the tool, with no tool detail in it."""
        agent = self._make_agent()
        agent.tool_id = None
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: SimpleNamespace(invalidate_agents=AsyncMock()))
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with patch("mcpgateway.services.tool_service.tool_service.update_tool_from_a2a_agent", AsyncMock(side_effect=ToolNameConflictError("a2a_ag", enabled=False, tool_id="secret-tool-id", visibility="team"))):
                with pytest.raises(A2AAgentToolSyncError) as raised:
                    await service.update_agent(mock_db, "a1", A2AAgentUpdate(description="updated"))

        assert "secret-tool-id" not in str(raised.value)

    async def test_integrity_error(self, service, mock_db, monkeypatch):
        """IntegrityError from DB is re-raised."""
        # Third-Party
        from sqlalchemy.exc import IntegrityError as IE

        agent = self._make_agent()
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock(side_effect=IE("dup", None, Exception()))
            mock_db.rollback = MagicMock()
            update = A2AAgentUpdate(description="x")
            with pytest.raises(IE):
                await service.update_agent(mock_db, "a1", update)

    async def test_queryparam_switching_disabled_grandfather(self, service, mock_db, monkeypatch):
        """Switching to query_param when disabled raises ValueError."""
        agent = self._make_agent(auth_type="bearer")
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
                mock_settings.insecure_allow_queryparam_auth = False
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                update = A2AAgentUpdate.model_construct(
                    auth_type="query_param",
                    auth_query_param_key="k",
                    auth_query_param_value="v",
                )
                with pytest.raises(A2AAgentError, match="Failed to update"):
                    await service.update_agent(mock_db, "a1", update)

    async def test_queryparam_host_not_allowed_on_update(self, service, mock_db, monkeypatch):
        """Host allowlist is enforced when switching to query_param."""
        agent = self._make_agent(auth_type="bearer", endpoint_url="https://bad.host.com/agent")
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            with patch("mcpgateway.services.a2a_service.settings") as mock_settings:
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = ["safe.host.com"]
                update = A2AAgentUpdate.model_construct(
                    auth_type="query_param",
                    auth_query_param_key="k",
                    auth_query_param_value="v",
                )
                with pytest.raises(A2AAgentError, match="Failed to update"):
                    await service.update_agent(mock_db, "a1", update)


class TestInvokeAgentEdgeCases:
    """Cover invoke_agent branches: not-found, access denied, auth paths, exceptions."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_invoke_name_lookup_not_found(self, service, mock_db):
        """Name lookup returns None → A2AAgentNotFoundError."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        with pytest.raises(A2AAgentNotFoundError, match="not found with name"):
            await service.invoke_agent(mock_db, "no-agent", {})

    async def test_invoke_get_for_update_not_found(self, service, mock_db, monkeypatch):
        """get_for_update returns None → A2AAgentNotFoundError."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = "some-id"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: None)
        with pytest.raises(A2AAgentNotFoundError, match="not found with name"):
            await service.invoke_agent(mock_db, "missing-agent", {})

    async def test_invoke_access_denied(self, service, mock_db, monkeypatch):
        """Private agent inaccessible → A2AAgentNotFoundError."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        agent = SimpleNamespace(
            id="a1",
            name="secret",
            enabled=True,
            endpoint_url="https://x.com",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="private",
            team_id="t1",
            owner_email="other@x.com",
            agent_type="generic",
            protocol_version="1.0",
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)

        with pytest.raises(A2AAgentNotFoundError):
            await service.invoke_agent(mock_db, "secret", {}, user_email="me@x.com", token_teams=[])

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_dict_auth_value(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Dict auth_value is converted to string headers."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type="authheaders",
            auth_value={"X-Key": "val"},
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        await service.invoke_agent(mock_db, "ag", {"method": "message/send", "params": {}})
        headers_used = mock_client.post.call_args.kwargs["headers"]
        assert headers_used.get("X-Key") == "val"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_custom_a2a_format(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Non-generic agent type sends custom A2A format."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/custom",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="custom",
            protocol_version="2.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        await service.invoke_agent(mock_db, "ag", {"test": "data"}, interaction_type="query")
        post_data = mock_client.post.call_args.kwargs["json"]
        assert "interaction_type" in post_data
        assert post_data["protocol_version"] == "2.0"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_generic_exception(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Non-A2AAgentError exception is wrapped."""
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=ConnectionError("refused"))
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        with pytest.raises(A2AAgentError, match="Failed to invoke"):
            await service.invoke_agent(mock_db, "ag", {})

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_metrics_error(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Metrics recording failure doesn't fail invocation."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_metrics_fn.side_effect = Exception("metrics down")

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None

        result = await service.invoke_agent(mock_db, "ag", {})
        assert result["ok"] is True

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_last_interaction_update_error(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Last interaction update failure doesn't fail invocation."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_metrics_fn.return_value = MagicMock()
        mock_fresh_db.return_value.__enter__.side_effect = Exception("db error")
        mock_fresh_db.return_value.__exit__.return_value = None

        result = await service.invoke_agent(mock_db, "ag", {})
        assert result["ok"] is True

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_last_interaction_skipped_when_disabled(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Disabled agents in the timestamp session skip last_interaction update."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        disabled_ts_agent = SimpleNamespace(enabled=False)

        def get_for_update(db, *_args, **_kwargs):
            return disabled_ts_agent if db is mock_ts_db else agent

        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", get_for_update)

        result = await service.invoke_agent(mock_db, "ag", {})
        assert result["ok"] is True
        mock_ts_db.commit.assert_not_called()

    @pytest.mark.parametrize(
        ("response", "transport_error", "expected_reachable", "raises"),
        [
            (MagicMock(status_code=200, json=MagicMock(return_value={"ok": True})), None, True, None),
            (MagicMock(status_code=200, json=MagicMock(return_value={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}})), None, True, None),
            (MagicMock(status_code=500, text="server error"), None, True, A2AAgentError),
            (None, httpx.ConnectError("refused"), False, A2AAgentError),
            (None, httpx.ReadTimeout("slow"), False, A2AAgentError),
            (None, ValueError("Out of range float values are not JSON compliant"), None, A2AAgentError),
            (None, httpx.LocalProtocolError("Illegal header value"), None, A2AAgentError),
            (None, httpx.RemoteProtocolError("Server disconnected"), None, A2AAgentError),
            (None, httpx.ReadError("connection reset"), None, A2AAgentError),
        ],
        ids=["success", "jsonrpc-error", "http-500", "connect-failure", "timeout", "local-serialization-error", "local-protocol-error", "remote-protocol-error", "read-error"],
    )
    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_records_reachability(self, mock_get_client, mock_fresh_db, mock_metrics_fn, response, transport_error, expected_reachable, raises, service, mock_db, monkeypatch):
        """An answer of any kind marks the agent reachable. A transport failure marks it unreachable. A local failure records nothing."""
        mock_client = AsyncMock()
        if transport_error is not None:
            mock_client.post.side_effect = transport_error
        else:
            mock_client.post.return_value = response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
            reachable=None,
            last_seen=None,
            last_interaction=None,
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = MagicMock()
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        if raises:
            with pytest.raises(raises):
                await service.invoke_agent(mock_db, "ag", {})
        else:
            await service.invoke_agent(mock_db, "ag", {})

        assert agent.reachable is expected_reachable
        assert (agent.last_seen is not None) is (expected_reachable is not None)

    @patch("mcpgateway.services.a2a_service.prepare_pinned_a2a_invocation")
    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    async def test_invoke_policy_block_leaves_reachability_unchanged(self, mock_fresh_db, mock_metrics_fn, mock_prepare, service, mock_db, monkeypatch):
        """A request the gateway blocks before sending says nothing about the agent."""
        mock_prepare.side_effect = ValueError("blocked")
        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
            reachable=True,
            last_seen=None,
            last_interaction=None,
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = MagicMock()
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        with pytest.raises(A2AAgentError):
            await service.invoke_agent(mock_db, "ag", {})

        assert agent.reachable is True
        assert agent.last_seen is None

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_query_param_auth(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Query param auth decrypts and applies to URL."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/api",
            auth_type="query_param",
            auth_value=None,
            auth_query_params={"api_key": "encrypted_blob"},  # pragma: allowlist secret
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.decode_auth", lambda x: {"api_key": "secret123"})  # pragma: allowlist secret
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.apply_query_param_auth", lambda url, params: url + "?api_key=secret123")
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        await service.invoke_agent(mock_db, "ag", {})
        # Verify the URL was modified with query params
        call_url = mock_client.post.call_args[0][0]
        assert "api_key=secret123" in call_url

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_query_param_error_redacts_secret_from_message(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Error messages from failed invocations must redact query param auth values."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=500, text="Internal error at https://x.com/api?api_key=secret123")
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/api",
            auth_type="query_param",
            auth_value=None,
            auth_query_params={"api_key": "encrypted_blob"},  # pragma: allowlist secret
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.decode_auth", lambda x: {"api_key": "secret123"})  # pragma: allowlist secret
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.apply_query_param_auth", lambda url, params: url + "?api_key=secret123")
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        with pytest.raises(A2AAgentError) as exc_info:
            await service.invoke_agent(mock_db, "ag", {})
        assert "secret123" not in str(exc_info.value)
        assert "REDACTED" in str(exc_info.value) or "api_key" not in str(exc_info.value)

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_query_param_auth_decrypt_error_fails_closed(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Query-param decrypt failures must fail the invocation, not silently drop the credential.

        Sending the request without the credential can reach the agent as an
        unauthenticated call with unpredictable results; we require fail-closed
        semantics matching the header auth path.
        """
        mock_client = AsyncMock()
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/api",
            auth_type="query_param",
            auth_value=None,
            auth_query_params={"api_key": "bad"},  # pragma: allowlist secret
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.decode_auth", lambda _x: (_ for _ in ()).throw(ValueError("bad auth")))
        mock_apply = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.apply_query_param_auth", mock_apply)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        with pytest.raises(A2AAgentError, match="query_param"):
            await service.invoke_agent(mock_db, "ag", {})
        mock_client.post.assert_not_called()
        mock_apply.assert_not_called()

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_auth_headers_from_dict(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """auth_value dict is used directly for supported auth types."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type="authheaders",
            auth_value={"X-API-Key": "secret"},
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        result = await service.invoke_agent(mock_db, "ag", {})
        assert result["ok"] is True
        headers_used = mock_client.post.call_args.kwargs["headers"]
        assert headers_used.get("X-API-Key") == "secret"

    async def test_invoke_auth_value_decode_failure_raises(self, service, mock_db, monkeypatch):
        """decode_auth failures for auth_value raise A2AAgentError."""
        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type="basic",
            auth_value="bad",
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_protocol.decode_auth", lambda _x: (_ for _ in ()).throw(ValueError("bad")))

        with pytest.raises(A2AAgentError, match="Failed to decrypt authentication"):
            await service.invoke_agent(mock_db, "ag", {})

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_with_correlation_id(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Correlation ID is forwarded in outbound headers."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_correlation_id", lambda: "corr-123")
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        await service.invoke_agent(mock_db, "ag", {})
        headers_used = mock_client.post.call_args.kwargs["headers"]
        assert headers_used.get("X-Correlation-ID") == "corr-123"

    @patch("mcpgateway.services.metrics_buffer_service.get_metrics_buffer_service")
    @patch("mcpgateway.services.a2a_service.fresh_db_session")
    @patch("mcpgateway.services.http_client_service.get_http_client")
    async def test_invoke_query_uses_v1_send_message_payload(self, mock_get_client, mock_fresh_db, mock_metrics_fn, service, mock_db, monkeypatch):
        """Default query invocations should use A2A v1 SendMessage payloads for v1 agents."""
        mock_client = AsyncMock()
        mock_response = MagicMock(status_code=200, json=MagicMock(return_value={"ok": True}))
        mock_client.post.return_value = mock_response
        mock_get_client.return_value = mock_client

        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()

        mock_ts_db = MagicMock()
        mock_fresh_db.return_value.__enter__.return_value = mock_ts_db
        mock_fresh_db.return_value.__exit__.return_value = None
        mock_metrics_fn.return_value = MagicMock()

        await service.invoke_agent(mock_db, "ag", {"query": "hello"})
        outbound_json = mock_client.post.call_args.kwargs["json"]
        outbound_headers = mock_client.post.call_args.kwargs["headers"]

        assert outbound_json["method"] == "SendMessage"
        assert outbound_json["params"]["message"]["role"] == "ROLE_USER"
        assert outbound_json["params"]["message"]["parts"] == [{"text": "hello"}]
        assert "kind" not in outbound_json["params"]["message"]
        assert outbound_headers["A2A-Version"] == "1.0"

    async def test_get_agent_card_returns_none_when_agent_missing(self, service, mock_db):
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        assert await service.get_agent_card(mock_db, "missing") is None

    async def test_get_agent_card_returns_none_when_visibility_denies(self, service, mock_db):
        """PR #4341 (S6-a) coverage: in-service gate returns None on visibility deny.

        Exercises a2a_service.py:1155 — the deny path of the gate ``get_agent_card``
        adopted in cycle 2. A private agent owned by a different user with the
        anonymous-bypass shape must return None (not raise, not return the card).
        """
        agent = SimpleNamespace(
            name="ag",
            description="desc",
            endpoint_url="https://x.com",
            version=1,
            protocol_version="1.0",
            capabilities={},
            visibility="private",
            team_id=None,
            owner_email="other@example.com",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag", user_email=None, token_teams=None)

        assert result is None

    async def test_get_agent_card_builds_capabilities(self, service, mock_db):
        agent = SimpleNamespace(
            name="ag",
            description="desc",
            endpoint_url="https://x.com",
            version=2,
            protocol_version="1.0",
            capabilities={"streaming": True, "pushNotifications": True, "stateTransitionHistory": False, "skills": [{"id": "s1"}]},
            visibility="public",
            team_id=None,
            owner_email=None,
            tenant=None,
            icon_url=None,
            auth_type=None,
            oauth_config=None,
            auth_query_params=None,
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["name"] == "ag"
        assert result["capabilities"]["streaming"] is True
        assert result["capabilities"]["pushNotifications"] is True
        assert result["skills"] == [{"id": "s1"}]

    async def test_get_agent_card_prefers_skills_field_over_capabilities(self, service, mock_db):
        agent = self._make_card_agent(skills=[{"id": "new"}], capabilities={"streaming": True, "skills": [{"id": "legacy"}]})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["skills"] == [{"id": "new"}]
        assert result["capabilities"]["streaming"] is True

    async def test_get_agent_card_falls_back_to_capabilities_skills(self, service, mock_db):
        agent = self._make_card_agent(skills=None, capabilities={"skills": [{"id": "legacy"}]})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["skills"] == [{"id": "legacy"}]

    @staticmethod
    def _make_card_agent(**overrides):
        """Build a SimpleNamespace with every field the card builders touch, defaults overridable (#7027)."""
        defaults = dict(
            id="agent-1",
            name="ag",
            description="desc",
            endpoint_url="https://x.com",
            version=2,
            protocol_version="1.0",
            capabilities={},
            visibility="public",
            team_id=None,
            owner_email=None,
            tenant=None,
            icon_url=None,
            auth_type=None,
            oauth_config=None,
            auth_query_params=None,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    async def test_get_agent_card_v1_reports_supported_interfaces(self, service, mock_db):
        """A v1.0 agent's card reports transport via supportedInterfaces, not a bare url (#7027)."""
        agent = self._make_card_agent(protocol_version="1.0", tenant="acme")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert "url" not in result
        assert "supportsAuthenticatedExtendedCard" not in result
        assert "stateTransitionHistory" not in result["capabilities"]
        assert result["capabilities"]["extendedAgentCard"] is True
        assert result["supportedInterfaces"] == [{"url": "https://x.com", "protocolBinding": "JSONRPC", "protocolVersion": "1.0", "tenant": "acme"}]

    async def test_get_agent_card_legacy_shape_for_v03_agent(self, service, mock_db):
        """A v0.3 agent keeps the pre-1.0 shape, so existing v0.3 callers see no change (#7027)."""
        agent = self._make_card_agent(protocol_version="0.3", capabilities={"stateTransitionHistory": True})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["url"] == "https://x.com"
        assert result["supportsAuthenticatedExtendedCard"] is True
        assert result["capabilities"]["stateTransitionHistory"] is True
        assert "supportedInterfaces" not in result

    async def test_get_agent_card_v1_uses_stored_input_output_modes(self, service, mock_db):
        """Input/output modes come from stored capabilities, not a hardcoded ["text"] (#7027)."""
        agent = self._make_card_agent(capabilities={"defaultInputModes": ["text", "file"], "defaultOutputModes": ["image"]})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["defaultInputModes"] == ["text", "file"]
        assert result["defaultOutputModes"] == ["image"]

    async def test_get_agent_card_v1_defaults_modes_when_unset(self, service, mock_db):
        """Absent stored modes fall back to ["text"] rather than omitting the field (#7027)."""
        agent = self._make_card_agent(capabilities={})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["defaultInputModes"] == ["text"]
        assert result["defaultOutputModes"] == ["text"]

    async def test_get_agent_card_v1_includes_icon_url_when_present(self, service, mock_db):
        agent = self._make_card_agent(icon_url="https://x.com/icon.png")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["iconUrl"] == "https://x.com/icon.png"

    async def test_get_agent_card_v1_omits_icon_url_when_absent(self, service, mock_db):
        agent = self._make_card_agent(icon_url=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert "iconUrl" not in result

    async def test_get_agent_card_v1_omits_security_fields_when_no_auth(self, service, mock_db):
        agent = self._make_card_agent(auth_type=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert "securitySchemes" not in result
        assert "securityRequirements" not in result

    @pytest.mark.parametrize(
        "auth_type,expected_scheme",
        [
            ("basic", {"httpAuthSecurityScheme": {"scheme": "basic"}}),
            ("bearer", {"httpAuthSecurityScheme": {"scheme": "bearer"}}),
        ],
    )
    def test_build_security_scheme_http_and_api_key_types(self, auth_type, expected_scheme):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type=auth_type)

        schemes, requirements = _build_security_scheme(agent)

        scheme_name = f"{auth_type}Auth"  # basicAuth / bearerAuth
        assert schemes == {scheme_name: expected_scheme}
        assert requirements == [{"schemes": {scheme_name: {}}}]

    def test_build_security_scheme_authheaders_omitted_without_name(self):
        """authheaders has no non-secret header name, so no schema-invalid apiKey scheme is emitted."""
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        assert _build_security_scheme(self._make_card_agent(auth_type="authheaders")) == (None, None)

    def test_build_security_scheme_query_param_without_names_omitted(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        assert _build_security_scheme(self._make_card_agent(auth_type="query_param", auth_query_params={})) == (None, None)

    def test_build_security_scheme_oauth_reads_stored_scopes_list(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type="oauth", oauth_config={"grant_type": "client_credentials", "token_url": "https://auth.example.com/token", "scopes": ["read", "write"]})

        schemes, _requirements = _build_security_scheme(agent)

        assert schemes["oauth2Auth"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]["scopes"] == {"read": "read", "write": "write"}

    def test_build_security_scheme_oauth_always_emits_scopes_map(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type="oauth", oauth_config={"grant_type": "client_credentials", "token_url": "https://auth.example.com/token"})

        schemes, _requirements = _build_security_scheme(agent)

        assert schemes["oauth2Auth"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]["scopes"] == {}

    @pytest.mark.parametrize(
        "oauth_config",
        [
            {"grant_type": "client_credentials"},
            {"grant_type": "authorization_code", "token_url": "https://auth.example.com/token"},
            {"grant_type": "password", "token_url": "https://auth.example.com/token"},
            {},
        ],
    )
    def test_build_security_scheme_oauth_missing_required_fields_omitted(self, oauth_config):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        assert _build_security_scheme(self._make_card_agent(auth_type="oauth", oauth_config=oauth_config)) == (None, None)

    def test_build_security_scheme_query_param_surfaces_param_name_only(self):
        """The param name (a dict key) is safe to surface; the encrypted value never is (#7027)."""
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type="query_param", auth_query_params={"tavilyApiKey": "<encrypted>"})  # pragma: allowlist secret

        schemes, _requirements = _build_security_scheme(agent)

        assert schemes == {"apiKeyAuth": {"apiKeySecurityScheme": {"location": "query", "name": "tavilyApiKey"}}}
        assert "<encrypted>" not in str(schemes)

    def test_build_security_scheme_oauth_client_credentials(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "token_url": "https://auth.example.com/token",
                "scope": "read write",
                "client_secret": "<should-never-appear>",  # pragma: allowlist secret
            },
        )

        schemes, _requirements = _build_security_scheme(agent)

        flows = schemes["oauth2Auth"]["oauth2SecurityScheme"]["flows"]
        assert flows["clientCredentials"]["tokenUrl"] == "https://auth.example.com/token"
        assert flows["clientCredentials"]["scopes"] == {"read": "read", "write": "write"}
        assert "<should-never-appear>" not in str(schemes)

    def test_build_security_scheme_oauth_authorization_code(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(
            auth_type="oauth",
            oauth_config={"grant_type": "authorization_code", "authorization_url": "https://auth.example.com/authorize", "token_url": "https://auth.example.com/token"},
        )

        schemes, _requirements = _build_security_scheme(agent)

        flows = schemes["oauth2Auth"]["oauth2SecurityScheme"]["flows"]
        assert flows["authorizationCode"]["authorizationUrl"] == "https://auth.example.com/authorize"
        assert flows["authorizationCode"]["tokenUrl"] == "https://auth.example.com/token"

    def test_build_security_scheme_unrecognized_auth_type_returns_none(self):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type="not-a-real-type")

        assert _build_security_scheme(agent) == (None, None)

    @pytest.mark.parametrize("caller_version,expect_v1", [(None, True), ("", True), ("1.0", True), ("v1.0", True), ("0.3", False)])
    async def test_get_agent_card_caller_version_selects_shape(self, service, mock_db, caller_version, expect_v1):
        """A pre-1.0 caller keeps the legacy shape for a 1.x agent; otherwise the stored version decides (#7027)."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = self._make_card_agent(protocol_version="1.0")

        result = await service.get_agent_card(mock_db, "ag", caller_version=caller_version)

        assert ("supportedInterfaces" in result) is expect_v1
        assert ("url" in result) is (not expect_v1)

    async def test_get_agent_card_v1_caller_does_not_upgrade_legacy_agent(self, service, mock_db):
        mock_db.execute.return_value.scalar_one_or_none.return_value = self._make_card_agent(protocol_version="0.3")

        result = await service.get_agent_card(mock_db, "ag", caller_version="1.0")

        assert "supportedInterfaces" not in result

    @pytest.mark.parametrize("scopes", [5, {"a": 1}, True])
    def test_build_security_scheme_oauth_non_list_scopes_coerced_to_empty(self, scopes):
        # First-Party
        from mcpgateway.services.a2a_service import _build_security_scheme

        agent = self._make_card_agent(auth_type="oauth", oauth_config={"grant_type": "client_credentials", "token_url": "https://auth.example.com/token", "scopes": scopes})

        schemes, _requirements = _build_security_scheme(agent)

        assert schemes["oauth2Auth"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]["scopes"] == {}

    async def test_get_agent_card_null_skills_yield_empty_list(self, service, mock_db):
        for version in ("1.0", "0.3"):
            agent = self._make_card_agent(protocol_version=version, capabilities={"skills": None})
            mock_db.execute.return_value.scalar_one_or_none.return_value = agent

            result = await service.get_agent_card(mock_db, "ag")

            assert result["skills"] == []

    async def test_get_agent_card_v1_includes_extensions(self, service, mock_db):
        extensions = [{"uri": "https://example.com/ext", "required": False}]
        mock_db.execute.return_value.scalar_one_or_none.return_value = self._make_card_agent(capabilities={"extensions": extensions})

        result = await service.get_agent_card(mock_db, "ag")

        assert result["capabilities"]["extensions"] == extensions

    async def test_get_agent_card_v1_full_card_with_auth_never_leaks_credentials_and_parses_with_sdk(self, service, mock_db):
        """A full v1 card carries the derived scheme, no credential values, and parses as an SDK AgentCard (#7027)."""
        agent = self._make_card_agent(
            auth_type="oauth",
            auth_value="<enc-auth-value>",  # pragma: allowlist secret
            oauth_config={
                "grant_type": "client_credentials",
                "token_url": "https://auth.example.com/token",
                "scopes": ["read"],
                "client_secret": "<leak-client-secret>",  # pragma: allowlist secret
                "private_key": "<leak-private-key>",  # pragma: allowlist secret
            },
            capabilities={"streaming": True, "skills": [{"id": "s1", "name": "S1", "description": "d", "tags": ["t"]}]},
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, "ag")

        assert result["securitySchemes"]["oauth2Auth"]["oauth2SecurityScheme"]["flows"]["clientCredentials"]["scopes"] == {"read": "read"}
        assert result["securityRequirements"] == [{"schemes": {"oauth2Auth": {}}}]
        rendered = str(result)
        for secret in ("<enc-auth-value>", "<leak-client-secret>", "<leak-private-key>"):
            assert secret not in rendered

        json_format = pytest.importorskip("google.protobuf.json_format")
        types = pytest.importorskip("a2a.types")
        json_format.ParseDict(result, types.AgentCard())

    async def test_get_agent_card_by_id_returns_none_when_agent_missing(self, service, mock_db):
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        assert await service.get_agent_card(mock_db, agent_id="missing") is None

    async def test_get_agent_card_by_id_returns_none_when_visibility_denies(self, service, mock_db):
        """Mirrors ``test_get_agent_card_returns_none_when_visibility_denies`` for the by-ID lookup (#6700)."""
        agent = self._make_card_agent(visibility="private", owner_email="other@example.com")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, agent_id="a1", user_email=None, token_teams=None)

        assert result is None

    async def test_get_agent_card_by_id_builds_capabilities(self, service, mock_db):
        agent = self._make_card_agent(capabilities={"streaming": True, "pushNotifications": True, "skills": [{"id": "s1"}]})
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, agent_id="a1")

        assert result["name"] == "ag"
        assert result["capabilities"]["streaming"] is True
        assert result["capabilities"]["pushNotifications"] is True
        assert result["skills"] == [{"id": "s1"}]

    async def test_get_agent_card_by_id_honours_caller_version(self, service, mock_db):
        agent = self._make_card_agent(protocol_version="1.0")
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent

        result = await service.get_agent_card(mock_db, agent_id="a1", caller_version="0.3")

        assert result["url"] == "https://x.com"
        assert "supportedInterfaces" not in result

    async def test_invoke_prepare_failure_without_auth_wraps_error(self, service, mock_db, monkeypatch):
        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_service.prepare_a2a_invocation", lambda **_kw: (_ for _ in ()).throw(ValueError("bad prep")))

        with pytest.raises(A2AAgentError, match="Failed to prepare A2A invocation"):
            await service.invoke_agent(mock_db, "ag", {})

    async def test_invoke_passes_protocol_binding_to_prepare(self, service, mock_db, monkeypatch):
        agent = SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
            protocol_binding="http_json",
        )
        mock_db.execute.return_value.scalar_one_or_none.return_value = "a1"
        mock_db.commit = MagicMock()
        mock_db.close = MagicMock()
        prepare = MagicMock(side_effect=ValueError("stop here"))
        monkeypatch.setattr("mcpgateway.services.a2a_service.get_for_update", lambda *a, **kw: agent)
        monkeypatch.setattr("mcpgateway.services.a2a_service.prepare_a2a_invocation", prepare)

        with pytest.raises(A2AAgentError):
            await service.invoke_agent(mock_db, "ag", {})

        assert prepare.call_args.kwargs["protocol_binding"] == "http_json"


class TestA2AInvalidationBestEffort:
    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    @pytest.fixture
    def sample_agent_create(self):
        return A2AAgentCreate(
            name="test-agent",
            description="desc",
            endpoint_url="https://example.com/agent",
            agent_type="generic",
            protocol_version="1.0",
            capabilities={},
            config={},
            tags=[],
        )

    @pytest.fixture
    def sample_db_agent(self):
        return SimpleNamespace(
            id="agent-1",
            name="test-agent",
            slug="test-agent",
            endpoint_url="https://example.com/agent",
            description="desc",
            enabled=True,
            version=1,
            visibility="public",
            team_id=None,
            owner_email=None,
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            protocol_version="1.0",
            agent_type="generic",
            tool_id=None,
            metrics=[],
        )

    async def test_register_agent_ignores_runtime_error_from_invalidation(self, service, mock_db, sample_agent_create, monkeypatch):
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        mock_db.add = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())
        with patch("asyncio.get_running_loop", side_effect=RuntimeError("no loop")), patch("mcpgateway.schemas.ToolRead.model_validate", return_value=MagicMock()):
            await service.register_agent(mock_db, sample_agent_create)

    @staticmethod
    def _create_task_rejecting_loop():
        """Build a mock loop whose create_task closes the coroutine, then fails.

        Closing the coroutine argument prevents the "coroutine ... was never
        awaited" RuntimeWarning that fires when the mock raises instead of
        scheduling it.
        """
        loop = MagicMock()

        def _reject(coro=None, **_kwargs):
            if coro is not None:
                coro.close()
            raise Exception("boom")

        loop.create_task.side_effect = _reject
        return loop

    async def test_update_agent_ignores_generic_invalidation_error(self, service, mock_db, sample_db_agent, monkeypatch):
        sample_db_agent.version = 1
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        with patch("asyncio.get_running_loop", return_value=self._create_task_rejecting_loop()), patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                await service.update_agent(mock_db, sample_db_agent.id, A2AAgentUpdate(description="Updated description"))

    async def test_delete_agent_ignores_generic_invalidation_error(self, service, mock_db, sample_db_agent, monkeypatch):
        mock_db.execute.return_value.scalar_one_or_none.return_value = sample_db_agent
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()
        with patch("asyncio.get_running_loop", return_value=self._create_task_rejecting_loop()):
            await service.delete_agent(mock_db, sample_db_agent.id)

    async def test_schedule_invalidation_does_not_leak_coroutine_when_create_task_fails(self, recwarn):
        """A create_task failure must not leave an un-awaited coroutine behind."""
        # First-Party
        from mcpgateway.services.a2a_service import _schedule_a2a_invalidation  # noqa: PLC0415

        loop = MagicMock()
        loop.create_task.side_effect = Exception("boom")
        with patch("asyncio.get_running_loop", return_value=loop):
            _schedule_a2a_invalidation("test-agent")

        coro = loop.create_task.call_args[0][0]
        gc.collect()
        assert not [w for w in recwarn.list if issubclass(w.category, RuntimeWarning) and "was never awaited" in str(w.message)]
        assert inspect.getcoroutinestate(coro) == "CORO_CLOSED"

    async def test_schedule_invalidation_keeps_a_strong_reference_until_done(self):
        """The scheduled task must be retained so the GC cannot drop it mid-flight."""
        # First-Party
        from mcpgateway.services.a2a_service import _BACKGROUND_TASKS, _schedule_a2a_invalidation  # noqa: PLC0415

        started = asyncio.Event()
        release = asyncio.Event()

        async def _blocking_publish(*_args, **_kwargs):
            started.set()
            await release.wait()

        with patch("mcpgateway.services.a2a_service._publish_a2a_invalidation", _blocking_publish):
            _schedule_a2a_invalidation("test-agent")
            await started.wait()
            assert len(_BACKGROUND_TASKS) == 1
            task = next(iter(_BACKGROUND_TASKS))
            release.set()
            await task

        assert task not in _BACKGROUND_TASKS


class TestA2ATaskWireAndUpsert:
    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def test_task_to_wire_prefers_latest_message_and_payload(self, service):
        task = SimpleNamespace(
            task_id="t1",
            context_id="ctx",
            state="working",
            latest_message={"role": "agent", "parts": [{"text": "hi"}]},
            last_error=None,
            payload={"history": [1], "artifacts": [2]},
        )

        result = service._task_to_wire(task)

        assert result["status"]["message"] == {"role": "agent", "parts": [{"text": "hi"}]}
        assert result["history"] == [1]
        assert result["artifacts"] == [2]

    def test_task_to_wire_uses_last_error_for_failed_tasks(self, service):
        task = SimpleNamespace(task_id="t1", context_id=None, state="failed", latest_message=None, last_error="boom", payload=None)

        result = service._task_to_wire(task)

        assert result["status"]["message"]["parts"][0]["text"] == "boom"

    def test_task_to_wire_emits_times_and_severity(self, service):
        """The wire task carries the state time, the creation and completion times, and the severity."""
        created = datetime(2026, 1, 1, tzinfo=timezone.utc)
        updated = datetime(2026, 1, 2, tzinfo=timezone.utc)
        done = datetime(2026, 1, 3, tzinfo=timezone.utc)
        task = SimpleNamespace(task_id="t1", context_id=None, state="completed", latest_message=None, last_error=None, payload=None, created_at=created, updated_at=updated, completed_at=done)

        result = service._task_to_wire(task)

        assert result["status"]["timestamp"] == updated.isoformat()
        assert result["metadata"] == {"severity": "success", "createdAt": created.isoformat(), "completedAt": done.isoformat()}

    def test_task_to_wire_marks_naive_times_as_utc(self, service):
        """A naive database datetime is emitted as UTC."""
        naive = datetime(2026, 1, 1, 12, 0, 0)
        task = SimpleNamespace(task_id="t1", context_id=None, state="working", latest_message=None, last_error=None, payload=None, created_at=naive, updated_at=naive, completed_at=None)

        result = service._task_to_wire(task)

        assert result["status"]["timestamp"] == "2026-01-01T12:00:00+00:00"
        assert result["metadata"]["createdAt"] == "2026-01-01T12:00:00+00:00"

    def test_task_to_wire_omits_completed_at_for_non_terminal_task(self, service):
        """A task that is not terminal has no completion time."""
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        task = SimpleNamespace(task_id="t1", context_id=None, state="input-required", latest_message=None, last_error=None, payload=None, created_at=now, updated_at=now, completed_at=None)

        result = service._task_to_wire(task, include_details=False)

        assert "completedAt" not in result["metadata"]
        assert result["metadata"]["severity"] == "warning"


@pytest.fixture
def real_task_db():
    """A real in-memory SQLite session with one public agent, so the owner rules run against the real constraint."""
    # Third-Party
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add(DbA2AAgent(id="agent-1", name="agent", slug="agent", endpoint_url="https://agent.example.com", owner_email="agent-owner@test.com", visibility="public"))
    db.commit()
    yield db
    db.close()
    engine.dispose()


class TestUpsertTaskOwner:
    """upsert_task decides who may write a row from one read of that row (#7790)."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @staticmethod
    def _row(db, owner, state="working", task_id="task-1"):
        row = A2ATask(a2a_agent_id="agent-1", task_id=task_id, state=state, owner_email=owner)
        db.add(row)
        db.commit()
        return row

    @pytest.mark.asyncio
    async def test_creates_the_row_with_the_caller_as_owner_and_marks_a_terminal_task_completed(self, service, real_task_db):
        manage = AsyncMock(return_value=False)
        with patch.object(service, "check_agent_manage_access", manage):
            wire = await service.upsert_task(real_task_db, "agent-1", "task-1", "completed", context_id="ctx", latest_message={"role": "agent"}, payload={"history": [1]}, owner_email="creator@test.com", credential_turn=False)

        row = real_task_db.query(A2ATask).one()
        assert (row.owner_email, row.state, row.context_id, row.completed_at is not None) == ("creator@test.com", "completed", "ctx", True)
        assert wire["id"] == "task-1"
        manage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_credential_turn_survives_a_reload_and_a_later_payload_write_keeps_the_flag(self, service, real_task_db):
        """The flag is a column: a credential turn stores it, and a later turn that assigns payload leaves it set."""
        self._row(real_task_db, "creator@test.com", state="auth-required")
        await service.upsert_task(real_task_db, "agent-1", "task-1", "completed", context_id="ctx-9", latest_message={"role": "agent"}, payload={"history": ["leak"]}, owner_email="creator@test.com", credential_turn=True)
        real_task_db.expire_all()
        row = real_task_db.query(A2ATask).one()
        assert (row.auth_sensitive, row.latest_message, row.payload, row.context_id, row.state) == (True, None, None, "ctx-9", "completed")

        await service.upsert_task(real_task_db, "agent-1", "task-1", "working", payload={"history": ["kept"]}, latest_message={"role": "agent"}, owner_email="creator@test.com", credential_turn=False)
        real_task_db.expire_all()
        row = real_task_db.query(A2ATask).one()
        assert (row.auth_sensitive, row.payload, row.latest_message) == (True, {"history": ["kept"]}, {"role": "agent"})

    @pytest.mark.asyncio
    async def test_a_normal_turn_on_a_new_task_leaves_the_flag_unset(self, service, real_task_db):
        await service.upsert_task(real_task_db, "agent-1", "task-1", "working", owner_email="creator@test.com", credential_turn=False)
        assert real_task_db.query(A2ATask).one().auth_sensitive is False

    @pytest.mark.asyncio
    async def test_the_owner_updates_their_own_row_without_the_manage_check(self, service, real_task_db):
        row = self._row(real_task_db, "creator@test.com")
        manage = AsyncMock(return_value=False)

        with patch.object(service, "check_agent_manage_access", manage):
            await service.upsert_task(real_task_db, "agent-1", "task-1", "completed", owner_email="creator@test.com", credential_turn=False)

        assert row.state == "completed"
        manage.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored_owner", "caller"),
        [("creator@test.com", "other@test.com"), ("creator@test.com", None), (None, "other@test.com"), (None, None)],
        ids=["other-caller", "caller-without-email", "ownerless-row", "ownerless-row-and-no-email"],
    )
    async def test_refuses_a_caller_who_is_not_the_owner_and_does_not_manage(self, service, real_task_db, stored_owner, caller):
        """None and None never count as a match: a missing owner on either side needs the manage check."""
        row = self._row(real_task_db, stored_owner)

        with patch.object(service, "check_agent_manage_access", AsyncMock(return_value=False)) as manage:
            with pytest.raises(A2ATaskOwnerError, match="another caller created"):
                await service.upsert_task(real_task_db, "agent-1", "task-1", "failed", latest_message={"x": 1}, payload={"history": []}, owner_email=caller, credential_turn=False)

        manage.assert_awaited_once()
        real_task_db.refresh(row)
        assert (row.state, row.latest_message, row.payload, row.owner_email) == ("working", None, None, stored_owner)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored_owner", ["creator@test.com", None], ids=["owned-row", "ownerless-row"])
    async def test_a_manager_updates_the_row_and_the_owner_stays(self, service, real_task_db, stored_owner):
        row = self._row(real_task_db, stored_owner)

        with patch.object(service, "check_agent_manage_access", AsyncMock(return_value=True)) as manage:
            await service.upsert_task(real_task_db, "agent-1", "task-1", "completed", owner_email="manager@test.com", token_teams=["team-1"], credential_turn=False)

        manage.assert_awaited_once_with(real_task_db, "agent-1", "manager@test.com", ["team-1"])
        assert (row.state, row.owner_email) == ("completed", stored_owner)

    @pytest.mark.asyncio
    async def test_does_not_create_a_row_when_the_request_cannot_create_one(self, service, real_task_db):
        result = await service.upsert_task(real_task_db, "agent-1", "never-stored", "working", owner_email="caller@test.com", create=False, credential_turn=False)

        assert result is None
        assert real_task_db.query(A2ATask).count() == 0

    @pytest.mark.asyncio
    async def test_a_second_insert_for_the_same_new_task_is_rejected_and_the_first_owner_stays(self, service, real_task_db):
        """Two callers whose first replies name the same new task can both find no row. The unique constraint rejects the second insert."""
        # Third-Party
        from sqlalchemy.exc import IntegrityError

        row = self._row(real_task_db, "first@test.com")
        with patch.object(real_task_db, "query") as stale_query:
            stale_query.return_value.filter.return_value.first.return_value = None
            with pytest.raises(IntegrityError):
                await service.upsert_task(real_task_db, "agent-1", "task-1", "working", owner_email="second@test.com", credential_turn=False)
        real_task_db.rollback()

        real_task_db.refresh(row)
        assert (row.owner_email, real_task_db.query(A2ATask).count()) == ("first@test.com", 1)


class TestTaskOwnerFilters:
    """The owner filter limits what a caller who only created tasks reads, cancels, continues and lists (#7790)."""

    @pytest.fixture
    def service(self):
        service = A2AAgentService()
        service._check_agent_access = AsyncMock(return_value=True)
        return service

    @staticmethod
    def _seed(db):
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for task_id, owner in [("mine-1", "creator@test.com"), ("mine-2", "creator@test.com"), ("mine-3", "creator@test.com"), ("theirs", "other@test.com"), ("legacy", None)]:
            db.add(A2ATask(id=f"row-{task_id}", a2a_agent_id="agent-1", task_id=task_id, state="input-required", owner_email=owner, updated_at=stamp))
        db.commit()

    @pytest.mark.asyncio
    async def test_get_task_returns_it_to_the_creator_and_a_manager_only(self, service, real_task_db):
        self._seed(real_task_db)

        assert (await service.get_task(real_task_db, "mine-1", agent_id="agent-1", owner_email="creator@test.com"))["id"] == "mine-1"
        assert await service.get_task(real_task_db, "theirs", agent_id="agent-1", owner_email="creator@test.com") is None
        assert await service.get_task(real_task_db, "legacy", agent_id="agent-1", owner_email="creator@test.com") is None
        assert (await service.get_task(real_task_db, "theirs", agent_id="agent-1", owner_email=None))["id"] == "theirs", "no owner filter is the manager view"

    @pytest.mark.asyncio
    async def test_cancel_task_leaves_a_task_the_caller_did_not_create_untouched(self, service, real_task_db):
        self._seed(real_task_db)

        assert await service.cancel_task(real_task_db, "theirs", agent_id="agent-1", owner_email="creator@test.com") is None
        assert real_task_db.query(A2ATask).filter_by(task_id="theirs").one().state == "input-required"
        assert (await service.cancel_task(real_task_db, "mine-1", agent_id="agent-1", owner_email="creator@test.com"))["status"]["state"] == "canceled"

    @pytest.mark.asyncio
    async def test_continue_task_hides_a_task_another_caller_created_and_never_calls_the_agent(self, service, real_task_db):
        self._seed(real_task_db)
        service.invoke_agent = AsyncMock(return_value={"result": {"id": "mine-1", "status": {"state": "completed"}}})
        service._record_task_event = MagicMock()

        for task_id in ("theirs", "legacy"):
            with pytest.raises(A2AAgentNotFoundError):
                await service.continue_task(real_task_db, "agent-1", task_id, {"parts": [{"text": "x"}]}, user_email="creator@test.com", owner_email="creator@test.com")
        service.invoke_agent.assert_not_awaited()

        await service.continue_task(real_task_db, "agent-1", "mine-1", {"parts": [{"text": "x"}]}, user_email="creator@test.com", owner_email="creator@test.com")
        service.invoke_agent.assert_awaited_once()

    def test_list_returns_only_the_callers_tasks_across_pages_with_a_state_filter(self, service, real_task_db):
        self._seed(real_task_db)
        seen, after = [], None
        for _ in range(4):
            rows = service.list_tasks_page(real_task_db, "agent-1", state="input-required", limit=2, after=after, owner_email="creator@test.com")
            seen += [wire["id"] for wire, _, _ in rows]
            if len(rows) < 2:
                break
            after = (rows[-1][1], rows[-1][2])

        assert sorted(seen) == ["mine-1", "mine-2", "mine-3"] and len(seen) == 3
        assert service.list_tasks_page(real_task_db, "agent-1", state="completed", owner_email="creator@test.com") == []
        assert len(service.list_tasks_page(real_task_db, "agent-1")) == 5, "no owner filter lists every task, legacy rows included"


class TestConvertAgentToRead:
    """Cover convert_agent_to_read branches: not found, team lookup, metrics."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    def test_not_found_raises(self, service):
        with pytest.raises(A2AAgentNotFoundError, match="not found"):
            service.convert_agent_to_read(None)

    def test_team_from_team_map(self, service):
        """Team name is resolved from team_map when provided."""
        agent = MagicMock()
        agent.team = None  # not pre-populated
        agent.team_id = "t1"
        agent.auth_value = None
        agent.auth_query_params = None

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated):
            result = service.convert_agent_to_read(agent, team_map={"t1": "Alpha"})
        assert result is mock_validated

    def test_team_from_db(self, service):
        """Team name is resolved from DB when team_map not provided."""
        agent = MagicMock()
        agent.team = None
        agent.team_id = "t1"
        agent.auth_value = None
        agent.auth_query_params = None

        mock_db = MagicMock()
        service._get_team_name = MagicMock(return_value="Beta")

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated):
            service.convert_agent_to_read(agent, db=mock_db)
        service._get_team_name.assert_called_once()

    def test_with_metrics(self, service):
        """Metrics are computed when include_metrics=True."""
        m1 = SimpleNamespace(is_success=True, response_time=1.0, timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
        m2 = SimpleNamespace(is_success=False, response_time=3.0, timestamp=datetime(2025, 1, 2, tzinfo=timezone.utc))
        agent = MagicMock()
        agent.team = "Team"
        agent.team_id = None
        agent.auth_value = None
        agent.auth_query_params = None
        agent.metrics = [m1, m2]

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated) as mock_mv:
            service.convert_agent_to_read(agent, include_metrics=True)

            # Verify model_validate was called with metrics included
            call_data = mock_mv.call_args[0][0]
            assert call_data["metrics"] is not None
            assert call_data["metrics"].total_executions == 2
            assert call_data["metrics"].successful_executions == 1

    def test_with_metrics_empty_list(self, service):
        """include_metrics=True with no metrics avoids response-time calculations."""
        agent = MagicMock()
        agent.team = "Team"
        agent.team_id = None
        agent.auth_value = None
        agent.auth_query_params = None
        agent.metrics = []

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated) as mock_mv:
            service.convert_agent_to_read(agent, include_metrics=True)
            call_data = mock_mv.call_args[0][0]
            assert call_data["metrics"] is not None
            assert call_data["metrics"].total_executions == 0

    def test_with_metrics_response_times_missing(self, service):
        """Metrics branch handles metrics without response_time values."""
        m1 = SimpleNamespace(is_success=True, response_time=None, timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
        agent = MagicMock()
        agent.team = "Team"
        agent.team_id = None
        agent.auth_value = None
        agent.auth_query_params = None
        agent.metrics = [m1]

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated) as mock_mv:
            service.convert_agent_to_read(agent, include_metrics=True)
            call_data = mock_mv.call_args[0][0]
            assert call_data["metrics"].min_response_time is None

    def test_no_team_no_db(self, service):
        """No team_map, no db → team_name stays None."""
        agent = MagicMock()
        agent.team = None
        agent.team_id = "t1"
        agent.auth_value = None
        agent.auth_query_params = None

        mock_validated = MagicMock()
        mock_validated.masked.return_value = mock_validated
        with patch.object(A2AAgentRead, "model_validate", return_value=mock_validated):
            service.convert_agent_to_read(agent)
        # team was set to None since no db or team_map
        assert agent.team is None


class TestAggregateMetricsEdgeCases:
    """Cover aggregate_metrics cache hit and cache write branches."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_cache_hit(self, service, mock_db, monkeypatch):
        """Cached metrics are returned without DB query."""
        # First-Party
        from mcpgateway.schemas import A2AAgentAggregateMetrics

        cached_dict = {
            "total_agents": 5,
            "active_agents": 3,
            "total_interactions": 100,
            "successful_interactions": 90,
            "failed_interactions": 10,
            "success_rate": 90.0,
            "avg_response_time": 1.5,
            "min_response_time": 0.5,
            "max_response_time": 3.0,
        }

        monkeypatch.setattr("mcpgateway.cache.metrics_cache.is_cache_enabled", lambda: True)
        monkeypatch.setattr(
            "mcpgateway.cache.metrics_cache.metrics_cache",
            SimpleNamespace(
                get=MagicMock(return_value=cached_dict),
            ),
        )

        result = await service.aggregate_metrics(mock_db)
        assert isinstance(result, A2AAgentAggregateMetrics)
        assert result.total_agents == 5
        assert result.active_agents == 3

    async def test_cache_write(self, service, mock_db, monkeypatch):
        """Computed metrics are written to cache."""
        # First-Party
        from mcpgateway.schemas import A2AAgentAggregateMetrics
        from mcpgateway.services.metrics_query_service import AggregatedMetrics

        mock_metrics = AggregatedMetrics(
            total_executions=10,
            successful_executions=8,
            failed_executions=2,
            failure_rate=0.2,
            min_response_time=0.1,
            max_response_time=2.0,
            avg_response_time=1.0,
            last_execution_time=None,
            raw_count=10,
            rollup_count=0,
        )

        mock_cache = MagicMock()
        mock_cache.get.return_value = None  # cache miss
        mock_cache.set = MagicMock()

        monkeypatch.setattr("mcpgateway.cache.metrics_cache.is_cache_enabled", lambda: True)
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", mock_cache)
        monkeypatch.setattr("mcpgateway.services.metrics_query_service.aggregate_metrics_combined", lambda db, t: mock_metrics)

        # Mock agent counts via a2a_stats_cache (avoids singleton cache interference)
        monkeypatch.setattr("mcpgateway.cache.a2a_stats_cache.a2a_stats_cache.get_counts", lambda db: {"total": 3, "active": 2})

        result = await service.aggregate_metrics(mock_db)
        assert isinstance(result, A2AAgentAggregateMetrics)
        assert result.total_agents == 3
        assert result.active_agents == 2
        assert result.total_interactions == 10
        mock_cache.set.assert_called_once()

    async def test_cache_non_dict_falls_through(self, service, mock_db, monkeypatch):
        """Non-dict cached value (e.g. list from leaked mock) is ignored and metrics are recomputed."""
        # First-Party
        from mcpgateway.schemas import A2AAgentAggregateMetrics
        from mcpgateway.services.metrics_query_service import AggregatedMetrics

        mock_metrics = AggregatedMetrics(
            total_executions=7,
            successful_executions=6,
            failed_executions=1,
            failure_rate=round(1 / 7, 4),
            min_response_time=0.2,
            max_response_time=1.5,
            avg_response_time=0.8,
            last_execution_time=None,
            raw_count=7,
            rollup_count=0,
        )

        mock_cache = MagicMock()
        mock_cache.get.return_value = [1, 2, 3]  # Non-dict: should be skipped
        mock_cache.set = MagicMock()

        monkeypatch.setattr("mcpgateway.cache.metrics_cache.is_cache_enabled", lambda: True)
        monkeypatch.setattr("mcpgateway.cache.metrics_cache.metrics_cache", mock_cache)
        monkeypatch.setattr("mcpgateway.services.metrics_query_service.aggregate_metrics_combined", lambda db, t: mock_metrics)
        monkeypatch.setattr("mcpgateway.cache.a2a_stats_cache.a2a_stats_cache.get_counts", lambda db: {"total": 4, "active": 3})

        result = await service.aggregate_metrics(mock_db)
        assert isinstance(result, A2AAgentAggregateMetrics)
        assert result.total_agents == 4
        assert result.total_interactions == 7
        mock_cache.set.assert_called_once()


class TestListAgentsCacheAttributeError:
    """Cover list_agents AttributeError branch when cache set fails (line 721-722)."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    async def test_cache_set_attribute_error_skipped(self, service, mock_db, monkeypatch):
        """AttributeError during cache set is silently ignored."""
        # Return an object without model_dump to trigger AttributeError
        agent = SimpleNamespace(id="a1", team_id=None, visibility="public")
        mock_db.execute.return_value.scalars.return_value.all.return_value = [agent]
        mock_db.execute.return_value.all.return_value = []
        mock_db.commit = MagicMock()

        service.convert_agent_to_read = MagicMock(return_value=SimpleNamespace(no_model_dump=True))
        cache = SimpleNamespace(
            hash_filters=MagicMock(return_value="h"),
            get=AsyncMock(return_value=None),
            set=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)

        # Should not raise even though result objects lack model_dump
        result, cursor = await service.list_agents(mock_db)
        assert len(result) == 1


class TestUpdateAgentQueryParamAuth:
    """Cover update_agent query_param auth branches (lines 1052-1053, 1086-1128)."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _make_agent(self, **overrides):
        defaults = dict(
            id="a1",
            name="ag",
            slug="ag",
            endpoint_url="https://example.com",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            enabled=True,
            version=1,
            visibility="public",
            team_id=None,
            owner_email=None,
            passthrough_headers=None,
            oauth_config=None,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    async def test_switching_away_from_queryparam_clears_params(self, service, mock_db, monkeypatch):
        """Switching from query_param to bearer clears auth_query_params (lines 1051-1053)."""
        agent = self._make_agent(auth_type="query_param", auth_query_params={"api_key": "encrypted"})  # pragma: allowlist secret
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with patch("mcpgateway.services.tool_service.tool_service") as ts:
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)
                update = A2AAgentUpdate.model_construct(auth_type="bearer", auth_value="new-token")
                await service.update_agent(mock_db, "a1", update)

        assert agent.auth_query_params is None

    async def test_switching_to_queryparam_with_new_value(self, service, mock_db, monkeypatch):
        """Switching to query_param with key+value encrypts and stores (lines 1086-1111, 1126-1128)."""
        agent = self._make_agent(auth_type="bearer", auth_value="old-token")
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                update = A2AAgentUpdate.model_construct(
                    auth_type="query_param",
                    auth_query_param_key="api_key",
                    auth_query_param_value="secret123",
                )
                await service.update_agent(mock_db, "a1", update)

        assert agent.auth_type == "query_param"
        assert agent.auth_value is None
        assert agent.auth_query_params is not None
        assert "api_key" in agent.auth_query_params

    async def test_updating_queryparam_value_only_rotation(self, service, mock_db, monkeypatch):
        """Updating value without key reuses existing key (lines 1089-1092)."""
        agent = self._make_agent(
            auth_type="query_param",
            auth_query_params={"existing_key": encode_auth({"existing_key": "old_value"})},
        )
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                # Only value provided, no key — should reuse "existing_key"
                update = A2AAgentUpdate.model_construct(
                    auth_query_param_key=None,
                    auth_query_param_value="new_value",
                )
                await service.update_agent(mock_db, "a1", update)

        assert agent.auth_query_params is not None
        assert "existing_key" in agent.auth_query_params

    async def test_updating_queryparam_masked_value_same_key(self, service, mock_db, monkeypatch):
        """Masked placeholder value with same key preserves existing encrypted value (line 1112)."""
        agent = self._make_agent(
            auth_type="query_param",
            auth_query_params={"api_key": encode_auth({"api_key": "real_secret"})},  # pragma: allowlist secret
        )
        original_params = dict(agent.auth_query_params)

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                mock_settings.masked_auth_value = "****"
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                # SecretStr-like value that returns the masked placeholder
                masked_value = MagicMock()
                masked_value.get_secret_value.return_value = "****"
                update = A2AAgentUpdate.model_construct(
                    auth_query_param_key="api_key",
                    auth_query_param_value=masked_value,
                )
                await service.update_agent(mock_db, "a1", update)

        # Params unchanged because key is the same and value was masked
        assert agent.auth_query_params == original_params

    async def test_updating_queryparam_masked_value_different_key(self, service, mock_db, monkeypatch):
        """Masked value with changed key re-encrypts under new key (lines 1115-1123)."""
        agent = self._make_agent(
            auth_type="query_param",
            auth_query_params={"old_key": encode_auth({"old_key": "real_secret"})},
        )

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                mock_settings.masked_auth_value = "****"
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                masked_value = MagicMock()
                masked_value.get_secret_value.return_value = "****"
                update = A2AAgentUpdate.model_construct(
                    auth_query_param_key="new_key",
                    auth_query_param_value=masked_value,
                )
                await service.update_agent(mock_db, "a1", update)

        # Key should have changed
        assert "new_key" in agent.auth_query_params
        assert "old_key" not in agent.auth_query_params

    async def test_updating_queryparam_no_value_provided(self, service, mock_db, monkeypatch):
        """Key provided without value results in raw_value=None, no update (lines 1105-1106)."""
        agent = self._make_agent(
            auth_type="query_param",
            auth_query_params={"api_key": encode_auth({"api_key": "real_secret"})},  # pragma: allowlist secret
        )
        original_params = dict(agent.auth_query_params)

        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                update = A2AAgentUpdate.model_construct(
                    auth_query_param_key="api_key",
                    auth_query_param_value=None,
                )
                await service.update_agent(mock_db, "a1", update)

        # No change since raw_value was None
        assert agent.auth_query_params == original_params

    async def test_queryparam_string_value(self, service, mock_db, monkeypatch):
        """Plain string value (no get_secret_value) is used directly (lines 1103-1104)."""
        agent = self._make_agent(auth_type="query_param", auth_query_params={"api_key": "old"})  # pragma: allowlist secret
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()
            service.convert_agent_to_read = MagicMock(return_value=MagicMock())

            dummy_cache = SimpleNamespace(invalidate_agents=AsyncMock())
            monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)
            monkeypatch.setattr("mcpgateway.cache.admin_stats_cache.admin_stats_cache", SimpleNamespace(invalidate_tags=AsyncMock()))

            with (
                patch("mcpgateway.services.a2a_service.settings") as mock_settings,
                patch("mcpgateway.services.tool_service.tool_service") as ts,
            ):
                mock_settings.insecure_allow_queryparam_auth = True
                mock_settings.insecure_queryparam_auth_allowed_hosts = []
                ts.update_tool_from_a2a_agent = AsyncMock(return_value=None)

                # Plain string, not a SecretStr
                update = A2AAgentUpdate.model_construct(
                    auth_query_param_key="api_key",
                    auth_query_param_value="new_plain_value",
                )
                await service.update_agent(mock_db, "a1", update)

        assert agent.auth_query_params is not None
        assert "api_key" in agent.auth_query_params


class TestSetAgentStateToolCascade:
    """Cover set_agent_state tool cascade branches (lines 1236-1240)."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    @pytest.mark.parametrize(
        "activate,integration_type,agent_reference,linked",
        [
            (True, "A2A", "123", True),
            (False, "A2A", "123", True),
            (False, "A2A", "other-agent", False),
            (False, "A2A", None, False),
            (False, "A2A", 123, False),
            (True, "REST", "123", False),
        ],
    )
    async def test_state_cascade_requires_persisted_forward_binding(self, service, monkeypatch, activate, integration_type, agent_reference, linked):
        """Change the agent state and cascade only to its linked derived tool."""
        cache = SimpleNamespace(invalidate_agents=AsyncMock(), invalidate_tools=AsyncMock())
        lookup = SimpleNamespace(invalidate=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: cache)
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_tool_lookup_cache", lambda: lookup)
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                tool = DbTool(
                    original_name="fixture-tool",
                    url="https://agent.example.com",
                    integration_type=integration_type,
                    request_type="POST",
                    input_schema={},
                    enabled=not activate,
                    annotations={"a2a_agent_id": agent_reference} if agent_reference else {},
                )
                agent = DbA2AAgent(id="123", name="agent", endpoint_url="https://agent.example.com", enabled=not activate, tool=tool)
                db.add(agent)
                db.commit()

                await service.set_agent_state(db, agent.id, activate=activate)

                db.refresh(tool)
                assert agent.enabled is activate
                assert tool.enabled is (activate if linked else not activate)
                assert cache.invalidate_tools.await_count == int(linked)
                assert lookup.invalidate.await_count == int(linked)
        finally:
            engine.dispose()

    async def test_cascade_deactivates_tool(self, service, mock_db, monkeypatch):
        """Deactivating agent with tool_id cascades to tool (lines 1236-1240)."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, tool_id="t1", tool=SimpleNamespace(name="my-tool", gateway_id="gw1"))
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        tool_update_result = MagicMock()
        tool_update_result.rowcount = 1
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=agent)),
            tool_update_result,
        ]
        mock_db.execute.side_effect = execute_results

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        dummy_tool_lookup_cache = SimpleNamespace(invalidate=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_tool_lookup_cache", lambda: dummy_tool_lookup_cache)

        await service.set_agent_state(mock_db, "a1", activate=False)

        assert agent.enabled is False
        assert mock_db.execute.call_count == 2
        dummy_cache.invalidate_tools.assert_awaited_once()
        dummy_tool_lookup_cache.invalidate.assert_awaited_once_with("my-tool", gateway_id="gw1", affected_server_ids=())

    async def test_cascade_activates_tool(self, service, mock_db, monkeypatch):
        """Activating agent with tool_id cascades to tool."""
        agent = SimpleNamespace(id="a1", enabled=False, name="ag", reachable=True, tool_id="t1", tool=SimpleNamespace(name="my-tool", gateway_id="gw1"))
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        tool_update_result = MagicMock()
        tool_update_result.rowcount = 1
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=agent)),
            tool_update_result,
        ]
        mock_db.execute.side_effect = execute_results

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        dummy_tool_lookup_cache = SimpleNamespace(invalidate=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_tool_lookup_cache", lambda: dummy_tool_lookup_cache)

        await service.set_agent_state(mock_db, "a1", activate=True)

        assert agent.enabled is True
        dummy_cache.invalidate_tools.assert_awaited_once()
        dummy_tool_lookup_cache.invalidate.assert_awaited_once_with("my-tool", gateway_id="gw1", affected_server_ids=())

    async def test_cascade_deactivates_tool_no_gateway_id(self, service, mock_db, monkeypatch):
        """Deactivating agent with tool that has no gateway_id passes gateway_id=None."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, tool_id="t1", tool=SimpleNamespace(name="my-tool", gateway_id=None))
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        tool_update_result = MagicMock()
        tool_update_result.rowcount = 1
        server_ids_result = MagicMock()
        server_ids_result.scalars.return_value.all.return_value = ["srv-1"]
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=agent)),
            tool_update_result,
            server_ids_result,
        ]
        mock_db.execute.side_effect = execute_results

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        dummy_tool_lookup_cache = SimpleNamespace(invalidate=AsyncMock())
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_tool_lookup_cache", lambda: dummy_tool_lookup_cache)

        await service.set_agent_state(mock_db, "a1", activate=False)

        assert agent.enabled is False
        dummy_tool_lookup_cache.invalidate.assert_awaited_once_with("my-tool", gateway_id=None, affected_server_ids=("srv-1",))

    async def test_cascade_no_tool_id_skips_update(self, service, mock_db, monkeypatch):
        """Agent without tool_id skips tool cascade."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, tool_id=None, tool=None)
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        await service.set_agent_state(mock_db, "a1", activate=False)

        assert mock_db.execute.call_count == 1  # Only agent lookup
        dummy_cache.invalidate_tools.assert_not_awaited()

    async def test_cascade_tool_already_matching_no_commit(self, service, mock_db, monkeypatch):
        """Tool already in desired state — rowcount=0, no extra commit or cache invalidation."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, tool_id="t1", tool=SimpleNamespace(name="my-tool"))
        mock_db.execute.return_value.scalar_one_or_none.return_value = agent
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        tool_update_result = MagicMock()
        tool_update_result.rowcount = 0
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=agent)),
            tool_update_result,
        ]
        mock_db.execute.side_effect = execute_results

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        await service.set_agent_state(mock_db, "a1", activate=False)

        assert mock_db.execute.call_count == 2
        dummy_cache.invalidate_tools.assert_not_awaited()

    async def test_cascade_tool_update_failure_propagates(self, service, mock_db, monkeypatch):
        """Tool cascade failure propagates to caller (matches gateway_service pattern)."""
        agent = SimpleNamespace(id="a1", enabled=True, name="ag", reachable=True, tool_id="t1", tool=SimpleNamespace(name="my-tool"))

        # First call returns agent, second call (tool UPDATE) raises
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=agent)),
        ]
        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return execute_results[0]
            raise RuntimeError("DB write failed")

        mock_db.execute.side_effect = side_effect
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        dummy_cache = SimpleNamespace(
            invalidate_agents=AsyncMock(),
            invalidate_tools=AsyncMock(),
        )
        monkeypatch.setattr("mcpgateway.services.a2a_service._get_registry_cache", lambda: dummy_cache)

        with pytest.raises(RuntimeError, match="DB write failed"):
            await service.set_agent_state(mock_db, "a1", activate=False)


# ---------------------------------------------------------------------------
# New method coverage tests
# ---------------------------------------------------------------------------


class TestCancelTask:
    """Unit tests for A2AAgentService.cancel_task."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _make_task(self, state: str = "submitted"):
        task = MagicMock()
        task.task_id = "task-1"
        task.a2a_agent_id = "agent-1"
        task.state = state
        task.completed_at = None
        task.context_id = None
        task.latest_message = None
        task.last_error = None
        task.payload = None
        return task

    @staticmethod
    def _mock_task_query(task):
        """Build a mock query that behaves like ``.limit(2).all() → [task]``."""
        q = MagicMock()
        q.filter.return_value = q
        q.limit.return_value = q
        q.all.return_value = [task] if task is not None else []
        return q

    @pytest.mark.asyncio
    async def test_cancel_active_task(self, service, mock_db):
        """Task found in non-terminal state is set to canceled and returned as wire dict."""
        task = self._make_task("submitted")
        mock_db.query.return_value = self._mock_task_query(task)
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        result = await service.cancel_task(mock_db, "task-1")

        assert task.state == "canceled"
        mock_db.commit.assert_called_once()
        mock_db.refresh.assert_called_once_with(task)
        assert result["id"] == "task-1"
        assert result["status"]["state"] == "canceled"

    @pytest.mark.asyncio
    async def test_cancel_already_terminal_task(self, service, mock_db):
        """Task already in terminal state is returned as-is without modification."""
        task = self._make_task("completed")
        mock_db.query.return_value = self._mock_task_query(task)

        result = await service.cancel_task(mock_db, "task-1")

        assert task.state == "completed"
        mock_db.commit.assert_not_called()
        assert result["id"] == "task-1"
        assert result["status"]["state"] == "completed"

    @pytest.mark.asyncio
    async def test_cancel_task_not_found_returns_none(self, service, mock_db):
        """Returns None when the task does not exist."""
        mock_db.query.return_value = self._mock_task_query(None)

        result = await service.cancel_task(mock_db, "missing-task")

        assert result is None

    @pytest.mark.asyncio
    async def test_cancel_task_with_agent_id_filter(self, service, mock_db):
        """agent_id parameter adds an extra filter clause."""
        task = self._make_task("submitted")
        mock_query = self._mock_task_query(task)
        mock_db.query.return_value = mock_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        await service.cancel_task(mock_db, "task-1", agent_id="agent-1")

        # filter called: task_id, agent_id, and agent visibility lookup
        assert mock_query.filter.call_count >= 2

    @pytest.mark.asyncio
    async def test_cancel_ambiguous_task_without_agent_id_returns_none(self, service, mock_db):
        """Two rows with the same ``task_id`` and no ``agent_id`` filter must refuse to guess."""
        task_a = self._make_task("submitted")
        task_a.a2a_agent_id = "agent-a"
        task_b = self._make_task("submitted")
        task_b.a2a_agent_id = "agent-b"

        q = MagicMock()
        q.filter.return_value = q
        q.limit.return_value = q
        q.all.return_value = [task_a, task_b]
        mock_db.query.return_value = q

        result = await service.cancel_task(mock_db, "shared-task-id")
        assert result is None
        # task_a must not have been cancelled by a "first match wins" policy.
        assert task_a.state == "submitted"
        assert task_b.state == "submitted"

    def _setup_task_and_agent(self, mock_db, task, agent):
        """Wire mock_db.query() to return task on first call and agent on second."""
        mock_task_q = self._mock_task_query(task)
        mock_agent_q = MagicMock()
        mock_agent_q.filter.return_value = mock_agent_q
        mock_agent_q.first.return_value = agent
        mock_db.query.side_effect = [mock_task_q, mock_agent_q]

    @pytest.mark.asyncio
    async def test_cancel_task_hidden_from_wrong_team(self, service, mock_db):
        """Team-scoped user cannot cancel tasks on a different team's agent."""
        task = self._make_task("submitted")
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-b"
        agent.owner_email = "other@test.com"
        self._setup_task_and_agent(mock_db, task, agent)

        result = await service.cancel_task(mock_db, "task-1", user_email="user@test.com", token_teams=["team-a"])
        assert result is None

    @pytest.mark.asyncio
    async def test_cancel_task_admin_bypass_denies_private(self, service, mock_db):
        """SECURITY: admin bypass cannot cancel tasks on private agents (Layer 1 visibility applies)."""
        task = self._make_task("submitted")
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "other@test.com"
        self._setup_task_and_agent(mock_db, task, agent)
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        result = await service.cancel_task(mock_db, "task-1", user_email=None, token_teams=None)
        assert result is None

    @pytest.mark.asyncio
    async def test_cancel_task_admin_bypass_allows_team(self, service, mock_db):
        """Admin bypass can cancel tasks on team agents (only private is denied)."""
        task = self._make_task("submitted")
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-a"
        agent.owner_email = "other@test.com"
        self._setup_task_and_agent(mock_db, task, agent)
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        result = await service.cancel_task(mock_db, "task-1", user_email=None, token_teams=None)
        assert result is not None
        assert result["status"]["state"] == "canceled"

    @pytest.mark.asyncio
    async def test_cancel_task_public_only_user_denied_for_private(self, service, mock_db):
        """Public-only user (empty teams) cannot cancel private agent tasks."""
        task = self._make_task("submitted")
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "user@test.com"
        self._setup_task_and_agent(mock_db, task, agent)

        result = await service.cancel_task(mock_db, "task-1", user_email="user@test.com", token_teams=[])
        assert result is None

    @pytest.mark.asyncio
    async def test_cancel_task_hidden_when_agent_deleted(self, service, mock_db):
        """If the owning agent was deleted, cancel_task returns None (fail-closed per PR #4341)."""
        task = self._make_task("submitted")
        mock_task_q = self._mock_task_query(task)
        mock_agent_q = MagicMock()
        mock_agent_q.filter.return_value = mock_agent_q
        mock_agent_q.first.return_value = None
        mock_db.query.side_effect = [mock_task_q, mock_agent_q]
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        result = await service.cancel_task(mock_db, "task-1", user_email="user@test.com", token_teams=["team-a"])
        assert result is None
        mock_db.commit.assert_not_called()


class TestPushConfigCRUD:
    """Unit tests for push notification config CRUD methods."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _config_data(self):
        return {
            "a2a_agent_id": "agent-1",
            "task_id": "task-1",
            "webhook_url": "https://example.com/webhook",
            "auth_token": "secret-token",
            "events": ["state_change"],
            "enabled": True,
        }

    def test_create_push_config(self, service, mock_db):
        """create_push_config adds a record and returns a dict."""
        # The duplicate-check query must return None so the insert path runs.
        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = None
        mock_db.query.return_value = mock_dup_query
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        expected = {"id": "cfg-1", "task_id": "task-1"}
        with (
            patch("mcpgateway.db.A2APushNotificationConfig") as mock_model,
            patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv,
        ):
            cfg_instance = MagicMock()
            mock_model.return_value = cfg_instance
            mock_mv.return_value.model_dump.return_value = expected

            result = service.create_push_config(mock_db, self._config_data())

        mock_db.add.assert_called_once_with(cfg_instance)
        mock_db.commit.assert_called_once()
        mock_db.refresh.assert_called_once_with(cfg_instance)
        assert result == expected

    def test_create_push_config_idempotent_retry_is_noop(self, service, mock_db):
        """Re-registering the exact same config is an idempotent no-op.

        ``updated_at`` must NOT be bumped — neither commit nor refresh is
        called when none of the mutable fields differ.
        """
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = encode_auth({"token": "secret-token"})  # pragma: allowlist secret
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        expected = {"id": "cfg-existing", "task_id": "task-1"}
        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = expected
            result = service.create_push_config(mock_db, self._config_data())

        mock_db.add.assert_not_called()
        mock_db.commit.assert_not_called()
        mock_db.refresh.assert_not_called()
        assert result == expected

    def test_create_push_config_upserts_rotated_auth_token(self, service, mock_db):
        """Re-registering with a rotated bearer secret must update the stored token.

        This is the security fix: previously the stale row was returned
        verbatim so a client attempting to rotate a leaked secret would
        silently keep dispatching with the old one.
        """
        # First-Party
        from mcpgateway.utils.services_auth import decode_auth, encode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = encode_auth({"token": "old-token"})  # pragma: allowlist secret
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        rotated = self._config_data()
        rotated["auth_token"] = "new-token"  # pragma: allowlist secret

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, rotated)

        mock_db.commit.assert_called_once()
        mock_db.refresh.assert_called_once_with(existing_cfg)
        assert decode_auth(existing_cfg.auth_token) == {"token": "new-token"}  # pragma: allowlist secret

    def test_create_push_config_upserts_changed_events_and_enabled(self, service, mock_db):
        """Re-registering with a narrowed event set or enabled=False must apply."""
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = encode_auth({"token": "secret-token"})  # pragma: allowlist secret
        existing_cfg.events = ["completed", "failed"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        updated = self._config_data()
        updated["events"] = ["completed"]
        updated["enabled"] = False

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, updated)

        mock_db.commit.assert_called_once()
        assert existing_cfg.events == ["completed"]
        assert existing_cfg.enabled is False

    def test_create_push_config_upserts_when_existing_ciphertext_is_undecryptable(self, service, mock_db):
        """Legacy cleartext or rotated-key ciphertext must be replaced with fresh ciphertext."""
        # First-Party
        from mcpgateway.utils.services_auth import decode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = "legacy-cleartext-or-rotated-ciphertext"  # pragma: allowlist secret
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, self._config_data())

        mock_db.commit.assert_called_once()
        assert decode_auth(existing_cfg.auth_token) == {"token": "secret-token"}  # pragma: allowlist secret

    def test_create_push_config_upserts_add_token_to_previously_unauthenticated(self, service, mock_db):
        """None → Some: adding a bearer token to a previously-unsecured webhook."""
        # First-Party
        from mcpgateway.utils.services_auth import decode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = None
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, self._config_data())

        mock_db.commit.assert_called_once()
        assert existing_cfg.auth_token is not None, "token must be set"
        assert decode_auth(existing_cfg.auth_token) == {"token": "secret-token"}  # pragma: allowlist secret

    def test_create_push_config_upserts_remove_token_with_decryptable_existing(self, service, mock_db):
        """Some → None: caller rotates the token away (set auth_token=None)."""
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth

        existing_cfg = MagicMock()
        existing_cfg.auth_token = encode_auth({"token": "to-be-removed"})  # pragma: allowlist secret
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        data = self._config_data()
        data["auth_token"] = None  # explicit clear

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, data)

        mock_db.commit.assert_called_once()
        assert existing_cfg.auth_token is None, "token must be cleared"

    def test_create_push_config_race_lost_branch_applies_upsert(self, service, mock_db):
        """If an IntegrityError loses the insert race, the winner row must still be upserted.

        Sequence: pre-check sees no row → INSERT → commit raises
        IntegrityError → rollback → re-find finds the racing winner →
        ``_apply_push_config_mutations`` runs against the winner.  This
        path was added as part of the upsert refactor; this test pins it.
        """
        # First-Party
        from mcpgateway.utils.services_auth import decode_auth, encode_auth

        winner_cfg = MagicMock()
        winner_cfg.auth_token = encode_auth({"token": "loser-token"})  # pragma: allowlist secret
        winner_cfg.events = ["state_change"]
        winner_cfg.enabled = True

        # First query: pre-check finds nothing.  Second query (after
        # rollback): re-find returns the racing winner.
        empty_query = MagicMock()
        empty_query.filter.return_value = empty_query
        empty_query.first.return_value = None
        winner_query = MagicMock()
        winner_query.filter.return_value = winner_query
        winner_query.first.return_value = winner_cfg

        mock_db.query.side_effect = [empty_query, winner_query]
        mock_db.add = MagicMock()
        # First commit raises (race lost); second commit (the upsert) succeeds.
        mock_db.commit = MagicMock(side_effect=[Exception("IntegrityError simulated"), None])
        mock_db.rollback = MagicMock()
        mock_db.refresh = MagicMock()

        rotated = self._config_data()
        rotated["auth_token"] = "winner-rotated-token"  # pragma: allowlist secret

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "winner"}
            service.create_push_config(mock_db, rotated)

        mock_db.rollback.assert_called_once()
        # The upsert must have actually run on the winner — token rotated.
        assert decode_auth(winner_cfg.auth_token) == {"token": "winner-rotated-token"}  # pragma: allowlist secret

    def test_create_push_config_upserts_remove_token_with_undecryptable_existing(self, service, mock_db):
        """Some(undecryptable) → None regression.

        If the existing ciphertext cannot be decrypted (rotated master key,
        corrupt row) AND the caller rotates to no-auth, the stale ciphertext
        must still be cleared.  A prior bug fell through this branch
        silently — the upsert would report success while leaving the
        un-decryptable ciphertext in place, so ``list_push_configs_for_dispatch``
        kept logging ``failed to decrypt`` on every dispatch.
        """
        existing_cfg = MagicMock()
        existing_cfg.auth_token = "corrupt-ciphertext"  # pragma: allowlist secret
        existing_cfg.events = ["state_change"]
        existing_cfg.enabled = True

        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = existing_cfg
        mock_db.query.return_value = mock_dup_query
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        data = self._config_data()
        data["auth_token"] = None  # explicit clear

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {"id": "cfg-existing"}
            service.create_push_config(mock_db, data)

        mock_db.commit.assert_called_once()
        assert existing_cfg.auth_token is None, "undecryptable ciphertext must be cleared"

    @staticmethod
    def _mock_push_query(rows):
        """Build a mock query that behaves like ``.order_by(...).limit(2).all() → rows``."""
        q = MagicMock()
        q.filter.return_value = q
        q.order_by.return_value = q
        q.limit.return_value = q
        q.all.return_value = list(rows)
        return q

    def test_get_push_config_found(self, service, mock_db):
        """get_push_config returns a dict when config exists."""
        cfg = MagicMock()
        mock_db.query.return_value = self._mock_push_query([cfg])

        expected = {"id": "cfg-1", "task_id": "task-1"}
        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = expected
            result = service.get_push_config(mock_db, "task-1")

        assert result == expected

    def test_get_push_config_not_found(self, service, mock_db):
        """get_push_config returns None when no config exists for the task."""
        mock_db.query.return_value = self._mock_push_query([])

        result = service.get_push_config(mock_db, "missing-task")

        assert result is None

    def test_get_push_config_ambiguous_without_agent_id_returns_none(self, service, mock_db):
        """Two rows with the same ``task_id`` and no ``agent_id`` filter must refuse to guess."""
        cfg_a = MagicMock()
        cfg_b = MagicMock()
        mock_db.query.return_value = self._mock_push_query([cfg_a, cfg_b])

        result = service.get_push_config(mock_db, "shared-task-id")
        assert result is None

    def test_get_push_config_with_agent_id(self, service, mock_db):
        """agent_id adds a second filter clause to get_push_config."""
        cfg = MagicMock()
        mock_query = self._mock_push_query([cfg])
        mock_db.query.return_value = mock_query

        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.return_value.model_dump.return_value = {}
            service.get_push_config(mock_db, "task-1", agent_id="agent-1")

        assert mock_query.filter.call_count == 2

    def test_list_push_configs_returns_list(self, service, mock_db):
        """list_push_configs returns a list of serialized config dicts."""
        cfg1 = MagicMock()
        cfg2 = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [cfg1, cfg2]
        mock_db.query.return_value = mock_query

        row1 = {"id": "c1", "task_id": "t1"}
        row2 = {"id": "c2", "task_id": "t2"}
        with patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv:
            mock_mv.side_effect = [
                MagicMock(model_dump=MagicMock(return_value=row1)),
                MagicMock(model_dump=MagicMock(return_value=row2)),
            ]
            result = service.list_push_configs(mock_db)

        assert result == [row1, row2]

    def test_list_push_configs_with_filters(self, service, mock_db):
        """list_push_configs applies agent_id and task_id filters."""
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = []
        mock_db.query.return_value = mock_query

        service.list_push_configs(mock_db, agent_id="agent-1", task_id="task-1")

        assert mock_query.filter.call_count == 2

    def test_delete_push_config_found(self, service, mock_db):
        """delete_push_config deletes the record and returns True."""
        cfg = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = cfg
        mock_db.query.return_value = mock_query
        mock_db.delete = MagicMock()
        mock_db.commit = MagicMock()

        result = service.delete_push_config(mock_db, "cfg-1")

        mock_db.delete.assert_called_once_with(cfg)
        mock_db.commit.assert_called_once()
        assert result is True

    def test_delete_push_config_not_found(self, service, mock_db):
        """delete_push_config returns False when the config does not exist."""
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.first.return_value = None
        mock_db.query.return_value = mock_query

        result = service.delete_push_config(mock_db, "missing-cfg")

        mock_db.delete.assert_not_called()
        assert result is False

    def test_create_push_config_encrypts_auth_token_at_rest(self, service, mock_db):
        """Plaintext auth_token must be encrypted before being written to the DB.

        The bearer token that signs outbound webhook requests is sensitive
        and must not be recoverable from a raw DB dump or backup.
        """
        # First-Party
        from mcpgateway.utils.services_auth import decode_auth

        # No existing row → insert path.
        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = None
        mock_db.query.return_value = mock_dup_query
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()
        mock_db.refresh = MagicMock()

        captured = {}

        def capture_init(**kwargs):
            captured.update(kwargs)
            stub = MagicMock()
            stub.auth_token = kwargs.get("auth_token")
            return stub

        with (
            patch("mcpgateway.db.A2APushNotificationConfig", side_effect=capture_init),
            patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv,
        ):
            mock_mv.return_value.model_dump.return_value = {}
            service.create_push_config(mock_db, self._config_data())

        stored = captured["auth_token"]
        assert stored != "secret-token", "auth_token must be ciphertext, not cleartext"  # pragma: allowlist secret
        # Round-trip via decode_auth proves it was encrypted (not, e.g.,
        # blanked out) and that the original value is recoverable for
        # webhook dispatch.
        decoded = decode_auth(stored)
        assert decoded == {"token": "secret-token"}  # pragma: allowlist secret

    def test_create_push_config_with_no_auth_token_stores_none(self, service, mock_db):
        """A missing/empty auth_token stays as NULL (not an empty ciphertext)."""
        mock_dup_query = MagicMock()
        mock_dup_query.filter.return_value = mock_dup_query
        mock_dup_query.first.return_value = None
        mock_db.query.return_value = mock_dup_query

        captured = {}

        def capture_init(**kwargs):
            captured.update(kwargs)
            return MagicMock()

        data = self._config_data()
        data["auth_token"] = None
        with (
            patch("mcpgateway.db.A2APushNotificationConfig", side_effect=capture_init),
            patch("mcpgateway.schemas.A2APushNotificationConfigRead.model_validate") as mock_mv,
        ):
            mock_mv.return_value.model_dump.return_value = {}
            service.create_push_config(mock_db, data)

        assert captured["auth_token"] is None

    def test_list_push_configs_for_dispatch_decrypts_auth_token(self, service, mock_db):
        """Rust-facing dispatch listing must return the plaintext token."""
        # First-Party
        from mcpgateway.utils.services_auth import encode_auth

        cfg = MagicMock()
        cfg.id = "cfg-1"
        cfg.a2a_agent_id = "agent-1"
        cfg.task_id = "task-1"
        cfg.webhook_url = "https://example.com/webhook"
        cfg.auth_token = encode_auth({"token": "live-secret"})  # pragma: allowlist secret
        cfg.events = ["completed"]
        cfg.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [cfg]
        mock_db.query.return_value = mock_query

        rows = service.list_push_configs_for_dispatch(mock_db, agent_id="agent-1")
        assert len(rows) == 1
        assert rows[0]["auth_token"] == "live-secret"  # pragma: allowlist secret
        assert rows[0]["webhook_url"] == "https://example.com/webhook"

    def test_list_push_configs_for_dispatch_admin_bypass_applies_visibility_filter(self, service, mock_db):
        """Admin bypass now scopes dispatch rows to public + team visibility.

        The admin path still consults ``_visible_agent_ids`` and applies the
        resulting visibility filter instead of returning every row unscoped.
        """
        cfg = MagicMock()
        cfg.id = "cfg-1"
        cfg.a2a_agent_id = "agent-1"
        cfg.task_id = "task-1"
        cfg.webhook_url = "https://example.com/webhook"
        cfg.auth_token = None
        cfg.events = None
        cfg.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [cfg]
        mock_db.query.return_value = mock_query

        with patch.object(service, "_visible_agent_ids") as mock_visible:
            rows = service.list_push_configs_for_dispatch(mock_db, user_email=None, token_teams=None)
            mock_visible.assert_called_once_with(mock_db, None, None)

        assert len(rows) == 1

    def test_list_push_configs_for_dispatch_non_admin_scopes_via_sql(self, service, mock_db):
        """Non-admin caller must have visibility pushed into the SQL query."""
        cfg = MagicMock()
        cfg.id = "cfg-1"
        cfg.a2a_agent_id = "agent-visible"
        cfg.task_id = "task-1"
        cfg.webhook_url = "https://example.com/webhook"
        cfg.auth_token = None
        cfg.events = None
        cfg.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [cfg]
        mock_db.query.return_value = mock_query

        with patch.object(service, "_visible_agent_ids", return_value=["agent-visible"]):
            rows = service.list_push_configs_for_dispatch(mock_db, user_email="u@test.com", token_teams=["team-a"])

        # A non-admin call must apply a visibility filter — at minimum one
        # ``.filter()`` call beyond the optional agent_id/task_id filters.
        assert mock_query.filter.call_count >= 1
        assert len(rows) == 1

    def test_list_push_configs_for_dispatch_empty_visible_set_short_circuits(self, service, mock_db):
        """Empty visible-agents set must return [] without executing ``.all()``.

        A public-only user whose filters match no public agents should not
        cause a full scan of ``a2a_push_notification_configs``.
        """
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_db.query.return_value = mock_query

        with patch.object(service, "_visible_agent_ids", return_value=[]):
            rows = service.list_push_configs_for_dispatch(mock_db, user_email="u@test.com", token_teams=[])

        assert rows == []
        mock_query.all.assert_not_called()

    def test_list_push_configs_for_dispatch_drops_undecryptable_token(self, service, mock_db):
        """Ciphertext encrypted under a rotated key must not leak as a bearer token."""
        cfg = MagicMock()
        cfg.id = "cfg-1"
        cfg.a2a_agent_id = "agent-1"
        cfg.task_id = "task-1"
        cfg.webhook_url = "https://example.com/webhook"
        cfg.auth_token = "not-valid-ciphertext"
        cfg.events = None
        cfg.enabled = True

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [cfg]
        mock_db.query.return_value = mock_query

        rows = service.list_push_configs_for_dispatch(mock_db)
        assert rows[0]["auth_token"] is None


class TestFlushAndReplayEvents:
    """Unit tests for flush_events and replay_events."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def test_flush_events_inserts_and_returns_count(self, service, mock_db):
        """flush_events batch-inserts all events and returns the count."""
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()

        events = [
            {"task_id": "t1", "event_id": "e1", "sequence": 1, "event_type": "status_update", "payload": {"state": "running"}},
            {"task_id": "t1", "event_id": "e2", "sequence": 2, "event_type": "status_update", "payload": None},
        ]

        with patch("mcpgateway.db.A2ATaskEvent") as mock_model:
            mock_model.side_effect = [MagicMock(), MagicMock()]
            count = service.flush_events(mock_db, events)

        assert count == 2
        assert mock_db.add.call_count == 2
        mock_db.commit.assert_called_once()

    def test_flush_events_empty_list(self, service, mock_db):
        """flush_events with an empty list commits and returns 0."""
        mock_db.add = MagicMock()
        mock_db.commit = MagicMock()

        count = service.flush_events(mock_db, [])

        assert count == 0
        mock_db.add.assert_not_called()
        mock_db.commit.assert_called_once()

    def test_replay_events_returns_ordered_list(self, service, mock_db):
        """replay_events returns events with sequence > after_sequence, ordered by sequence."""
        ev1 = MagicMock()
        ev2 = MagicMock()
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.all.return_value = [ev1, ev2]
        mock_db.query.return_value = mock_query

        row1 = {"id": "r1", "sequence": 5}
        row2 = {"id": "r2", "sequence": 6}
        with patch("mcpgateway.schemas.A2ATaskEventRead.model_validate") as mock_mv:
            mock_mv.side_effect = [
                MagicMock(model_dump=MagicMock(return_value=row1)),
                MagicMock(model_dump=MagicMock(return_value=row2)),
            ]
            result = service.replay_events(mock_db, "t1", after_sequence=4)

        assert result == [row1, row2]
        mock_query.filter.assert_called_once()
        mock_query.order_by.assert_called_once()
        mock_query.limit.assert_called_once()

    def test_replay_events_empty(self, service, mock_db):
        """replay_events returns an empty list when no events qualify."""
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.all.return_value = []
        mock_db.query.return_value = mock_query

        result = service.replay_events(mock_db, "t1", after_sequence=999)

        assert result == []


class TestPublishA2AInvalidation:
    """Unit tests for the module-level _publish_a2a_invalidation async function."""

    async def test_publishes_when_redis_available(self):
        """Message is published to Redis when a client is available."""
        mock_redis = AsyncMock()
        mock_redis.publish = AsyncMock()

        # get_redis_client is imported locally inside the function, so patch at its source.
        mock_get_redis = AsyncMock(return_value=mock_redis)
        with patch("mcpgateway.utils.redis_client.get_redis_client", mock_get_redis):
            # First-Party
            from mcpgateway.services.a2a_service import _publish_a2a_invalidation  # noqa: PLC0415

            await _publish_a2a_invalidation("agent_updated", agent_id="a1")

        mock_get_redis.assert_awaited_once()
        mock_redis.publish.assert_awaited_once()
        channel, payload_bytes = mock_redis.publish.call_args[0]
        assert channel == "mcpgw:a2a:invalidate"
        assert "agent_updated" in payload_bytes

    async def test_no_error_when_redis_unavailable(self):
        """No exception is raised when Redis client returns None."""
        mock_get_redis = AsyncMock(return_value=None)
        with patch("mcpgateway.utils.redis_client.get_redis_client", mock_get_redis):
            # First-Party
            from mcpgateway.services.a2a_service import _publish_a2a_invalidation  # noqa: PLC0415

            # Must not raise
            await _publish_a2a_invalidation("agent_deleted", agent_id="a99")

    async def test_no_error_on_redis_exception(self):
        """Exception from Redis publish is silently swallowed."""
        mock_redis = AsyncMock()
        mock_redis.publish = AsyncMock(side_effect=ConnectionError("redis down"))

        mock_get_redis = AsyncMock(return_value=mock_redis)
        with patch("mcpgateway.utils.redis_client.get_redis_client", mock_get_redis):
            # First-Party
            from mcpgateway.services.a2a_service import _publish_a2a_invalidation  # noqa: PLC0415

            await _publish_a2a_invalidation("agent_created", agent_id="a2")


class TestShadowModeComparison:
    """Unit tests for the observe-only shadow mode block inside invoke_agent.

    Shadow mode no longer dispatches a second live call to the Rust sidecar
    (to avoid duplicate side effects on non-idempotent agents).  It only
    logs that the runtime is available.  The Rust runtime client should
    NOT be invoked.
    """

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _make_agent(self):
        return SimpleNamespace(
            id="a1",
            name="ag",
            enabled=True,
            endpoint_url="https://x.com/",
            auth_type=None,
            auth_value=None,
            auth_query_params=None,
            visibility="public",
            team_id=None,
            owner_email=None,
            agent_type="generic",
            protocol_version="1.0",
        )


# ---------------------------------------------------------------------------
# Visibility and task scoping tests
# ---------------------------------------------------------------------------


class TestCheckAgentAccessById:
    """Unit tests for _check_agent_access_by_id (fail-closed on missing agent)."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    @pytest.mark.asyncio
    async def test_deleted_agent_returns_false(self, service, mock_db):
        """Non-existent agent ID returns False (fail-closed)."""
        mock_db.query.return_value.filter.return_value.first.return_value = None
        assert await service._check_agent_access_by_id(mock_db, "deleted-id", "user@test.com", ["team1"]) is False

    @pytest.mark.asyncio
    async def test_public_agent_returns_true(self, service, mock_db):
        agent = MagicMock()
        agent.visibility = "public"
        mock_db.query.return_value.filter.return_value.first.return_value = agent
        assert await service._check_agent_access_by_id(mock_db, "agent-1", "user@test.com", ["team1"]) is True

    @pytest.mark.asyncio
    async def test_private_agent_wrong_owner_returns_false(self, service, mock_db):
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "other@test.com"
        agent.team_id = "team1"
        mock_db.query.return_value.filter.return_value.first.return_value = agent
        assert await service._check_agent_access_by_id(mock_db, "agent-1", "user@test.com", ["team1"]) is False

    @pytest.mark.asyncio
    async def test_admin_bypass_denies_private(self, service, mock_db):
        """SECURITY: admin bypass (user_email=None, token_teams=None) must NOT grant access to private agents."""
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "other@test.com"
        mock_db.query.return_value.filter.return_value.first.return_value = agent
        assert await service._check_agent_access_by_id(mock_db, "agent-1", None, None) is False

    @pytest.mark.asyncio
    async def test_admin_bypass_allows_team(self, service, mock_db):
        """Admin bypass grants access to team agents (only private is denied)."""
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-a"
        agent.owner_email = "other@test.com"
        mock_db.query.return_value.filter.return_value.first.return_value = agent
        assert await service._check_agent_access_by_id(mock_db, "agent-1", None, None) is True


class TestVisibleAgentIds:
    """Unit tests for _visible_agent_ids visibility scoping SQL."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def test_admin_bypass_returns_filtered_list(self, service, mock_db):
        """Admin context (user_email=None, token_teams=None) returns public+team agents only (PR #4341)."""
        # Mock the query to return public and team agents (excluding private)
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [("id-pub",), ("id-team",)]

        result = service._visible_agent_ids(mock_db, user_email=None, token_teams=None)
        # Post-#4341: admin bypass returns a filtered list (not None)
        assert result is not None
        assert isinstance(result, list)
        assert result == ["id-pub", "id-team"]

    def test_public_only_user_filters_to_public(self, service, mock_db):
        """Empty token_teams means public-only — query runs with public visibility filter."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [("id-pub",)]

        result = service._visible_agent_ids(mock_db, user_email="user@test.com", token_teams=[])
        assert result == ["id-pub"]
        # filter should have been called: once for enabled, once for visibility
        assert mock_query.filter.call_count >= 1

    def test_team_scoped_user(self, service, mock_db):
        """User with teams sees public + their team's agents + their private agents."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [("id-1",), ("id-2",)]

        result = service._visible_agent_ids(mock_db, user_email="user@test.com", token_teams=["team-a"])
        assert result == ["id-1", "id-2"]

    def test_no_user_email_returns_public_only(self, service, mock_db):
        """No user_email with some teams still acts as public-only."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = []

        result = service._visible_agent_ids(mock_db, user_email=None, token_teams=["team1"])
        # Not admin (token_teams is not None), no user_email → is_public_only is True
        assert result == []

    def test_admin_with_email_returns_filtered_list(self, service, mock_db):
        """Admin with email context (token_teams=None, user_email set) still gets admin bypass only when both are None."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [("id-all",)]

        result = service._visible_agent_ids(mock_db, user_email="admin@test.com", token_teams=None)
        # token_teams=None but user_email set → NOT admin bypass, runs query
        assert result == ["id-all"]

    def test_db_admin_with_email_runs_filtered_query(self, service, mock_db):
        """PR #4341 regression: DB-admin (email, None) shape runs the filtered query.

        Previously _visible_agent_ids used ``is_admin_bypass_granted`` which matched
        the (email, None) DB-admin shape. That bypassed the per-agent visibility
        filter and let DB admins enumerate other users' private agents via
        list_tasks / list_push_configs_for_dispatch.

        The hardened assertion below compiles the second ``filter()`` argument and
        confirms the SQL still scopes to public + team + own-private, and crucially
        that ``owner_email`` is bound only to the caller (not bypassed or omitted).
        Without this, a regression that re-introduced the unscoped path could pass
        a test that only asserted ``result is not None``.
        """
        mock_db.info = {}
        install_admin_user(mock_db, email="admin@test.com")
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.all.return_value = [("agent-public",), ("agent-own-private",)]

        result = service._visible_agent_ids(mock_db, user_email="admin@test.com", token_teams=None)

        assert result == ["agent-public", "agent-own-private"]

        # Production code calls .filter(enabled).filter(or_(visibility_filters)).
        # Capture the visibility predicate (second filter call) and verify shape.
        filter_calls = mock_query.filter.call_args_list
        assert len(filter_calls) >= 2, "expected enabled + visibility filters"
        visibility_clause = filter_calls[1].args[0]
        compiled = str(visibility_clause.compile(compile_kwargs={"literal_binds": True}))

        assert "visibility = 'public'" in compiled or "'public'" in compiled
        assert "visibility = 'private'" in compiled or "'private'" in compiled
        assert "owner_email" in compiled
        assert "admin@test.com" in compiled, f"private branch must scope owner to caller, got: {compiled}"


class TestGetTask:
    """Unit tests for get_task visibility enforcement."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def _setup_task_query(self, mock_db, task, agent=None):
        """Wire mock_db.query() to return task on first call and agent on second.

        ``get_task``/``cancel_task`` now fetch with ``.limit(2).all()`` and
        refuse ambiguous matches; return a single-element list so the
        disambiguation guard passes through to the agent-visibility check.
        """
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.all.return_value = [task] if task is not None else []

        mock_agent_query = MagicMock()
        mock_agent_query.filter.return_value = mock_agent_query
        mock_agent_query.first.return_value = agent

        mock_db.query.side_effect = [mock_query, mock_agent_query]

    @pytest.mark.asyncio
    async def test_task_not_found_returns_none(self, service, mock_db):
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.all.return_value = []
        mock_db.query.return_value = mock_query

        assert await service.get_task(mock_db, "missing") is None

    @pytest.mark.asyncio
    async def test_ambiguous_task_without_agent_id_returns_none(self, service, mock_db):
        """Two matches without agent_id must refuse to guess."""
        task_a = MagicMock()
        task_a.a2a_agent_id = "agent-a"
        task_b = MagicMock()
        task_b.a2a_agent_id = "agent-b"

        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.all.return_value = [task_a, task_b]
        mock_db.query.return_value = mock_query

        assert await service.get_task(mock_db, "shared-task-id", user_email=None, token_teams=None) is None

    def _wire_task(self, **overrides):
        """Return a MagicMock with the attributes _task_to_wire needs."""
        t = MagicMock()
        t.task_id = overrides.get("task_id", "t1")
        t.a2a_agent_id = overrides.get("a2a_agent_id", "agent-1")
        t.state = overrides.get("state", "completed")
        t.context_id = overrides.get("context_id", None)
        t.latest_message = overrides.get("latest_message", None)
        t.last_error = overrides.get("last_error", None)
        t.payload = overrides.get("payload", None)
        return t

    @pytest.mark.asyncio
    async def test_task_hidden_from_admin_for_private(self, service, mock_db):
        """SECURITY: admin bypass cannot see tasks on private agents (Layer 1 visibility)."""
        task = self._wire_task()
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "other@test.com"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email=None, token_teams=None)

        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_task", "cancel_task"])
    async def test_owner_filter_hides_a_task_another_caller_created(self, service, mock_db, method):
        task = self._wire_task()
        task.owner_email = "creator@test.com"
        agent = MagicMock()
        agent.visibility = "public"
        self._setup_task_query(mock_db, task, agent)

        result = await getattr(service, method)(mock_db, "t1", user_email="other@test.com", token_teams=[], owner_email="other@test.com")

        assert result is None
        mock_db.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_owner_filter_returns_the_creators_task(self, service, mock_db):
        task = self._wire_task()
        task.owner_email = "creator@test.com"
        agent = MagicMock()
        agent.visibility = "public"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email="creator@test.com", token_teams=[], owner_email="creator@test.com")

        assert result["id"] == "t1"

    @pytest.mark.asyncio
    async def test_owner_filter_hides_a_task_without_an_owner(self, service, mock_db):
        task = self._wire_task()
        task.owner_email = None
        agent = MagicMock()
        agent.visibility = "public"
        self._setup_task_query(mock_db, task, agent)

        assert await service.get_task(mock_db, "t1", user_email="other@test.com", token_teams=[], owner_email="other@test.com") is None

    @pytest.mark.asyncio
    async def test_no_owner_filter_reads_any_task(self, service, mock_db):
        task = self._wire_task()
        task.owner_email = "creator@test.com"
        agent = MagicMock()
        agent.visibility = "public"
        self._setup_task_query(mock_db, task, agent)

        assert (await service.get_task(mock_db, "t1", user_email="manager@test.com", token_teams=[]))["id"] == "t1"

    @pytest.mark.asyncio
    async def test_task_visible_to_admin_for_team(self, service, mock_db):
        """Admin bypass sees tasks on team agents (only private is denied)."""
        task = self._wire_task()
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-a"
        agent.owner_email = "other@test.com"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email=None, token_teams=None)

        assert result["id"] == "t1"

    @pytest.mark.asyncio
    async def test_task_hidden_from_wrong_team(self, service, mock_db):
        """Team-scoped user cannot see tasks owned by agents in a different team."""
        task = MagicMock()
        task.a2a_agent_id = "agent-1"
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-b"
        agent.owner_email = "other@test.com"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email="user@test.com", token_teams=["team-a"])

        assert result is None

    @pytest.mark.asyncio
    async def test_task_visible_to_correct_team(self, service, mock_db):
        """Team-scoped user can see tasks owned by agents in their team."""
        task = self._wire_task()
        agent = MagicMock()
        agent.visibility = "team"
        agent.team_id = "team-a"
        agent.owner_email = "other@test.com"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email="user@test.com", token_teams=["team-a"])
        assert result["id"] == "t1"

    @pytest.mark.asyncio
    async def test_task_hidden_when_agent_deleted(self, service, mock_db):
        """If the owning agent was deleted, the task is hidden (fail-closed per PR #4341)."""
        task = self._wire_task(a2a_agent_id="deleted-agent")
        self._setup_task_query(mock_db, task, agent=None)

        result = await service.get_task(mock_db, "t1", user_email="user@test.com", token_teams=["team-a"])
        assert result is None

    @pytest.mark.asyncio
    async def test_public_only_user_sees_public_agent_task(self, service, mock_db):
        """Public-only user (empty teams) can see tasks for public agents."""
        task = self._wire_task()
        agent = MagicMock()
        agent.visibility = "public"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email="user@test.com", token_teams=[])
        assert result["id"] == "t1"

    @pytest.mark.asyncio
    async def test_public_only_user_cannot_see_private_agent_task(self, service, mock_db):
        """Public-only user (empty teams) cannot see tasks for private agents."""
        task = MagicMock()
        task.a2a_agent_id = "agent-1"
        agent = MagicMock()
        agent.visibility = "private"
        agent.owner_email = "user@test.com"
        self._setup_task_query(mock_db, task, agent)

        result = await service.get_task(mock_db, "t1", user_email="user@test.com", token_teams=[])

        assert result is None


class TestListTasks:
    """Unit tests for list_tasks visibility scoping."""

    @pytest.fixture
    def service(self):
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        return MagicMock(spec=Session)

    def test_admin_bypass_applies_visibility_filter(self, service, mock_db):
        """Admin bypass now applies the visible-agent filter to task listing."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = []

        with patch.object(service, "_visible_agent_ids", return_value=["agent-1"]):
            result = service.list_tasks(mock_db, user_email=None, token_teams=None)

        assert result == []
        # Verify .in_() was called (agent ID filter applied)
        assert any("IN" in str(arg) for call in mock_query.filter.call_args_list for arg in call.args), "Admin should have .in_() filter"

    def test_team_scoped_user_gets_filtered_tasks(self, service, mock_db):
        """Team user only sees tasks for visible agents."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        task = MagicMock()
        task.task_id = "t1"
        task.state = "completed"
        task.context_id = None
        task.latest_message = None
        task.last_error = None
        task.payload = None
        mock_query.all.return_value = [task]

        with patch.object(service, "_visible_agent_ids", return_value=["agent-1"]):
            result = service.list_tasks(mock_db, user_email="user@test.com", token_teams=["team-a"])

        assert result == [{"id": "t1", "contextId": None, "status": {"state": "completed"}, "metadata": {"severity": "success"}}]

    def test_state_filter_applied(self, service, mock_db):
        """State parameter adds a filter clause."""
        mock_query = MagicMock()
        mock_db.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = []

        with patch.object(service, "_visible_agent_ids", return_value=["agent-1"]):
            service.list_tasks(mock_db, state="completed", user_email=None, token_teams=None)

        # filter called at least once for state
        assert mock_query.filter.call_count >= 1


class TestUAIDGenerationCoverage:
    """Test UAID generation during agent registration."""

    @pytest.fixture
    def service(self):
        """Create A2AAgentService instance."""
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        db = MagicMock(spec=Session)
        db.execute.return_value.scalar_one_or_none.return_value = None  # No existing agent
        db.commit = MagicMock()
        db.refresh = MagicMock()
        db.add = MagicMock()
        return db

    @pytest.fixture
    def sample_db_agent(self):
        """Sample database A2A agent."""
        agent_id = uuid.uuid4().hex
        return DbA2AAgent(
            id=agent_id,
            name="test-agent",
            slug="test-agent",
            description="Test agent for unit tests",
            endpoint_url="https://api.example.com/agent",
            agent_type="custom",
            protocol_version="1.0",
            capabilities={"chat": True, "tools": False},
            config={"max_tokens": 1000},
            auth_type="basic",
            auth_value="encoded-auth-value",
            enabled=True,
            reachable=True,
            tags=[{"id": "test", "label": "test"}, {"id": "ai", "label": "ai"}],
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            version=1,
            metrics=[],
        )

    async def test_register_agent_with_uaid_generation(self, service, mock_db, monkeypatch):
        """Test agent registration with UAID generation enabled."""
        # Standard
        from unittest.mock import patch

        # Capture the agent that gets added
        captured_agent = None

        def _capture_add(obj):
            nonlocal captured_agent
            if isinstance(obj, DbA2AAgent):
                captured_agent = obj

        mock_db.add = MagicMock(side_effect=_capture_add)
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Create agent with UAID generation enabled
        agent_data = A2AAgentCreate(
            name="UAID Test Agent",
            description="Test agent with UAID",
            endpoint_url="https://uaid-agent.example.com",
            auth_type="basic",
            auth_username="user",
            auth_password="pass",
            generate_uaid=True,
            uaid_registry="context-forge",
            uaid_protocol="a2a",
            version="1.0.0",
            uaid_skills=[0, 17],
        )

        # First-Party
        import mcpgateway.schemas

        with patch.object(mcpgateway.schemas.ToolRead, "model_validate", return_value=MagicMock()):
            await service.register_agent(mock_db, agent_data)

        # Verify UAID was generated and stored in separate field
        assert captured_agent is not None
        # Note: id will be None here because SQLAlchemy defaults aren't evaluated until persist
        # In real usage, the UUID is generated on db.add() + db.flush()
        assert captured_agent.uaid is not None
        assert captured_agent.uaid.startswith("uaid:aid:")
        assert captured_agent.uaid_registry == "context-forge"
        assert captured_agent.uaid_proto == "a2a"
        assert captured_agent.uaid_native_id == "https://uaid-agent.example.com"

    async def test_register_agent_uaid_generation_failure(self, service, mock_db, monkeypatch):
        """Test agent registration falls back when UAID generation fails."""
        # Standard
        from unittest.mock import patch

        # Mock generate_uaid to raise an exception
        def mock_generate_uaid(*args, **kwargs):
            raise ValueError("UAID generation failed")

        monkeypatch.setattr("mcpgateway.utils.uaid.generate_uaid", mock_generate_uaid)

        # Capture the agent that gets added
        captured_agent = None

        def _capture_add(obj):
            nonlocal captured_agent
            if isinstance(obj, DbA2AAgent):
                captured_agent = obj

        mock_db.add = MagicMock(side_effect=_capture_add)
        service.convert_agent_to_read = MagicMock(return_value=MagicMock())

        # Create agent with UAID generation enabled
        agent_data = A2AAgentCreate(
            name="Fallback Test Agent",
            description="Test agent with UAID fallback",
            endpoint_url="https://fallback-agent.example.com",
            auth_type="basic",
            auth_username="user",
            auth_password="pass",
            generate_uaid=True,
        )

        # First-Party
        import mcpgateway.schemas

        with patch.object(mcpgateway.schemas.ToolRead, "model_validate", return_value=MagicMock()):
            await service.register_agent(mock_db, agent_data)

        # Verify fallback to UUID (id should be None, letting SQLAlchemy generate UUID)
        assert captured_agent is not None
        assert captured_agent.id is None  # Falls back to UUID generation

    async def test_update_agent_with_uaid_validation(self, service, mock_db, sample_db_agent, monkeypatch, caplog):
        """Test update_agent validates endpoint domain when regenerating UAID.

        Security: Domain validation failures must propagate (not be silently swallowed)
        to prevent registration of agents pointing to unauthorized domains.
        """
        # Standard
        from unittest.mock import patch

        # Set version attribute
        sample_db_agent.version = 1

        # Configure UAID allowlist
        monkeypatch.setattr("mcpgateway.config.settings.uaid_allowed_domains", ["allowed.example.com"])
        monkeypatch.setattr("mcpgateway.config.settings.uaid_allow_all_domains", False)

        # Mock get_for_update to return the agent
        with patch("mcpgateway.services.a2a_service.get_for_update", return_value=sample_db_agent):
            mock_db.commit = MagicMock()
            mock_db.refresh = MagicMock()

            # Mock the convert_agent_to_read method
            with patch.object(service, "convert_agent_to_read", return_value=MagicMock()):
                # Try to update agent with UAID generation for a blocked domain
                agent_update = A2AAgentUpdate(
                    endpoint_url="https://blocked.example.com/agent",
                    generate_uaid=True,
                    uaid_registry="context-forge",
                )

                # Security: validation failure must raise, not silently continue
                with pytest.raises(A2AAgentError, match="not in UAID_ALLOWED_DOMAINS"):
                    await service.update_agent(
                        mock_db,
                        agent_id=sample_db_agent.id,
                        agent_data=agent_update,
                        modified_by="test-user",
                    )


class TestCrossGatewayRoutingCoverage:
    """Test cross-gateway routing for UAID agents."""

    @pytest.fixture(autouse=True)
    def override_uaid_settings_for_allowlist_tests(self, monkeypatch):
        """Override the global mock_uaid_settings to test allowlist validation.

        These tests specifically test allowlist behavior, so they need
        uaid_allow_all_domains=False (not the bypass=True from the global fixture).
        """
        # Don't bypass validation for these tests
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allow_all_domains", False)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_max_federation_hops", 5)

    @pytest.fixture
    def service(self):
        """Create A2AAgentService instance."""
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        db = MagicMock(spec=Session)
        # Mock execute to return None (agent not found locally)
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        db.execute.return_value = result
        return db

    async def test_invoke_agent_triggers_cross_gateway_routing(self, service, mock_db, monkeypatch):
        """Test invoke_agent with UAID not found locally triggers cross-gateway routing."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        # Mock HTTP client to return success
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "cross-gateway success"}

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        # Call invoke_agent with UAID (will trigger cross-gateway routing)
        result = await service.invoke_agent(
            db=mock_db,
            agent_name="dummy",  # Will be overridden by agent_id
            parameters={"test": "data"},
            interaction_type="request",
            agent_id=uaid,
        )

        # Verify cross-gateway routing was called. The UAID is passed in
        # the request body instead of the URL path to support UAIDs containing
        # forward slashes (which break FastAPI path parameter matching).
        assert result == {"result": "cross-gateway success"}
        assert mock_client.post.called
        call_args = mock_client.post.call_args

        # Check URL is the body-based invoke endpoint (not path-based). The
        # dialled URL is now pinned to the resolved address (outbound DNS
        # pinning), so the path is asserted on the URL and the original
        # hostname is asserted on the Host header instead of the raw URL.
        assert call_args.args[0].endswith("/a2a/invoke")
        assert call_args.kwargs["headers"]["Host"] == "agent.example.com"

        # Check UAID is in request body as agent_id
        sent_json = call_args.kwargs.get("json") or (call_args.args[1] if len(call_args.args) > 1 else {})
        assert sent_json.get("agent_id") == uaid, f"UAID not in body: {sent_json}"

        # Hop counter must be stamped on outbound requests so the
        # receiving gateway can enforce `uaid_max_federation_hops`
        # and break recursion.  First outbound from a direct client
        # call stamps hop 1.
        sent_headers = call_args.kwargs.get("headers") or (call_args.args[2] if len(call_args.args) > 2 else {})
        assert sent_headers.get("X-Contextforge-UAID-Hop") == "1", f"missing/wrong hop counter in: {sent_headers}"

    async def test_invoke_agent_rejects_uaid_at_hop_limit(self, service, mock_db):
        """A UAID invocation whose inbound hop count has reached
        `uaid_max_federation_hops` must abort — otherwise a misrouted
        UAID loops the receiving gateway (either A→B→A via
        `_invoke_remote_agent` or self-referential `endpoint_url` via
        `_execute_agent_request`)."""
        uaid = "uaid:aid:LOOP;uid=0;registry=context-forge;proto=a2a;nativeId=us.example.com"

        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        with pytest.raises(A2AAgentNotFoundError, match="hop limit"):
            await service.invoke_agent(
                db=mock_db,
                agent_name="unused",
                parameters={"test": "data"},
                interaction_type="request",
                agent_id=uaid,
                hop_count=settings.uaid_max_federation_hops,
            )

    async def test_local_agent_invoke_stamps_hop_on_prepared_headers(self, service, monkeypatch):
        """The local-agent path (`_execute_agent_request`) must also stamp
        `X-Contextforge-UAID-Hop` on the outbound request, not just the
        cross-gateway path.  A self-referential `endpoint_url` would
        otherwise loop through `invoke_agent` without the counter ever
        reaching the re-entry's guard."""
        # First-Party
        from mcpgateway.services import a2a_service as a2a_service_module  # pylint: disable=import-outside-toplevel

        captured_headers: dict[str, str] = {}

        class FakeResponse:
            status_code = 200
            text = "{}"

            def json(self):
                return {"result": "ok"}

        class FakeClient:
            async def post(self, url, json=None, headers=None):  # pylint: disable=redefined-outer-name,unused-argument
                captured_headers.update(headers or {})
                return FakeResponse()

        async def mock_get_http_client():
            return FakeClient()

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)

        # Build a minimal locally-registered agent row.
        agent = MagicMock()
        agent.id = "agent-id-local-loop"
        agent.name = "self-looping-agent"
        agent.endpoint_url = "https://federation.example.com/a2a/self-looping-agent/invoke"
        agent.agent_type = "generic"
        agent.protocol_version = "1.0"
        agent.auth_type = None
        agent.auth_value = None
        agent.auth_query_params = None
        agent.enabled = True
        agent.visibility = "public"
        agent.owner_email = None
        agent.team_id = None
        agent.tags = []
        # UAID fields - set to None to skip UAID validation
        agent.uaid = None
        agent.uaid_native_id = None

        mock_db = MagicMock(spec=Session)
        result = MagicMock()
        result.scalar_one_or_none.return_value = agent.id
        mock_db.execute.return_value = result
        monkeypatch.setattr(a2a_service_module, "get_for_update", lambda db, model, pk: agent)

        await service.invoke_agent(
            db=mock_db,
            agent_name="self-looping-agent",
            parameters={"query": "hi"},
            interaction_type="query",
            hop_count=1,  # inbound claims we're on hop 1
        )

        assert captured_headers.get("X-Contextforge-UAID-Hop") == "2", f"local-agent outbound must stamp hop+1; headers={captured_headers!r}"

    async def test_federation_chain_increments_hop_and_rejects_at_max(self, service, mock_db, monkeypatch):
        """Three-hop chain locks in the stamp-N+1 vs reject-at-max
        off-by-one contract.  Starting at hop 0 (fresh client request)
        with the default limit of 5, each outbound POST should carry
        hop 1, 2, 3, ... until the inbound guard fires.  A regression
        that flips `>=` to `>` or `+1` to `+0` changes the chain length
        and this test catches it."""
        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        uaid = "uaid:aid:CHAIN;uid=0;registry=context-forge;proto=a2a;nativeId=peer.example.com"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ok": True}

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        max_hops = settings.uaid_max_federation_hops

        # Each permitted hop increments exactly once.  A chain with the
        # inbound hop one below the max must still outbound as max-1+1
        # = max, which is what the next receiver reads and rejects on.
        for inbound_hop in range(max_hops):
            mock_client.post.reset_mock()
            await service.invoke_agent(
                db=mock_db,
                agent_name="dummy",
                parameters={},
                interaction_type="query",
                agent_id=uaid,
                hop_count=inbound_hop,
            )
            assert mock_client.post.called
            call_args = mock_client.post.call_args
            sent_headers = call_args.kwargs.get("headers") or {}
            assert sent_headers.get("X-Contextforge-UAID-Hop") == str(inbound_hop + 1), f"hop {inbound_hop} should stamp {inbound_hop + 1} outbound, got: {sent_headers}"

        # At the limit: no outbound call, service raises.
        mock_client.post.reset_mock()
        with pytest.raises(A2AAgentNotFoundError, match="hop limit"):
            await service.invoke_agent(
                db=mock_db,
                agent_name="dummy",
                parameters={},
                interaction_type="query",
                agent_id=uaid,
                hop_count=max_hops,
            )
        assert not mock_client.post.called, "rejected request must not issue any outbound POST"

    async def test_invoke_remote_agent_success(self, service, monkeypatch):
        """Test _invoke_remote_agent with successful response."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        # Mock HTTP client
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "success"}

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )

        assert result == {"result": "success"}

    async def test_invoke_remote_agent_injects_trace_context(self, service, monkeypatch):
        """Cross-gateway forwarding injects the active trace context and keeps hop/auth headers."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "success"}

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        def fake_inject(headers):
            return {**headers, "traceparent": "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"}  # pragma: allowlist secret

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])
        monkeypatch.setattr("mcpgateway.services.a2a_service.inject_trace_context_headers", fake_inject)

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
            hop_count=2,
        )

        assert result == {"result": "success"}
        sent_headers = mock_client.post.call_args.kwargs.get("headers") or {}
        assert sent_headers["traceparent"] == "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"  # pragma: allowlist secret
        assert sent_headers["X-Contextforge-UAID-Hop"] == "3"
        assert sent_headers["Content-Type"] == "application/json"

    async def test_invoke_remote_agent_with_mcp_protocol(self, service, monkeypatch):
        """Test _invoke_remote_agent with MCP protocol."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=mcp;nativeId=mcp.example.com"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "mcp success"}

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )

        assert result == {"result": "mcp success"}
        # Verify MCP endpoint was used. The dialled URL is pinned to the
        # resolved address, so the path is asserted on the URL and the
        # original hostname is asserted on the Host header.
        call_args = mock_client.post.call_args
        assert call_args.args[0].endswith("/mcp/tools/call")
        assert call_args.kwargs["headers"]["Host"] == "mcp.example.com"

    async def test_invoke_remote_agent_http_error(self, service, monkeypatch):
        """Test _invoke_remote_agent with HTTP error."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        with pytest.raises(A2AAgentError, match="Cross-gateway routing failed.*HTTP 500"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_domain_allowlist_check(self, service, monkeypatch):
        """Test _invoke_remote_agent domain allowlist enforcement."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=blocked.example.com"

        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["allowed.com"])

        with pytest.raises(A2AAgentError, match="not allowed.*UAID_ALLOWED_DOMAINS"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_invalid_uaid(self, service):
        """Test _invoke_remote_agent with invalid UAID."""
        with pytest.raises(A2AAgentError, match="Invalid UAID"):
            await service._invoke_remote_agent(
                uaid="invalid-uaid",
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_network_error(self, service, monkeypatch):
        """Test _invoke_remote_agent with network error."""
        # Third-Party
        import httpx

        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_client = MagicMock()
        # Use `httpx.ConnectError` (not a bare `Exception`) — the handler
        # now narrows from `except Exception` to wire-level failures, so
        # we must raise something in the httpx/OSError hierarchy to
        # exercise the wrapping path.
        mock_client.post = AsyncMock(side_effect=httpx.ConnectError("Network error"))

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        with pytest.raises(A2AAgentError, match="Cross-gateway routing failed: An unexpected error occurred"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    @pytest.mark.parametrize(
        "status_code",
        [200, 201, 202, 206],
        ids=["200_ok", "201_created", "202_accepted", "206_partial"],
    )
    @pytest.mark.parametrize(
        "decode_error_cls,decode_error_args",
        [
            # A remote returning HTML (e.g., reverse-proxy error page) with
            # a 2xx status — realistic in production behind misconfigured
            # CDNs that swallow upstream errors.
            (json.JSONDecodeError, ("Expecting value", "<html>502</html>", 0)),
            # A remote advertising UTF-8 Content-Type but returning bytes
            # that httpx can't decode when we touch `.text`.
            (UnicodeDecodeError, ("utf-8", b"\xff\xfe", 0, 1, "invalid start byte")),
        ],
        ids=["json_decode_error", "unicode_decode_error"],
    )
    async def test_invoke_remote_agent_2xx_with_unparseable_body(self, service, monkeypatch, status_code, decode_error_cls, decode_error_args):
        """Any 2xx response with a body that fails to decode must land in
        the dual-sink diagnostic path (not the terse transport-error sink)
        and raise an `A2AAgentError` whose error message reports the
        ACTUAL status code, not a hardcoded "200".  An earlier revision
        misreported non-200 success responses as `"remote returned 200
        with unparseable body"` — this parametrization catches that
        regression across all 2xx status codes the handler accepts.
        """
        # First-Party
        from mcpgateway.services import a2a_service as a2a_service_module

        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_response = MagicMock()
        mock_response.status_code = status_code
        # Non-empty body so the empty-body short-circuit doesn't swallow it.
        mock_response.content = b"<html>502 Bad Gateway</html>"
        mock_response.json.side_effect = decode_error_cls(*decode_error_args)
        mock_response.text = "<html>502 Bad Gateway</html>"

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        # Capture structured_logger.log calls so we can assert the
        # decode path fires the distinct `CrossGatewayDecodeError` event
        # (as opposed to `CrossGatewayHTTPError` on the non-2xx path).
        logged_events = []

        def capture_log(**kwargs):
            logged_events.append(kwargs)

        monkeypatch.setattr(a2a_service_module.structured_logger, "log", capture_log)

        with pytest.raises(A2AAgentError, match=rf"remote returned HTTP {status_code} with unparseable body") as exc_info:
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

        # Cause chain: A2AAgentError `raise ... from decode_error` must
        # attach the original decode exception as `__cause__`, not drop it.
        assert isinstance(exc_info.value.__cause__, decode_error_cls)

        # Structured log must carry the decode-specific error_type so
        # operators can distinguish this class of failure from the
        # generic HTTP error path, and must reference the actual status.
        decode_events = [e for e in logged_events if e.get("error_details", {}).get("error_type") == "CrossGatewayDecodeError"]
        assert len(decode_events) == 1, f"expected exactly one CrossGatewayDecodeError event, got: {logged_events!r}"
        assert str(status_code) in decode_events[0]["error_details"]["error_message"], f"log must cite actual status {status_code}, not hardcoded 200"
        assert decode_events[0]["metadata"]["status_code"] == status_code

    @pytest.mark.parametrize(
        "status_code,description",
        [
            (204, "204 No Content — spec-forbidden from carrying a body"),
            (202, "202 Accepted with empty body (async task acknowledgement)"),
            (200, "200 OK with Content-Length: 0 (null success)"),
        ],
        ids=["204_no_content", "202_accepted_empty", "200_empty_body"],
    )
    async def test_invoke_remote_agent_accepts_empty_body_2xx(self, service, monkeypatch, status_code, description):
        """An empty-body 2xx response must be treated as clean success.

        Without the empty-body short-circuit, `.json()` on `b""` raises
        `JSONDecodeError` and the response would incorrectly land in the
        "2xx with unparseable body" sink.  This regression caught a real
        failure against agents that acknowledge requests with `204 No
        Content` per HTTP spec.
        """
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_response = MagicMock()
        mock_response.status_code = status_code
        # Empty body — the bytes httpx actually exposes on the wire.
        mock_response.content = b""
        # `.json()` and `.text` would normally be reached only after our
        # empty-body short-circuit returns, but set them to realistic
        # failure modes so a future regression that removes the
        # short-circuit surfaces immediately as a test failure.
        mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
        mock_response.text = ""

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )
        # Empty-body 2xx maps to an empty dict — callers receive a
        # success signal with no payload rather than a spurious error.
        assert result == {}, f"{description}: expected empty dict, got {result!r}"

    async def test_invoke_remote_agent_accepts_201_as_success(self, service, monkeypatch):
        """Legitimate 2xx-other responses (201, 202, 204) must flow
        through the success path, not the failure sink.

        Regression guard: a pre-fix `status_code == 200` check turned
        every `201 Created` from an A2A agent into a spurious
        `A2AAgentError`.  The handler now accepts the full 2xx range.
        """
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"id": "task-001", "status": "accepted"}
        mock_response.text = '{"id": "task-001", "status": "accepted"}'

        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )
        assert result == {"id": "task-001", "status": "accepted"}

    # ═══════════════════════════════════════════════════════════════════════════
    # Security: SSRF and Domain Allowlist Bypass Tests
    # ═══════════════════════════════════════════════════════════════════════════

    async def test_invoke_remote_agent_domain_allowlist_bypass_attack(self, service, monkeypatch):
        """Test domain allowlist blocks bypass via suffix matching (e.g., evilallowed.com vs allowed.com)."""
        # Attack: Try to bypass allowlist by using domain that ends with allowed domain
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=evilallowed.com"

        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["allowed.com"])

        with pytest.raises(A2AAgentError, match="not allowed.*not in UAID_ALLOWED_DOMAINS"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_domain_allowlist_subdomain_valid(self, service, monkeypatch):
        """Test domain allowlist accepts valid subdomains (e.g., sub.example.com for example.com)."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=gateway.example.com"

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "success"}
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )

        assert result == {"result": "success"}

    async def test_invoke_remote_agent_domain_allowlist_exact_match(self, service, monkeypatch):
        """Test domain allowlist accepts exact domain match."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=example.com"

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "success"}
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )

        assert result == {"result": "success"}

    async def test_invoke_remote_agent_ssrf_protocol_injection(self, service):
        """Test SSRF protection blocks protocol injection (file://, gopher://, etc.)."""
        # Attack: Inject protocol prefix to access local files or other protocols
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=file:///etc/passwd"

        with pytest.raises(A2AAgentError, match="Invalid UAID or endpoint not allowed.*cannot contain protocol prefix.*SSRF protection"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_ssrf_userinfo_bypass(self, service):
        """Test SSRF protection blocks user-info bypass (evil@127.0.0.1)."""
        # Attack: Use @ to bypass hostname validation and route to internal IP
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=evil.com@127.0.0.1"

        with pytest.raises(A2AAgentError, match="Invalid UAID or endpoint not allowed.*cannot contain @ character.*SSRF protection"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    @pytest.mark.parametrize(
        "native_id,attack_name",
        [
            ("example.com/admin", "path"),
            ("example.com?token=stolen", "query"),
            ("example.com#fragment", "fragment"),
        ],
    )
    async def test_invoke_remote_agent_ssrf_path_query_fragment_rejection(self, service, native_id, attack_name):
        """SSRF protection blocks path, query, and fragment injection.

        The implementation rejects all three characters together (`/`,
        `?`, `#`) so a regression that splits the check into three
        separate `if` statements and drops one of them would only be
        caught if we parametrize across all three.  Without this test
        a path-only regression test would miss `?token=` and `#frag`
        smuggling.
        """
        uaid = f"uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId={native_id}"

        with pytest.raises(A2AAgentError, match=r"Invalid UAID or endpoint not allowed.*cannot contain path/query/fragment components.*SSRF protection"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_ssrf_internal_ip_empty_allowlist(self, service, monkeypatch):
        """Test internal IP routing is blocked when allowlist is empty (fail-closed)."""
        # When UAID_ALLOWED_DOMAINS is empty, all cross-gateway routing is blocked
        # This is fail-closed behavior - operators must explicitly configure allowlist
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=127.0.0.1"

        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", [])  # Empty allowlist

        # With empty allowlist, the call is blocked (fail-closed behavior)
        with pytest.raises(A2AAgentError, match="UAID_ALLOWED_DOMAINS is empty"):
            await service._invoke_remote_agent(
                uaid=uaid,
                parameters={"test": "data"},
                interaction_type="request",
            )

    async def test_invoke_remote_agent_ssrf_internal_ip_blocked_by_allowlist(self, service):
        """Test internal IP routing is blocked when allowlist is configured (safe behavior)."""
        # When UAID_ALLOWED_DOMAINS is configured, internal IPs should be blocked
        # by the allowlist validation (they won't match any allowed domain)
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=127.0.0.1"

        # Configure allowlist with only trusted domains
        # First-Party
        from mcpgateway.config import settings

        original_domains = settings.uaid_allowed_domains
        try:
            settings.uaid_allowed_domains = ["trusted.example.com", "gateway.example.org"]

            # The call should be rejected because 127.0.0.1 is not in allowlist
            with pytest.raises(A2AAgentError, match="not in UAID_ALLOWED_DOMAINS"):
                await service._invoke_remote_agent(
                    uaid=uaid,
                    parameters={"test": "data"},
                    interaction_type="request",
                )
        finally:
            # Restore original setting
            settings.uaid_allowed_domains = original_domains

    async def test_invoke_remote_agent_port_allowed(self, service, monkeypatch):
        """Test legitimate custom ports are allowed (gateway.example.com:8443)."""
        uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=gateway.example.com:8443"

        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"result": "success"}
        mock_client.post = AsyncMock(return_value=mock_response)

        async def mock_get_http_client():
            return mock_client

        monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
        monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

        result = await service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )

        assert result == {"result": "success"}
        # Verify URL was constructed with port. The dialled URL is pinned to
        # the resolved address, so the port is asserted on the URL and the
        # original hostname:port is asserted on the Host header.
        call_args = mock_client.post.call_args
        assert call_args.args[0].endswith(":8443/a2a/invoke")
        assert call_args.kwargs["headers"]["Host"] == "gateway.example.com:8443"


# Module-level fixtures for cross-gateway routing tests
@pytest.fixture
def module_service():
    """Create A2A agent service instance for module-level tests."""
    return A2AAgentService()


@pytest.fixture
def module_mock_db():
    """Create mock database session for module-level tests."""
    db = MagicMock(spec=Session)
    # Set up query mock to return empty results by default
    mock_query = MagicMock()
    mock_query.filter.return_value = mock_query
    mock_query.first.return_value = None
    mock_query.all.return_value = []
    db.query.return_value = mock_query
    db.execute.return_value.scalar_one_or_none.return_value = None
    db.commit = MagicMock()
    db.add = MagicMock()
    return db


# Test 1: Cross-Gateway HTTP Error Handling
async def test_invoke_agent_cross_gateway_routing_http_error(module_service, module_mock_db, monkeypatch):
    """Test cross-gateway routing handles HTTP errors gracefully."""
    # First-Party
    from mcpgateway.services.a2a_service import A2AAgentError

    # Covers lines 1839, 1861: error handling in _invoke_remote_agent

    def mock_extract_routing(*args, **kwargs):
        return {"protocol": "a2a", "endpoint": "remote.example.com", "registry": "test"}

    monkeypatch.setattr("mcpgateway.utils.uaid.extract_routing_info", mock_extract_routing)

    # Allow all domains (empty list means no restrictions)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

    # Mock HTTP client to return 500 error.  The service now reads
    # `.text` for the (redacted, operator-only) error log body, so the
    # mock must expose it alongside `.json()`.
    async def mock_post(*args, **kwargs):
        class MockResponse:
            status_code = 500
            text = '{"error": "Internal server error"}'

            def json(self):
                return {"error": "Internal server error"}

        return MockResponse()

    mock_client = type("obj", (object,), {"post": mock_post})()

    async def mock_get_client():
        return mock_client

    monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_client)

    uaid = "uaid:aid:hash;uid=0;registry=test;proto=a2a;nativeId=remote.example.com"

    with pytest.raises(A2AAgentError, match="Cross-gateway routing failed"):
        await module_service.invoke_agent(db=module_mock_db, agent_name="test", agent_id=uaid, parameters={"query": "test"})


# Test 2: Disallowed Domain Rejection
async def test_invoke_agent_uaid_disallowed_domain(module_service, module_mock_db, monkeypatch):
    """Test cross-gateway routing rejects disallowed domains."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services.a2a_service import A2AAgentError

    # Override the global mock to test allowlist validation
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allow_all_domains", False)
    monkeypatch.setattr(settings, "uaid_allowed_domains", ["trusted.com"])

    def mock_extract_routing(*args, **kwargs):
        return {"protocol": "a2a", "endpoint": "untrusted.example.com", "registry": "test"}

    monkeypatch.setattr("mcpgateway.utils.uaid.extract_routing_info", mock_extract_routing)

    uaid = "uaid:aid:hash;uid=0;registry=test;proto=a2a;nativeId=untrusted.example.com"

    with pytest.raises(A2AAgentError, match="endpoint not allowed.*not in UAID_ALLOWED_DOMAINS"):
        await module_service.invoke_agent(db=module_mock_db, agent_name="test", agent_id=uaid, parameters={"query": "test"})


# Test 3: Team Access Control
async def test_invoke_agent_access_denied_by_team(module_service, module_mock_db):
    """Test agent invocation respects team visibility."""
    # First-Party
    from mcpgateway.db import A2AAgent as DbA2AAgent
    from mcpgateway.services.a2a_service import A2AAgentNotFoundError

    # Covers lines 1566, 1578: access check edge cases
    # Create team-scoped agent
    agent = DbA2AAgent(id="test-agent-id", name="team-agent", endpoint_url="https://example.com", visibility="team", team_id="team-123", enabled=True)
    module_mock_db.add(agent)
    module_mock_db.commit()

    # Invoke with different team (should fail with 404, not 403)
    with pytest.raises(A2AAgentNotFoundError):
        await module_service.invoke_agent(db=module_mock_db, agent_name="team-agent", parameters={"query": "test"}, token_teams=["different-team"])  # Wrong team


async def test_invoke_agent_by_id_not_found(module_service, module_mock_db):
    """Test invoking agent by ID when get_for_update returns None (covers line 1566)."""
    # Standard
    from unittest.mock import patch

    # First-Party
    from mcpgateway.services.a2a_service import A2AAgentNotFoundError

    # Mock get_for_update to return None
    with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get_for_update:
        mock_get_for_update.return_value = None

        # Should raise A2AAgentNotFoundError
        with pytest.raises(A2AAgentNotFoundError, match="A2A Agent not found"):
            await module_service.invoke_agent(
                db=module_mock_db,
                agent_name="",  # Empty name when using agent_id
                parameters={"query": "test"},
                agent_id="non-existent-id",  # Use agent_id not agent_name
            )


async def test_invoke_agent_by_id_access_denied(module_service, module_mock_db):
    """Test invoking agent by ID with access denied (covers line 1578)."""
    # Standard
    from unittest.mock import patch

    # First-Party
    from mcpgateway.db import A2AAgent as DbA2AAgent
    from mcpgateway.services.a2a_service import A2AAgentNotFoundError

    # Create team-scoped agent
    agent = DbA2AAgent(id="test-agent-id", name="team-agent", endpoint_url="https://example.com", visibility="team", team_id="team-123", enabled=True)

    # Mock get_for_update to return the agent
    with patch("mcpgateway.services.a2a_service.get_for_update") as mock_get_for_update:
        mock_get_for_update.return_value = agent

        # Invoke by ID (not name) with wrong team - should hit line 1578
        with pytest.raises(A2AAgentNotFoundError, match="A2A Agent not found"):
            await module_service.invoke_agent(
                db=module_mock_db,
                agent_name="",  # Empty name when using agent_id
                parameters={"query": "test"},
                agent_id="test-agent-id",  # Use agent_id not agent_name
                token_teams=["different-team"],  # Wrong team
            )


async def test_invoke_remote_agent_unsupported_protocol(module_service, monkeypatch):
    """Test _invoke_remote_agent with unsupported protocol (covers line 1839)."""
    # First-Party
    from mcpgateway.services.a2a_service import A2AAgentError

    # UAID with unsupported protocol
    uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=grpc;nativeId=grpc.example.com"

    # Mock settings
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

    # Should raise A2AAgentError (ValueError is caught and re-raised)
    with pytest.raises(A2AAgentError, match="Invalid UAID or endpoint not allowed"):
        await module_service._invoke_remote_agent(
            uaid=uaid,
            parameters={"test": "data"},
            interaction_type="request",
        )


async def test_invoke_remote_agent_no_correlation_id(module_service, monkeypatch):
    """Test _invoke_remote_agent when correlation_id is None (covers line 1892-1893)."""
    uaid = "uaid:aid:9BjK3mP7xQv;uid=0;registry=context-forge;proto=a2a;nativeId=agent.example.com"

    # Mock HTTP client
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"result": "success"}

    mock_client = MagicMock()
    mock_client.post = AsyncMock(return_value=mock_response)

    async def mock_get_http_client():
        return mock_client

    monkeypatch.setattr("mcpgateway.services.http_client_service.get_http_client", mock_get_http_client)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])
    # Mock get_correlation_id to return None
    monkeypatch.setattr("mcpgateway.services.a2a_service.get_correlation_id", lambda: None)

    result = await module_service._invoke_remote_agent(
        uaid=uaid,
        parameters={"test": "data"},
        interaction_type="request",
    )

    assert result == {"result": "success"}
    # Verify that X-Correlation-ID was NOT added to headers
    call_args = mock_client.post.call_args
    headers = call_args.kwargs.get("headers", {})
    assert "X-Correlation-ID" not in headers


class TestListAgentsForUserTypeValidation:
    """Test suite for list_agents_for_user email type validation (issue #4670)."""

    @pytest.fixture
    def service(self):
        """Create A2A agent service instance."""
        return A2AAgentService()

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        db = MagicMock(spec=Session)
        # Mock the execute chain for query results
        db.execute.return_value.scalars.return_value.all.return_value = []
        return db

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_string_email(self, service, mock_db):
        """Test that string email is handled correctly (legacy path)."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            result = await service.list_agents_for_user(db=mock_db, user_info="user@example.com", team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should call get_user_teams with the string email
            mock_team_service.return_value.get_user_teams.assert_called_once_with("user@example.com")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_dict_valid_email(self, service, mock_db):
        """Test that dict with valid string email is handled correctly."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            user_dict = {"email": "admin@example.com", "full_name": "Admin User", "is_admin": True}

            result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should extract email string and call get_user_teams
            mock_team_service.return_value.get_user_teams.assert_called_once_with("admin@example.com")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_dict_email_value(self, service, mock_db, caplog):
        """Test that dict with nested dict email triggers warning and uses empty string (issue #4670)."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            # Simulate the bug: email key contains a dict instead of string
            user_dict = {"email": {"nested": "dict", "value": "admin@example.com"}, "full_name": "Admin User", "is_admin": True}

            with caplog.at_level("WARNING"):
                result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should log warning about non-string type
            assert any("user_info['email'] is non-string type dict" in record.message for record in caplog.records)

            # Should call get_user_teams with empty string (public-only access)
            mock_team_service.return_value.get_user_teams.assert_called_once_with("")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_list_email_value(self, service, mock_db, caplog):
        """Test that dict with list email triggers warning and uses empty string."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            # Email key contains a list instead of string
            user_dict = {"email": ["admin@example.com", "backup@example.com"], "full_name": "Admin User"}

            with caplog.at_level("WARNING"):
                result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should log warning about non-string type
            assert any("user_info['email'] is non-string type list" in record.message for record in caplog.records)

            # Should call get_user_teams with empty string
            mock_team_service.return_value.get_user_teams.assert_called_once_with("")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_none_email_value(self, service, mock_db):
        """Test that dict with None email uses empty string (no warning needed)."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            user_dict = {"email": None, "full_name": "Anonymous User"}

            result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should call get_user_teams with empty string (None is not a string)
            # Note: None.get() would fail, but user_dict.get("email") returns None,
            # which is then checked by isinstance(email_value, str) and fails
            mock_team_service.return_value.get_user_teams.assert_called_once_with("")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_missing_email_key(self, service, mock_db):
        """Test that dict without email key uses empty string."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            user_dict = {"full_name": "User Without Email", "is_admin": False}

            result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should call get_user_teams with empty string (default from .get())
            mock_team_service.return_value.get_user_teams.assert_called_once_with("")
            assert result == []

    @pytest.mark.asyncio
    async def test_list_agents_for_user_with_integer_email_value(self, service, mock_db, caplog):
        """Test that dict with integer email triggers warning."""
        with patch("mcpgateway.services.a2a_service.TeamManagementService") as mock_team_service:
            mock_team_service.return_value.get_user_teams = AsyncMock(return_value=[])

            user_dict = {"email": 12345, "full_name": "User With Integer Email"}

            with caplog.at_level("WARNING"):
                result = await service.list_agents_for_user(db=mock_db, user_info=user_dict, team_id=None, visibility=None, include_inactive=False, skip=0, limit=100)

            # Should log warning about non-string type
            assert any("user_info['email'] is non-string type int" in record.message for record in caplog.records)

            # Should call get_user_teams with empty string
            mock_team_service.return_value.get_user_teams.assert_called_once_with("")
            assert result == []


class TestFollowUpMessageDeclaresTheSensitiveInputExtension:
    """The gateway builds the follow-up message, so it declares the extension that the marked parts use (#7906)."""

    task = {"id": "t1", "contextId": "ctx-1"}

    def test_a_marked_part_adds_the_uri_to_extensions_of_the_message(self):
        message = {"parts": [{"text": "secret", "metadata": {SENSITIVE_INPUT_EXTENSION_URI: {"sensitive": True}}}], "extensions": ["urn:other"]}

        follow_up = A2AAgentService._bind_follow_up_message(self.task, "t1", message)  # pylint: disable=protected-access

        assert follow_up["extensions"] == ["urn:other", SENSITIVE_INPUT_EXTENSION_URI]
        assert (follow_up["taskId"], follow_up["contextId"], follow_up["role"]) == ("t1", "ctx-1", "user")

    def test_a_message_without_a_mark_gets_no_extensions(self):
        follow_up = A2AAgentService._bind_follow_up_message(self.task, "t1", {"parts": [{"text": "hello"}]})  # pylint: disable=protected-access

        assert "extensions" not in follow_up
