# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/routers/test_teams.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Comprehensive unit tests for teams router.
This module tests all team management endpoints including CRUD operations,
member management, invitations, and join requests.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import BackgroundTasks, FastAPI, HTTPException, status
import pytest
from sqlalchemy.orm import Session

from mcpgateway.db import EmailTeam, EmailTeamInvitation, EmailTeamJoinRequest, EmailTeamMember, EmailUser
from mcpgateway.schemas import (
    EmailDeliveryStatus,
    EmailUserResponse,
    TeamCreateRequest,
    TeamInviteRequest,
    TeamJoinRequest,
    TeamMemberUpdateRequest,
    TeamUpdateRequest,
)
from mcpgateway.services.team_invitation_service import (
    InvitationDeliveryResult,
    InvitationEmailMismatchError,
    InvitationNotFoundError,
    TeamInvitationService,
)
from mcpgateway.services.team_management_service import SeededInvitation, SeededMember, TeamManagementService, TeamMemberLimitExceededError, TeamNameConflictError, TeamSeedResult


# Local
from tests.helpers.auth import make_test_scope_request
from tests.utils.rbac_mocks import patch_rbac_decorators, restore_rbac_decorators


def mock_permission_check(is_admin=False):
    """Helper context manager to mock PermissionService.check_platform_admin_permission."""
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, patch

    @contextmanager
    def _mock():
        with patch("mcpgateway.routers.teams.PermissionService") as MockPermissionService:
            mock_perm_service = AsyncMock()
            mock_perm_service.check_platform_admin_permission = AsyncMock(return_value=is_admin)
            MockPermissionService.return_value = mock_perm_service
            yield mock_perm_service

    return _mock()


class TestTeamsRouter:
    """Comprehensive test suite for teams router endpoints."""

    @pytest.fixture(autouse=True)
    def setup_rbac_mocks(self):
        """Setup and teardown RBAC mocks for each test."""
        originals = patch_rbac_decorators()
        yield
        restore_rbac_decorators(originals)

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def mock_current_user(self):
        """Create mock current user."""
        user = EmailUserResponse(
            email="test@example.com", full_name="Test User", is_admin=False, is_active=True, auth_provider="basic", created_at=datetime.now(timezone.utc), last_login=datetime.now(timezone.utc)
        )
        return user

    @pytest.fixture
    def mock_admin_user(self):
        """Create mock admin user."""
        user = EmailUserResponse(
            email="admin@example.com", full_name="Admin User", is_admin=True, is_active=True, auth_provider="basic", created_at=datetime.now(timezone.utc), last_login=datetime.now(timezone.utc)
        )
        return user

    @pytest.fixture
    def mock_user_context(self, mock_db):
        """Create mock user context matching actual get_current_user_with_permissions structure."""
        return {
            "email": "test@example.com",
            "full_name": "Test User",
            "is_admin": False,
            "ip_address": "127.0.0.1",
            "user_agent": "test-agent",
            "db": None,  # Session closed; use endpoint's db param instead
            "auth_method": "basic",
            "request_id": "test-request-id",
            "team_id": None,
            "token_teams": None,
            "token_use": None,
            "plugin_context_table": {},
            "plugin_global_context": {},
        }

    @pytest.fixture
    def mock_admin_context(self, mock_db):
        """Create mock admin user context matching actual get_current_user_with_permissions structure."""
        return {
            "email": "admin@example.com",
            "full_name": "Admin User",
            "is_admin": True,
            "ip_address": "127.0.0.1",
            "user_agent": "test-agent",
            "db": None,  # Session closed; use endpoint's db param instead
            "auth_method": "basic",
            "request_id": "test-request-id",
            "team_id": None,
            "token_teams": None,
            "token_use": None,
            "plugin_context_table": {},
            "plugin_global_context": {},
        }

    @pytest.fixture
    def mock_sso_platform_admin_context(self, mock_db):
        """Create mock SSO user context with platform_admin RBAC role (is_admin=False in DB)."""
        return {
            "email": "sso-admin@example.com",
            "full_name": "SSO Platform Admin",
            "is_admin": False,  # DB flag is False for SSO users
            "ip_address": "127.0.0.1",
            "user_agent": "test-agent",
            "db": None,  # Session closed; use endpoint's db param instead
            "auth_method": "oauth",
            "request_id": "test-request-id",
            "team_id": None,
            "token_teams": None,  # SSO users typically have token_teams=None
            "token_use": "session",
            "plugin_context_table": {},
            "plugin_global_context": {},
        }

    @pytest.fixture
    def mock_team(self):
        """Create mock team."""
        team = MagicMock(spec=EmailTeam)
        team.id = str(uuid4())
        team.name = "Test Team"
        team.slug = "test-team"
        team.description = "A test team"
        team.created_by = "test@example.com"
        team.is_personal = False
        team.visibility = "private"
        team.max_members = 100
        team.created_at = datetime.now(timezone.utc)
        team.updated_at = datetime.now(timezone.utc)
        team.is_active = True
        team.get_member_count = MagicMock(return_value=1)
        return team

    @pytest.fixture
    def mock_public_team(self):
        """Create mock public team."""
        team = MagicMock(spec=EmailTeam)
        team.id = str(uuid4())
        team.name = "Public Team"
        team.slug = "public-team"
        team.description = "A public team"
        team.created_by = "owner@example.com"
        team.is_personal = False
        team.visibility = "public"
        team.max_members = 200
        team.created_at = datetime.now(timezone.utc)
        team.updated_at = datetime.now(timezone.utc)
        team.is_active = True
        team.get_member_count = MagicMock(return_value=5)
        return team

    @pytest.fixture
    def mock_team_member(self):
        """Create mock team member."""
        member = MagicMock(spec=EmailTeamMember)
        member.id = str(uuid4())
        member.team_id = str(uuid4())
        member.user_email = "member@example.com"
        member.role = "member"
        member.joined_at = datetime.now(timezone.utc)
        member.invited_by = "owner@example.com"
        member.is_active = True
        member.grant_source = None
        return member

    @pytest.fixture
    def mock_invitation(self):
        """Create mock team invitation."""
        invitation = MagicMock(spec=EmailTeamInvitation)
        invitation.id = str(uuid4())
        invitation.team_id = str(uuid4())
        invitation.email = "invited@example.com"
        invitation.role = "member"
        invitation.invited_by = "owner@example.com"
        invitation.invited_at = datetime.now(timezone.utc)
        invitation.expires_at = datetime.now(timezone.utc) + timedelta(days=7)
        invitation.token = "test-token-123"
        invitation.is_active = True
        invitation.is_expired = MagicMock(return_value=False)
        return invitation

    @pytest.fixture
    def mock_join_request(self):
        """Create mock team join request."""
        join_req = MagicMock(spec=EmailTeamJoinRequest)
        join_req.id = str(uuid4())
        join_req.team_id = str(uuid4())
        join_req.user_email = "requester@example.com"
        join_req.message = "I'd like to join this team"
        join_req.status = "pending"
        join_req.requested_at = datetime.now(timezone.utc)
        join_req.expires_at = datetime.now(timezone.utc) + timedelta(days=7)
        return join_req

    # =========================================================================
    # Team CRUD Operations Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_create_team_success(self, mock_user_context, mock_team, mock_db):
        """Test successful team creation."""
        request = TeamCreateRequest(name="New Team", description="A new team", visibility="private", max_members=50)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            # Mock TeamManagementService
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=TeamSeedResult(team=mock_team))
            MockService.return_value = mock_service

            # Import the function to test
            from mcpgateway.routers.teams import create_team

            result = await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert result.id == mock_team.id
            assert result.name == mock_team.name
            assert result.description == mock_team.description
            mock_service.create_team_with_members.assert_called_once_with(
                name=request.name,
                description=request.description,
                created_by=mock_user_context["email"],
                visibility=request.visibility,
                max_members=request.max_members,
                skip_limits=False,
                members=request.members,
            )

    @pytest.mark.asyncio
    async def test_create_team_reports_seeded_members_and_invitations(self, mock_user_context, mock_team, mock_invitation, mock_db):
        """Seeded members are reported and email delivery starts after DB close."""
        request = TeamCreateRequest(
            name="New Team",
            visibility="private",
            members=[
                {"email": "alice@example.com", "role": "member"},
                {"email": "external@partner.com", "role": "owner"},
            ],
        )

        seed_result = TeamSeedResult(
            team=mock_team,
            members_added=[SeededMember(email="alice@example.com", role="member")],
            invitations_sent=[SeededInvitation(email="external@partner.com", role="owner", invitation_id="inv-1")],
            invitations_to_deliver=[mock_invitation],
        )

        async def deliver_after_close(*_args):
            assert mock_db.close.called
            return []

        with (
            mock_permission_check(is_admin=False),
            patch("mcpgateway.routers.teams.TeamManagementService") as MockService,
            patch("mcpgateway.routers.teams.TeamInvitationService") as MockInvitationService,
        ):
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=seed_result)
            MockService.return_value = mock_service
            invitation_service = AsyncMock(spec=TeamInvitationService)
            invitation_service.deliver_invitation_emails = AsyncMock(side_effect=deliver_after_close)
            MockInvitationService.return_value = invitation_service

            from mcpgateway.routers.teams import create_team

            background_tasks = BackgroundTasks()
            result = await create_team(request, background_tasks, current_user_ctx=mock_user_context, db=mock_db)
            invitation_service.deliver_invitation_emails.assert_not_awaited()
            await background_tasks()

            # The team fields stay at the top level, so existing clients keep working
            assert result.id == mock_team.id

            assert [(m.email, m.role) for m in result.members_added] == [("alice@example.com", "member")]
            assert [(i.email, i.role, i.invitation_id) for i in result.invitations_sent] == [("external@partner.com", "owner", "inv-1")]

            assert mock_service.create_team_with_members.call_args.kwargs["members"] == request.members
            invitation_service.deliver_invitation_emails.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_team_with_explicit_empty_members(self, mock_user_context, mock_team, mock_db):
        """An explicit ``members=[]`` is passed through and returns empty result arrays, not None."""
        request = TeamCreateRequest(name="New Team", visibility="private", members=[])

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=TeamSeedResult(team=mock_team))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            result = await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert result.members_added == []
            assert result.invitations_sent == []
            assert mock_service.create_team_with_members.call_args.kwargs["members"] == []

    @pytest.mark.asyncio
    async def test_create_team_seed_failure_returns_400(self, mock_user_context, mock_db):
        """A member row the server cannot apply fails the whole request."""
        request = TeamCreateRequest(name="New Team", visibility="private", members=[{"email": "alice@example.com"}])

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=TeamMemberLimitExceededError("Team would start with 5 members, exceeding the maximum of 3"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "exceeding the maximum" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_name_conflict_admin_returns_400(self, mock_admin_context, mock_db):
        """ICA20-1559: a caller authorized to list all teams (platform admin) sees the specific
        conflict message on an active name collision — this is the 400 ICA depends on to trigger
        its recovery-by-name lookup."""
        request = TeamCreateRequest(name="Existing Active Team", visibility="private")

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=TeamNameConflictError("A team named 'Existing Active Team' already exists"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_admin_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "already exists" in str(exc_info.value.detail)
            assert "Existing Active Team" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_name_conflict_non_admin_returns_generic_409(self, mock_user_context, mock_db):
        """Security/deny-path: a non-admin who hits an active name collision gets a generic 409 that
        does NOT confirm a team with that name exists (prevents name-existence oracle)."""
        request = TeamCreateRequest(name="Existing Active Team", visibility="private")

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=TeamNameConflictError("A team named 'Existing Active Team' already exists"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_409_CONFLICT
            assert "Existing Active Team" not in str(exc_info.value.detail)
            assert "already exists" not in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_non_admin_unrelated_validation_keeps_specific_400(self, mock_user_context, mock_db):
        """Precision guard: a non-admin hitting an UNRELATED validation error (not a name collision)
        still gets its specific 400 message, not the generic collision 409."""
        request = TeamCreateRequest(name="New Team", visibility="private")

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=TeamMemberLimitExceededError("max_members cannot exceed the configured limit of 500"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "configured limit" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_value_error(self, mock_user_context, mock_db):
        """Test team creation with service-level validation error."""
        request = TeamCreateRequest(
            name="Valid Name",  # Valid name to pass Pydantic validation
            description="A new team",
            visibility="private",
            max_members=50,
        )

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=ValueError("Service validation error"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "Service validation error" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_unexpected_error(self, mock_user_context, mock_db):
        """Test team creation with unexpected error."""
        request = TeamCreateRequest(name="New Team", description="A new team", visibility="private", max_members=50)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=Exception("Database error"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "Failed to create team" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_list_teams_admin(self, mock_admin_context, mock_team, mock_db):
        """Test listing teams as admin (sees all teams)."""
        teams = [mock_team]
        next_cursor = None  # No more pages

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            # Service returns (teams, next_cursor) tuple for cursor pagination
            mock_service.list_teams = AsyncMock(return_value=(teams, next_cursor))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            # Mock the batch cached method for member counts
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_admin_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == mock_team.id
            # personal_owner_email must be forwarded so an admin sees their own personal team (issue #5391)
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=None, search_query=None)

    @pytest.mark.asyncio
    async def test_list_teams_scoped_admin_forwards_team_ids_to_query_and_count(self, mock_admin_context, mock_team, mock_db):
        """A narrowed admin token scopes both the listed teams and the pagination total."""
        scoped_context = {**mock_admin_context, "token_teams": ["team-b", {"id": "team-c"}]}
        mock_team.id = "team-b"

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([mock_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={"team-b": 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=scoped_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == "team-b"
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=["team-b", "team-c"], search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=["team-b", "team-c"], search_query=None)

    @pytest.mark.asyncio
    async def test_list_teams_public_only_admin_token_returns_no_fallback_teams(self, mock_admin_context, mock_team, mock_db):
        """A public-only admin token falls through permission-wise but still sees zero teams."""
        public_only_context = {**mock_admin_context, "token_teams": []}

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team])
            mock_service.list_teams = AsyncMock()
            mock_service.get_teams_count = AsyncMock()
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=public_only_context, db=mock_db)

            assert result.teams == []
            assert result.total == 0
            mock_service.get_user_teams.assert_called_once_with("admin@example.com", include_personal=True)
            mock_service.list_teams.assert_not_called()
            mock_service.get_teams_count.assert_not_called()
            mock_service.get_member_counts_batch_cached.assert_called_once_with([])

    @pytest.mark.asyncio
    async def test_list_teams_admin_includes_own_personal_team(self, mock_admin_context, mock_team, mock_db):
        """Regression for issue #5391: admin whose only team is personal must not get an empty list.

        The admin branch forwards personal_owner_email to list_teams/get_teams_count so the
        caller's own personal team is returned (matching the /admin/teams/partial admin view).
        """
        personal_team = mock_team
        personal_team.is_personal = True
        personal_team.created_by = "admin@example.com"

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([personal_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(personal_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_admin_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == personal_team.id
            assert result.total == 1
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=None, search_query=None)

    @pytest.mark.asyncio
    async def test_list_teams_admin_with_cursor_pagination(self, mock_admin_context, mock_team, mock_db):
        """Test listing teams as admin with include_pagination=True returns cursor format.

        get_teams_count must NOT be called — CursorPaginatedTeamsResponse has no total field
        so the DB round-trip is wasted.
        """
        teams = [mock_team]
        next_cursor = "eyJjcmVhdGVkX2F0IjogIjIwMjYtMDEtMTQiLCAiaWQiOiAiMTIzIn0="  # Base64 encoded cursor  # pragma: allowlist secret

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            # Service returns (teams, next_cursor) tuple for cursor pagination
            mock_service.list_teams = AsyncMock(return_value=(teams, next_cursor))
            mock_service.get_teams_count = AsyncMock(return_value=100)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=True, search_query=None, current_user_ctx=mock_admin_context, db=mock_db)

            # With include_pagination=True, should return CursorPaginatedTeamsResponse
            assert hasattr(result, "teams")
            assert hasattr(result, "next_cursor")
            assert len(result.teams) == 1
            assert result.next_cursor == next_cursor
            # S-001: get_teams_count must NOT be called for cursor pagination
            mock_service.get_teams_count.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_teams_regular_user(self, mock_user_context, mock_team, mock_db):
        """Test listing teams as regular user (sees only their teams)."""
        user_teams = [mock_team]

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=user_teams)
            # Mock the batch cached method for member counts
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_user_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.total == 1
            assert result.teams[0].id == mock_team.id
            mock_service.get_user_teams.assert_called_once_with(mock_user_context["email"], include_personal=True)

    @pytest.mark.asyncio
    async def test_list_teams_with_pagination(self, mock_user_context, mock_db):
        """Test listing teams with pagination."""
        # Create multiple mock teams
        teams = []
        member_counts = {}
        for i in range(10):
            team = MagicMock(spec=EmailTeam)
            team.id = str(uuid4())
            team.name = f"Team {i}"
            team.slug = f"team-{i}"
            team.description = f"Team {i} description"
            team.created_by = "test@example.com"
            team.is_personal = False
            team.visibility = "private"
            team.max_members = 100
            team.created_at = datetime.now(timezone.utc)
            team.updated_at = datetime.now(timezone.utc)
            team.is_active = True
            team.get_member_count = MagicMock(return_value=1)
            teams.append(team)
            member_counts[str(team.id)] = 1

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=teams)
            # Mock the batch cached method for member counts
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value=member_counts)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            # Test pagination - skip 5, limit 3
            result = await list_teams(skip=5, limit=3, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_user_context, db=mock_db)

            assert len(result.teams) == 3
            assert result.total == 10
            assert result.teams[0].name == "Team 5"
            assert result.teams[2].name == "Team 7"

    @pytest.mark.asyncio
    async def test_list_teams_sso_platform_admin(self, mock_sso_platform_admin_context, mock_team, mock_db):
        """Test listing teams as SSO user with platform_admin RBAC role (is_admin=False but has admin permissions)."""
        teams = [mock_team]
        next_cursor = None

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService, patch("mcpgateway.routers.teams.PermissionService") as MockPermissionService:
            # Mock PermissionService to return True for check_platform_admin_permission
            mock_perm_service = AsyncMock()
            mock_perm_service.check_platform_admin_permission = AsyncMock(return_value=True)
            MockPermissionService.return_value = mock_perm_service

            # Mock TeamManagementService
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=(teams, next_cursor))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_sso_platform_admin_context, db=mock_db)

            # SSO platform_admin should see all teams (admin path)
            assert len(result.teams) == 1
            assert result.teams[0].id == mock_team.id
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="sso-admin@example.com", team_ids=None, search_query=None)
            mock_perm_service.check_platform_admin_permission.assert_called_once_with(
                mock_sso_platform_admin_context["email"],
                token_teams=mock_sso_platform_admin_context.get("token_teams"),
                token_use=mock_sso_platform_admin_context.get("token_use"),
            )

    @pytest.mark.asyncio
    async def test_list_teams_non_admin_does_not_see_others_personal_teams(self, mock_user_context, mock_team, mock_db):
        """Security: a non-admin caller must only get teams scoped to their own membership.

        The non-admin branch resolves teams via ``get_user_teams(email, include_personal=True)``,
        which is scoped to the authenticated caller. It must never invoke the admin-only broad
        listing (``list_teams`` / ``get_teams_count``), which would expose other users' personal
        teams.
        """
        # get_user_teams only ever returns the caller's own teams (service-side scoping).
        own_team = mock_team
        own_team.created_by = mock_user_context["email"]

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[own_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(own_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_user_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == own_team.id
            # Scoped strictly to the authenticated caller.
            mock_service.get_user_teams.assert_called_once_with(mock_user_context["email"], include_personal=True)
            # The admin-only broad listing must never run for a non-admin caller.
            mock_service.list_teams.assert_not_called()
            mock_service.get_teams_count.assert_not_called()

    @pytest.mark.asyncio
    async def test_list_teams_admin_with_zero_teams(self, mock_admin_context, mock_db):
        """Edge case: an admin with no visible teams gets an empty list, not an error."""
        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([], None))
            mock_service.get_teams_count = AsyncMock(return_value=0)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_admin_context, db=mock_db)

            assert result.teams == []
            assert result.total == 0
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=None, search_query=None)

    @pytest.mark.asyncio
    async def test_list_teams_sso_platform_admin_includes_own_personal_team(self, mock_sso_platform_admin_context, mock_team, mock_db):
        """Security/regression: an SSO platform admin (is_admin=False in DB) must still see their own personal team.

        SSO admins gain admin access via RBAC rather than the DB ``is_admin`` flag, so the admin
        branch must forward the caller's own email as ``personal_owner_email`` to surface their
        personal team (issue #5391), while never widening visibility to other users' personal teams.
        """
        personal_team = mock_team
        personal_team.is_personal = True
        personal_team.created_by = "sso-admin@example.com"

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService, patch("mcpgateway.routers.teams.PermissionService") as MockPermissionService:
            mock_perm_service = AsyncMock()
            mock_perm_service.check_platform_admin_permission = AsyncMock(return_value=True)
            MockPermissionService.return_value = mock_perm_service

            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([personal_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(personal_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query=None, current_user_ctx=mock_sso_platform_admin_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == personal_team.id
            # The caller's own email (not a client-supplied value) scopes the personal team.
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="sso-admin@example.com", team_ids=None, search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="sso-admin@example.com", team_ids=None, search_query=None)

    @pytest.mark.asyncio
    async def test_create_team_sso_platform_admin_bypass_limits(self, mock_sso_platform_admin_context, mock_team, mock_db):
        """Test SSO platform_admin can bypass team creation limits."""
        request = TeamCreateRequest(name="New Team", description="A new team", visibility="private", max_members=50)

        with (
            patch("mcpgateway.routers.teams.TeamManagementService") as MockService,
            patch("mcpgateway.routers.teams.PermissionService") as MockPermissionService,
            patch("mcpgateway.routers.teams.settings") as mock_settings,
        ):
            # Disable team creation for regular users
            mock_settings.allow_team_creation = False

            # Mock PermissionService to return True for check_platform_admin_permission
            mock_perm_service = AsyncMock()
            mock_perm_service.check_platform_admin_permission = AsyncMock(return_value=True)
            MockPermissionService.return_value = mock_perm_service

            # Mock TeamManagementService
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=TeamSeedResult(team=mock_team))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            result = await create_team(request, BackgroundTasks(), current_user_ctx=mock_sso_platform_admin_context, db=mock_db)

            # Should succeed despite allow_team_creation=False
            assert result.id == mock_team.id
            mock_perm_service.check_platform_admin_permission.assert_called_once_with(
                mock_sso_platform_admin_context["email"],
                token_teams=mock_sso_platform_admin_context.get("token_teams"),
                token_use=mock_sso_platform_admin_context.get("token_use"),
            )
            # Verify skip_limits=True was passed
            mock_service.create_team_with_members.assert_called_once()
            call_kwargs = mock_service.create_team_with_members.call_args.kwargs
            assert call_kwargs["skip_limits"] is True

    @pytest.mark.asyncio
    async def test_update_team_sso_platform_admin_bypass_limits(self, mock_sso_platform_admin_context, mock_team, mock_db):
        """Test SSO platform_admin can bypass team update limits."""
        team_id = str(mock_team.id)
        request = TeamUpdateRequest(name="Updated Team", max_members=200)

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService, patch("mcpgateway.routers.teams.PermissionService") as MockPermissionService:
            # Mock PermissionService to return True for check_platform_admin_permission
            mock_perm_service = AsyncMock()
            mock_perm_service.check_platform_admin_permission = AsyncMock(return_value=True)
            MockPermissionService.return_value = mock_perm_service

            # Mock TeamManagementService
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(return_value=True)  # Returns bool, not team
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)  # Fetches team after update
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            result = await update_team(team_id, request, current_user=mock_sso_platform_admin_context, db=mock_db, http_request=make_test_scope_request())

            # Should succeed
            assert result.id == mock_team.id
            mock_perm_service.check_platform_admin_permission.assert_called_once_with(
                mock_sso_platform_admin_context["email"],
                token_teams=mock_sso_platform_admin_context.get("token_teams"),
                token_use=mock_sso_platform_admin_context.get("token_use"),
            )
            # Verify skip_limits=True was passed
            mock_service.update_team.assert_called_once()
            call_kwargs = mock_service.update_team.call_args.kwargs
            assert call_kwargs["skip_limits"] is True

    @pytest.mark.asyncio
    async def test_list_teams_admin_forwards_search_query(self, mock_admin_context, mock_team, mock_db):
        """Admin branch: search_query is forwarded to both list_teams and get_teams_count, and only matches come back."""
        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([mock_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="test", current_user_ctx=mock_admin_context, db=mock_db)

            assert len(result.teams) == 1
            assert result.teams[0].id == mock_team.id
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query="test")
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=None, search_query="test")

    @pytest.mark.asyncio
    async def test_list_teams_admin_search_query_no_match_returns_empty(self, mock_admin_context, mock_db):
        """Admin branch: a search_query with no matching team returns an empty list, not a 404."""
        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([], None))
            mock_service.get_teams_count = AsyncMock(return_value=0)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="no-such-team", current_user_ctx=mock_admin_context, db=mock_db)

            assert result.teams == []
            assert result.total == 0

    @pytest.mark.asyncio
    async def test_list_teams_regular_user_search_query_filters_locally_by_name(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """Non-admin branch: search_query narrows the caller's own teams via local name/slug filtering."""
        mock_team.name = "Rocket Squad"
        mock_team.slug = "rocket-squad"
        mock_public_team.name = "Unrelated Team"
        mock_public_team.slug = "unrelated-team"

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team, mock_public_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="rocket", current_user_ctx=mock_user_context, db=mock_db)

            assert result.total == 1
            assert result.teams[0].id == mock_team.id

    @pytest.mark.asyncio
    async def test_list_teams_regular_user_search_query_matches_description(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """Non-admin branch: a team whose description (not name/slug) contains the search string is matched too."""
        mock_team.name = "Some Team"
        mock_team.slug = "some-team"
        mock_team.description = "Owns the rocket-squad integration"
        mock_public_team.name = "Other Team"
        mock_public_team.slug = "other-team"
        mock_public_team.description = "Nothing related"

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team, mock_public_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="rocket-squad", current_user_ctx=mock_user_context, db=mock_db)

            assert result.total == 1
            assert result.teams[0].id == mock_team.id

    @pytest.mark.asyncio
    async def test_list_teams_regular_user_search_query_matches_across_name_and_description(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """Non-admin branch: the substring filter matches both an exact name and an incidental description mention, per _apply_team_list_filters(search_description=True) semantics."""
        mock_team.name = "rocket-squad"
        mock_team.slug = "rocket-squad"
        mock_team.description = None
        mock_public_team.name = "Ops Team"
        mock_public_team.slug = "ops-team"
        mock_public_team.description = "Escalates to rocket-squad when paged"

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team, mock_public_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1, str(mock_public_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="rocket-squad", current_user_ctx=mock_user_context, db=mock_db)

            # Both the exact name match and the incidental description mention match the substring
            # filter (matches _apply_team_list_filters(search_description=True) semantics) — this
            # confirms the filter is a real substring scan, not an exact-field check.
            result_ids = {team.id for team in result.teams}
            assert result_ids == {mock_team.id, mock_public_team.id}

    @pytest.mark.asyncio
    async def test_list_teams_admin_empty_string_search_query(self, mock_admin_context, mock_team, mock_db):
        """Empty-string search_query is normalised to None before both branches (FI-001).

        The handler does ``search_query = search_query or None`` at entry so both admin (SQL)
        and non-admin (in-memory) paths receive None and behave identically.
        """
        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([mock_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="", current_user_ctx=mock_admin_context, db=mock_db)

            # "" is normalised to None before forwarding — service receives None, not "".
            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query=None)
            mock_service.get_teams_count.assert_called_once_with(personal_owner_email="admin@example.com", team_ids=None, search_query=None)
            assert len(result.teams) == 1

    @pytest.mark.asyncio
    async def test_list_teams_non_admin_empty_string_search_query_skips_filter(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """Non-admin branch: empty-string normalised to None, so local filter is skipped
        and all of the caller's teams are returned unchanged (same outcome as admin path)."""
        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team, mock_public_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1, str(mock_public_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="", current_user_ctx=mock_user_context, db=mock_db)

            # "" → None → falsy guard skips filter → all teams returned.
            assert result.total == 2

    @pytest.mark.asyncio
    async def test_list_teams_admin_search_query_case_insensitive_slug(self, mock_admin_context, mock_team, mock_db):
        """Admin branch: search_query is case-insensitive — uppercase query matches lowercase slug."""
        mock_team.name = "Rocket Squad"
        mock_team.slug = "rocket-squad"

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([mock_team], None))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            # Uppercase query must still be forwarded; case folding is the service's responsibility.
            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="ROCKET", current_user_ctx=mock_admin_context, db=mock_db)

            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query="ROCKET")
            assert len(result.teams) == 1
            assert result.teams[0].slug == "rocket-squad"

    @pytest.mark.asyncio
    async def test_list_teams_non_admin_search_query_case_insensitive_slug(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """Non-admin branch: local filter is case-insensitive — ROCKET matches slug rocket-squad."""
        mock_team.name = "Rocket Squad"
        mock_team.slug = "rocket-squad"
        mock_team.description = None
        mock_public_team.name = "Ops Team"
        mock_public_team.slug = "ops-team"
        mock_public_team.description = None

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(return_value=[mock_team, mock_public_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="ROCKET", current_user_ctx=mock_user_context, db=mock_db)

            assert result.total == 1
            assert result.teams[0].id == mock_team.id

    @pytest.mark.asyncio
    async def test_list_teams_admin_cursor_pagination_with_search_query(self, mock_admin_context, mock_team, mock_db):
        """S-004: cursor-pagination (include_pagination=True) with a non-None search_query.

        search_query must be forwarded to list_teams and get_teams_count must NOT be called
        (CursorPaginatedTeamsResponse has no total field).
        """
        next_cursor = "eyJjcmVhdGVkX2F0IjogIjIwMjYtMDEtMTQiLCAiaWQiOiAiMTIzIn0="  # pragma: allowlist secret

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.list_teams = AsyncMock(return_value=([mock_team], next_cursor))
            mock_service.get_teams_count = AsyncMock(return_value=1)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=True, search_query="engineering", current_user_ctx=mock_admin_context, db=mock_db)

            mock_service.list_teams.assert_called_once_with(limit=50, offset=0, cursor=None, personal_owner_email="admin@example.com", team_ids=None, search_query="engineering")
            mock_service.get_teams_count.assert_not_called()
            assert result.next_cursor == next_cursor
            assert len(result.teams) == 1

    @pytest.mark.asyncio
    async def test_list_teams_non_admin_scoped_token_search_query_cannot_leak_out_of_scope(self, mock_user_context, mock_team, mock_public_team, mock_db):
        """FI-002: scoped token (token_teams set) + search_query must not surface out-of-scope teams.

        Scope narrowing is applied BEFORE the search filter. A search_query matching an
        out-of-scope team's name must not include it in results.
        """
        in_scope_team = mock_team
        in_scope_team.name = "Alpha Engineering"
        in_scope_team.slug = "alpha-engineering"
        in_scope_team.description = None

        out_of_scope_team = mock_public_team
        out_of_scope_team.name = "Beta Engineering"
        out_of_scope_team.slug = "beta-engineering"
        out_of_scope_team.description = None

        # Token scoped to only the in-scope team
        scoped_context = {**mock_user_context, "token_teams": [{"id": str(in_scope_team.id)}]}

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            # Service returns both teams as if the user is a member of both
            mock_service.get_user_teams = AsyncMock(return_value=[in_scope_team, out_of_scope_team])
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(in_scope_team.id): 1})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            # "engineering" matches BOTH teams by name — but only in-scope team must be returned
            result = await list_teams(skip=0, limit=50, cursor=None, include_pagination=False, search_query="engineering", current_user_ctx=scoped_context, db=mock_db)

            result_ids = {t.id for t in result.teams}
            assert str(in_scope_team.id) in result_ids, "In-scope matching team must be returned"
            assert str(out_of_scope_team.id) not in result_ids, "Out-of-scope team must not leak even if name matches search_query"

    @pytest.mark.asyncio
    async def test_list_teams_error(self, mock_user_context, mock_db):
        """Test listing teams with error."""
        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_teams = AsyncMock(side_effect=Exception("Database error"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_teams

            with pytest.raises(HTTPException) as exc_info:
                await list_teams(skip=0, limit=50, search_query=None, current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "Failed to list teams" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_get_team_success(self, mock_user_context, mock_db, mock_team):
        """Test getting a specific team successfully."""
        team_id = mock_team.id

        with (
            patch("mcpgateway.routers.teams.TeamManagementService") as MockService,
            patch("mcpgateway.routers.teams.PermissionService.check_platform_admin_permission", new=AsyncMock(return_value=False)) as platform_check,
        ):
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import get_team

            result = await get_team(team_id, current_user=dict(mock_user_context, token_use="session"), db=mock_db, http_request=make_test_scope_request())

            assert result.id == mock_team.id
            assert result.name == mock_team.name
            mock_service.get_team_by_id.assert_called_once_with(team_id)
            mock_service.get_user_role_in_team.assert_called_once_with(mock_user_context["email"], team_id)
            platform_check.assert_awaited_once_with(mock_user_context["email"], token_teams=mock_user_context["token_teams"], token_use="session")

    @pytest.mark.asyncio
    async def test_get_team_not_found(self, mock_user_context, mock_db):
        """Test getting a non-existent team."""
        team_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=None)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import get_team

            with pytest.raises(HTTPException) as exc_info:
                await get_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
            assert "Team not found" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_get_team_access_denied(self, mock_user_context, mock_db, mock_team):
        """Test getting a team without access."""
        team_id = mock_team.id

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value=None)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import get_team

            with pytest.raises(HTTPException) as exc_info:
                await get_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_update_team_success(self, mock_user_context, mock_db, mock_team):
        """Test updating a team successfully."""
        team_id = mock_team.id
        request = TeamUpdateRequest(name="Updated Team", description="Updated description", visibility="public", max_members=50)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(return_value=True)  # Returns bool, not team
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)  # Fetches team after update
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            result = await update_team(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.id == mock_team.id
            mock_service.update_team.assert_called_once_with(
                team_id=team_id, name=request.name, description=request.description, visibility=request.visibility, max_members=request.max_members, skip_limits=False
            )

    @pytest.mark.asyncio
    async def test_update_team_insufficient_permissions(self, mock_user_context, mock_db):
        """Test updating a team without owner permissions."""
        team_id = str(uuid4())
        request = TeamUpdateRequest(name="Updated Team", description="Updated description", visibility="public", max_members=50)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            with pytest.raises(HTTPException) as exc_info:
                await update_team(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_update_team_not_found(self, mock_user_context, mock_db):
        """Test updating a non-existent team."""
        team_id = str(uuid4())
        request = TeamUpdateRequest(name="Updated Team", description="Updated description", visibility="public", max_members=50)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(return_value=None)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            with pytest.raises(HTTPException) as exc_info:
                await update_team(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
            assert "Team not found" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_delete_team_success(self, mock_user_context, mock_db):
        """Test deleting a team successfully."""
        team_id = str(uuid4())

        with (
            patch("mcpgateway.routers.teams.TeamManagementService") as MockService,
            patch("mcpgateway.routers.teams.PermissionService.check_platform_admin_permission", new=AsyncMock(return_value=False)) as platform_check,
        ):
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.delete_team = AsyncMock(return_value=True)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import delete_team

            result = await delete_team(team_id, current_user=dict(mock_user_context, token_use="api"), db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Team deleted successfully"
            mock_service.delete_team.assert_called_once_with(team_id, mock_user_context["email"])
            platform_check.assert_awaited_once_with(mock_user_context["email"], token_teams=mock_user_context["token_teams"], token_use="api")

    @pytest.mark.asyncio
    async def test_delete_team_insufficient_permissions(self, mock_user_context, mock_db):
        """Test deleting a team without owner permissions."""
        team_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import delete_team

            with pytest.raises(HTTPException) as exc_info:
                await delete_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_delete_team_not_found(self, mock_user_context, mock_db):
        """Test deleting a non-existent team."""
        team_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.delete_team = AsyncMock(return_value=False)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import delete_team

            with pytest.raises(HTTPException) as exc_info:
                await delete_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
            assert "Team not found" in str(exc_info.value.detail)

    # =========================================================================
    # Team Member Management Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_list_team_members_success(self, mock_user_context, mock_db, mock_team_member):
        """Test listing team members successfully."""
        team_id = str(uuid4())

        # Mock user object to pair with membership
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = mock_team_member.user_email
        mock_user.full_name = "Test User"

        # When cursor=None and limit=None, get_team_members returns just a list
        members_tuples = [(mock_user, mock_team_member)]

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            mock_service.get_team_members = AsyncMock(return_value=members_tuples)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_team_members

            result = await list_team_members(team_id=team_id, cursor=None, limit=None, include_pagination=False, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert isinstance(result, list)
            assert len(result) == 1
            assert result[0].user_email == mock_team_member.user_email
            assert result[0].role == mock_team_member.role

    @pytest.mark.asyncio
    async def test_list_team_members_access_denied(self, mock_user_context, mock_db):
        """Test listing team members without access."""
        team_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value=None)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_team_members

            with pytest.raises(HTTPException) as exc_info:
                await list_team_members(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.skip(reason="RBAC mocking complex - functionality covered by test_teams_v2.py")
    @pytest.mark.asyncio
    async def test_update_team_member_success(self, mock_user_context, mock_db, mock_team_member):
        """Test updating a team member's role successfully."""
        team_id = str(uuid4())
        user_email = "member@example.com"
        request = TeamMemberUpdateRequest(role="owner")

        mock_team_member.role = "owner"  # Updated role

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_member_role = AsyncMock(return_value=mock_team_member)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team_member

            result = await update_team_member(team_id, user_email, request, mock_user_context, mock_db)

            assert result.role == "owner"
            mock_service.update_member_role.assert_called_once_with(team_id, user_email, request.role)

    @pytest.mark.skip(reason="RBAC mocking complex - functionality covered by test_teams_v2.py")
    @pytest.mark.asyncio
    async def test_update_team_member_insufficient_permissions(self, mock_user_context, mock_db):
        """Test updating a team member without owner permissions."""
        team_id = str(uuid4())
        user_email = "member@example.com"
        request = TeamMemberUpdateRequest(role="owner")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team_member

            with pytest.raises(HTTPException) as exc_info:
                await update_team_member(team_id, user_email, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.skip(reason="RBAC mocking complex - functionality covered by test_teams_v2.py")
    @pytest.mark.asyncio
    async def test_update_team_member_not_found(self, mock_user_context, mock_db):
        """Test updating a non-existent team member."""
        team_id = str(uuid4())
        user_email = "nonexistent@example.com"
        request = TeamMemberUpdateRequest(role="owner")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_member_role = AsyncMock(return_value=None)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team_member

            with pytest.raises(HTTPException) as exc_info:
                await update_team_member(team_id, user_email, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
            assert "Team member not found" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_remove_team_member_as_owner(self, mock_user_context, mock_db):
        """Test removing a team member as team owner."""
        team_id = str(uuid4())
        user_email = "member@example.com"

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.remove_member_from_team = AsyncMock(return_value=True)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import remove_team_member

            result = await remove_team_member(team_id, user_email, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Team member removed successfully"
            mock_service.remove_member_from_team.assert_called_once_with(team_id, user_email)

    @pytest.mark.asyncio
    async def test_remove_team_member_self(self, mock_user_context, mock_db):
        """Test user removing themselves from a team."""
        team_id = str(uuid4())
        user_email = mock_user_context["email"]  # Removing self

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            mock_service.remove_member_from_team = AsyncMock(return_value=True)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import remove_team_member

            result = await remove_team_member(team_id, user_email, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Team member removed successfully"

    @pytest.mark.asyncio
    async def test_remove_team_member_insufficient_permissions(self, mock_user_context, mock_db):
        """Test removing another member without owner permissions."""
        team_id = str(uuid4())
        user_email = "other@example.com"  # Trying to remove someone else

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import remove_team_member

            with pytest.raises(HTTPException) as exc_info:
                await remove_team_member(team_id, user_email, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    # =========================================================================
    # Team Invitation Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_invite_team_member_success(self, mock_user_context, mock_db, mock_invitation, mock_team):
        """Test inviting a user to join a team."""
        team_id = mock_team.id
        request = TeamInviteRequest(email="invited@example.com", role="member")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_team_service = AsyncMock(spec=TeamManagementService)
            mock_team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_team_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockTeamService.return_value = mock_team_service

            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.create_invitation = AsyncMock(return_value=mock_invitation)
            mock_invite_service.deliver_invitation_email = AsyncMock(
                return_value=InvitationDeliveryResult(
                    invitation_url=f"https://ui.example/app/accept-invitation/{mock_invitation.token}",
                    status=EmailDeliveryStatus.DISABLED,
                )
            )
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import invite_team_member

            result = await invite_team_member(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.id == mock_invitation.id
            assert result.email == mock_invitation.email
            assert result.role == mock_invitation.role
            assert result.team_name == mock_team.name
            assert result.email_delivery_status == "disabled"
            assert result.warning is None
            assert result.invitation_url.endswith(f"/accept-invitation/{mock_invitation.token}")

    @pytest.mark.asyncio
    async def test_invite_team_member_reports_delivery_failure_after_commit(self, mock_user_context, mock_db, mock_invitation, mock_team):
        """Committed invitation survives best-effort SMTP failure."""
        request = TeamInviteRequest(email="invited@example.com", role="member")

        with (
            patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService,
            patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService,
        ):
            team_service = AsyncMock(spec=TeamManagementService)
            team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            team_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockTeamService.return_value = team_service
            invitation_service = AsyncMock(spec=TeamInvitationService)
            invitation_service.create_invitation = AsyncMock(return_value=mock_invitation)

            async def deliver_after_close(**_kwargs):
                assert mock_db.close.called
                return InvitationDeliveryResult(
                    invitation_url=f"https://ui.example/app/accept-invitation/{mock_invitation.token}",
                    status=EmailDeliveryStatus.FAILED,
                    warning="Invitation created, but the email could not be delivered.",
                )

            invitation_service.deliver_invitation_email = AsyncMock(side_effect=deliver_after_close)
            MockInviteService.return_value = invitation_service

            from mcpgateway.routers.teams import invite_team_member

            result = await invite_team_member(mock_team.id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

        assert result.email_delivery_status == "failed"
        assert result.warning == "Invitation created, but the email could not be delivered."
        mock_db.commit.assert_called()
        invitation_service.deliver_invitation_email.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invite_team_member_contains_delivery_exception_after_commit(self, mock_user_context, mock_db, mock_invitation, mock_team):
        """Unexpected post-commit delivery error returns created invitation, not HTTP 500."""
        request = TeamInviteRequest(email="invited@example.com", role="member")

        with (
            patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService,
            patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService,
        ):
            team_service = AsyncMock(spec=TeamManagementService)
            team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            team_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockTeamService.return_value = team_service
            invitation_service = AsyncMock(spec=TeamInvitationService)
            invitation_service.create_invitation = AsyncMock(return_value=mock_invitation)
            invitation_service.deliver_invitation_email = AsyncMock(side_effect=RuntimeError("unexpected delivery error"))
            MockInviteService.return_value = invitation_service

            from mcpgateway.routers.teams import invite_team_member

            result = await invite_team_member(mock_team.id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

        assert result.id == mock_invitation.id
        assert result.email_delivery_status == EmailDeliveryStatus.FAILED
        assert result.warning == "Invitation created, but the email could not be delivered."
        mock_db.commit.assert_called_once()
        mock_db.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_invite_team_member_insufficient_permissions(self, mock_user_context, mock_db):
        """Test inviting a user without owner permissions."""
        team_id = str(uuid4())
        request = TeamInviteRequest(email="invited@example.com", role="member")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService:
            mock_team_service = AsyncMock(spec=TeamManagementService)
            mock_team_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockTeamService.return_value = mock_team_service

            from mcpgateway.routers.teams import invite_team_member

            with pytest.raises(HTTPException) as exc_info:
                await invite_team_member(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Access denied" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_list_team_invitations_success(self, mock_user_context, mock_db, mock_invitation, mock_team):
        """Test listing team invitations."""
        team_id = mock_team.id
        invitations = [mock_invitation]

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_team_service = AsyncMock(spec=TeamManagementService)
            mock_team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_team_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockTeamService.return_value = mock_team_service

            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.get_team_invitations = AsyncMock(return_value=invitations)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import list_team_invitations

            result = await list_team_invitations(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert len(result) == 1
            assert result[0].email == mock_invitation.email
            assert result[0].team_name == mock_team.name

    @pytest.mark.asyncio
    async def test_list_team_invitations_database_failure_returns_500(self, mock_user_context, mock_db):
        """Map invitation query failures to a safe server error."""
        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            team_service = AsyncMock(spec=TeamManagementService)
            team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            MockTeamService.return_value = team_service

            invitation_service = AsyncMock(spec=TeamInvitationService)
            invitation_service.get_team_invitations = AsyncMock(side_effect=RuntimeError("database unavailable"))
            MockInviteService.return_value = invitation_service

            from mcpgateway.routers.teams import list_team_invitations

            with pytest.raises(HTTPException) as exc_info:
                await list_team_invitations("team-1", current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

        assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert exc_info.value.detail == "Failed to list invitations"

    @pytest.mark.asyncio
    async def test_accept_team_invitation_success(self, mock_user_context, mock_db, mock_team_member):
        """Test accepting a team invitation."""
        token = "test-token-123"

        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.accept_invitation = AsyncMock(return_value=mock_team_member)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import accept_team_invitation

            result = await accept_team_invitation(token, current_user=mock_user_context, db=mock_db)

            assert result.id == mock_team_member.id
            assert result.user_email == mock_team_member.user_email
            mock_invite_service.accept_invitation.assert_called_once_with(token, mock_user_context["email"])

    @pytest.mark.asyncio
    async def test_accept_team_invitation_invalid_token(self, mock_user_context, mock_db):
        """Test accepting an invitation with invalid token."""
        token = "invalid-token"

        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.accept_invitation = AsyncMock(return_value=None)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import accept_team_invitation

            with pytest.raises(HTTPException) as exc_info:
                await accept_team_invitation(token, current_user=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
            assert "Invalid or expired invitation" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_accept_team_invitation_does_not_log_token_on_error(self, mock_user_context, mock_db, caplog):
        """Ensure invitation token value is never logged on unexpected failures."""
        token = "sensitive-invite-token-value"

        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.accept_invitation = AsyncMock(side_effect=RuntimeError("boom"))
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import accept_team_invitation

            with pytest.raises(HTTPException) as exc_info:
                await accept_team_invitation(token, current_user=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert token not in caplog.text

    @pytest.mark.asyncio
    async def test_decline_team_invitation_success(self, mock_user_context, mock_db):
        """Caller can decline an invitation addressed to their email."""
        token = "test-token-123"

        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.decline_invitation = AsyncMock(return_value=True)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import decline_team_invitation

            result = await decline_team_invitation(token, current_user=mock_user_context, db=mock_db)

        assert result.message == "Team invitation declined successfully"
        mock_invite_service.decline_invitation.assert_awaited_once_with(token, mock_user_context["email"])

    @pytest.mark.asyncio
    async def test_decline_team_invitation_stays_available_when_creation_disabled(self, mock_user_context, mock_db):
        """Creation flag does not block resolving an existing invitation."""
        from mcpgateway.routers import teams

        with patch.object(teams.settings, "allow_team_invitations", False), patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.decline_invitation = AsyncMock(return_value=True)
            MockInviteService.return_value = mock_invite_service

            result = await teams.decline_team_invitation("test-token", current_user=mock_user_context, db=mock_db)

        assert result.message == "Team invitation declined successfully"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("service_error", "expected_status"),
        [
            (InvitationNotFoundError("missing"), status.HTTP_404_NOT_FOUND),
            (InvitationEmailMismatchError("wrong user"), status.HTTP_403_FORBIDDEN),
        ],
    )
    async def test_decline_team_invitation_maps_domain_errors(self, mock_user_context, mock_db, service_error, expected_status):
        """Missing and wrong-owner invitations receive distinct safe responses."""
        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.decline_invitation = AsyncMock(side_effect=service_error)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import decline_team_invitation

            with pytest.raises(HTTPException) as exc_info:
                await decline_team_invitation("test-token", current_user=mock_user_context, db=mock_db)

        assert exc_info.value.status_code == expected_status

    @pytest.mark.asyncio
    async def test_decline_team_invitation_database_error_does_not_log_token(self, mock_user_context, mock_db, caplog):
        """Unexpected failures return 500 without leaking invitation tokens."""
        token = "sensitive-decline-token"
        with patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.decline_invitation = AsyncMock(side_effect=RuntimeError("database unavailable"))
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import decline_team_invitation

            with pytest.raises(HTTPException) as exc_info:
                await decline_team_invitation(token, current_user=mock_user_context, db=mock_db)

        assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert token not in caplog.text

    def test_decline_team_invitation_openapi_contract(self):
        """OpenAPI publishes decline response under canonical versioned path."""
        from mcpgateway.routers.teams import teams_router

        app = FastAPI()
        app.include_router(teams_router, prefix="/v1/teams")

        operation = app.openapi()["paths"]["/v1/teams/invitations/{token}/decline"]["post"]
        response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        assert response_schema["$ref"] == "#/components/schemas/SuccessResponse"

    @pytest.mark.asyncio
    async def test_cancel_team_invitation_success(self, mock_user_context, mock_db, mock_invitation):
        """Test cancelling a team invitation."""
        invitation_id = mock_invitation.id

        # Create a real mock object for the invitation query
        mock_query = MagicMock()
        mock_filter = MagicMock()
        mock_query.filter = MagicMock(return_value=mock_filter)
        mock_filter.first = MagicMock(return_value=mock_invitation)
        mock_db.query = MagicMock(return_value=mock_query)

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_team_service = AsyncMock(spec=TeamManagementService)
            mock_team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            MockTeamService.return_value = mock_team_service

            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.revoke_invitation = AsyncMock(return_value=True)
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import cancel_team_invitation

            result = await cancel_team_invitation(invitation_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Team invitation cancelled successfully"

    @pytest.mark.asyncio
    async def test_cancel_team_invitation_database_failure_returns_500(self, mock_user_context, mock_db, mock_invitation):
        """Map invitation revoke failures to a safe server error."""
        invitation_id = mock_invitation.id
        mock_filter = MagicMock()
        mock_filter.first.return_value = mock_invitation
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_filter
        mock_db.query.return_value = mock_query

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            team_service = AsyncMock(spec=TeamManagementService)
            team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            MockTeamService.return_value = team_service

            invitation_service = AsyncMock(spec=TeamInvitationService)
            invitation_service.revoke_invitation = AsyncMock(side_effect=RuntimeError("database unavailable"))
            MockInviteService.return_value = invitation_service

            from mcpgateway.routers.teams import cancel_team_invitation

            with pytest.raises(HTTPException) as exc_info:
                await cancel_team_invitation(invitation_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

        assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert exc_info.value.detail == "Failed to cancel invitation"

    # =========================================================================
    # Team Discovery and Join Request Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_discover_public_teams_success(self, mock_user_context, mock_public_team, mock_db):
        """Test discovering public teams."""
        public_teams = [mock_public_team]

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.discover_public_teams = AsyncMock(return_value=public_teams)
            # Mock the batch cached method for member counts
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_public_team.id): 5})
            mock_service.get_pending_join_requests_batch = MagicMock(return_value={str(mock_public_team.id): None})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import discover_public_teams

            result = await discover_public_teams(skip=0, limit=50, current_user_ctx=mock_user_context, db=mock_db)

            assert len(result) == 1
            assert result[0].name == mock_public_team.name
            assert result[0].max_members == 200
            assert result[0].has_pending_request is False
            assert result[0].is_joinable is True

    @pytest.mark.asyncio
    async def test_discover_public_teams_reports_pending_request_and_effective_max_members(self, mock_user_context, mock_public_team, mock_join_request, mock_db):
        """Discover returns effective max_members fallback and pending request status."""
        mock_public_team.max_members = None
        public_teams = [mock_public_team]

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.discover_public_teams = AsyncMock(return_value=public_teams)
            mock_service.get_member_counts_batch_cached = AsyncMock(return_value={str(mock_public_team.id): 5})
            mock_service.get_pending_join_requests_batch = MagicMock(return_value={str(mock_public_team.id): mock_join_request})
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import discover_public_teams
            from mcpgateway.services.team_management_service import get_effective_max_members

            result = await discover_public_teams(skip=0, limit=50, current_user_ctx=mock_user_context, db=mock_db)

            assert len(result) == 1
            assert result[0].max_members == get_effective_max_members(mock_public_team)
            assert result[0].has_pending_request is True
            assert result[0].is_joinable is False
            mock_service.get_pending_join_requests_batch.assert_called_once_with(mock_user_context["email"], [str(mock_public_team.id)])

    @pytest.mark.asyncio
    async def test_request_to_join_team_success(self, mock_user_context, mock_db, mock_public_team, mock_join_request):
        """Test requesting to join a public team."""
        team_id = mock_public_team.id
        join_request = TeamJoinRequest(message="I'd like to join")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value=None)  # Not a member
            mock_service.create_join_request = AsyncMock(return_value=mock_join_request)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import request_to_join_team

            result = await request_to_join_team(team_id, join_request, current_user=mock_user_context, db=mock_db)

            assert result.id == mock_join_request.id
            assert result.team_name == mock_public_team.name
            assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_request_to_join_team_not_public(self, mock_user_context, mock_db, mock_team):
        """Test requesting to join a non-public team."""
        team_id = mock_team.id  # Private team
        join_request = TeamJoinRequest(message="I'd like to join")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import request_to_join_team

            with pytest.raises(HTTPException) as exc_info:
                await request_to_join_team(team_id, join_request, current_user=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Can only request to join public teams" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_request_to_join_team_already_member(self, mock_user_context, mock_db, mock_public_team):
        """Test requesting to join a team when already a member."""
        team_id = mock_public_team.id
        join_request = TeamJoinRequest(message="I'd like to join")

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")  # Already a member
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import request_to_join_team

            with pytest.raises(HTTPException) as exc_info:
                await request_to_join_team(team_id, join_request, current_user=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "User is already a member of this team" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_leave_team_success(self, mock_user_context, mock_db, mock_team):
        """Test leaving a team successfully."""
        team_id = mock_team.id

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            mock_service.remove_member_from_team = AsyncMock(return_value=True)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import leave_team

            result = await leave_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Successfully left the team"

    @pytest.mark.asyncio
    async def test_leave_personal_team_fails(self, mock_user_context, mock_db):
        """Test that users cannot leave their personal team."""
        personal_team = MagicMock(spec=EmailTeam)
        personal_team.id = str(uuid4())
        personal_team.is_personal = True

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=personal_team)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import leave_team

            with pytest.raises(HTTPException) as exc_info:
                await leave_team(personal_team.id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Cannot leave personal team" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_list_team_join_requests_success(self, mock_user_context, mock_db, mock_public_team, mock_join_request):
        """Test listing join requests for a team."""
        team_id = mock_public_team.id
        join_requests = [mock_join_request]

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.list_join_requests = AsyncMock(return_value=join_requests)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import list_team_join_requests

            result = await list_team_join_requests(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert len(result) == 1
            assert result[0].user_email == mock_join_request.user_email
            assert result[0].team_name == mock_public_team.name

    @pytest.mark.asyncio
    async def test_approve_join_request_success(self, mock_user_context, mock_db, mock_public_team, mock_team_member):
        """Test approving a join request."""
        team_id = mock_public_team.id
        request_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.approve_join_request = AsyncMock(return_value=mock_team_member)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import approve_join_request

            result = await approve_join_request(team_id, request_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.id == mock_team_member.id
            mock_service.approve_join_request.assert_called_once_with(team_id, request_id, approved_by=mock_user_context["email"])

    @pytest.mark.asyncio
    async def test_reject_join_request_success(self, mock_user_context, mock_db, mock_public_team):
        """Test rejecting a join request."""
        team_id = mock_public_team.id
        request_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.reject_join_request = AsyncMock(return_value=True)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import reject_join_request

            result = await reject_join_request(team_id, request_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert result.message == "Join request rejected successfully"
            mock_service.reject_join_request.assert_called_once_with(team_id, request_id, rejected_by=mock_user_context["email"])

    @pytest.mark.asyncio
    async def test_reject_join_request_not_owner(self, mock_user_context, mock_db, mock_public_team):
        """Test rejecting a join request without owner permissions."""
        team_id = mock_public_team.id
        request_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_public_team)
            mock_service.get_user_role_in_team = AsyncMock(return_value="member")
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import reject_join_request

            with pytest.raises(HTTPException) as exc_info:
                await reject_join_request(team_id, request_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "Only team owners can reject join requests" in str(exc_info.value.detail)

    # =========================================================================
    # Error Handling and Edge Cases
    # =========================================================================

    @pytest.mark.asyncio
    async def test_team_operation_with_database_error(self, mock_user_context, mock_db):
        """Test handling of database errors in team operations."""
        team_id = str(uuid4())

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_team_by_id = AsyncMock(side_effect=Exception("Database connection lost"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import get_team

            with pytest.raises(HTTPException) as exc_info:
                await get_team(team_id, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "Failed to get team" in str(exc_info.value.detail)

    @pytest.mark.skip(reason="RBAC mocking complex - functionality covered by test_teams_v2.py")
    @pytest.mark.asyncio
    async def test_invitation_with_value_error(self, mock_user_context, mock_db):
        """Test handling of value errors in invitation operations."""
        team_id = str(uuid4())
        request = TeamInviteRequest(
            email="valid@example.com",  # Valid email format to pass Pydantic validation
            role="member",
        )

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockTeamService, patch("mcpgateway.routers.teams.TeamInvitationService") as MockInviteService:
            mock_team_service = AsyncMock(spec=TeamManagementService)
            mock_team_service.get_user_role_in_team = AsyncMock(return_value="owner")
            MockTeamService.return_value = mock_team_service

            mock_invite_service = AsyncMock(spec=TeamInvitationService)
            mock_invite_service.create_invitation = AsyncMock(side_effect=ValueError("Invalid email format"))
            MockInviteService.return_value = mock_invite_service

            from mcpgateway.routers.teams import invite_team_member

            with pytest.raises(HTTPException) as exc_info:
                await invite_team_member(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "Invalid email format" in str(exc_info.value.detail)

    # =========================================================================
    # max_members Enforcement Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_create_team_non_admin_max_members_too_high(self, mock_user_context, mock_db):
        """Non-admin users cannot set max_members above the configured limit."""
        request = TeamCreateRequest(name="Test Team", description="desc", visibility="private", max_members=9999)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.allow_team_creation = True
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(side_effect=ValueError("max_members cannot exceed the configured limit of 100"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            with pytest.raises(HTTPException) as exc_info:
                await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "max_members cannot exceed" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_create_team_non_admin_max_members_at_limit(self, mock_user_context, mock_team, mock_db):
        """Non-admin users can set max_members exactly at the configured limit."""
        request = TeamCreateRequest(name="Test Team", description="desc", visibility="private", max_members=100)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.allow_team_creation = True
            mock_settings.max_members_per_team = 100
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=TeamSeedResult(team=mock_team))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            result = await create_team(request, BackgroundTasks(), current_user_ctx=mock_user_context, db=mock_db)
            assert result.id == mock_team.id

    @pytest.mark.asyncio
    async def test_create_team_admin_can_exceed_max_members(self, mock_admin_context, mock_team, mock_db):
        """Admin users can set max_members above the configured limit."""
        request = TeamCreateRequest(name="Test Team", description="desc", visibility="private", max_members=9999)

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.allow_team_creation = True
            mock_settings.max_members_per_team = 100
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.create_team_with_members = AsyncMock(return_value=TeamSeedResult(team=mock_team))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import create_team

            result = await create_team(request, BackgroundTasks(), current_user_ctx=mock_admin_context, db=mock_db)
            assert result.id == mock_team.id
            mock_service.create_team_with_members.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_team_non_admin_max_members_too_high(self, mock_user_context, mock_db):
        """Non-admin users cannot set max_members above the configured limit on update."""
        team_id = str(uuid4())
        request = TeamUpdateRequest(max_members=9999)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.max_members_per_team = 100
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(side_effect=ValueError("max_members cannot exceed the configured limit of 100"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            with pytest.raises(HTTPException) as exc_info:
                await update_team(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "max_members cannot exceed" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_update_team_non_admin_max_members_at_limit(self, mock_user_context, mock_team, mock_db):
        """Non-admin users can set max_members exactly at the configured limit on update."""
        team_id = str(uuid4())
        request = TeamUpdateRequest(max_members=100)

        with mock_permission_check(is_admin=False), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.max_members_per_team = 100
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(return_value=True)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            result = await update_team(team_id, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())
            assert result.id == mock_team.id

    @pytest.mark.asyncio
    async def test_update_team_admin_can_exceed_max_members(self, mock_admin_context, mock_team, mock_db):
        """Admin users can set max_members above the configured limit on update."""
        team_id = str(uuid4())
        request = TeamUpdateRequest(max_members=9999)

        with mock_permission_check(is_admin=True), patch("mcpgateway.routers.teams.settings") as mock_settings, patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_settings.max_members_per_team = 100
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_team = AsyncMock(return_value=True)
            mock_service.get_team_by_id = AsyncMock(return_value=mock_team)
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team

            result = await update_team(team_id, request, current_user=mock_admin_context, db=mock_db, http_request=make_test_scope_request())
            assert result.id == mock_team.id
            mock_service.update_team.assert_called_once()

    @pytest.mark.skip(reason="RBAC mocking complex - functionality covered by test_teams_v2.py")
    @pytest.mark.asyncio
    async def test_member_operations_with_invalid_role(self, mock_user_context, mock_db):
        """Test member operations with invalid role values."""
        team_id = str(uuid4())
        user_email = "member@example.com"
        request = TeamMemberUpdateRequest(role="member")  # Valid role

        with patch("mcpgateway.routers.teams.TeamManagementService") as MockService:
            mock_service = AsyncMock(spec=TeamManagementService)
            mock_service.get_user_role_in_team = AsyncMock(return_value="owner")
            mock_service.update_member_role = AsyncMock(side_effect=ValueError("Invalid role"))
            MockService.return_value = mock_service

            from mcpgateway.routers.teams import update_team_member

            with pytest.raises(HTTPException) as exc_info:
                await update_team_member(team_id, user_email, request, current_user=mock_user_context, db=mock_db, http_request=make_test_scope_request())

            assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
            assert "Invalid role" in str(exc_info.value.detail)
