# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/routers/teams.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Team Management Router.
This module provides FastAPI routes for team management including
team creation, member management, and invitation handling.

Examples:
    >>> from fastapi import FastAPI
    >>> from mcpgateway.routers.teams import teams_router
    >>> app = FastAPI()
    >>> app.include_router(teams_router, prefix="/teams", tags=["Teams"])
    >>> isinstance(teams_router, APIRouter)
    True
    >>> len(teams_router.routes) > 10  # Multiple team management endpoints
    True
"""

# Standard
from typing import Any, cast, List, Optional, Union

# Third-Party
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.auth_context import extract_token_team_ids, get_user_email
from mcpgateway.common.query_params import QueryPaginationCursor, QueryPaginationCursorGeneric
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import get_db
from mcpgateway.middleware.rbac import _ACCESS_DENIED_MSG, get_current_user_with_permissions, get_team_management_scope, require_permission, require_team_scope
from mcpgateway.schemas import (
    CursorPaginatedTeamsResponse,
    PaginatedTeamMembersResponse,
    SeededInvitationResponse,
    SeededMemberResponse,
    SuccessResponse,
    TeamCreateRequest,
    TeamCreateResponse,
    TeamDiscoveryResponse,
    TeamInvitationCreateResponse,
    TeamInvitationResponse,
    TeamInviteRequest,
    TeamJoinRequest,
    TeamJoinRequestResponse,
    TeamListResponse,
    TeamMemberAddRequest,
    TeamMemberResponse,
    TeamMemberUpdateRequest,
    TeamResponse,
    TeamUpdateRequest,
)
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.permission_service import PermissionService
from mcpgateway.services.team_invitation_service import (
    failed_invitation_delivery_result,
    InvitationEmailMismatchError,
    InvitationNotFoundError,
    TeamInvitationService,
)
from mcpgateway.services.team_management_service import (
    InvalidRoleError,
    JoinRequestNotFoundError,
    MemberAlreadyExistsError,
    TeamManagementError,
    TeamManagementService,
    TeamMemberAddError,
    TeamMemberLimitExceededError,
    TeamNameConflictError,
    TeamNotFoundError,
    UserNotFoundError,
    get_effective_max_members,
)

# Initialize logging
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

# Create router
teams_router = APIRouter()


# ---------------------------------------------------------------------------
# Team CRUD Operations
# ---------------------------------------------------------------------------


@teams_router.post("/", response_model=TeamCreateResponse, status_code=status.HTTP_201_CREATED)
@require_permission("teams.create")
async def create_team(
    request: TeamCreateRequest, background_tasks: BackgroundTasks, current_user_ctx: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db)
) -> TeamCreateResponse:
    """Create a new team, optionally seeding it with members.

    Members supplied in the request are routed by the server: an address that
    belongs to an active user is added to the team directly, anything else is
    sent an invitation. Team, memberships and invitations are written as one
    transaction, so a bad row fails the whole request rather than leaving a
    half-populated team behind.

    Args:
        request: Team creation request data
        background_tasks: Response-scoped background task scheduler
        current_user_ctx: Currently authenticated user context
        db: Database session

    Returns:
        TeamCreateResponse: Created team data, plus how each seeded member was resolved

    Raises:
        HTTPException 400: Active team with same name exists (platform admin callers).
        HTTPException 403: Team creation disabled; caller is not platform admin.
        HTTPException 409: Active team with same name exists (non-admin; generic message prevents name enumeration).
        HTTPException 500: Unexpected service error.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(create_team)
        True
    """
    # Default-deny: if the permission lookup fails before is_admin is assigned, treat the caller as
    # a non-admin so the name-conflict path (which references is_admin) stays safe.
    is_admin = False
    try:
        # Check admin permissions using PermissionService (handles both is_admin flag and RBAC)
        permission_service = PermissionService(db)
        is_admin = await permission_service.check_platform_admin_permission(
            current_user_ctx["email"],
            token_teams=current_user_ctx.get("token_teams"),
            token_use=current_user_ctx.get("token_use"),
        )

        if not settings.allow_team_creation and not is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Team creation is currently disabled")

        service = TeamManagementService(db)
        result = await service.create_team_with_members(
            name=request.name,
            description=request.description,
            created_by=current_user_ctx["email"],
            visibility=request.visibility,
            max_members=request.max_members,
            skip_limits=is_admin,
            members=request.members,
        )
        team = result.team

        # Build response BEFORE closing session to avoid lazy-load issues with get_member_count()
        response = TeamCreateResponse(
            id=team.id,
            name=team.name,
            slug=team.slug,
            description=team.description,
            created_by=team.created_by,
            is_personal=team.is_personal,
            visibility=team.visibility,
            max_members=team.max_members,
            member_count=team.get_member_count(),
            created_at=team.created_at,
            updated_at=team.updated_at,
            is_active=team.is_active,
            members_added=[SeededMemberResponse(email=member.email, role=member.role) for member in result.members_added],
            invitations_sent=[SeededInvitationResponse(email=invite.email, role=invite.role, invitation_id=invite.invitation_id) for invite in result.invitations_sent],
        )
        invitation_service = TeamInvitationService(db) if result.invitations_to_deliver else None
        db.commit()
        db.close()

        if invitation_service:
            background_tasks.add_task(
                invitation_service.deliver_invitation_emails,
                result.invitations_to_deliver,
                team.name,
                current_user_ctx.get("full_name") or current_user_ctx["email"],
            )
        return response
    except HTTPException:
        raise
    except TeamNameConflictError as e:
        # Active-slug collision. Disclose the specific conflict (which reveals a team with this
        # name exists) only to callers authorized to list all teams (platform admin). Everyone else
        # gets a generic conflict that does not leak team-name existence.
        logger.info("Team creation blocked by name conflict: %s", e)
        if is_admin:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A team with the same name could not be created",
        )
    except (ValueError, TeamManagementError) as e:
        # TeamManagementError covers the member-seeding failures (capacity, team limits)
        logger.error(f"Team creation failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Unexpected error creating team: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create team")


@teams_router.get("/", response_model=Union[TeamListResponse, CursorPaginatedTeamsResponse])
@require_permission("teams.read")
async def list_teams(
    skip: int = Query(0, ge=0, description="Number of teams to skip"),
    limit: int = Query(50, ge=1, le=settings.pagination_max_page_size, description="Number of teams to return"),
    cursor: QueryPaginationCursorGeneric = None,
    include_pagination: bool = Query(False, description="Include pagination metadata (cursor)"),
    search_query: Optional[str] = Query(None, max_length=500, description="Filter teams by a substring of name, slug, or description"),
    current_user_ctx: dict = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> Union[TeamListResponse, CursorPaginatedTeamsResponse]:
    """List teams visible to the caller.

    - Administrators see all non-personal teams plus their own personal team (paginated)
    - Regular users see only teams they are a member of (paginated client-side)
    - search_query, when set, narrows either population to teams whose name, slug, or
      description contains it (case-insensitive)

    Args:
        skip: Number of teams to skip for pagination
        limit: Maximum number of teams to return
        cursor: Pagination cursor
        include_pagination: Include pagination metadata
        search_query: Substring filter on name/slug/description
        current_user_ctx: Current user context with permissions and database session
        db: Database session

    Returns:
        Union[TeamListResponse, CursorPaginatedTeamsResponse]: List of teams

    Raises:
        HTTPException: If there's an error listing teams
    """
    try:
        service = TeamManagementService(db)

        teams_data = []
        next_cursor = None
        total = 0
        scoped_team_ids = extract_token_team_ids(current_user_ctx)

        # Normalise empty string to None so the value passed downstream is always either a
        # non-empty string or None — never an empty string that could be misread as an
        # explicit filter by future callers.
        search_query = search_query or None

        # Check admin permissions using PermissionService (handles both is_admin flag and RBAC)
        permission_service = PermissionService(db)
        has_admin_team_access = await permission_service.check_platform_admin_permission(
            current_user_ctx["email"],
            token_teams=current_user_ctx.get("token_teams"),
            token_use=current_user_ctx.get("token_use"),
        )

        if has_admin_team_access:
            # Use updated list_teams logic
            # If current request uses offset (skip), mapped to offset.
            # If cursor, mapped to cursor.
            # page is None, so returns Tuple
            # personal_owner_email includes the caller's own personal team alongside
            # all non-personal teams, matching the /admin/teams/partial admin view.
            # Without it, an admin whose only team is personal would get an empty list.
            result = await service.list_teams(
                limit=limit,
                offset=skip,
                cursor=cursor,
                personal_owner_email=current_user_ctx["email"],
                team_ids=scoped_team_ids,
                search_query=search_query,
            )
            # Result is tuple (list, next_cursor)
            teams_data, next_cursor = result

            # Get accurate total count for API consumers (not needed for cursor pagination
            # because CursorPaginatedTeamsResponse has no total field — skip the DB round-trip).
            if not include_pagination:
                total = await service.get_teams_count(personal_owner_email=current_user_ctx["email"], team_ids=scoped_team_ids, search_query=search_query)
        else:
            # Fallback to user teams and apply pagination locally.
            # Scope narrowing (scoped_team_ids) is applied BEFORE search so out-of-scope
            # teams can never be surfaced by a search_query match.
            user_teams = await service.get_user_teams(current_user_ctx["email"], include_personal=True)
            if scoped_team_ids is not None:
                allowed_team_ids = set(scoped_team_ids)
                user_teams = [team for team in user_teams if str(team.id) in allowed_team_ids]
            if search_query:
                needle = search_query.lower()
                # Keep fields in sync with _apply_team_list_filters(search_description=True)
                # in team_management_service.py — name, slug, description.
                user_teams = [team for team in user_teams if needle in team.name.lower() or needle in team.slug.lower() or needle in (team.description or "").lower()]
            total = len(user_teams)
            teams_data = user_teams[skip : skip + limit]

        # Batch fetch member counts with caching (N+1 elimination)
        team_ids = [str(team.id) for team in teams_data]
        member_counts = await service.get_member_counts_batch_cached(team_ids)

        team_responses = [
            TeamResponse(
                id=team.id,
                name=team.name,
                slug=team.slug,
                description=team.description,
                created_by=team.created_by,
                is_personal=team.is_personal,
                visibility=team.visibility,
                max_members=team.max_members,
                member_count=member_counts.get(str(team.id), 0),
                created_at=team.created_at,
                updated_at=team.updated_at,
                is_active=team.is_active,
            )
            for team in teams_data
        ]

        # Release transaction before response serialization
        db.commit()
        db.close()

        if include_pagination:
            return CursorPaginatedTeamsResponse(teams=team_responses, nextCursor=next_cursor)

        return TeamListResponse(teams=team_responses, total=total)
    except Exception as e:
        logger.error(f"Error listing teams: {SecurityValidator.sanitize_log_message(str(e))}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list teams")


@teams_router.get("/discover", response_model=List[TeamDiscoveryResponse])
@require_permission("teams.read")
async def discover_public_teams(
    skip: int = Query(0, ge=0, description="Number of teams to skip"),
    limit: int = Query(50, ge=1, le=settings.pagination_max_page_size, description="Number of teams to return"),
    current_user_ctx: dict = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> List[TeamDiscoveryResponse]:
    """Discover public teams that can be joined.

    Returns public teams that are discoverable to all authenticated users.
    Only shows teams where the current user is not already a member.

    Args:
        skip: Number of teams to skip for pagination
        limit: Maximum number of teams to return
        current_user_ctx: Current user context with permissions and database session
        db: Database session

    Returns:
        List[TeamDiscoveryResponse]: List of discoverable public teams

    Raises:
        HTTPException: If there's an error discovering teams
    """
    try:
        team_service = TeamManagementService(db)

        # Get public teams where user is not already a member
        public_teams = await team_service.discover_public_teams(current_user_ctx["email"], skip=skip, limit=limit)

        # Batch fetch member counts with caching (N+1 elimination)
        team_ids = [str(team.id) for team in public_teams]
        member_counts = await team_service.get_member_counts_batch_cached(team_ids)
        pending_requests = team_service.get_pending_join_requests_batch(current_user_ctx["email"], team_ids)

        discovery_responses = []
        for team in public_teams:
            has_pending_request = bool(pending_requests.get(str(team.id)))
            discovery_responses.append(
                TeamDiscoveryResponse(
                    id=team.id,
                    name=team.name,
                    description=team.description,
                    member_count=member_counts.get(str(team.id), 0),
                    max_members=get_effective_max_members(team),
                    has_pending_request=has_pending_request,
                    created_at=team.created_at,
                    is_joinable=not has_pending_request,
                )
            )

        # Release transaction before response serialization
        db.commit()
        db.close()

        return discovery_responses
    except Exception as e:
        logger.error(f"Error discovering public teams: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to discover teams")


@teams_router.get("/{team_id}", response_model=TeamResponse)
@require_permission("teams.read")
async def get_team(team_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request) -> TeamResponse:
    """Get a specific team by ID.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamResponse: Team data

    Raises:
        HTTPException: If team not found or access denied
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)
        team = await service.get_team_by_id(team_id)

        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        # Check if user has access to the team
        user_role = await service.get_user_role_in_team(current_user["email"], team_id)
        permission_service = PermissionService(db)
        is_admin = await permission_service.check_platform_admin_permission(
            current_user["email"],
            token_teams=current_user.get("token_teams"),
            token_use=current_user.get("token_use"),
        )
        if not user_role and not is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        team_obj = cast(Any, team)
        # Build response BEFORE closing session to avoid lazy-load issues with get_member_count()
        response = TeamResponse(
            id=team_obj.id,
            name=team_obj.name,
            slug=team_obj.slug,
            description=team_obj.description,
            created_by=team_obj.created_by,
            is_personal=team_obj.is_personal,
            visibility=team_obj.visibility,
            max_members=team_obj.max_members,
            member_count=team_obj.get_member_count(),
            created_at=team_obj.created_at,
            updated_at=team_obj.updated_at,
            is_active=team_obj.is_active,
        )
        db.commit()
        db.close()
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to get team")


@teams_router.put("/{team_id}", response_model=TeamResponse)
@require_permission("teams.update")
async def update_team(
    team_id: str, request: TeamUpdateRequest, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> TeamResponse:
    """Update a team.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        request: Team update request data
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamResponse: Updated team data

    Raises:
        HTTPException: If team not found, access denied, or update fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        # Check admin permissions using PermissionService (handles both is_admin flag and RBAC)
        permission_service = PermissionService(db)
        is_admin = await permission_service.check_platform_admin_permission(
            current_user["email"],
            token_teams=current_user.get("token_teams"),
            token_use=current_user.get("token_use"),
        )

        service = TeamManagementService(db)

        # Check if user is team owner or platform admin
        role = await service.get_user_role_in_team(current_user["email"], team_id)
        if role != "owner" and not is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        # Only pass max_members when explicitly provided in the request body
        # (including explicit null) so update_team can distinguish "not provided"
        # from "clear the per-team override".
        update_kwargs: dict[str, Any] = dict(team_id=team_id, name=request.name, description=request.description, visibility=request.visibility, skip_limits=is_admin)
        if "max_members" in request.model_fields_set:
            update_kwargs["max_members"] = request.max_members
        success = await service.update_team(**update_kwargs)

        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found or update failed")

        # Fetch the updated team to build the response
        team = await service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found after update")

        team_obj = cast(Any, team)
        # Build response BEFORE closing session to avoid lazy-load issues with get_member_count()
        response = TeamResponse(
            id=team_obj.id,
            name=team_obj.name,
            slug=team_obj.slug,
            description=team_obj.description,
            created_by=team_obj.created_by,
            is_personal=team_obj.is_personal,
            visibility=team_obj.visibility,
            max_members=team_obj.max_members,
            member_count=team_obj.get_member_count(),
            created_at=team_obj.created_at,
            updated_at=team_obj.updated_at,
            is_active=team_obj.is_active,
        )
        db.commit()
        db.close()
        return response
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Team update failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update team")


@teams_router.delete("/{team_id}", response_model=SuccessResponse)
@require_permission("teams.delete")
async def delete_team(team_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request) -> SuccessResponse:
    """Delete a team.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        SuccessResponse: Success confirmation

    Raises:
        HTTPException: If team not found, access denied, or deletion fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)

        # Check if user is team owner or platform admin
        role = await service.get_user_role_in_team(current_user["email"], team_id)
        permission_service = PermissionService(db)
        is_admin = await permission_service.check_platform_admin_permission(
            current_user["email"],
            token_teams=current_user.get("token_teams"),
            token_use=current_user.get("token_use"),
        )
        if role != "owner" and not is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        success = await service.delete_team(team_id, current_user["email"])
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        db.commit()
        db.close()
        return SuccessResponse(message="Team deleted successfully")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete team")


# ---------------------------------------------------------------------------
# Team Member Management
# ---------------------------------------------------------------------------


@teams_router.get("/{team_id}/members", response_model=Union[PaginatedTeamMembersResponse, List[TeamMemberResponse]])
@require_permission("teams.read")
async def list_team_members(
    team_id: str,
    cursor: QueryPaginationCursor = None,
    limit: Optional[int] = Query(None, ge=1, le=settings.pagination_max_page_size, description="Maximum number of members to return (default: 50)"),
    include_pagination: bool = Query(False, description="Include cursor pagination metadata in response"),
    current_user: dict = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
    *,
    http_request: Request,
) -> Union[PaginatedTeamMembersResponse, List[TeamMemberResponse]]:
    """List team members with cursor-based pagination.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        cursor: Pagination cursor for fetching the next set of results
        limit: Maximum number of members to return (default: 50)
        include_pagination: Whether to include cursor pagination metadata in the response (default: false)
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        PaginatedTeamMembersResponse with members and nextCursor if include_pagination=true, or
        List of team members if include_pagination=false

    Raises:
        HTTPException: If team not found or access denied
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)

        # Check if user has access to the team
        user_role = await service.get_user_role_in_team(current_user["email"], team_id)
        if not user_role:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        # Get members - service returns different types based on parameters:
        # - cursor=None, limit=None: List[Tuple] (backward compat)
        # - cursor or limit provided: Tuple[List[Tuple], next_cursor]
        result = await service.get_team_members(team_id, cursor=cursor, limit=limit)

        # Handle different return types from service
        if cursor is not None or limit is not None:
            # Cursor pagination was used - result is a tuple
            members, next_cursor = result
        else:
            # No pagination - result is a plain list
            members = result
            next_cursor = None

        # Convert to response objects
        member_responses = []
        for user, membership in members:
            member_responses.append(
                TeamMemberResponse(
                    id=membership.id,
                    team_id=membership.team_id,
                    user_email=membership.user_email,
                    role=membership.role,
                    joined_at=membership.joined_at,
                    invited_by=membership.invited_by,
                    is_active=membership.is_active,
                )
            )

        # Return with pagination metadata if requested
        db.commit()
        db.close()
        if include_pagination:
            return PaginatedTeamMembersResponse(members=member_responses, nextCursor=next_cursor)

        return member_responses
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing team members for team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list team members")


@teams_router.post("/{team_id}/members", response_model=TeamMemberResponse, status_code=status.HTTP_201_CREATED)
@require_permission("teams.manage_members")
async def add_team_member(
    team_id: str, request: TeamMemberAddRequest, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> TeamMemberResponse:
    """Add a new member to a team.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        request: Member add request data with email and role
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamMemberResponse: New member data

    Raises:
        HTTPException: If team not found, access denied, or add fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)

        # Check if user is team owner
        role = await service.get_user_role_in_team(current_user["email"], team_id)
        if role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        # Add member to team and get the created member directly
        member = await service.add_member_to_team(team_id, request.email, request.role, invited_by=current_user["email"])

        db.commit()
        db.close()
        return TeamMemberResponse.model_validate(member)
    except HTTPException:
        raise
    except InvalidRoleError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except TeamNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except UserNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except MemberAlreadyExistsError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except TeamMemberLimitExceededError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except TeamMemberAddError as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))
    except TeamManagementError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error adding team member {SecurityValidator.sanitize_log_message(request.email)} to team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to add team member")


@teams_router.put("/{team_id}/members/{user_email}", response_model=TeamMemberResponse)
@require_permission("teams.manage_members")
async def update_team_member(
    team_id: str, user_email: str, request: TeamMemberUpdateRequest, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> TeamMemberResponse:
    """Update a team member's role.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        user_email: Email of the member to update
        request: Member update request data
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamMemberResponse: Updated member data

    Raises:
        HTTPException: If member not found, access denied, or update fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)

        # Check if user is team owner
        role = await service.get_user_role_in_team(current_user["email"], team_id)
        if role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        success = await service.update_member_role(team_id, user_email, request.role)
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team member not found or update failed")

        # Fetch the updated member to build the response
        member = await service.get_member(team_id, user_email)
        if not member:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team member not found after update")

        db.commit()
        db.close()
        return TeamMemberResponse.model_validate(member)
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Member update failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating team member {SecurityValidator.sanitize_log_message(user_email)} in team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update team member")


@teams_router.delete("/{team_id}/members/{user_email}", response_model=SuccessResponse)
@require_permission("teams.manage_members")
async def remove_team_member(
    team_id: str, user_email: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> SuccessResponse:
    """Remove a team member.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        user_email: Email of the member to remove
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        SuccessResponse: Success confirmation

    Raises:
        HTTPException: If member not found, access denied, or removal fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        service = TeamManagementService(db)

        # Users can remove themselves, or owners can remove others
        current_user_role = await service.get_user_role_in_team(current_user["email"], team_id)
        if current_user["email"] != user_email and current_user_role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        success = await service.remove_member_from_team(team_id, user_email)
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team member not found")

        db.commit()
        db.close()
        return SuccessResponse(message="Team member removed successfully")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing team member {SecurityValidator.sanitize_log_message(user_email)} from team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to remove team member")


# ---------------------------------------------------------------------------
# Team Invitations
# ---------------------------------------------------------------------------


@teams_router.post("/{team_id}/invitations", response_model=TeamInvitationCreateResponse, status_code=status.HTTP_201_CREATED)
@require_permission("teams.manage_members")
async def invite_team_member(
    team_id: str, request: TeamInviteRequest, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> TeamInvitationCreateResponse:
    """Invite a user to join a team.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        request: Invitation request data
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamInvitationCreateResponse: Created invitation and email delivery data

    Raises:
        HTTPException: If team not found, access denied, or invitation fails
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        if not settings.allow_team_invitations:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Team invitations are currently disabled")

        team_service = TeamManagementService(db)
        invitation_service = TeamInvitationService(db)

        # Check if user is team owner
        role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        invitation = await invitation_service.create_invitation(team_id=team_id, email=str(request.email), role=request.role, invited_by=current_user["email"])
        if not invitation:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create invitation")

        # Get team name for response
        team = await team_service.get_team_by_id(team_id)
        team_name = team.name if team else "Unknown Team"

        db.commit()
        db.close()
        try:
            delivery = await invitation_service.deliver_invitation_email(
                invitation=invitation,
                team_name=team_name,
                inviter_name=current_user.get("full_name") or current_user["email"],
            )
        except Exception:  # pragma: no cover - final boundary after persistence
            logger.warning("Team invitation email delivery failed for invitation %s", SecurityValidator.sanitize_log_message(invitation.id))
            delivery = failed_invitation_delivery_result()

        return TeamInvitationCreateResponse(
            id=invitation.id,
            team_id=invitation.team_id,
            team_name=team_name,
            email=invitation.email,
            role=invitation.role,
            invited_by=invitation.invited_by,
            invited_at=invitation.invited_at,
            expires_at=invitation.expires_at,
            token=invitation.token,
            is_active=invitation.is_active,
            is_expired=invitation.is_expired(),
            invitation_url=delivery.invitation_url,
            email_delivery_status=delivery.status,
            warning=delivery.warning,
        )
    except HTTPException:
        raise
    except (ValueError, TeamMemberLimitExceededError) as e:
        logger.error(f"Team invitation failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating team invitation for team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create invitation")


@teams_router.get("/{team_id}/invitations", response_model=List[TeamInvitationResponse])
@require_permission("teams.read")
async def list_team_invitations(team_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request) -> List[TeamInvitationResponse]:
    """List team invitations.

    Args:
        http_request: Incoming request context.
        team_id: Team UUID
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        List[TeamInvitationResponse]: List of team invitations

    Raises:
        HTTPException: If team not found or access denied
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        team_service = TeamManagementService(db)
        invitation_service = TeamInvitationService(db)

        # Check if user is team owner
        role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        invitations = await invitation_service.get_team_invitations(team_id)

        # Get team name for responses
        team = await team_service.get_team_by_id(team_id)
        team_name = team.name if team else "Unknown Team"

        invitation_responses = []
        for invitation in invitations:
            invitation_responses.append(
                TeamInvitationResponse(
                    id=invitation.id,
                    team_id=invitation.team_id,
                    team_name=team_name,
                    email=invitation.email,
                    role=invitation.role,
                    invited_by=invitation.invited_by,
                    invited_at=invitation.invited_at,
                    expires_at=invitation.expires_at,
                    token=invitation.token,
                    is_active=invitation.is_active,
                    is_expired=invitation.is_expired(),
                )
            )

        db.commit()
        db.close()
        return invitation_responses
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing team invitations for team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list invitations")


@teams_router.post("/invitations/{token}/accept", response_model=TeamMemberResponse)
@require_permission("teams.join")
async def accept_team_invitation(token: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db)) -> TeamMemberResponse:
    """Accept a team invitation.

    Args:
        token: Invitation token
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamMemberResponse: New team member data

    Raises:
        HTTPException: If invitation not found, expired, or acceptance fails
    """
    try:
        invitation_service = TeamInvitationService(db)

        member = await invitation_service.accept_invitation(token, current_user["email"])
        if not member or not hasattr(member, "id"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid or expired invitation")

        db.commit()
        db.close()
        return TeamMemberResponse.model_validate(member)
    except HTTPException:
        raise
    except (ValueError, TeamMemberLimitExceededError) as e:
        logger.error(f"Invitation acceptance failed: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("Error accepting invitation: %s", e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to accept invitation")


@teams_router.post("/invitations/{token}/decline", response_model=SuccessResponse)
@require_permission("teams.join")
async def decline_team_invitation(token: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db)) -> SuccessResponse:
    """Decline an active team invitation addressed to the caller.

    Expired invitations may still be declined so they can be deactivated.

    Args:
        token: Invitation token
        current_user: Authenticated user context
        db: Database session

    Returns:
        SuccessResponse: Success confirmation

    Raises:
        HTTPException: If the invitation is missing, belongs to another user, or cannot be declined
    """
    user_email = get_user_email(current_user)
    try:
        await TeamInvitationService(db).decline_invitation(token, user_email)
        return SuccessResponse(message="Team invitation declined successfully")
    except InvitationNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found") from error
    except InvitationEmailMismatchError as error:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG) from error
    except Exception as error:
        logger.error("Error declining invitation for user %s: %s", SecurityValidator.sanitize_log_message(user_email), error)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to decline invitation") from error


@teams_router.delete("/invitations/{invitation_id}", response_model=SuccessResponse)
@require_permission("teams.manage_members")
async def cancel_team_invitation(invitation_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request) -> SuccessResponse:
    """Cancel a team invitation.

    Args:
        http_request: Incoming request context.
        invitation_id: Invitation UUID
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        SuccessResponse: Success confirmation

    Raises:
        HTTPException: If invitation not found, access denied, or cancellation fails
    """
    try:
        team_service = TeamManagementService(db)
        invitation_service = TeamInvitationService(db)

        # Get invitation to check team permissions
        # First-Party
        from mcpgateway.db import EmailTeamInvitation

        token_teams = await get_team_management_scope(http_request, current_user, db)
        query = db.query(EmailTeamInvitation).filter(EmailTeamInvitation.id == invitation_id)
        if token_teams is not None:
            query = query.filter(EmailTeamInvitation.team_id.in_(token_teams))
        invitation = query.first()
        if not invitation:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")

        # Check if user is team owner or the inviter
        role = await team_service.get_user_role_in_team(current_user["email"], invitation.team_id)
        if role != "owner" and current_user["email"] != invitation.invited_by:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_ACCESS_DENIED_MSG)

        success = await invitation_service.revoke_invitation(invitation_id, current_user["email"])
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")

        db.commit()
        db.close()
        return SuccessResponse(message="Team invitation cancelled successfully")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error cancelling invitation {invitation_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to cancel invitation")


@teams_router.post("/{team_id}/join", response_model=TeamJoinRequestResponse)
@require_permission("teams.join")
async def request_to_join_team(
    team_id: str,
    join_request: TeamJoinRequest,
    current_user: dict = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> TeamJoinRequestResponse:
    """Request to join a public team.

    Allows users to request membership in public teams. The request will be
    pending until approved by a team owner.

    Args:
        team_id: ID of the team to join
        join_request: Join request details including optional message
        current_user: Currently authenticated user
        db: Database session

    Returns:
        TeamJoinRequestResponse: Created join request details

    Raises:
        HTTPException: If team not found, not public, user already member, or request fails
    """
    try:
        if not settings.allow_team_join_requests:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Team join requests are currently disabled")

        team_service = TeamManagementService(db)

        # Validate team exists and is public
        team = await team_service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        if team.visibility != "public":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Can only request to join public teams")

        # Check if user is already a member
        user_role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if user_role:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User is already a member of this team")

        # Create join request
        join_req = await team_service.create_join_request(team_id=team_id, user_email=current_user["email"], message=join_request.message)

        db.commit()
        db.close()
        return TeamJoinRequestResponse(
            id=join_req.id,
            team_id=join_req.team_id,
            team_name=team.name,
            user_email=join_req.user_email,
            message=join_req.message,
            status=join_req.status,
            requested_at=join_req.requested_at,
            expires_at=join_req.expires_at,
        )
    except ValueError as e:
        # Handle validation errors with 400 Bad Request
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating join request for team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create join request")


@teams_router.delete("/{team_id}/leave", response_model=SuccessResponse)
@require_permission("teams.join")
async def leave_team(team_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request) -> SuccessResponse:
    """Leave a team.

    Allows users to remove themselves from a team. Cannot leave personal teams
    or if they are the last owner of a team.

    Args:
        http_request: Incoming request context.
        team_id: ID of the team to leave
        current_user: Currently authenticated user
        db: Database session

    Returns:
        SuccessResponse: Confirmation of leaving the team

    Raises:
        HTTPException: If team not found, user not member, cannot leave personal team, or last owner
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        team_service = TeamManagementService(db)

        # Validate team exists
        team = await team_service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        # Cannot leave personal team
        if team.is_personal:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot leave personal team")

        # Check if user is member
        user_role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if not user_role:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User is not a member of this team")

        # Remove user from team
        success = await team_service.remove_member_from_team(team_id, current_user["email"], removed_by=current_user["email"])
        if not success:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot leave team - you may be the last owner")

        db.commit()
        db.close()
        return SuccessResponse(message="Successfully left the team")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error leaving team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to leave team")


@teams_router.get("/{team_id}/join-requests", response_model=List[TeamJoinRequestResponse])
@require_permission("teams.manage_members")
async def list_team_join_requests(
    team_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> List[TeamJoinRequestResponse]:
    """List pending join requests for a team.

    Only team owners can view join requests for their teams.

    Args:
        http_request: Incoming request context.
        team_id: ID of the team
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        List[TeamJoinRequestResponse]: List of pending join requests

    Raises:
        HTTPException: If team not found or user not authorized
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        team_service = TeamManagementService(db)

        # Validate team exists and user is owner
        team = await team_service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        user_role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if user_role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only team owners can view join requests")

        # Get join requests
        join_requests = await team_service.list_join_requests(team_id)

        result = [
            TeamJoinRequestResponse(
                id=req.id,
                team_id=req.team_id,
                team_name=team.name,
                user_email=req.user_email,
                message=req.message,
                status=req.status,
                requested_at=req.requested_at,
                expires_at=req.expires_at,
            )
            for req in join_requests
        ]
        db.commit()
        db.close()
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing join requests for team {SecurityValidator.sanitize_log_message(team_id)}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to list join requests")


@teams_router.post("/{team_id}/join-requests/{request_id}/approve", response_model=TeamMemberResponse)
@require_permission("teams.manage_members")
async def approve_join_request(
    team_id: str, request_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> TeamMemberResponse:
    """Approve a team join request.

    Only team owners can approve join requests for their teams.

    Args:
        http_request: Incoming request context.
        team_id: ID of the team
        request_id: ID of the join request
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        TeamMemberResponse: New team member data

    Raises:
        HTTPException: If request not found or user not authorized
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        team_service = TeamManagementService(db)

        # Validate team exists and user is owner
        team = await team_service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        user_role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if user_role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only team owners can approve join requests")

        # Approve join request
        member = await team_service.approve_join_request(team_id, request_id, approved_by=current_user["email"])

        db.commit()
        db.close()
        return TeamMemberResponse(
            id=member.id,
            team_id=member.team_id,
            user_email=member.user_email,
            role=member.role,
            joined_at=member.joined_at,
            invited_by=member.invited_by,
            is_active=member.is_active,
        )
    except JoinRequestNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except (ValueError, TeamMemberLimitExceededError) as e:
        error_msg = str(e)
        if "maximum team limit" in error_msg:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot approve: {error_msg.lower()}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error approving join request {request_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to approve join request")


@teams_router.delete("/{team_id}/join-requests/{request_id}", response_model=SuccessResponse)
@require_permission("teams.manage_members")
async def reject_join_request(
    team_id: str, request_id: str, current_user: dict = Depends(get_current_user_with_permissions), db: Session = Depends(get_db), *, http_request: Request
) -> SuccessResponse:
    """Reject a team join request.

    Only team owners can reject join requests for their teams.

    Args:
        http_request: Incoming request context.
        team_id: ID of the team
        request_id: ID of the join request
        current_user: Authenticated user context dict with email and permissions
        db: Database session

    Returns:
        SuccessResponse: Confirmation of rejection

    Raises:
        HTTPException: If request not found or user not authorized
    """
    await require_team_scope(http_request, current_user, team_id, db)
    try:
        team_service = TeamManagementService(db)

        # Validate team exists and user is owner
        team = await team_service.get_team_by_id(team_id)
        if not team:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Team not found")

        user_role = await team_service.get_user_role_in_team(current_user["email"], team_id)
        if user_role != "owner":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only team owners can reject join requests")

        # Reject join request
        await team_service.reject_join_request(team_id, request_id, rejected_by=current_user["email"])

        db.commit()
        db.close()
        return SuccessResponse(message="Join request rejected successfully")
    except JoinRequestNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rejecting join request {request_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to reject join request")
