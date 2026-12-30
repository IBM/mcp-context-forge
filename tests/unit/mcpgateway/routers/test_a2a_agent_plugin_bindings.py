# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_a2a_agent_plugin_bindings.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the A2A agent plugin bindings router.

Tests cover:
    - POST / (upsert): success, validation errors
    - GET / (list all): scoped reads and empty responses
    - GET /{team_id}: filtered list, empty, and deny-path behavior
    - DELETE /{binding_id}: success, not found, forbidden (non-admin foreign team)
    - DELETE / (by reference): non-admin scoped to own teams
"""

# Standard
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
from fastapi import HTTPException
import pytest
from pydantic import ValidationError

# First-Party
from mcpgateway.routers.a2a_agent_plugin_bindings import (
    delete_a2a_agent_plugin_binding,
    delete_a2a_agent_plugin_bindings_by_reference,
    list_a2a_agent_plugin_bindings,
    list_a2a_agent_plugin_bindings_for_team,
    upsert_a2a_agent_plugin_binding,
)
from mcpgateway.schemas import (
    A2AAgentPluginBindingListResponse,
    A2AAgentPluginBindingMode,
    A2AAgentPluginBindingRequest,
    A2AAgentPluginBindingResponse,
)

# Local
from tests.utils.rbac_mocks import patch_rbac_decorators, restore_rbac_decorators


@pytest.fixture
def db_session() -> MagicMock:
    """Mock database session for router unit tests."""
    return MagicMock()


@pytest.fixture
def user_ctx(db_session: MagicMock) -> dict[str, Any]:
    return {
        "email": "admin@example.com",
        "full_name": "Admin User",
        "is_admin": True,
        "token_teams": None,
        "db": db_session,
        "permissions": ["tools.manage_plugins", "tools.read"],
    }


def _make_request(
    agent_name: str = "agent_x",
    plugin_id: str = "OutputLengthGuardPlugin",
    mode: str = "enforce",
    priority: int = 50,
    config: dict[str, Any] | None = None,
    on_error: str | None = None,
) -> A2AAgentPluginBindingRequest:
    return A2AAgentPluginBindingRequest(
        agent_name=agent_name,
        plugin_id=plugin_id,
        mode=mode,
        priority=priority,
        config=config or {"enabled": True},
        on_error=on_error,
    )


class TestA2AAgentPluginBindingsRouter:
    @pytest.fixture(autouse=True)
    def setup_rbac_mocks(self) -> Any:
        originals = patch_rbac_decorators()
        with patch("mcpgateway.middleware.rbac.check_permission_inline", new_callable=AsyncMock, return_value=True):
            yield
        restore_rbac_decorators(originals)

    # ------------------------------------------------------------------
    # POST / — upsert
    # ------------------------------------------------------------------

    def _make_binding_response(
        self,
        *,
        binding_id: str = "binding-1",
        team_id: str = "team-a",
        agent_name: str = "agent_x",
        plugin_id: str = "OutputLengthGuardPlugin",
        mode: str = "enforce",
        priority: int = 50,
        config: dict[str, Any] | None = None,
        created_by: str = "admin@example.com",
        updated_by: str = "admin@example.com",
        binding_reference_id: str | None = None,
    ) -> A2AAgentPluginBindingResponse:
        now = datetime.now(timezone.utc)
        return A2AAgentPluginBindingResponse(
            id=binding_id,
            team_id=team_id,
            agent_name=agent_name,
            plugin_id=plugin_id,
            mode=mode,
            priority=priority,
            config=config or {"enabled": True},
            on_error=None,
            binding_reference_id=binding_reference_id,
            created_at=now,
            created_by=created_by,
            updated_at=now,
            updated_by=updated_by,
        )

    @pytest.mark.asyncio
    async def test_upsert_success(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        request = _make_request()
        expected = self._make_binding_response()
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ) as mock_invalidate,
        ):
            mock_service.upsert_binding.return_value = expected

            result = await upsert_a2a_agent_plugin_binding(
                request=request,
                current_user_ctx=user_ctx,
                db=db_session,
                team_id="team-a",
            )

        assert isinstance(result, A2AAgentPluginBindingResponse)
        assert result.team_id == "team-a"
        assert result.agent_name == "agent_x"
        assert result.plugin_id == "OutputLengthGuardPlugin"
        assert result.mode == "enforce"
        assert result.priority == 50
        assert result.created_by == "admin@example.com"
        mock_service.upsert_binding.assert_called_once()
        db_session.commit.assert_called_once()
        mock_invalidate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upsert_idempotent_update(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        request = _make_request()
        first = self._make_binding_response(mode="enforce", priority=50, config={"enabled": True})
        second = self._make_binding_response(mode="permissive", priority=99, config={"enabled": True, "max_chars": 500})

        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ),
        ):
            mock_service.upsert_binding.side_effect = [first, second]

            result1 = await upsert_a2a_agent_plugin_binding(
                request=request,
                current_user_ctx=user_ctx,
                db=db_session,
                team_id="team-a",
            )
            request2 = _make_request(mode="permissive", priority=99, config={"enabled": True, "max_chars": 500})
            result2 = await upsert_a2a_agent_plugin_binding(
                request=request2,
                current_user_ctx=user_ctx,
                db=db_session,
                team_id="team-a",
            )

        assert result2.id == result1.id
        assert result2.mode == "permissive"
        assert result2.priority == 99
        assert result2.config["max_chars"] == 500

    @pytest.mark.asyncio
    async def test_upsert_wildcard_agent(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        request = _make_request(agent_name="*", plugin_id="RateLimiterPlugin")
        expected = self._make_binding_response(agent_name="*", plugin_id="RateLimiterPlugin")
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ),
        ):
            mock_service.upsert_binding.return_value = expected

            result = await upsert_a2a_agent_plugin_binding(
                request=request,
                current_user_ctx=user_ctx,
                db=db_session,
                team_id="team-a",
            )
        assert result.agent_name == "*"

    @pytest.mark.asyncio
    async def test_upsert_forbidden_team(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        non_admin_ctx = {**user_ctx, "is_admin": False, "token_teams": {"team-b"}}
        request = _make_request()
        # Third-Party

        with pytest.raises(HTTPException) as exc:
            await upsert_a2a_agent_plugin_binding(
                request=request,
                current_user_ctx=non_admin_ctx,
                db=db_session,
                team_id="team-a",
            )
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_upsert_value_error(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        """ValueError from the service is converted to HTTP 400."""
        # Third-Party

        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import _service

        with patch.object(_service, "upsert_binding", side_effect=ValueError("invalid config")):
            with pytest.raises(HTTPException) as exc:
                await upsert_a2a_agent_plugin_binding(
                    request=_make_request(config={"invalid": object()}),
                    current_user_ctx=user_ctx,
                    db=db_session,
                    team_id="team-a",
                )
        assert exc.value.status_code == 400

    def test_request_schema_rejects_unknown_mode(self) -> None:
        """An unknown mode such as report is rejected at schema validation (#7590)."""
        # Third-Party
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            _make_request(mode="report")
        assert "mode" in str(exc.value).lower()

    def test_request_schema_accepts_permissive_mode(self) -> None:
        """Mapped modes such as permissive are accepted by the request schema."""
        request = _make_request(mode="permissive")
        assert request.mode == "permissive"

    @pytest.mark.parametrize("mode", list(A2AAgentPluginBindingMode))
    def test_request_schema_accepts_all_mapped_modes(self, mode: A2AAgentPluginBindingMode) -> None:
        """Every A2AAgentPluginBindingMode value is accepted."""
        request = _make_request(mode=mode)
        assert request.mode == mode

    @pytest.mark.parametrize("mode", ["sequential", "concurrent", "transform", "audit", "fire_and_forget"])
    def test_request_schema_rejects_unmapped_plugin_modes(self, mode: str) -> None:
        """Unmapped PluginBindingMode values are rejected so they cannot be stored with mode=None."""
        # Third-Party
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            _make_request(mode=mode)
        assert "mode" in str(exc.value).lower()

    def test_request_schema_rejects_unknown_on_error(self) -> None:
        """on_error values outside fail/ignore/disable are rejected."""
        # Third-Party
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            _make_request(on_error="skip")

    @pytest.mark.parametrize("on_error", ["fail", "ignore", "disable", None])
    def test_request_schema_accepts_on_error_values(self, on_error: str | None) -> None:
        """The three on_error literals and None are accepted."""
        request = _make_request(on_error=on_error)
        assert request.on_error == on_error

    @pytest.mark.parametrize("priority", [0, 1001])
    def test_request_schema_rejects_out_of_range_priority(self, priority: int) -> None:
        """Priority outside 1-1000 is rejected."""
        # Third-Party
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            _make_request(priority=priority)

    @pytest.mark.parametrize("priority", [1, 1000])
    def test_request_schema_accepts_priority_bounds(self, priority: int) -> None:
        """Priority 1 and 1000 are accepted."""
        request = _make_request(priority=priority)
        assert request.priority == priority

    def _http_client(self, user_ctx: dict[str, Any], db_session: MagicMock):
        """Minimal app that exposes the bindings router over HTTP."""
        # Third-Party
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        # First-Party
        from mcpgateway.db import get_db
        from mcpgateway.middleware.rbac import get_current_user_with_permissions
        from mcpgateway.routers.a2a_agent_plugin_bindings import router

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = lambda: db_session
        app.dependency_overrides[get_current_user_with_permissions] = lambda: user_ctx
        return TestClient(app)

    def _real_db_session(self):
        """In-memory SQLite session so HTTP tests can assert stored rows."""
        # Third-Party
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        # First-Party
        from mcpgateway.db import Base

        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
        return engine, session

    def test_post_unknown_plugin_id_returns_400(self, user_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        """POST with a real service and patched catalog rejects an unknown plugin_id and stores no row."""
        # First-Party
        from mcpgateway.services.a2a_agent_plugin_binding_service import A2AAgentPluginBindingService

        engine, session = self._real_db_session()
        try:
            user_ctx = {**user_ctx, "db": session}
            monkeypatch.setattr(
                "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
                lambda: {"OutputLengthGuardPlugin"},
            )
            client = self._http_client(user_ctx, session)
            response = client.post(
                "/v1/a2a-agents/plugin-bindings/",
                params={"team_id": "team-a"},
                json={
                    "agent_name": "agent_x",
                    "plugin_id": "NotALoadedPlugin",
                    "mode": "enforce",
                    "priority": 50,
                    "config": {"enabled": True},
                },
            )
            assert response.status_code == 400
            assert "Unknown plugin_id" in response.json()["detail"]
            bindings, total = A2AAgentPluginBindingService().list_bindings(session, team_id="team-a")
            assert bindings == []
            assert total == 0
        finally:
            session.close()
            engine.dispose()

    @pytest.mark.parametrize(
        "payload_overrides, field",
        [
            ({"mode": "report"}, "mode"),
            ({"mode": "sequential"}, "mode"),
            ({"priority": 0}, "priority"),
            ({"priority": 1001}, "priority"),
            ({"on_error": "skip"}, "on_error"),
        ],
    )
    def test_post_invalid_field_returns_422(
        self,
        user_ctx: dict[str, Any],
        db_session: MagicMock,
        payload_overrides: dict[str, Any],
        field: str,
    ) -> None:
        """Invalid mode, priority, or on_error return 422 naming the field and do not call upsert."""
        client = self._http_client(user_ctx, db_session)
        payload = {
            "agent_name": "agent_x",
            "plugin_id": "OutputLengthGuardPlugin",
            "mode": "enforce",
            "priority": 50,
            "config": {"enabled": True},
        }
        payload.update(payload_overrides)
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            response = client.post(
                "/v1/a2a-agents/plugin-bindings/",
                params={"team_id": "team-a"},
                json=payload,
            )
        assert response.status_code == 422
        loc = response.json()["detail"][0]["loc"]
        assert field in loc
        mock_service.upsert_binding.assert_not_called()

    # ------------------------------------------------------------------
    # GET / — list all
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_list_all_empty(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            result = await list_a2a_agent_plugin_bindings(
                current_user_ctx=user_ctx,
                db=db_session,
            )

        assert isinstance(result, A2AAgentPluginBindingListResponse)
        assert result.total == 0
        assert result.bindings == []
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id=None,
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams=None,
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_all_scopes_non_admin_to_allowed_teams(self, db_session: MagicMock) -> None:
        non_admin_ctx = {
            "email": "member@example.com",
            "full_name": "Member User",
            "is_admin": False,
            "token_teams": ["team-a"],
            "db": db_session,
            "permissions": ["tools.read"],
        }
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            result = await list_a2a_agent_plugin_bindings(
                current_user_ctx=non_admin_ctx,
                db=db_session,
            )

        assert result.total == 0
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id=None,
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams={"team-a"},
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_all_filtered_by_reference(self, user_ctx, db_session):
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 1)

            result = await list_a2a_agent_plugin_bindings(
                current_user_ctx=user_ctx,
                db=db_session,
                binding_reference_id="ref-001",
            )

        assert result.total == 1
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id=None,
            binding_reference_id="ref-001",
            limit=100,
            offset=0,
            allowed_teams=None,
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_all_filtered_by_agent_name(self, user_ctx, db_session):
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            await list_a2a_agent_plugin_bindings(current_user_ctx=user_ctx, db=db_session, agent_name="agent-x")

        assert mock_service.list_bindings.call_args.kwargs["agent_name"] == "agent-x"

    @pytest.mark.asyncio
    async def test_list_by_team_filtered_by_agent_name(self, user_ctx, db_session):
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            await list_a2a_agent_plugin_bindings_for_team("team-a", current_user_ctx=user_ctx, db=db_session, agent_name="agent-x")

        assert mock_service.list_bindings.call_args.kwargs["agent_name"] == "agent-x"

    # ------------------------------------------------------------------
    # GET /{team_id} — list by team
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_list_by_team(self, user_ctx, db_session):
        expected = self._make_binding_response(agent_name="agent_team-a")
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([expected], 1)

            result = await list_a2a_agent_plugin_bindings_for_team(
                team_id="team-a",
                current_user_ctx=user_ctx,
                db=db_session,
            )

        assert result.total == 1
        assert result.bindings[0].team_id == "team-a"
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id="team-a",
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams=None,
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_by_team_empty(self, user_ctx, db_session):
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            result = await list_a2a_agent_plugin_bindings_for_team(
                team_id="team-nonexistent",
                current_user_ctx=user_ctx,
                db=db_session,
            )

        assert result.total == 0
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id="team-nonexistent",
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams=None,
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_by_team_non_member_returns_empty_via_scoping(self, db_session):
        non_admin_ctx = {
            "email": "member@example.com",
            "full_name": "Member User",
            "is_admin": False,
            "token_teams": ["team-a"],
            "db": db_session,
            "permissions": ["tools.read"],
        }
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            result = await list_a2a_agent_plugin_bindings_for_team(
                team_id="team-b",
                current_user_ctx=non_admin_ctx,
                db=db_session,
            )

        assert result.total == 0
        assert result.bindings == []
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id="team-b",
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams={"team-a"},
            agent_name=None,
        )

    @pytest.mark.asyncio
    async def test_list_by_team_admin_with_empty_token_teams_returns_empty_scoped_result(self, db_session):
        admin_ctx = {
            "email": "admin@example.com",
            "full_name": "Admin User",
            "is_admin": True,
            "token_teams": [],
            "db": db_session,
            "permissions": ["tools.read"],
        }
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            mock_service.list_bindings.return_value = ([], 0)

            result = await list_a2a_agent_plugin_bindings_for_team(
                team_id="team-a",
                current_user_ctx=admin_ctx,
                db=db_session,
            )

        assert result.total == 0
        assert result.bindings == []
        mock_service.list_bindings.assert_called_once_with(
            db_session,
            team_id="team-a",
            binding_reference_id=None,
            limit=100,
            offset=0,
            allowed_teams=set(),
            agent_name=None,
        )

    # ------------------------------------------------------------------
    # DELETE /{binding_id} — delete by UUID
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_delete_by_id_success(self, user_ctx, db_session):
        created = self._make_binding_response()
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ) as mock_invalidate,
        ):
            mock_service.delete_binding.return_value = created

            deleted = await delete_a2a_agent_plugin_binding(
                binding_id=created.id,
                current_user_ctx=user_ctx,
                db=db_session,
            )

        assert isinstance(deleted, A2AAgentPluginBindingResponse)
        assert deleted.id == created.id
        mock_service.delete_binding.assert_called_once_with(db_session, created.id, allowed_teams=None)
        db_session.commit.assert_called_once()
        mock_invalidate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_by_id_not_found(self, user_ctx, db_session):
        # Third-Party

        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            # First-Party
            from mcpgateway.services.a2a_agent_plugin_binding_service import A2AAgentPluginBindingNotFoundError

            mock_service.delete_binding.side_effect = A2AAgentPluginBindingNotFoundError("not found")
            with pytest.raises(HTTPException) as exc:
                await delete_a2a_agent_plugin_binding(
                    binding_id="nonexistent",
                    current_user_ctx=user_ctx,
                    db=db_session,
                )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_by_id_forbidden_non_admin(self, user_ctx, db_session):
        # Third-Party

        user_ctx_b = {**user_ctx, "is_admin": False, "token_teams": {"team-b"}}
        with patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service:
            # First-Party
            from mcpgateway.services.a2a_agent_plugin_binding_service import A2AAgentPluginBindingForbiddenError

            mock_service.delete_binding.side_effect = A2AAgentPluginBindingForbiddenError("forbidden")
            with pytest.raises(HTTPException) as exc:
                await delete_a2a_agent_plugin_binding(
                    binding_id="binding-1",
                    current_user_ctx=user_ctx_b,
                    db=db_session,
                )
        assert exc.value.status_code == 403

    # ------------------------------------------------------------------
    # DELETE / — delete by external reference ID
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_delete_by_reference_success(self, user_ctx, db_session):
        deleted_binding = self._make_binding_response(binding_reference_id="ref-001")
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ) as mock_invalidate,
        ):
            mock_service.delete_bindings_by_reference.return_value = [deleted_binding]

            deleted = await delete_a2a_agent_plugin_bindings_by_reference(
                binding_reference_id="ref-001",
                current_user_ctx=user_ctx,
                db=db_session,
            )

        assert isinstance(deleted, A2AAgentPluginBindingListResponse)
        assert deleted.total == 1
        assert deleted.bindings[0].agent_name == "agent_x"
        mock_service.delete_bindings_by_reference.assert_called_once_with(db_session, "ref-001", allowed_teams=None)
        db_session.commit.assert_called_once()
        mock_invalidate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_by_reference_scoped_to_team(self, user_ctx, db_session):
        deleted_binding = self._make_binding_response(team_id="team-a", binding_reference_id="ref-001")
        user_ctx_a = {**user_ctx, "is_admin": False, "token_teams": {"team-a"}}
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch(
                "mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast",
                new_callable=AsyncMock,
            ),
        ):
            mock_service.delete_bindings_by_reference.return_value = [deleted_binding]

            deleted = await delete_a2a_agent_plugin_bindings_by_reference(
                binding_reference_id="ref-001",
                current_user_ctx=user_ctx_a,
                db=db_session,
            )

        assert deleted.total == 1
        assert deleted.bindings[0].team_id == "team-a"
        mock_service.delete_bindings_by_reference.assert_called_once_with(db_session, "ref-001", allowed_teams={"team-a"})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["upsert", "delete"])
    async def test_member_without_management_permission_cannot_mutate(self, operation, user_ctx, db_session):
        """A visible team requires its own plugin management grant."""
        # Third-Party
        from fastapi import HTTPException

        member = {**user_ctx, "is_admin": False, "token_teams": ["team-a", "unrelated-team"]}
        db_session.get.return_value = self._make_binding_response(team_id="team-a")
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.get_authorized_teams", new_callable=AsyncMock, return_value=set()) as check,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as service,
        ):
            with pytest.raises(HTTPException) as exc:
                if operation == "upsert":
                    await upsert_a2a_agent_plugin_binding(request=_make_request(), team_id="team-a", current_user_ctx=member, db=db_session)
                else:
                    await delete_a2a_agent_plugin_binding(binding_id="binding-1", current_user_ctx=member, db=db_session)
        assert exc.value.status_code == 403
        check.assert_awaited_once()
        assert check.await_args.kwargs["candidate_teams"] == {"team-a"}
        service.upsert_binding.assert_not_called()
        service.delete_binding.assert_not_called()
        db_session.commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_reference_deletion_checks_each_visible_team(self, db_session):
        """Reference deletion excludes teams without a management grant."""
        member = {"email": "member@example.com", "is_admin": False, "token_teams": ["team-a", "team-b"], "team_id": "team-a"}
        with (
            patch("mcpgateway.middleware.rbac.check_permission_inline", new_callable=AsyncMock, side_effect=lambda *args, **kwargs: kwargs["team_id"] == "team-a"),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as service,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock),
        ):
            service.delete_bindings_by_reference.return_value = []
            result = await delete_a2a_agent_plugin_bindings_by_reference(binding_reference_id="shared-reference", current_user_ctx=member, db=db_session)
        service.delete_bindings_by_reference.assert_called_once_with(db_session, "shared-reference", allowed_teams={"team-a"})
        assert result.total == 0

    @pytest.mark.asyncio
    async def test_upsert_forwards_reference_id(self, user_ctx, db_session):
        """A2A POST preserves the reference ID for later filtering and deletion."""
        request = _make_request().model_copy(update={"binding_reference_id": "external-ref"})
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as service,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock),
        ):
            service.upsert_binding.return_value = self._make_binding_response(binding_reference_id="external-ref")
            result = await upsert_a2a_agent_plugin_binding(request=request, team_id="team-a", current_user_ctx=user_ctx, db=db_session)
        assert result.binding_reference_id == "external-ref"
        assert service.upsert_binding.call_args.kwargs["binding_reference_id"] == "external-ref"


class TestInvalidateAndBroadcast:
    """Eviction targets agent contexts only."""

    @pytest.mark.asyncio
    async def test_specific_binding_reloads_and_publishes_agent_context_id(self):
        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import _invalidate_and_broadcast

        binding = MagicMock(team_id="t1", agent_name="search")
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.reload_plugin_context", new_callable=AsyncMock) as reload,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_binding_change", new_callable=AsyncMock) as publish,
        ):
            await _invalidate_and_broadcast([binding])

        reload.assert_awaited_once_with("a2a-agent::t1::search")
        publish.assert_awaited_once_with("a2a-agent::t1::search")

    @pytest.mark.asyncio
    async def test_wildcard_binding_invalidates_agent_kind_only(self):
        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import _invalidate_and_broadcast

        binding = MagicMock(team_id="t1", agent_name="*")
        factory = MagicMock()
        factory.invalidate_team = AsyncMock()
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.get_plugin_manager_factory", return_value=factory),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_team_binding_change", new_callable=AsyncMock) as publish,
        ):
            await _invalidate_and_broadcast([binding])

        factory.invalidate_team.assert_awaited_once_with("t1", "::", kind="agent")
        publish.assert_awaited_once_with("t1", kind="agent")

    @pytest.mark.asyncio
    async def test_one_failed_reload_does_not_skip_other_contexts_or_the_team_broadcast(self, caplog):
        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import _invalidate_and_broadcast

        specific = [MagicMock(team_id="t1", agent_name="a"), MagicMock(team_id="t1", agent_name="b")]
        wildcard = MagicMock(team_id="t2", agent_name="*")
        factory = MagicMock()
        factory.invalidate_team = AsyncMock()

        async def reload(ctx_id):
            if ctx_id == "a2a-agent::t1::a":
                raise RuntimeError("reload failed")

        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.reload_plugin_context", side_effect=reload),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_binding_change", new_callable=AsyncMock, return_value=True) as publish,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.get_plugin_manager_factory", return_value=factory),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_team_binding_change", new_callable=AsyncMock, return_value=True) as publish_team,
            caplog.at_level("ERROR"),
        ):
            await _invalidate_and_broadcast([*specific, wildcard])

        publish.assert_awaited_once_with("a2a-agent::t1::b")
        publish_team.assert_awaited_once_with("t2", kind="agent")
        assert "a2a-agent::t1::a" in caplog.text

    @pytest.mark.asyncio
    async def test_failed_publish_is_logged_as_error(self, caplog):
        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import _invalidate_and_broadcast

        specific = MagicMock(team_id="t1", agent_name="search")
        wildcard = MagicMock(team_id="t2", agent_name="*")
        factory = MagicMock()
        factory.invalidate_team = AsyncMock()
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.reload_plugin_context", new_callable=AsyncMock),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_binding_change", new_callable=AsyncMock, return_value=False),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.get_plugin_manager_factory", return_value=factory),
            patch("mcpgateway.routers.a2a_agent_plugin_bindings.publish_team_binding_change", new_callable=AsyncMock, return_value=False),
            caplog.at_level("ERROR"),
        ):
            await _invalidate_and_broadcast([specific, wildcard])

        assert "a2a-agent::t1::search was not published" in caplog.text
        assert "team t2 was not published" in caplog.text

    @pytest.mark.asyncio
    async def test_rest_upsert_returns_the_saved_binding_when_invalidation_fails(self, user_ctx: dict[str, Any], db_session: MagicMock) -> None:
        # First-Party
        from mcpgateway.routers.a2a_agent_plugin_bindings import upsert_a2a_agent_plugin_binding

        saved = MagicMock()
        with (
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._service") as mock_service,
            patch("mcpgateway.routers.a2a_agent_plugin_bindings._invalidate_and_broadcast", new_callable=AsyncMock, side_effect=RuntimeError("redis down")),
        ):
            mock_service.upsert_binding.return_value = saved
            result = await upsert_a2a_agent_plugin_binding(request=_make_request(), current_user_ctx=user_ctx, db=db_session, team_id="team-a")

        assert result is saved
        db_session.commit.assert_called_once()


@pytest.mark.parametrize("reference", ["", "-invalid", "x" * 256])
def test_a2a_reference_id_rejects_invalid_values(reference):
    """A2A reference IDs use the same validation as tool reference IDs."""
    with pytest.raises(ValidationError):
        A2AAgentPluginBindingRequest(agent_name="*", plugin_id="OutputLengthGuardPlugin", binding_reference_id=reference)
