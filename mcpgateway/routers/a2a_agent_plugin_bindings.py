# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/routers/a2a_agent_plugin_bindings.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

A2A Agent Plugin Bindings Router.
Provides endpoints for configuring per-agent per-tenant plugin policies for A2A agents.

Endpoints:
    POST   /v1/a2a-agents/plugin-bindings                              — Create or update a binding (upsert)
    GET    /v1/a2a-agents/plugin-bindings                              — List all bindings
    GET    /v1/a2a-agents/plugin-bindings/{team_id}                    — List bindings for a specific team
    DELETE /v1/a2a-agents/plugin-bindings?binding_reference_id={ref}   — Delete all bindings by external reference ID
    DELETE /v1/a2a-agents/plugin-bindings/{id}                         — Delete a binding by UUID
"""

# Standard
from typing import Any, Dict, List, Optional

# Third-Party
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.db import A2AAgentPluginBinding, get_db
from mcpgateway.middleware.rbac import get_authorized_teams, get_current_user_with_permissions, require_permission
from mcpgateway.plugins import get_plugin_manager_factory, publish_binding_change, publish_team_binding_change, reload_plugin_context
from mcpgateway.plugins.gateway_plugin_manager import CONTEXT_ID_SEPARATOR, make_agent_context_id
from mcpgateway.schemas import A2AAgentPluginBindingListResponse, A2AAgentPluginBindingRequest, A2AAgentPluginBindingResponse
from mcpgateway.services.a2a_agent_plugin_binding_service import a2a_binding_team_scope as _allowed_teams_from_ctx
from mcpgateway.services.a2a_agent_plugin_binding_service import A2AAgentPluginBindingForbiddenError, A2AAgentPluginBindingNotFoundError, A2AAgentPluginBindingService
from mcpgateway.services.logging_service import LoggingService

logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

router = APIRouter(prefix="/v1/a2a-agents/plugin-bindings", tags=["A2A Agent Plugin Bindings"])

_service = A2AAgentPluginBindingService()


async def _reload_and_publish_agent_context(ctx_id: str) -> None:
    """Reload one agent context locally and publish the change to peers.

    Args:
        ctx_id: Agent context ID to refresh.
    """
    await reload_plugin_context(ctx_id)
    if not await publish_binding_change(ctx_id):
        logger.error("A2A agent plugin binding change for %s was not published to peer workers", ctx_id)


async def _invalidate_and_publish_team_agents(team_id: str) -> None:
    """Evict every cached agent context of a team and publish the team-wide change.

    Args:
        team_id: Team whose agent contexts a wildcard binding affects.
    """
    factory = get_plugin_manager_factory()
    if factory is not None:
        await factory.invalidate_team(team_id, CONTEXT_ID_SEPARATOR, kind="agent")
    if not await publish_team_binding_change(team_id, kind="agent"):
        logger.error("A2A agent plugin binding change for team %s was not published to peer workers", team_id)


async def _invalidate_and_broadcast(bindings: List[A2AAgentPluginBindingResponse]) -> None:
    """Evict local caches and broadcast pub/sub frames for a batch of bindings.

    Wildcard bindings (``agent_name == "*"``) affect every cached context for
    the team, so they go through the team-wide channel; specific bindings only
    evict the one context. Each context and team runs in its own ``try`` so one
    failure never skips the others. A failed publish is logged as an error.

    Args:
        bindings: Bindings that were created, updated, or deleted.
    """
    wildcard_teams = {b.team_id for b in bindings if b.agent_name == "*"}
    specific_ctx_ids = {make_agent_context_id(b.team_id, b.agent_name) for b in bindings if b.agent_name != "*"}

    for ctx_id in specific_ctx_ids:
        try:
            await _reload_and_publish_agent_context(ctx_id)
        except Exception as exc:  # pylint: disable=broad-except
            logger.error("A2A agent plugin binding cache invalidation failed for %s after commit: %s", ctx_id, exc)

    for team_id in wildcard_teams:
        try:
            await _invalidate_and_publish_team_agents(team_id)
        except Exception as exc:  # pylint: disable=broad-except
            logger.error("A2A agent plugin binding cache invalidation failed for team %s after commit: %s", team_id, exc)


async def invalidate_committed_bindings(bindings: List[A2AAgentPluginBindingResponse]) -> None:
    """Evict and broadcast caches after bindings are committed, logging any failure.

    The binding rows are already saved when this runs, so a cache or Redis
    failure must not fail the caller's request. Peers converge on the next
    invalidation or listener reconnect. Every REST and Admin write path uses
    this one policy.

    Args:
        bindings: Bindings that were created, updated, or deleted.
    """
    try:
        await _invalidate_and_broadcast(bindings)
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("A2A agent plugin binding cache invalidation failed after commit: %s", exc)


# ---------------------------------------------------------------------------
# POST — upsert binding
# ---------------------------------------------------------------------------


@router.post("/", response_model=A2AAgentPluginBindingResponse, status_code=status.HTTP_200_OK)
@require_permission("tools.manage_plugins")
async def upsert_a2a_agent_plugin_binding(
    request: A2AAgentPluginBindingRequest,
    current_user_ctx: Dict[str, Any] = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
    team_id: str = Query(..., min_length=1, description="Team ID to create the binding for"),
) -> A2AAgentPluginBindingResponse:
    """Create or update an A2A agent plugin binding.

    Each (team_id, agent_name, plugin_id) triple is upserted:
    - Existing rows are updated in place (id and created_* fields preserved).
    - New rows are inserted.

    Args:
        request: Validated binding payload.
        current_user_ctx: Authenticated user context.
        db: Database session.
        team_id: Team ID to create the binding for (required query parameter).

    Returns:
        A2AAgentPluginBindingResponse: The created or updated binding.

    Raises:
        HTTPException: 400 if the request payload is invalid, 403 if the caller lacks permission.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(upsert_a2a_agent_plugin_binding)
        True
    """
    try:
        caller_email: str = current_user_ctx["email"]
        allowed_teams = await get_authorized_teams(current_user_ctx, "tools.manage_plugins", _allowed_teams_from_ctx(current_user_ctx), db=db, candidate_teams={team_id})
        user_teams: set = set() if allowed_teams is None else allowed_teams

        if allowed_teams is not None and team_id not in user_teams:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized to configure bindings for team: {team_id}",
            )

        binding = _service.upsert_binding(
            db=db,
            team_id=team_id,
            agent_name=request.agent_name,
            plugin_id=request.plugin_id,
            mode=request.mode,
            priority=request.priority,
            config=request.config,
            on_error=request.on_error,
            caller_email=caller_email,
            binding_reference_id=request.binding_reference_id,
        )
        db.commit()
        await invalidate_committed_bindings([binding])
        return binding
    except ValueError as exc:
        logger.error("Failed to upsert A2A agent plugin binding: %s", exc)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# GET — list all bindings
# ---------------------------------------------------------------------------


@router.get("/", response_model=A2AAgentPluginBindingListResponse)
@require_permission("tools.read")
async def list_a2a_agent_plugin_bindings(
    binding_reference_id: Optional[str] = None,
    agent_name: Optional[str] = Query(None, description="Return only bindings for this agent name"),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Maximum number of results"),
    offset: Optional[int] = Query(None, ge=0, description="Number of results to skip"),
    current_user_ctx: Dict[str, Any] = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> A2AAgentPluginBindingListResponse:
    """List all A2A agent plugin bindings across all teams.

    Callers with tools.read can read the full config of visible team bindings.
    Reading requires no tools.manage_plugins permission.

    Args:
        binding_reference_id: Optional filter — return only bindings with this reference ID.
        agent_name: Optional filter — return only bindings for this agent name.
        limit: Maximum number of results to return.
        offset: Number of results to skip.
        current_user_ctx: Authenticated user context.
        db: Database session.

    Returns:
        A2AAgentPluginBindingListResponse: Paginated bindings.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(list_a2a_agent_plugin_bindings)
        True
    """
    limit_val = limit if isinstance(limit, int) else 100
    offset_val = offset if isinstance(offset, int) else 0
    allowed_teams = _allowed_teams_from_ctx(current_user_ctx)
    bindings, total = _service.list_bindings(
        db, team_id=None, binding_reference_id=binding_reference_id, limit=limit_val, offset=offset_val, allowed_teams=allowed_teams, agent_name=agent_name if isinstance(agent_name, str) else None
    )
    return A2AAgentPluginBindingListResponse(bindings=bindings, total=total)


# ---------------------------------------------------------------------------
# GET /{team_id} — list bindings for a team
# ---------------------------------------------------------------------------


@router.get("/{team_id}", response_model=A2AAgentPluginBindingListResponse)
@require_permission("tools.read")
async def list_a2a_agent_plugin_bindings_for_team(
    team_id: str,
    binding_reference_id: Optional[str] = None,
    agent_name: Optional[str] = Query(None, description="Return only bindings for this agent name"),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Maximum number of results"),
    offset: Optional[int] = Query(None, ge=0, description="Number of results to skip"),
    current_user_ctx: Dict[str, Any] = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> A2AAgentPluginBindingListResponse:
    """List all A2A agent plugin bindings for a specific team.

    Callers with tools.read can read the full config of visible team bindings.
    Reading requires no tools.manage_plugins permission.

    Args:
        team_id: Team identifier to filter by.
        binding_reference_id: Optional filter — return only bindings with this reference ID.
        agent_name: Optional filter — return only bindings for this agent name.
        limit: Maximum number of results to return.
        offset: Number of results to skip.
        current_user_ctx: Authenticated user context.
        db: Database session.

    Returns:
        A2AAgentPluginBindingListResponse: Bindings for the specified team.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(list_a2a_agent_plugin_bindings_for_team)
        True
    """
    allowed_teams = _allowed_teams_from_ctx(current_user_ctx)
    limit_val = limit if isinstance(limit, int) else 100
    offset_val = offset if isinstance(offset, int) else 0
    bindings, total = _service.list_bindings(
        db, team_id=team_id, binding_reference_id=binding_reference_id, limit=limit_val, offset=offset_val, allowed_teams=allowed_teams, agent_name=agent_name if isinstance(agent_name, str) else None
    )
    return A2AAgentPluginBindingListResponse(bindings=bindings, total=total)


# ---------------------------------------------------------------------------
# DELETE / — remove all bindings by external reference ID
# ---------------------------------------------------------------------------


@router.delete("/", response_model=A2AAgentPluginBindingListResponse, status_code=status.HTTP_200_OK)
@require_permission("tools.manage_plugins")
async def delete_a2a_agent_plugin_bindings_by_reference(
    binding_reference_id: str = Query(..., min_length=1, description="External reference ID whose bindings to delete"),
    current_user_ctx: Dict[str, Any] = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> A2AAgentPluginBindingListResponse:
    """Delete all bindings associated with an external reference ID.

    Intended for use by external systems that need to remove all ContextForge
    bindings tied to one of their own reference objects without knowing the
    internal ContextForge UUIDs.

    Returns the deleted records (empty list if none matched — not an error).

    Non-admin callers can delete bindings only in teams where they can manage plugins.
    Skip bindings in other teams.

    Args:
        binding_reference_id: The external reference ID whose bindings to delete.
        current_user_ctx: Authenticated user context.
        db: Database session.

    Returns:
        A2AAgentPluginBindingListResponse: All deleted binding records.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(delete_a2a_agent_plugin_bindings_by_reference)
        True
    """
    allowed_teams = await get_authorized_teams(current_user_ctx, "tools.manage_plugins", _allowed_teams_from_ctx(current_user_ctx), db=db)
    deleted: List[A2AAgentPluginBindingResponse] = _service.delete_bindings_by_reference(db, binding_reference_id, allowed_teams=allowed_teams)
    db.commit()
    await invalidate_committed_bindings(deleted)
    return A2AAgentPluginBindingListResponse(bindings=deleted, total=len(deleted))


# ---------------------------------------------------------------------------
# DELETE /{id} — remove a binding by its UUID
# ---------------------------------------------------------------------------


@router.delete("/{binding_id}", response_model=A2AAgentPluginBindingResponse, status_code=status.HTTP_200_OK)
@require_permission("tools.manage_plugins")
async def delete_a2a_agent_plugin_binding(
    binding_id: str,
    current_user_ctx: Dict[str, Any] = Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> A2AAgentPluginBindingResponse:
    """Delete an A2A agent plugin binding by its unique ID.

    Returns the full details of the deleted binding so callers can
    confirm exactly what was removed without a prior GET.

    Args:
        binding_id: UUID of the binding to delete.
        current_user_ctx: Authenticated user context.
        db: Database session.

    Returns:
        A2AAgentPluginBindingResponse: The deleted binding record.

    Raises:
        HTTPException: 403 if the caller cannot manage plugins in the binding's team.
        HTTPException: 404 if no binding with the given ID exists.

    Examples:
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(delete_a2a_agent_plugin_binding)
        True
    """
    try:
        allowed_teams = _allowed_teams_from_ctx(current_user_ctx)
        if allowed_teams is not None:
            binding = db.get(A2AAgentPluginBinding, binding_id)
            if binding is None:
                raise A2AAgentPluginBindingNotFoundError(f"Binding '{binding_id}' not found")
            allowed_teams = await get_authorized_teams(current_user_ctx, "tools.manage_plugins", allowed_teams, db=db, candidate_teams={binding.team_id})
            if allowed_teams is not None and binding.team_id not in allowed_teams:
                raise A2AAgentPluginBindingForbiddenError(f"Not authorized to delete binding '{binding_id}' for team '{binding.team_id}'")
        deleted = _service.delete_binding(db, binding_id, allowed_teams=allowed_teams)
        db.commit()
        await invalidate_committed_bindings([deleted])
        return deleted
    except A2AAgentPluginBindingNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except A2AAgentPluginBindingForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
