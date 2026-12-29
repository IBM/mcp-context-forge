# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/server_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

ContextForge Server Service

This module implements server management for the MCP Servers Catalog.
It handles server registration, listing, retrieval, updates, activation toggling, and deletion.
It also publishes event notifications for server changes.
"""

# Standard
import asyncio
import binascii
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timezone
from functools import cache as memoize_once
from typing import Any, AsyncGenerator, cast, Dict, List, NamedTuple, Optional, Sequence, Union
from uuid import uuid4

# Third-Party
import httpx
from pydantic import ValidationError
from sqlalchemy import and_, delete, desc, or_, select, union, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import joinedload, selectinload, Session

# First-Party
from mcpgateway.common.models import DEFAULT_SERVER_INSTRUCTIONS
from mcpgateway.config import settings
from mcpgateway.db import A2AAgent as DbA2AAgent
from mcpgateway.db import Base, get_for_update, server_a2a_association, server_prompt_association, server_resource_association, server_tool_association, ServerMetric, ServerMetricsHourly, SessionLocal
from mcpgateway.db import EmailTeam as DbEmailTeam
from mcpgateway.db import EmailTeamMember as DbEmailTeamMember
from mcpgateway.db import Gateway as DbGateway
from mcpgateway.db import Prompt as DbPrompt
from mcpgateway.db import Resource as DbResource
from mcpgateway.db import Server as DbServer
from mcpgateway.db import ServerInterface as DbServerInterface
from mcpgateway.db import Tool as DbTool
from mcpgateway.schemas import interface_identity, ServerCreate, ServerInterfaceInput, ServerMetrics, ServerRead, ServerUpdate, TopPerformer
from mcpgateway.services.audit_trail_service import get_audit_trail_service
from mcpgateway.services.base_service import BaseService
from mcpgateway.services.dataplane_publisher.dataplane_publisher import notify_dataplane
from mcpgateway.services.encryption_service import decrypt_oauth_config_for_runtime, protect_oauth_config_for_storage
from mcpgateway.services.import_effects import after_import_commit, after_import_commit_sync
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.metrics_cleanup_service import delete_metrics_in_batches, pause_rollup_during_purge
from mcpgateway.services.performance_tracker import get_performance_tracker
from mcpgateway.services.structured_logger import get_structured_logger
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.utils.admin_check import a2a_tool_references_agent, agent_visible_to, is_admin_bypass_granted
from mcpgateway.utils.error_formatter import PublicValidationError, unexpected_error_detail
from mcpgateway.utils.metrics_common import build_top_performers
from mcpgateway.utils.pagination import unified_paginate
from mcpgateway.utils.server_oauth import resolve_server_oauth_issuers, server_oauth_is_approved
from mcpgateway.utils.server_urls import build_server_display_url
from mcpgateway.utils.sqlalchemy_modifier import json_contains_tag_expr

# ---------------------------------------------------------------------------
# Server-associable entity registry
# ---------------------------------------------------------------------------
# The single source of truth for entity types that have many-to-many
# relationships with DbServer.  All other metadata (relationship attribute
# name, schema input field, selectinload options) is derived from
# SQLAlchemy mapper introspection so that adding a fifth entity type
# requires only one new entry here.

SERVER_ASSOCIABLE_ENTITY_MODELS: tuple[type[Base], ...] = (DbTool, DbResource, DbPrompt, DbA2AAgent)


class _AssociationType(NamedTuple):
    """Metadata for a single server-associable entity type."""

    model: type[Base]
    rel_attr: str
    input_field: str
    label: str


class _ServerAccessRecord(NamedTuple):
    """Minimal server fields required for a Layer 1 visibility decision."""

    id: str
    visibility: str
    team_id: Optional[str]
    owner_email: Optional[str]


_server_rels: dict[type[Base], Any] = {rel.mapper.class_: rel for rel in sa_inspect(DbServer).relationships if rel.mapper.class_ in set(SERVER_ASSOCIABLE_ENTITY_MODELS)}
_LABEL_OVERRIDES: dict[type[Base], str] = {DbA2AAgent: "A2A Agent"}

SERVER_ASSOCIATION_TYPES: list[_AssociationType] = [
    _AssociationType(
        model=m,
        rel_attr=_server_rels[m].key,
        input_field=f"associated_{_server_rels[m].key}",
        label=_LABEL_OVERRIDES.get(m, m.__name__),
    )
    for m in SERVER_ASSOCIABLE_ENTITY_MODELS
]

SERVER_ASSOCIATION_SELECTINLOADS: list[Any] = [
    *(selectinload(getattr(DbServer, at.rel_attr)) for at in SERVER_ASSOCIATION_TYPES),
    selectinload(DbServer.a2a_agents).selectinload(DbA2AAgent.tool),
]

# Cache import (lazy to avoid circular dependencies)
_REGISTRY_CACHE = None
_TOOL_LOOKUP_CACHE = None


def _get_registry_cache():
    """Get registry cache singleton lazily.

    Returns:
        RegistryCache instance.
    """
    global _REGISTRY_CACHE  # pylint: disable=global-statement
    if _REGISTRY_CACHE is None:
        # First-Party
        from mcpgateway.cache.registry_cache import registry_cache  # pylint: disable=import-outside-toplevel

        _REGISTRY_CACHE = registry_cache
    return _REGISTRY_CACHE


def _get_tool_lookup_cache() -> Any:
    """Get tool lookup cache singleton lazily.

    Returns:
        ToolLookupCache instance.
    """
    global _TOOL_LOOKUP_CACHE  # pylint: disable=global-statement
    if _TOOL_LOOKUP_CACHE is None:
        # First-Party
        from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache  # pylint: disable=import-outside-toplevel

        _TOOL_LOOKUP_CACHE = tool_lookup_cache
    return _TOOL_LOOKUP_CACHE


def _validate_server_team_assignment(db: Session, user_email: Optional[str], target_team_id: Optional[str]) -> None:
    """Validate team assignment and ownership requirements for server updates.

    Args:
        db: Database session used for membership checks.
        user_email: Requesting user email. When omitted, ownership checks are skipped
            for system/internal update paths.
        target_team_id: Team identifier to validate.

    Raises:
        ValueError: If team ID is missing, team does not exist, or caller is not
            an active team owner.
    """
    if not target_team_id:
        raise PublicValidationError("Cannot set visibility to 'team' without a team_id")

    team = db.query(DbEmailTeam).filter(DbEmailTeam.id == target_team_id).first()
    if not team:
        raise PublicValidationError(f"Team {target_team_id} not found")

    # Preserve existing behavior for system/internal updates where
    # user context may be intentionally omitted.
    if not user_email:
        return

    membership = (
        db.query(DbEmailTeamMember)
        .filter(DbEmailTeamMember.team_id == target_team_id, DbEmailTeamMember.user_email == user_email, DbEmailTeamMember.is_active, DbEmailTeamMember.role == "owner")
        .first()
    )
    if not membership:
        raise PublicValidationError("User membership in team not sufficient for this update.")


# Initialize logging service first
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)


class ServerError(Exception):
    """Base class for server-related errors."""


class ServerAssociationVisibilityError(ServerError):
    """Raised when a requested association cannot be attached."""


class ServerNotFoundError(ServerError):
    """Raised when a requested server is not found."""


class ServerLockConflictError(ServerError):
    """Raised when a server row is locked by another transaction."""


class ServerNameConflictError(ServerError):
    """Raised when a server name conflicts with an existing one."""

    def __init__(self, name: str, enabled: bool = True, server_id: Optional[str] = None, visibility: str = "public") -> None:
        """
        Initialize a ServerNameConflictError exception.

        This exception indicates a server name conflict, with additional context about visibility,
        whether the conflicting server is active, and its ID if known. The error message starts
        with the visibility information.

        Visibility rules:
            - public: Restricts server names globally (across all teams).
            - team: Restricts server names only within the same team.

        Args:
            name: The server name that caused the conflict.
            enabled: Whether the conflicting server is currently active. Defaults to True.
            server_id: The ID of the conflicting server, if known. Only included in message for inactive servers.
            visibility: The visibility of the conflicting server (e.g., "public", "private", "team").

        Examples:
            >>> error = ServerNameConflictError("My Server")
            >>> str(error)
            'Public Server already exists with name: My Server'
            >>> error = ServerNameConflictError("My Server", enabled=False, server_id=123)
            >>> str(error)
            'Public Server already exists with name: My Server (currently inactive, ID: 123)'
            >>> error.enabled
            False
            >>> error.server_id
            123
            >>> error = ServerNameConflictError("My Server", enabled=False, visibility="team")
            >>> str(error)
            'Team Server already exists with name: My Server (currently inactive, ID: None)'
            >>> error.enabled
            False
            >>> error.server_id is None
            True
        """
        self.name = name
        self.enabled = enabled
        self.server_id = server_id
        message = f"{visibility.capitalize()} Server already exists with name: {name}"
        if not enabled:
            message += f" (currently inactive, ID: {server_id})"
        super().__init__(message)


def _sync_agent_tools(server: DbServer, dropped_agents: Optional[List[DbA2AAgent]] = None) -> None:
    """Sync the derived tools of the A2A agents on a server.

    MCP clients list a server's tools from ``server_tool_association``. They never read
    ``server_a2a_association``. An agent is callable through a server only when its
    derived tool is in ``server.tools``. The tool of each associated agent is attached,
    and the tool of each dropped agent is detached.

    Args:
        server: Server ORM instance to modify.
        dropped_agents: Agents the caller detached in this change. Their derived tools leave the server,
            unless an agent that stays on the server uses the same tool.
    """
    current = {tool.id for tool in server.tools}
    still_used = set()
    for agent in server.a2a_agents:
        tool = agent.tool
        if tool is None or not a2a_tool_references_agent(tool, agent.id):
            continue
        still_used.add(tool.id)
        if tool.id not in current:
            server.tools.append(tool)
            current.add(tool.id)
            logger.info("A2A agent %s tool %s attached to server %s", agent.name, tool.id, server.name)
    still_attached = {agent.id for agent in server.a2a_agents}
    for agent in dropped_agents or []:
        tool = agent.tool
        if agent.id not in still_attached and tool is not None and tool.id not in still_used and tool.id in current and a2a_tool_references_agent(tool, agent.id):
            server.tools.remove(tool)
            current.discard(tool.id)
            logger.info("A2A agent %s tool %s detached from server %s", agent.name, tool.id, server.name)


def _require_visible_a2a_agents(db: Session, agent_ids: Optional[Sequence[str]], user_email: Optional[str], token_teams: Optional[List[str]], attached: Sequence[DbA2AAgent] = ()) -> None:
    """Reject agent IDs that the caller cannot see.

    A missing agent and an invisible agent raise the same error, so the error does not reveal
    whether an ID exists. Agents already attached to the server stay allowed.

    Args:
        db: Database session.
        agent_ids: Agent IDs the request attaches to the server.
        user_email: Email of the caller, for owner matching.
        token_teams: Teams of the caller token. ``None`` is the admin bypass, ``[]`` is public-only.
        attached: Agents already attached to the server. They need no new check.

    Raises:
        ServerError: If any requested agent is missing or not visible to the caller.
    """
    already_attached = {agent.id for agent in attached}
    requested = {id_.strip() for id_ in agent_ids or [] if id_ and id_.strip()} - already_attached
    if not requested:
        return
    agents = db.execute(select(DbA2AAgent).where(DbA2AAgent.id.in_(requested))).scalars().all()
    visible = {agent.id for agent in agents if agent_visible_to(db, agent, user_email, token_teams)}
    unavailable = requested - visible
    if unavailable:
        raise ServerError(f"A2A Agents with ids {sorted(unavailable)} do not exist.")


def _requested_association_ids(raw_ids: Optional[Sequence[str]], attached: Sequence[Any] = ()) -> set[str]:
    """Return association IDs the caller must be allowed to attach.

    Args:
        raw_ids: IDs already normalized by the request schema.
        attached: Items already on the server. Their IDs need no new check.

    Returns:
        Requested IDs that are not already attached.
    """
    already_attached = {item.id for item in attached}
    return {id_ for id_ in raw_ids or () if id_} - already_attached


async def _tool_visible_to(db: Session, tool: Any, user_email: Optional[str], token_teams: Optional[List[str]], resolve_team_ids: Callable[[], Collection[str]]) -> bool:
    """Return whether the caller can see a tool, using the shared tool visibility rule.

    Args:
        db: Database session.
        tool: Tool ORM object or stand-in with visibility, team_id and owner_email.
        user_email: Email of the caller, for owner matching.
        resolve_team_ids: Caller-local membership lookup.
        token_teams: Teams of the caller token. ``None`` uses caller identity, ``[]`` is public-only.

    Returns:
        True if the caller can see the tool.
    """
    # First-Party
    from mcpgateway.services.tool_service import tool_visible_to  # pylint: disable=import-outside-toplevel

    payload = {
        "visibility": tool.visibility,
        "team_id": getattr(tool, "team_id", None),
        "owner_email": getattr(tool, "owner_email", None),
    }
    return await tool_visible_to(db, payload, user_email, token_teams, resolve_team_ids=resolve_team_ids)


async def _resource_visible_to(db: Session, resource: Any, user_email: Optional[str], token_teams: Optional[List[str]], resolve_team_ids: Callable[[], Collection[str]]) -> bool:
    """Return whether the caller can see a resource, using the shared resource visibility rule.

    Args:
        db: Database session.
        resource: Resource ORM object or stand-in with visibility, team_id and owner_email.
        user_email: Email of the caller, for owner matching.
        resolve_team_ids: Caller-local membership lookup.
        token_teams: Teams of the caller token. ``None`` uses caller identity, ``[]`` is public-only.

    Returns:
        True if the caller can see the resource.
    """
    # First-Party
    from mcpgateway.services.resource_service import resource_visible_to  # pylint: disable=import-outside-toplevel

    return await resource_visible_to(db, resource, user_email, token_teams, resolve_team_ids=resolve_team_ids)


async def _prompt_visible_to(db: Session, prompt: Any, user_email: Optional[str], token_teams: Optional[List[str]], resolve_team_ids: Callable[[], Collection[str]]) -> bool:
    """Return whether the caller can see a prompt, using the shared prompt visibility rule.

    Args:
        db: Database session.
        prompt: Prompt ORM object or stand-in with visibility, team_id and owner_email.
        user_email: Email of the caller, for owner matching.
        resolve_team_ids: Caller-local membership lookup.
        token_teams: Teams of the caller token. ``None`` uses caller identity, ``[]`` is public-only.

    Returns:
        True if the caller can see the prompt.
    """
    # First-Party
    from mcpgateway.services.prompt_service import prompt_visible_to  # pylint: disable=import-outside-toplevel

    return await prompt_visible_to(db, prompt, user_email, token_teams, resolve_team_ids=resolve_team_ids)


async def _require_visible_items(
    db: Session,
    raw_ids: Optional[Sequence[str]],
    *,
    model: type[DbTool] | type[DbResource] | type[DbPrompt],
    label: str,
    user_email: Optional[str],
    token_teams: Optional[List[str]],
    attached: Sequence[Any] = (),
    is_visible: Callable[[Session, Any, Optional[str], Optional[List[str]], Callable[[], Collection[str]]], Awaitable[bool]],
    resolve_team_ids: Callable[[], Collection[str]],
) -> None:
    """Reject association IDs that the caller cannot see.

    A missing item and an invisible item raise the same error, so the error does not reveal
    whether an ID exists. Items already attached to the server stay allowed.

    Args:
        db: Database session.
        raw_ids: IDs the request attaches to the server.
        model: ORM model for the association type.
        label: Human-readable type name used in the error.
        user_email: Email of the caller, for owner matching.
        token_teams: Teams of the caller token. ``None`` uses caller identity, ``[]`` is public-only.
        attached: Items already attached to the server. They need no new check.
        is_visible: Async callable that applies the type's read-side visibility rule.
        resolve_team_ids: Caller-local membership lookup.

    Raises:
        ServerAssociationVisibilityError: If any requested item is missing or not visible to the caller.
    """
    requested = _requested_association_ids(raw_ids, attached)
    if not requested:
        return
    if not user_email and token_teams is None:
        raise ServerAssociationVisibilityError(f"{label}s with ids {sorted(requested)} do not exist.")
    items = cast(Sequence[DbTool | DbResource | DbPrompt], db.execute(select(model).where(model.id.in_(requested))).scalars().all())
    visible = {item.id for item in items if getattr(item, "visibility", None) in ("public", "team", "private") and await is_visible(db, item, user_email, token_teams, resolve_team_ids)}
    unavailable = requested - visible
    if unavailable:
        raise ServerAssociationVisibilityError(f"{label}s with ids {sorted(unavailable)} do not exist.")


_SERVER_ITEM_VISIBILITY = {
    DbTool: _tool_visible_to,
    DbResource: _resource_visible_to,
    DbPrompt: _prompt_visible_to,
}


async def _require_visible_server_entities(
    db: Session,
    request: ServerCreate | ServerUpdate,
    user_email: Optional[str],
    token_teams: Optional[List[str]],
    *,
    current: DbServer | None = None,
) -> None:
    """Check new tool, resource and prompt attachments using the read-side visibility rules."""

    @memoize_once
    def resolve_team_ids() -> Collection[str]:
        """Return the caller's active team IDs once per association check.

        Only resolved on demand for unscoped non-admin callers. Do not reuse
        the dashboard helper here: it may commit the surrounding server write.
        """
        return frozenset(
            db.scalars(
                select(DbEmailTeamMember.team_id)
                .join(DbEmailTeam, DbEmailTeam.id == DbEmailTeamMember.team_id)
                .where(DbEmailTeamMember.user_email == user_email, DbEmailTeamMember.is_active.is_(True), DbEmailTeam.is_active.is_(True))
            ).all()
        )

    for association in SERVER_ASSOCIATION_TYPES:
        # A2A retains its dedicated validation and update behavior.
        if association.model not in _SERVER_ITEM_VISIBILITY:
            continue
        model = cast(type[DbTool] | type[DbResource] | type[DbPrompt], association.model)
        await _require_visible_items(
            db,
            getattr(request, association.input_field, None),
            model=model,
            label=association.label,
            user_email=user_email,
            token_teams=token_teams,
            attached=getattr(current, association.rel_attr) if current is not None else (),
            is_visible=_SERVER_ITEM_VISIBILITY[model],
            resolve_team_ids=resolve_team_ids,
        )


def _associate_server_entities(db: Session, db_server: DbServer, server_in: ServerCreate) -> None:
    """Associate tools/resources/prompts/a2a_agents with a server during creation.

    Iterates over ``SERVER_ASSOCIATION_TYPES`` and, for each type whose input
    field is non-empty, validates that the referenced IDs exist and appends
    the loaded objects to the corresponding server relationship.
    """
    for at in SERVER_ASSOCIATION_TYPES:
        input_ids = getattr(server_in, at.input_field, None)
        if not input_ids:
            continue
        ids = [id_.strip() for id_ in input_ids if id_.strip()]
        if not ids:
            continue
        rel = getattr(db_server, at.rel_attr)
        if len(ids) > 1:
            objs = db.execute(select(at.model).where(at.model.id.in_(ids))).scalars().all()
            found = {o.id for o in objs}
            missing = set(ids) - found
            if missing:
                raise ServerError(f"{at.label}s with ids {missing} do not exist.")
            rel.extend(objs)
            if at.model is DbA2AAgent:
                for obj in objs:
                    logger.info("A2A agent %s associated with server %s", obj.name, db_server.name)
        else:
            obj = db.get(at.model, ids[0])
            if not obj:
                raise ServerError(f"{at.label} with id {ids[0]} does not exist.")
            rel.append(obj)
            if at.model is DbA2AAgent:
                logger.info("A2A agent %s associated with server %s", obj.name, db_server.name)
    _sync_agent_tools(db_server)


def _apply_server_interfaces(server: DbServer, interfaces: Optional[List[ServerInterfaceInput]]) -> None:
    """Replace the interfaces published by a server.

    A ``None`` value leaves the stored interfaces untouched. Entries that match an
    existing protocol and binding pair update that row in place so its ``id`` and
    ``config`` survive. Existing rows missing from the input are deleted.

    Args:
        server: Server ORM instance to modify.
        interfaces: Interfaces declared by the caller, or None to keep the current ones.
    """
    if interfaces is None:
        return
    existing = {interface_identity(i.protocol, i.binding): i for i in server.interfaces}
    kept: List[DbServerInterface] = []
    for item in interfaces:
        row = existing.get(interface_identity(item.protocol, item.binding))
        if row is None:
            row = DbServerInterface(protocol=item.protocol, binding=item.binding)
        row.protocol = item.protocol
        row.binding = item.binding
        row.version = item.version
        row.tenant = item.tenant
        row.enabled = item.enabled
        kept.append(row)
    server.interfaces = kept


def _update_server_associations(db: Session, server: DbServer, server_update: ServerUpdate) -> None:
    """Replace tool/resource/prompt/a2a_agent associations during server update.

    For each association type whose input field is explicitly provided (not
    ``None``), clears the existing relationship and re-populates it from the
    supplied IDs.
    """
    changes_agent_tools = any(getattr(server_update, field, None) is not None for field in ("associated_tools", "associated_a2a_agents"))
    previous_agents: List[DbA2AAgent] = list(server.a2a_agents) if changes_agent_tools else []
    for at in SERVER_ASSOCIATION_TYPES:
        new_ids = getattr(server_update, at.input_field, None)
        if new_ids is None:
            continue
        setattr(server, at.rel_attr, [])
        ids = [id_ for id_ in new_ids if id_]
        if ids:
            objs = db.execute(select(at.model).where(at.model.id.in_(ids))).scalars().all()
            setattr(server, at.rel_attr, list(objs))
    if changes_agent_tools:
        _sync_agent_tools(server, dropped_agents=previous_agents)


class ServerService(BaseService):
    """Service for managing MCP Servers in the catalog.

    Provides methods to create, list, retrieve, update, set state, and delete server records.
    Also supports event notifications for changes in server data.
    """

    _visibility_model_cls = DbServer

    def __init__(self) -> None:
        """Initialize a new ServerService instance.

        Sets up the service with:
        - An empty list for event subscribers that will receive server change notifications
        - An HTTP client configured with timeout and SSL verification settings from config

        The HTTP client is used for health checks and other server-related HTTP operations.
        Event subscribers can register to receive notifications about server additions,
        updates, activations, deactivations, and deletions.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> service = ServerService()
            >>> isinstance(service._event_subscribers, list)
            True
            >>> len(service._event_subscribers)
            0
            >>> hasattr(service, '_http_client')
            True
        """
        self._event_subscribers: List[asyncio.Queue] = []
        self._http_client = httpx.AsyncClient(
            timeout=settings.federation_timeout,
            verify=not settings.skip_ssl_verify,
            limits=httpx.Limits(
                max_connections=settings.httpx_max_connections,
                max_keepalive_connections=settings.httpx_max_keepalive_connections,
                keepalive_expiry=settings.httpx_keepalive_expiry,
            ),
        )
        self._structured_logger = get_structured_logger("server_service")
        self._audit_trail = get_audit_trail_service()
        self._performance_tracker = get_performance_tracker()

    async def initialize(self) -> None:
        """Initialize the server service."""
        logger.info("Initializing server service")

    async def shutdown(self) -> None:
        """Shutdown the server service."""
        await self._http_client.aclose()
        logger.info("Server service shutdown complete")

    # get_top_server
    async def get_top_servers(self, db: Session, limit: Optional[int] = 5, include_deleted: bool = False) -> List[TopPerformer]:
        """Retrieve the top-performing servers based on execution count.

        Queries the database to get servers with their metrics, ordered by the number of executions
        in descending order. Combines recent raw metrics with historical hourly rollups for complete
        historical coverage. Returns a list of TopPerformer objects containing server details and
        performance metrics. Results are cached for performance.

        Args:
            db (Session): Database session for querying server metrics.
            limit (Optional[int]): Maximum number of servers to return. Defaults to 5.
            include_deleted (bool): Whether to include deleted servers from rollups.

        Returns:
            List[TopPerformer]: A list of TopPerformer objects, each containing:
                - id: Server ID.
                - name: Server name.
                - execution_count: Total number of executions.
                - avg_response_time: Average response time in seconds, or None if no metrics.
                - success_rate: Success rate percentage, or None if no metrics.
                - last_execution: Timestamp of the last execution, or None if no metrics.
        """
        # Check cache first (if enabled)
        # First-Party
        from mcpgateway.cache.metrics_cache import is_cache_enabled, metrics_cache  # pylint: disable=import-outside-toplevel

        effective_limit = limit or 5
        cache_key = f"top_servers:{effective_limit}:include_deleted={include_deleted}"

        if is_cache_enabled():
            cached = metrics_cache.get(cache_key)
            if cached is not None:
                return cached

        # Use combined query that includes both raw metrics and rollup data
        # First-Party
        from mcpgateway.services.metrics_query_service import get_top_performers_combined  # pylint: disable=import-outside-toplevel

        results = get_top_performers_combined(
            db=db,
            metric_type="server",
            entity_model=DbServer,
            limit=effective_limit,
            include_deleted=include_deleted,
        )
        top_performers = build_top_performers(results)

        # Cache the result (if enabled)
        if is_cache_enabled():
            metrics_cache.set(cache_key, top_performers)

        return top_performers

    def convert_server_to_read(
        self, server: DbServer, include_metrics: bool = False, *, db: Optional[Session] = None, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None
    ) -> ServerRead:
        """
        Converts a DbServer instance into a ServerRead model, optionally including aggregated metrics.

        Args:
            server (DbServer): The ORM instance of the server.
            include_metrics (bool): Whether to include metrics in the result. Defaults to False.
                Set to False for list operations to avoid N+1 query issues.
            db: Database session for visibility checks.
            user_email: Caller identity.
            token_teams: Caller team scope.

        Returns:
            ServerRead: The Pydantic model representing the server, optionally including aggregated metrics.

        Examples:
            >>> from types import SimpleNamespace
            >>> from datetime import datetime, timezone
            >>> svc = ServerService()
            >>> now = datetime.now(timezone.utc)
            >>> # Fake metric objects
            >>> m1 = SimpleNamespace(is_success=True, response_time=0.2, timestamp=now)
            >>> m2 = SimpleNamespace(is_success=False, response_time=0.4, timestamp=now)
            >>> server = SimpleNamespace(
            ...     id='s1', name='S', description=None, icon=None,
            ...     created_at=now, updated_at=now, enabled=True,
            ...     associated_tools=[], associated_resources=[], associated_prompts=[], associated_a2a_agents=[],
            ...     tags=[], metrics=[m1, m2],
            ...     metrics_summary={"total_executions": 2, "successful_executions": 1, "failed_executions": 1,
            ...                      "failure_rate": 0.5, "min_response_time": 0.2, "max_response_time": 0.4,
            ...                      "avg_response_time": 0.3, "last_execution_time": now},
            ...     tools=[], resources=[], prompts=[], a2a_agents=[],
            ...     team_id=None, owner_email=None, visibility=None,
            ...     created_by=None, modified_by=None
            ... )
            >>> result = svc.convert_server_to_read(server, include_metrics=True)
            >>> result.metrics.total_executions
            2
            >>> result.metrics.successful_executions
            1
        """
        # Build dict explicitly from attributes to ensure SQLAlchemy populates them
        # (using __dict__.copy() can return empty dict with certain query patterns)
        server_dict = {
            "id": server.id,
            "name": server.name,
            "description": server.description,
            "icon": server.icon,
            "enabled": server.enabled,
            # Same APP_DOMAIN-derived base URL OAuth's redirect_uri default and
            # the RFC 8707/9728 resource URL already use, plus APP_ROOT_PATH so
            # the URL is actually reachable when the gateway is mounted under a
            # subpath — see build_server_display_url's docstring for why this
            # must come from settings rather than the request's Host header.
            "url": build_server_display_url(server.id) or None,
            "created_at": server.created_at,
            "updated_at": server.updated_at,
            "team_id": server.team_id,
            "owner_email": server.owner_email,
            "visibility": server.visibility,
            "created_by": server.created_by,
            "created_from_ip": getattr(server, "created_from_ip", None),
            "created_via": getattr(server, "created_via", None),
            "created_user_agent": getattr(server, "created_user_agent", None),
            "modified_by": server.modified_by,
            "modified_from_ip": getattr(server, "modified_from_ip", None),
            "modified_via": getattr(server, "modified_via", None),
            "modified_user_agent": getattr(server, "modified_user_agent", None),
            "import_batch_id": getattr(server, "import_batch_id", None),
            "federation_source": getattr(server, "federation_source", None),
            "version": getattr(server, "version", None),
            "tags": server.tags or [],
            # OAuth 2.0 configuration for RFC 9728 Protected Resource Metadata
            "oauth_enabled": getattr(server, "oauth_enabled", False),
            "oauth_config": getattr(server, "oauth_config", None),
            "oauth_config_approved": getattr(server, "oauth_config_approved", False) is True,
            "instructions": getattr(server, "instructions", None),
        }

        # Compute aggregated metrics only if requested (avoids N+1 queries in list operations)
        if include_metrics:
            # Use metrics_summary which combines raw + hourly rollup data (matches tool_service pattern)
            metrics = server.metrics_summary
            server_dict["metrics"] = {
                "total_executions": metrics["total_executions"],
                "successful_executions": metrics["successful_executions"],
                "failed_executions": metrics["failed_executions"],
                "failure_rate": metrics["failure_rate"],
                "min_response_time": metrics["min_response_time"],
                "max_response_time": metrics["max_response_time"],
                "avg_response_time": metrics["avg_response_time"],
                "last_execution_time": metrics["last_execution_time"],
            }
        else:
            server_dict["metrics"] = None
        # Add associated IDs from relationships
        # Tool, resource, and prompt associations include disabled components for editing.
        server_dict["associated_tools"] = [tool.name for tool in server.tools] if server.tools else []
        server_dict["associated_tool_ids"] = [str(tool.id) for tool in server.tools] if server.tools else []
        server_dict["associated_resources"] = [res.id for res in server.resources] if server.resources else []
        server_dict["associated_prompts"] = [prompt.id for prompt in server.prompts] if server.prompts else []
        server_dict["associated_a2a_agents"] = [agent.id for agent in server.a2a_agents if agent.enabled and agent_visible_to(db, agent, user_email, token_teams)] if db is not None else []
        server_dict["interfaces"] = list(getattr(server, "interfaces", None) or [])

        # Team name is loaded via server.team property from email_team relationship
        server_dict["team"] = getattr(server, "team", None)

        return ServerRead.model_validate(server_dict).masked()

    def _assemble_associated_items(
        self,
        tools: Optional[List[str]],
        resources: Optional[List[str]],
        prompts: Optional[List[str]],
        a2a_agents: Optional[List[str]] = None,
        gateways: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Assemble the associated items dictionary from the separate fields.

        Args:
            tools: List of tool IDs.
            resources: List of resource IDs.
            prompts: List of prompt IDs.
            a2a_agents: List of A2A agent IDs.
            gateways: List of gateway IDs.

        Returns:
            A dictionary with keys "tools", "resources", "prompts", "a2a_agents", and "gateways".

        Examples:
            >>> service = ServerService()
            >>> # Test with all None values
            >>> result = service._assemble_associated_items(None, None, None)
            >>> result
            {'tools': [], 'resources': [], 'prompts': [], 'a2a_agents': [], 'gateways': []}

            >>> # Test with empty lists
            >>> result = service._assemble_associated_items([], [], [])
            >>> result
            {'tools': [], 'resources': [], 'prompts': [], 'a2a_agents': [], 'gateways': []}

            >>> # Test with actual values
            >>> result = service._assemble_associated_items(['tool1', 'tool2'], ['res1'], ['prompt1'])
            >>> result
            {'tools': ['tool1', 'tool2'], 'resources': ['res1'], 'prompts': ['prompt1'], 'a2a_agents': [], 'gateways': []}

            >>> # Test with mixed None and values
            >>> result = service._assemble_associated_items(['tool1'], None, ['prompt1'])
            >>> result
            {'tools': ['tool1'], 'resources': [], 'prompts': ['prompt1'], 'a2a_agents': [], 'gateways': []}
        """
        return {
            "tools": tools or [],
            "resources": resources or [],
            "prompts": prompts or [],
            "a2a_agents": a2a_agents or [],
            "gateways": gateways or [],
        }

    async def register_server(
        self,
        db: Session,
        server_in: ServerCreate,
        created_by: Optional[str] = None,
        created_from_ip: Optional[str] = None,
        created_via: Optional[str] = None,
        created_user_agent: Optional[str] = None,
        team_id: Optional[str] = None,
        owner_email: Optional[str] = None,
        visibility: Optional[str] = "public",
        *,
        oauth_authorized: bool = False,
        token_teams: Optional[List[str]] = None,
    ) -> ServerRead:
        """
        Register a new server in the catalog and validate that all associated items exist.

        This function performs the following steps:
        1. Checks if a server with the same name already exists.
        2. Creates a new server record.
        3. For each ID provided in associated_tools, associated_resources, and associated_prompts,
            verifies that the corresponding item exists and is visible to the caller. A missing or
            invisible ID raises the same not-found error.
        4. Associates the verified items to the new server.
        5. Commits the transaction, refreshes the ORM instance, and forces the loading of relationship data.
        6. Constructs a response dictionary that includes lists of associated item IDs.
        7. Notifies subscribers of the addition and returns the validated response.

        Args:
            db (Session): The SQLAlchemy database session.
            server_in (ServerCreate): The server creation schema containing server details and lists of
                associated tool, resource, and prompt IDs (as strings).
            created_by (Optional[str]): Email of the user creating the server, used for ownership tracking.
            created_from_ip (Optional[str]): IP address from which the creation request originated.
            created_via (Optional[str]): Source of creation (api, ui, import).
            created_user_agent (Optional[str]): User agent string from the creation request.
            team_id (Optional[str]): Team ID to assign the server to.
            owner_email (Optional[str]): Email of the user who owns this server.
            visibility (str): Server visibility level (private, team, public).
            oauth_authorized: Whether the route authorizes explicit OAuth configuration.
            token_teams: Teams of the caller token. Limits which tools, resources, prompts and A2A agents the caller can attach.

        Returns:
            ServerRead: The newly created server, with associated item IDs.

        Raises:
            IntegrityError: If a database integrity error occurs.
            ServerNameConflictError: If a server name conflict occurs (public or team visibility).
            ServerAssociationVisibilityError: If any associated tool, resource, or prompt is missing or not visible to the caller.
            ServerError: If any other registration error occurs.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock, AsyncMock, patch
            >>> from mcpgateway.schemas import ServerRead
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> server_in = MagicMock()
            >>> server_in.id = None  # No custom UUID for this test
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> db.add = MagicMock()
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> service._notify_server_added = AsyncMock()
            >>> service.convert_server_to_read = MagicMock(return_value='server_read')
            >>> service._structured_logger = MagicMock()  # Mock structured logger to prevent database writes
            >>> service._audit_trail = MagicMock()  # Mock audit trail to prevent database writes
            >>> ServerRead.model_validate = MagicMock(return_value='server_read')
            >>> import asyncio
            >>> asyncio.run(service.register_server(db, server_in))
            'server_read'
        """
        try:
            logger.info("Registering server: %s", server_in.name)
            oauth_config = await protect_oauth_config_for_storage(getattr(server_in, "oauth_config", None))
            # # Create the new server record.
            db_server = DbServer(
                name=server_in.name,
                description=server_in.description,
                icon=server_in.icon,
                enabled=True,
                tags=server_in.tags or [],
                team_id=team_id,
                owner_email=owner_email or created_by,
                # IMPORTANT: Prefer function parameter over schema default
                # The API has visibility as a separate Body param that should override schema default
                visibility=visibility or getattr(server_in, "visibility", None) or "public",
                # OAuth 2.0 configuration for RFC 9728 Protected Resource Metadata
                oauth_enabled=getattr(server_in, "oauth_enabled", False) or False,
                oauth_config=oauth_config,
                oauth_config_approved=bool(oauth_authorized and server_in.oauth_enabled and oauth_config and resolve_server_oauth_issuers(oauth_config)),
                oauth_config_generation=uuid4().hex,
                instructions=getattr(server_in, "instructions", None),
                # Metadata fields
                created_by=created_by,
                created_from_ip=created_from_ip,
                created_via=created_via,
                created_user_agent=created_user_agent,
                version=1,
            )
            # Check for existing server with the same name (with row locking to prevent race conditions)
            # The unique constraint is on (team_id, owner_email, name), so we check based on that
            owner_email_to_check = owner_email or created_by
            team_id_to_check = team_id

            # Build conditions based on the actual unique constraint: (team_id, owner_email, name)
            conditions = [
                DbServer.name == server_in.name,  # pylint: disable=comparison-with-callable
                DbServer.team_id == team_id_to_check if team_id_to_check else DbServer.team_id.is_(None),
                DbServer.owner_email == owner_email_to_check if owner_email_to_check else DbServer.owner_email.is_(None),
            ]
            if server_in.id:
                conditions.append(DbServer.id != server_in.id)

            existing_server = get_for_update(db, DbServer, where=and_(*conditions))
            if existing_server:
                raise ServerNameConflictError(server_in.name, enabled=existing_server.enabled, server_id=existing_server.id, visibility=existing_server.visibility)
            # Set custom UUID if provided
            if server_in.id:
                logger.info("Setting custom UUID for server: %s", server_in.id)
                db_server.id = server_in.id
            logger.info("Adding server to DB session: %s", db_server.name)
            db.add(db_server)

            await _require_visible_server_entities(db, server_in, owner_email, token_teams)
            _require_visible_a2a_agents(db, server_in.associated_a2a_agents, owner_email or created_by, token_teams)
            _associate_server_entities(db, db_server, server_in)
            _apply_server_interfaces(db_server, getattr(server_in, "interfaces", None))

            # Commit the new record and refresh.
            db.commit()
            db.refresh(db_server)
            after_import_commit_sync(notify_dataplane)

            cache = _get_registry_cache()
            await after_import_commit(cache.invalidate_servers)

            # Force load the relationship attributes.
            _ = db_server.tools, db_server.resources, db_server.prompts, db_server.a2a_agents

            # Assemble response data with associated item IDs.
            server_data = {
                "id": db_server.id,
                "name": db_server.name,
                "description": db_server.description,
                "icon": db_server.icon,
                "created_at": db_server.created_at,
                "updated_at": db_server.updated_at,
                "enabled": db_server.enabled,
                "associated_tools": [str(tool.id) for tool in db_server.tools],
                "associated_resources": [str(resource.id) for resource in db_server.resources],
                "associated_prompts": [str(prompt.id) for prompt in db_server.prompts],
            }
            logger.debug("Server Data: %s", server_data)
            await after_import_commit(self._notify_server_added, db_server)
            logger.info("Registered server: %s", server_in.name)

            # Structured logging: Audit trail for server creation
            after_import_commit_sync(
                self._audit_trail.log_action,
                user_id=created_by or "system",
                action="create_server",
                resource_type="server",
                resource_id=db_server.id,
                team_id=db_server.team_id,
                details={
                    "server_name": db_server.name,
                    "visibility": visibility,
                    "team_id": db_server.team_id,
                    "associated_tools_count": len(db_server.tools),
                    "associated_resources_count": len(db_server.resources),
                    "associated_prompts_count": len(db_server.prompts),
                    "associated_a2a_agents_count": len(db_server.a2a_agents),
                    "oauth_enabled": db_server.oauth_enabled,
                    "oauth_config_approved": db_server.oauth_config_approved,
                    "oauth_config_generation": db_server.oauth_config_generation,
                },
                metadata={
                    "created_from_ip": created_from_ip,
                    "created_via": created_via,
                    "created_user_agent": created_user_agent,
                },
            )

            # Structured logging: Log successful server creation
            self._structured_logger.log(
                level="INFO",
                message="Server created successfully",
                event_type="server_created",
                component="server_service",
                server_id=db_server.id,
                server_name=db_server.name,
                visibility=visibility,
                created_by=created_by,
                user_email=created_by,
            )

            # Team name is loaded via db_server.team property from email_team relationship
            return self.convert_server_to_read(db_server, db=db, user_email=owner_email or created_by, token_teams=token_teams)
        except IntegrityError as ie:
            db.rollback()
            logger.error("IntegrityErrors in group: %s", ie)

            # Structured logging: Log database integrity error
            self._structured_logger.log(
                level="ERROR",
                message="Server creation failed due to database integrity error",
                event_type="server_creation_failed",
                component="server_service",
                server_name=server_in.name,
                error_type="IntegrityError",
                error_message=str(ie),
                created_by=created_by,
                user_email=created_by,
            )
            raise ie
        except ServerNameConflictError as se:
            db.rollback()

            # Structured logging: Log name conflict error
            self._structured_logger.log(
                level="WARNING",
                message="Server creation failed due to name conflict",
                event_type="server_name_conflict",
                component="server_service",
                server_name=server_in.name,
                visibility=visibility,
                created_by=created_by,
                user_email=created_by,
            )
            raise se
        except ServerAssociationVisibilityError as ex:
            db.rollback()
            raise ServerAssociationVisibilityError(f"Failed to register server: {ex}") from ex
        except Exception as ex:
            db.rollback()

            # Structured logging: Log generic server creation failure
            self._structured_logger.log(
                level="ERROR",
                message="Server creation failed",
                event_type="server_creation_failed",
                component="server_service",
                server_name=server_in.name,
                error_type=type(ex).__name__,
                error_message=str(ex),
                created_by=created_by,
                user_email=created_by,
            )
            raise ServerError(f"Failed to register server: {unexpected_error_detail(ex)}")

    async def list_servers(
        self,
        db: Session,
        include_inactive: bool = False,
        include_metrics: bool = False,
        tags: Optional[List[str]] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        user_email: Optional[str] = None,
        team_id: Optional[str] = None,
        visibility: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> Union[tuple[List[ServerRead], Optional[str]], Dict[str, Any]]:
        """List all registered servers with cursor or page-based pagination and optional team filtering.

        Args:
            db: Database session.
            include_inactive: Whether to include inactive servers.
            include_metrics: Whether to include aggregated metrics in the results.
            tags: Filter servers by tags. If provided, only servers with at least one matching tag will be returned.
            cursor: Cursor for pagination (encoded last created_at and id).
            limit: Maximum number of servers to return. None for default, 0 for unlimited.
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination. Defaults to pagination_default_page_size.
            user_email: Email of user for team-based access control. None for no access control.
            team_id: Optional team ID to filter by specific team. Applies to every caller
                shape, including the admin and anonymous bypasses; globally-public rows
                from other teams remain visible.
            visibility: Optional visibility filter (private, team, public) (requires user_email).
            token_teams: Optional list of team IDs from the token (None=unrestricted, []=public-only).

        Returns:
            If page is provided: Dict with {"data": [...], "pagination": {...}, "links": {...}}
            If cursor is provided or neither: tuple of (list of ServerRead objects, next_cursor).

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> server_read = MagicMock()
            >>> service.convert_server_to_read = MagicMock(return_value=server_read)
            >>> db.execute.return_value.scalars.return_value.all.return_value = [MagicMock()]
            >>> import asyncio
            >>> servers, cursor = asyncio.run(service.list_servers(db))
            >>> isinstance(servers, list) and cursor is None
            True
        """
        # Check cache for first page only
        # SECURITY: Only cache public-only results (token_teams=[])
        # - token_teams=None (admin bypass): Don't cache - admin sees all, should be fresh
        # - token_teams=[] (public-only): Cache - same result for all public-only users
        # - token_teams=[...] (team-scoped): Don't cache - results vary by team
        # - user_email set: Don't cache - results vary by user ownership
        cache = _get_registry_cache()
        is_public_only = token_teams is not None and len(token_teams) == 0
        use_cache = cursor is None and user_email is None and page is None and is_public_only
        if use_cache:
            filters_hash = cache.hash_filters(include_inactive=include_inactive, tags=sorted(tags) if tags else None, visibility=visibility, team_id=team_id)
            cached = await cache.get("servers", filters_hash)
            if cached is not None:
                # Reconstruct ServerRead objects from cached dicts
                cached_servers = [ServerRead.model_validate(s).masked() for s in cached["servers"]]
                server_ids = [server.id for server in cached_servers]
                current_agents: dict[str, list[str]] = {}
                if server_ids:
                    # Recheck public agent associations against the database on each cache hit.
                    rows = db.execute(
                        select(DbServer.id, DbA2AAgent.id).join(DbServer.a2a_agents).where(DbServer.id.in_(server_ids), DbA2AAgent.enabled.is_(True), DbA2AAgent.visibility == "public")
                    ).all()
                    for server_id, agent_id in rows:
                        current_agents.setdefault(server_id, []).append(agent_id)
                for server in cached_servers:
                    server.associated_a2a_agents = current_agents.get(server.id, [])
                return (cached_servers, cached.get("next_cursor"))

        # Build base query with ordering and eager load relationships to avoid N+1
        query = (
            select(DbServer)
            .options(
                selectinload(DbServer.tools),
                selectinload(DbServer.resources),
                selectinload(DbServer.prompts),
                selectinload(DbServer.a2a_agents),
                selectinload(DbServer.interfaces),
                joinedload(DbServer.email_team),
            )
            .order_by(desc(DbServer.created_at), desc(DbServer.id))
        )

        # Eager load metrics relationships to prevent N+1 queries when include_metrics=true
        if include_metrics:
            query = query.options(selectinload(DbServer.metrics), selectinload(DbServer.metrics_hourly))

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbServer.enabled)

        query = await self._apply_access_control(query, db, user_email, token_teams, team_id)

        if visibility:
            query = query.where(DbServer.visibility == visibility)

        # Add tag filtering if tags are provided (supports both List[str] and List[Dict] formats)
        if tags:
            query = query.where(json_contains_tag_expr(db, DbServer.tags, tags, match_any=True))

        # Use unified pagination helper - handles both page and cursor pagination
        pag_result = await unified_paginate(
            db=db,
            query=query,
            page=page,
            per_page=per_page,
            cursor=cursor,
            limit=limit,
            base_url="/admin/servers",  # Used for page-based links
            query_params={"include_inactive": include_inactive} if include_inactive else {},
        )

        next_cursor = None
        # Extract servers based on pagination type
        if page is not None:
            # Page-based: pag_result is a dict
            servers_db = pag_result["data"]
        else:
            # Cursor-based: pag_result is a tuple
            servers_db, next_cursor = pag_result

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Convert to ServerRead (common for both pagination types)
        # Team names are loaded via joinedload(DbServer.email_team)
        result = []
        for s in servers_db:
            try:
                result.append(self.convert_server_to_read(s, include_metrics=include_metrics, db=db, user_email=user_email, token_teams=token_teams))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert server %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)
                # Continue with remaining servers instead of failing completely

        # Return appropriate format based on pagination type
        if page is not None:
            # Page-based format
            return {
                "data": result,
                "pagination": pag_result["pagination"],
                "links": pag_result["links"],
            }

        # Cursor-based format

        # Cache first page results - only for public-only queries (no user/team filtering)
        # SECURITY: Only cache public-only results (token_teams=[]), never admin bypass or team-scoped
        if cursor is None and user_email is None and is_public_only:
            try:
                cache_data = {"servers": [s.model_dump(mode="json") for s in result], "next_cursor": next_cursor}
                await cache.set("servers", cache_data, filters_hash)
            except AttributeError:
                pass  # Skip caching if result objects don't support model_dump (e.g., in doctests)

        return (result, next_cursor)

    async def list_servers_for_user(
        self, db: Session, user_email: str, team_id: Optional[str] = None, visibility: Optional[str] = None, include_inactive: bool = False, skip: int = 0, limit: int = 100
    ) -> List[ServerRead]:
        """
        DEPRECATED: Use list_servers() with user_email parameter instead.

        This method is maintained for backward compatibility but is no longer used.
        New code should call list_servers() with user_email, team_id, and visibility parameters.

        List servers user has access to with team filtering.

        Args:
            db: Database session
            user_email: Email of the user requesting servers
            team_id: Optional team ID to filter by specific team
            visibility: Optional visibility filter (private, team, public)
            include_inactive: Whether to include inactive servers
            skip: Number of servers to skip for pagination
            limit: Maximum number of servers to return

        Returns:
            List[ServerRead]: Servers the user has access to
        """
        # Build query following existing patterns from list_servers()
        team_service = TeamManagementService(db)
        user_teams = await team_service.get_user_teams(user_email)
        team_ids = [team.id for team in user_teams]

        # Eager load relationships to avoid N+1 queries
        query = select(DbServer).options(
            selectinload(DbServer.tools),
            selectinload(DbServer.resources),
            selectinload(DbServer.prompts),
            selectinload(DbServer.a2a_agents),
            selectinload(DbServer.interfaces),
            joinedload(DbServer.email_team),
        )

        # Apply active/inactive filter
        if not include_inactive:
            query = query.where(DbServer.enabled)

        if team_id:
            if team_id not in team_ids:
                return []  # No access to team

            access_conditions = []
            # Filter by specific team
            access_conditions.append(and_(DbServer.team_id == team_id, DbServer.visibility.in_(["team", "public"])))

            access_conditions.append(and_(DbServer.team_id == team_id, DbServer.owner_email == user_email))

            query = query.where(or_(*access_conditions))
        else:
            # Get user's accessible teams
            # Build access conditions following existing patterns
            access_conditions = []

            # 1. User's personal resources (owner_email matches)
            access_conditions.append(DbServer.owner_email == user_email)

            # 2. Team resources where user is member
            if team_ids:
                access_conditions.append(and_(DbServer.team_id.in_(team_ids), DbServer.visibility.in_(["team", "public"])))

            # 3. Public resources (if visibility allows)
            access_conditions.append(DbServer.visibility == "public")

            query = query.where(or_(*access_conditions))

        # Apply visibility filter if specified
        if visibility:
            query = query.where(DbServer.visibility == visibility)

        # Apply pagination following existing patterns
        query = query.offset(skip).limit(limit)

        servers = db.execute(query).scalars().all()

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Skip metrics to avoid N+1 queries in list operations
        # Team names are loaded via joinedload(DbServer.email_team)
        result = []
        for s in servers:
            try:
                result.append(self.convert_server_to_read(s, include_metrics=False, db=db, user_email=user_email, token_teams=team_ids))
            except (ValidationError, ValueError, KeyError, TypeError, binascii.Error) as e:
                logger.exception("Failed to convert server %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)
                # Continue with remaining servers instead of failing completely
        return result

    async def _check_server_access(
        self,
        db: Session,
        server: Union[DbServer, _ServerAccessRecord],
        user_email: Optional[str],
        token_teams: Optional[List[str]],
        *,
        resolved_team_ids: Optional[List[str]] = None,
    ) -> bool:
        """Check whether the caller is allowed to view *server* under Layer 1 visibility.

        Args:
            db: Database session (used to resolve team membership when token_teams is None).
            server: The ORM ``DbServer`` instance (must expose ``visibility``, ``team_id``, ``owner_email``).
            user_email: Requesting user email; ``None`` combined with ``token_teams=None`` is admin bypass.
            token_teams: JWT-scoped team list; ``None``=admin bypass, ``[]``=public-only, ``[...]``=team-scoped.
            resolved_team_ids: Optional preloaded DB team memberships for an unscoped non-admin caller.

        Returns:
            ``True`` when the caller can see the server, ``False`` otherwise.

        Notes:
            Admin bypass grants access to public and team servers, but NEVER to private servers.
        """
        visibility = getattr(server, "visibility", "public")
        if visibility == "public":
            return True

        if is_admin_bypass_granted(db, user_email, token_teams):
            # Admin bypass grants access to public + team resources + OWN private resources (PR #4341 / issue #4694)
            if visibility == "private":
                server_owner_email = getattr(server, "owner_email", None)
                return server_owner_email and server_owner_email == user_email
            return True  # public or team visibility

        if not user_email:
            return False

        is_public_only_token = token_teams is not None and len(token_teams) == 0
        if is_public_only_token:
            return False

        server_owner_email = getattr(server, "owner_email", None)
        if visibility == "private" and server_owner_email and server_owner_email == user_email:
            return True

        server_team_id = getattr(server, "team_id", None)
        if server_team_id and visibility in ("team", "public"):
            if token_teams is not None:
                team_ids = token_teams
            elif resolved_team_ids is not None:
                team_ids = resolved_team_ids
            else:
                team_service = TeamManagementService(db)
                user_teams = await team_service.get_user_teams(user_email)
                team_ids = [team.id for team in user_teams]
            if server_team_id in team_ids:
                return True

        return False

    async def ensure_server_access(
        self,
        db: Session,
        server_id: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> None:
        """Verify server visibility without hydrating its associated entities.

        This is intended for request preflights that only need the server's
        Layer 1 visibility decision. It deliberately avoids the resource graph
        loading, schema conversion, and view audit emitted by :meth:`get_server`.

        Args:
            db: Database session.
            server_id: The server identifier to authorize.
            user_email: Effective requester email for visibility checks.
            token_teams: Team scope from the caller token.

        Raises:
            ServerNotFoundError: If the server does not exist or is not visible
                to the caller. Both cases use the same response to avoid
                disclosing server existence.
        """
        row = db.execute(
            select(
                DbServer.id,
                DbServer.visibility,
                DbServer.team_id,
                DbServer.owner_email,
            ).where(DbServer.id == server_id)
        ).one_or_none()
        if not row:
            raise ServerNotFoundError(f"Server not found: {server_id}")
        server = _ServerAccessRecord(
            id=str(row.id),
            visibility=row.visibility,
            team_id=row.team_id,
            owner_email=row.owner_email,
        )

        if await self._check_server_access(db, server, user_email, token_teams):
            return

        self._structured_logger.log(
            level="INFO",
            message="Server access denied",
            event_type="server_access_denied",
            component="server_service",
            resource_type="server",
            resource_id=str(server.id),
            team_id=server.team_id,
            user_email=user_email,
            custom_fields={
                "visibility": server.visibility,
                "admin_bypass": is_admin_bypass_granted(db, user_email, token_teams),
            },
        )
        raise ServerNotFoundError(f"Server not found: {server_id}")

    async def get_server(
        self,
        db: Session,
        server_id: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> ServerRead:
        """Retrieve server details by ID with access control.

        Args:
            db: Database session.
            server_id: The unique identifier of the server.
            user_email: Email of the requesting user. ``None`` paired with ``token_teams=None`` means admin bypass.
            token_teams: JWT-scoped team list used for Layer 1 visibility checks.

        Returns:
            The corresponding ServerRead object.

        Raises:
            ServerNotFoundError: If no server with the given ID exists, or the caller lacks visibility.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> server = MagicMock()
            >>> db.get.return_value = server
            >>> service.convert_server_to_read = MagicMock(return_value='server_read')
            >>> import asyncio
            >>> asyncio.run(service.get_server(db, 'server_id'))
            'server_read'
        """
        server = db.execute(
            select(DbServer)
            .options(
                selectinload(DbServer.tools),
                selectinload(DbServer.resources),
                selectinload(DbServer.prompts),
                selectinload(DbServer.a2a_agents),
                selectinload(DbServer.interfaces),
                joinedload(DbServer.email_team),
            )
            .where(DbServer.id == server_id)
        ).scalar_one_or_none()
        if not server:
            raise ServerNotFoundError(f"Server not found: {server_id}")

        if not await self._check_server_access(db, server, user_email, token_teams):
            self._structured_logger.log(
                level="INFO",
                message="Server access denied",
                event_type="server_access_denied",
                component="server_service",
                resource_type="server",
                resource_id=str(server.id),
                team_id=getattr(server, "team_id", None),
                user_email=user_email,
                custom_fields={
                    "visibility": getattr(server, "visibility", None),
                    "admin_bypass": is_admin_bypass_granted(db, user_email, token_teams),
                },
            )
            raise ServerNotFoundError(f"Server not found: {server_id}")
        server_data = {
            "id": server.id,
            "name": server.name,
            "description": server.description,
            "icon": server.icon,
            "created_at": server.created_at,
            "updated_at": server.updated_at,
            "enabled": server.enabled,
            "associated_tools": [tool.name for tool in server.tools],
            "associated_resources": [res.id for res in server.resources],
            "associated_prompts": [prompt.id for prompt in server.prompts],
        }
        logger.debug("Server Data: %s", server_data)
        # Team name is loaded via server.team property from email_team relationship
        server_read = self.convert_server_to_read(server, db=db, user_email=user_email, token_teams=token_teams)

        self._structured_logger.log(
            level="INFO",
            message="Server retrieved successfully",
            event_type="server_viewed",
            component="server_service",
            server_id=server.id,
            server_name=server.name,
            team_id=getattr(server, "team_id", None),
            resource_type="server",
            resource_id=server.id,
            custom_fields={
                "enabled": server.enabled,
                "tool_count": len(getattr(server, "tools", []) or []),
                "resource_count": len(getattr(server, "resources", []) or []),
                "prompt_count": len(getattr(server, "prompts", []) or []),
            },
        )

        self._audit_trail.log_action(
            action="view_server",
            resource_type="server",
            resource_id=server.id,
            resource_name=server.name,
            user_id="system",
            team_id=getattr(server, "team_id", None),
            context={"enabled": server.enabled},
        )

        return server_read

    async def update_server(
        self,
        db: Session,
        server_id: str,
        server_update: ServerUpdate,
        user_email: Optional[str],
        modified_by: Optional[str] = None,
        modified_from_ip: Optional[str] = None,
        modified_via: Optional[str] = None,
        modified_user_agent: Optional[str] = None,
        *,
        oauth_authorized: bool = False,
        token_teams: Optional[List[str]] = None,
        import_platform_admin: bool = False,
    ) -> ServerRead:
        """Update an existing server.

        Args:
            db: Database session.
            server_id: The unique identifier of the server.
            server_update: Server update schema with new data.
            user_email: email of the user performing the update (for permission checks).
            modified_by: Username who modified this server.
            modified_from_ip: IP address from which modification was made.
            modified_via: Source of modification (api, ui, etc.).
            modified_user_agent: User agent of the client making the modification.
            oauth_authorized: Whether the route authorizes explicit OAuth configuration.
            token_teams: Teams of the caller token. Limits which tools, resources, prompts and A2A agents the caller can attach.
            import_platform_admin: Verified unrestricted administrator for this import update.

        Returns:
            The updated ServerRead object.

        Raises:
            ServerNotFoundError: If the server is not found.
            PermissionError: If user doesn't own the server.
            ServerNameConflictError: If a new name conflicts with an existing server.
            ServerAssociationVisibilityError: If a newly attached tool, resource, or prompt is missing or not visible to the caller.
            ServerError: For other update errors.
            IntegrityError: If a database integrity error occurs.
            ValueError: If visibility or team constraints are violated.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock, AsyncMock, patch
            >>> from mcpgateway.schemas import ServerRead
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> server = MagicMock()
            >>> server.id = 'server_id'
            >>> server.name = 'test_server'
            >>> server.owner_email = 'user_email'  # Set owner to match user performing update
            >>> server.team_id = None
            >>> server.visibility = 'public'
            >>> db.get.return_value = server
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> db.execute.return_value.scalar_one_or_none.return_value = None
            >>> service.convert_server_to_read = MagicMock(return_value='server_read')
            >>> service._structured_logger = MagicMock()  # Mock structured logger to prevent database writes
            >>> service._audit_trail = MagicMock()  # Mock audit trail to prevent database writes
            >>> ServerRead.model_validate = MagicMock(return_value='server_read')
            >>> server_update = MagicMock()
            >>> server_update.id = None  # No UUID change
            >>> server_update.name = None  # No name change
            >>> server_update.description = None
            >>> server_update.icon = None
            >>> server_update.visibility = None
            >>> server_update.team_id = None
            >>> import asyncio
            >>> with patch('mcpgateway.services.server_service.get_for_update', return_value=server):
            ...     asyncio.run(service.update_server(db, 'server_id', server_update, 'user_email'))
            'server_read'
        """
        try:
            server = get_for_update(
                db,
                DbServer,
                server_id,
                options=[
                    *SERVER_ASSOCIATION_SELECTINLOADS,
                    selectinload(DbServer.interfaces),
                    selectinload(DbServer.email_team),
                ],
            )
            if not server:
                raise ServerNotFoundError(f"Server not found: {server_id}")
            original_server_id = str(server.id)

            # Check ownership if user_email provided
            if user_email and not import_platform_admin:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, server):
                    raise PermissionError("Only the owner can update this server")

            # SECURITY: authorize the target team before any conflict check so a 409 never confirms a name in a foreign team.
            if server_update.team_id is not None and server_update.team_id != server.team_id:
                _validate_server_team_assignment(db, user_email, server_update.team_id)

            # Check for name conflict if name is being changed and visibility is public
            if server_update.name and server_update.name != server.name:
                visibility = server_update.visibility or server.visibility
                team_id = server_update.team_id or server.team_id
                if visibility.lower() == "public":
                    # Check for existing public server with the same name
                    existing_server = get_for_update(db, DbServer, where=and_(DbServer.name == server_update.name, DbServer.visibility == "public", DbServer.id != server.id))  # pylint: disable=comparison-with-callable
                    if existing_server:
                        raise ServerNameConflictError(server_update.name, enabled=existing_server.enabled, server_id=existing_server.id, visibility=existing_server.visibility)
                elif visibility.lower() == "team" and team_id:
                    # Check for existing team server with the same name
                    existing_server = get_for_update(
                        db,
                        DbServer,
                        where=and_(DbServer.name == server_update.name, DbServer.visibility == "team", DbServer.team_id == team_id, DbServer.id != server.id),  # pylint: disable=comparison-with-callable
                    )
                    if existing_server:
                        raise ServerNameConflictError(server_update.name, enabled=existing_server.enabled, server_id=existing_server.id, visibility=existing_server.visibility)

            # Update simple fields
            if server_update.id is not None and server_update.id != server.id:
                # Check if the new UUID is already in use
                existing = db.get(DbServer, server_update.id)
                if existing:
                    raise ServerError(f"Server with ID {server_update.id} already exists")
                server.id = server_update.id
            if server_update.name is not None:
                server.name = server_update.name
            if server_update.description is not None:
                server.description = server_update.description
            if server_update.icon is not None:
                server.icon = server_update.icon

            if server_update.visibility is not None:
                new_visibility = server_update.visibility

                # Validate visibility transitions
                if new_visibility == "team":
                    target_team_id = server_update.team_id if server_update.team_id is not None else server.team_id
                    _validate_server_team_assignment(db, None if import_platform_admin else user_email, target_team_id)

                elif new_visibility == "public":
                    # Optional: Check if user has permission to make resources public
                    # This could be a platform-level permission
                    pass

                server.visibility = new_visibility

            if server_update.team_id is not None:
                server.team_id = server_update.team_id

            await _require_visible_server_entities(db, server_update, user_email, token_teams, current=server)
            associated_agent_ids = getattr(server_update, "associated_a2a_agents", None)
            _require_visible_a2a_agents(db, associated_agent_ids, user_email, token_teams, attached=server.a2a_agents)
            if associated_agent_ids is not None:
                # A client that echoes back what the read returned cannot see the agents hidden from
                # it, nor the disabled ones the read leaves out, so neither is dropped by its update.
                kept_ids = [agent.id for agent in server.a2a_agents if not agent.enabled or not agent_visible_to(db, agent, user_email, token_teams)]
                server_update = server_update.model_copy(update={"associated_a2a_agents": list(dict.fromkeys(associated_agent_ids + kept_ids))})
            _update_server_associations(db, server, server_update)
            _apply_server_interfaces(server, server_update.interfaces)

            # Update tags if provided
            if server_update.tags is not None:
                server.tags = server_update.tags

            previous_oauth_enabled = server.oauth_enabled
            previous_oauth_config = server.oauth_config

            # Update OAuth 2.0 configuration if provided
            # Track if OAuth is being explicitly disabled to prevent config re-assignment
            oauth_being_disabled = server_update.oauth_enabled is not None and not server_update.oauth_enabled

            if server_update.oauth_enabled is not None:
                server.oauth_enabled = server_update.oauth_enabled
                # If OAuth is being disabled, clear the config
                if oauth_being_disabled:
                    server.oauth_config = None

            # Only update oauth_config if OAuth is not being explicitly disabled
            # This prevents the case where oauth_enabled=False and oauth_config are both provided
            if not oauth_being_disabled:
                if hasattr(server_update, "model_fields_set") and "oauth_config" in server_update.model_fields_set:
                    server.oauth_config = await protect_oauth_config_for_storage(server_update.oauth_config, existing_oauth_config=server.oauth_config)
                elif server_update.oauth_config is not None:
                    server.oauth_config = await protect_oauth_config_for_storage(server_update.oauth_config, existing_oauth_config=server.oauth_config)

            oauth_changed = previous_oauth_enabled != server.oauth_enabled or (
                previous_oauth_config != server.oauth_config and await decrypt_oauth_config_for_runtime(previous_oauth_config) != await decrypt_oauth_config_for_runtime(server.oauth_config)
            )
            if oauth_changed:
                server.oauth_config_generation = uuid4().hex
                server.oauth_config_approved = bool(oauth_authorized and server.oauth_enabled and server.oauth_config and resolve_server_oauth_issuers(server.oauth_config))
            else:
                server.oauth_config = previous_oauth_config

            # NULL means "not set" and "" means "send no instructions", so only a supplied field changes the value
            if "instructions" in getattr(server_update, "model_fields_set", ()):
                server.instructions = server_update.instructions

            # Update metadata fields
            server.updated_at = datetime.now(timezone.utc)
            if modified_by:
                server.modified_by = modified_by
            if modified_from_ip:
                server.modified_from_ip = modified_from_ip
            if modified_via:
                server.modified_via = modified_via
            if modified_user_agent:
                server.modified_user_agent = modified_user_agent
            if hasattr(server, "version") and server.version is not None:
                server.version = server.version + 1
            else:
                server.version = 1

            db.commit()
            db.refresh(server)
            after_import_commit_sync(notify_dataplane)
            # Force loading relationships
            _ = server.tools, server.resources, server.prompts

            # Invalidate cache after successful update
            cache = _get_registry_cache()
            await after_import_commit(cache.invalidate_servers)
            tool_lookup_cache = _get_tool_lookup_cache()
            await after_import_commit(tool_lookup_cache.invalidate_server, original_server_id)
            updated_server_id = str(server.id)
            if updated_server_id != original_server_id:
                await after_import_commit(tool_lookup_cache.invalidate_server, updated_server_id)
            # Also invalidate tags cache since server tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await after_import_commit(admin_stats_cache.invalidate_tags)

            await after_import_commit(self._notify_server_updated, server)
            logger.info("Updated server: %s", server.name)

            # Structured logging: Audit trail for server update
            changes = []
            if server_update.name:
                changes.append(f"name: {server_update.name}")
            if server_update.visibility:
                changes.append(f"visibility: {server_update.visibility}")
            if server_update.team_id:
                changes.append(f"team_id: {server_update.team_id}")
            if server_update.interfaces is not None:
                changes.append(f"interfaces: {len(server_update.interfaces)}")

            after_import_commit_sync(
                self._audit_trail.log_action,
                user_id=user_email or "system",
                action="update_server",
                resource_type="server",
                resource_id=server.id,
                team_id=server.team_id,
                details={
                    "server_name": server.name,
                    "changes": ", ".join(changes) if changes else "metadata only",
                    "oauth_changed": oauth_changed,
                    "oauth_enabled": server.oauth_enabled,
                    "oauth_config_approved": server.oauth_config_approved,
                    "oauth_config_generation": server.oauth_config_generation,
                    "version": server.version,
                },
                metadata={
                    "modified_from_ip": modified_from_ip,
                    "modified_via": modified_via,
                    "modified_user_agent": modified_user_agent,
                },
            )

            # Structured logging: Log successful server update
            self._structured_logger.log(
                level="INFO",
                message="Server updated successfully",
                event_type="server_updated",
                component="server_service",
                server_id=server.id,
                server_name=server.name,
                modified_by=user_email,
                user_email=user_email,
            )

            # Build a dictionary with associated IDs
            # Team name is loaded via server.team property from email_team relationship
            server_data = {
                "id": server.id,
                "name": server.name,
                "description": server.description,
                "icon": server.icon,
                "team": server.team,
                "created_at": server.created_at,
                "updated_at": server.updated_at,
                "enabled": server.enabled,
                "associated_tools": [tool.id for tool in server.tools],
                "associated_resources": [res.id for res in server.resources],
                "associated_prompts": [prompt.id for prompt in server.prompts],
            }
            logger.debug("Server Data: %s", server_data)
            return self.convert_server_to_read(server, db=db, user_email=user_email, token_teams=token_teams)
        except IntegrityError as ie:
            db.rollback()
            logger.error("IntegrityErrors in group: %s", ie)

            # Structured logging: Log database integrity error
            self._structured_logger.log(
                level="ERROR",
                message="Server update failed due to database integrity error",
                event_type="server_update_failed",
                component="server_service",
                server_id=server_id,
                error_type="IntegrityError",
                error_message=str(ie),
                modified_by=user_email,
                user_email=user_email,
            )
            raise ie
        except ServerNameConflictError as snce:
            db.rollback()
            logger.error("Server name conflict: %s", snce)

            # Structured logging: Log name conflict error
            self._structured_logger.log(
                level="WARNING",
                message="Server update failed due to name conflict",
                event_type="server_name_conflict",
                component="server_service",
                server_id=server_id,
                modified_by=user_email,
                user_email=user_email,
            )
            raise snce
        except ServerAssociationVisibilityError as ex:
            db.rollback()
            raise ServerAssociationVisibilityError(f"Failed to update server: {ex}") from ex
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic server update failure
            self._structured_logger.log(
                level="ERROR",
                message="Server update failed",
                event_type="server_update_failed",
                component="server_service",
                server_id=server_id,
                error_type=type(e).__name__,
                error_message=str(e),
                modified_by=user_email,
                user_email=user_email,
            )
            raise ServerError(f"Failed to update server: {unexpected_error_detail(e)}")

    async def approve_oauth_config(self, db: Session, server_id: str, expected_version: int, *, user_id: str) -> dict[str, Any]:
        """Approve the OAuth configuration reviewed by an authorized route.

        Args:
            db: Active database session.
            server_id: Reviewed virtual-server identifier.
            expected_version: Server version displayed during administrator review.
            user_id: Authenticated approver identity.

        Returns:
            Read-only approval status and the new server version.

        Raises:
            ServerNotFoundError: If the server does not exist.
            ServerLockConflictError: If the reviewed version is stale.
            ServerError: If OAuth lacks usable issuer configuration.
        """
        server = get_for_update(db, DbServer, server_id)
        if server is None:
            raise ServerNotFoundError(f"Server not found: {server_id}")
        if server.version != expected_version:
            raise ServerLockConflictError("Server changed. Review its OAuth configuration again.")
        if not server.oauth_enabled or not server.oauth_config or not resolve_server_oauth_issuers(server.oauth_config):
            raise ServerError("Enabled OAuth with a valid authorization server is required for approval")
        generation = uuid4().hex
        team_id = server.team_id
        result = db.execute(
            update(DbServer).where(DbServer.id == server_id, DbServer.version == expected_version).values(oauth_config_approved=True, oauth_config_generation=generation, version=expected_version + 1)
        )
        if result.rowcount != 1:
            db.rollback()
            raise ServerLockConflictError("Server changed. Review its OAuth configuration again.")
        db.commit()
        self._audit_trail.log_action(
            user_id=user_id,
            action="approve_server_oauth",
            resource_type="server",
            resource_id=server_id,
            team_id=team_id,
            details={"oauth_config_generation": generation, "reviewed_version": expected_version, "version": expected_version + 1},
        )
        notify_dataplane()
        await _get_registry_cache().invalidate_servers()
        await _get_tool_lookup_cache().invalidate_server(server_id)
        return {"oauth_config_approved": True, "version": expected_version + 1}

    async def set_server_state(self, db: Session, server_id: str, activate: bool, user_email: Optional[str] = None, token_teams: Optional[List[str]] = None) -> ServerRead:
        """Set the activation status of a server.

        Args:
            db: Database session.
            server_id: The unique identifier of the server.
            activate: True to activate, False to deactivate.
            user_email: Optional[str] The email of the user to check if the user has permission to modify.
            token_teams: Caller team scope.

        Returns:
            The updated ServerRead object.

        Raises:
            ServerNotFoundError: If the server is not found.
            ServerLockConflictError: If the server row is locked by another transaction.
            ServerError: For other errors.
            PermissionError: If user doesn't own the agent.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock, AsyncMock, patch
            >>> from mcpgateway.schemas import ServerRead
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> server = MagicMock()
            >>> db.get.return_value = server
            >>> db.commit = MagicMock()
            >>> db.refresh = MagicMock()
            >>> service._notify_server_activated = AsyncMock()
            >>> service._notify_server_deactivated = AsyncMock()
            >>> service.convert_server_to_read = MagicMock(return_value='server_read')
            >>> service._structured_logger = MagicMock()  # Mock structured logger to prevent database writes
            >>> service._audit_trail = MagicMock()  # Mock audit trail to prevent database writes
            >>> ServerRead.model_validate = MagicMock(return_value='server_read')
            >>> import asyncio
            >>> asyncio.run(service.set_server_state(db, 'server_id', True))
            'server_read'
        """
        try:
            # Use nowait=True to fail fast if row is locked, preventing lock contention under high load
            try:
                server = get_for_update(
                    db,
                    DbServer,
                    server_id,
                    nowait=True,
                    options=[
                        *SERVER_ASSOCIATION_SELECTINLOADS,
                        selectinload(DbServer.email_team),
                    ],
                )
            except OperationalError as lock_err:
                # Row is locked by another transaction - fail fast with 409
                db.rollback()
                raise ServerLockConflictError(f"Server {server_id} is currently being modified by another request") from lock_err
            if not server:
                raise ServerNotFoundError(f"Server not found: {server_id}")

            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, server):
                    raise PermissionError("Only the owner can activate the Server" if activate else "Only the owner can deactivate the Server")

            if server.enabled != activate:
                server.enabled = activate
                server.updated_at = datetime.now(timezone.utc)
                db.commit()
                db.refresh(server)
                notify_dataplane()

                # Invalidate cache after status change
                cache = _get_registry_cache()
                await cache.invalidate_servers()
                await _get_tool_lookup_cache().invalidate_server(str(server.id))

                if activate:
                    await self._notify_server_activated(server)
                else:
                    await self._notify_server_deactivated(server)
                logger.info("Server %s %s", server.name, "activated" if activate else "deactivated")

                # Structured logging: Audit trail for server state change
                self._audit_trail.log_action(
                    user_id=user_email or "system",
                    action="activate_server" if activate else "deactivate_server",
                    resource_type="server",
                    resource_id=server.id,
                    team_id=server.team_id,
                    details={
                        "server_name": server.name,
                        "new_status": "active" if activate else "inactive",
                    },
                )

                # Structured logging: Log server status change
                self._structured_logger.log(
                    level="INFO",
                    message=f"Server {'activated' if activate else 'deactivated'}",
                    event_type="server_status_changed",
                    component="server_service",
                    server_id=server.id,
                    server_name=server.name,
                    new_status="active" if activate else "inactive",
                    changed_by=user_email,
                    user_email=user_email,
                )

            # Team name is loaded via server.team property from email_team relationship
            server_data = {
                "id": server.id,
                "name": server.name,
                "description": server.description,
                "icon": server.icon,
                "team": server.team,
                "created_at": server.created_at,
                "updated_at": server.updated_at,
                "enabled": server.enabled,
                "associated_tools": [tool.id for tool in server.tools],
                "associated_resources": [res.id for res in server.resources],
                "associated_prompts": [prompt.id for prompt in server.prompts],
            }
            logger.info("Server Data: %s", server_data)
            return self.convert_server_to_read(server, db=db, user_email=user_email, token_teams=token_teams)
        except PermissionError as e:
            # Structured logging: Log permission error
            self._structured_logger.log(
                level="WARNING",
                message="Server state change failed due to insufficient permissions",
                event_type="server_state_change_permission_denied",
                component="server_service",
                server_id=server_id,
                user_email=user_email,
            )
            raise e
        except ServerLockConflictError:
            # Re-raise lock conflicts without wrapping - allows 409 response
            raise
        except ServerNotFoundError:
            # Re-raise not found without wrapping - allows 404 response
            raise
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic server state change failure
            self._structured_logger.log(
                level="ERROR",
                message="Server state change failed",
                event_type="server_state_change_failed",
                component="server_service",
                server_id=server_id,
                error_type=type(e).__name__,
                error_message=str(e),
                user_email=user_email,
            )
            raise ServerError(f"Failed to set server state: {unexpected_error_detail(e)}")

    async def delete_server(self, db: Session, server_id: str, user_email: Optional[str] = None, purge_metrics: bool = False) -> None:
        """Permanently delete a server.

        Args:
            db: Database session.
            server_id: The unique identifier of the server.
            user_email: Email of user performing deletion (for ownership check).
            purge_metrics: If True, delete raw + rollup metrics for this server.

        Raises:
            ServerNotFoundError: If the server is not found.
            PermissionError: If user doesn't own the server.
            ServerError: For other deletion errors.
        """
        try:
            server = db.get(DbServer, server_id)
            if not server:
                raise ServerNotFoundError(f"Server not found: {server_id}")

            # Check ownership if user_email provided
            if user_email:
                # First-Party
                from mcpgateway.services.permission_service import PermissionService  # pylint: disable=import-outside-toplevel

                permission_service = PermissionService(db)
                if not await permission_service.check_resource_ownership(user_email, server):
                    raise PermissionError("Only the owner can delete this server")

            server_info = {"id": server.id, "name": server.name}
            server_team_id = server.team_id
            if purge_metrics:
                with pause_rollup_during_purge(reason=f"purge_server:{server_id}"):
                    delete_metrics_in_batches(db, ServerMetric, ServerMetric.server_id, server_id)
                    delete_metrics_in_batches(db, ServerMetricsHourly, ServerMetricsHourly.server_id, server_id)
            db.delete(server)
            db.commit()
            notify_dataplane()

            # Invalidate cache after successful deletion
            cache = _get_registry_cache()
            await cache.invalidate_servers()
            await _get_tool_lookup_cache().invalidate_server(str(server_info["id"]))
            # Also invalidate tags cache since server tags may have changed
            # First-Party
            from mcpgateway.cache.admin_stats_cache import admin_stats_cache  # pylint: disable=import-outside-toplevel

            await admin_stats_cache.invalidate_tags()
            # First-Party
            from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

            metrics_cache.invalidate_prefix("top_servers:")
            metrics_cache.invalidate("servers")

            await self._notify_server_deleted(server_info)
            logger.info("Deleted server: %s", server_info["name"])

            # Structured logging: Audit trail for server deletion
            self._audit_trail.log_action(
                user_id=user_email or "system",
                action="delete_server",
                resource_type="server",
                resource_id=server_info["id"],
                team_id=server_team_id,
                details={
                    "server_name": server_info["name"],
                },
            )

            # Structured logging: Log successful server deletion
            self._structured_logger.log(
                level="INFO",
                message="Server deleted successfully",
                event_type="server_deleted",
                component="server_service",
                server_id=server_info["id"],
                server_name=server_info["name"],
                deleted_by=user_email,
                user_email=user_email,
                purge_metrics=purge_metrics,
            )
        except PermissionError as pe:
            db.rollback()

            # Structured logging: Log permission error
            self._structured_logger.log(
                level="WARNING",
                message="Server deletion failed due to insufficient permissions",
                event_type="server_deletion_permission_denied",
                component="server_service",
                server_id=server_id,
                user_email=user_email,
            )
            raise pe
        except Exception as e:
            db.rollback()

            # Structured logging: Log generic server deletion failure
            self._structured_logger.log(
                level="ERROR",
                message="Server deletion failed",
                event_type="server_deletion_failed",
                component="server_service",
                server_id=server_id,
                error_type=type(e).__name__,
                error_message=str(e),
                user_email=user_email,
            )
            raise ServerError(f"Failed to delete server: {unexpected_error_detail(e)}")

    async def _publish_event(self, event: Dict[str, Any]) -> None:
        """
        Publish an event to all subscribed queues.

        Args:
            event: Event to publish
        """
        for queue in self._event_subscribers:
            await queue.put(event)

    async def subscribe_events(self) -> AsyncGenerator[Dict[str, Any], None]:
        """Subscribe to server events.

        Yields:
            Server event messages.
        """
        queue: asyncio.Queue = asyncio.Queue()
        self._event_subscribers.append(queue)
        try:
            while True:
                event = await queue.get()
                yield event
        finally:
            self._event_subscribers.remove(queue)

    async def _notify_server_added(self, server: DbServer) -> None:
        """
        Notify subscribers that a new server has been added.

        Args:
            server: Server to add
        """
        associated_tools = [tool.id for tool in server.tools] if server.tools else []
        associated_resources = [res.id for res in server.resources] if server.resources else []
        associated_prompts = [prompt.id for prompt in server.prompts] if server.prompts else []
        event = {
            "type": "server_added",
            "data": {
                "id": server.id,
                "name": server.name,
                "description": server.description,
                "icon": server.icon,
                "associated_tools": associated_tools,
                "associated_resources": associated_resources,
                "associated_prompts": associated_prompts,
                "enabled": server.enabled,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_server_updated(self, server: DbServer) -> None:
        """
        Notify subscribers that a server has been updated.

        Args:
            server: Server to update
        """
        associated_tools = [tool.id for tool in server.tools] if server.tools else []
        associated_resources = [res.id for res in server.resources] if server.resources else []
        associated_prompts = [prompt.id for prompt in server.prompts] if server.prompts else []
        event = {
            "type": "server_updated",
            "data": {
                "id": server.id,
                "name": server.name,
                "description": server.description,
                "icon": server.icon,
                "associated_tools": associated_tools,
                "associated_resources": associated_resources,
                "associated_prompts": associated_prompts,
                "enabled": server.enabled,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_server_activated(self, server: DbServer) -> None:
        """
        Notify subscribers that a server has been activated.

        Args:
            server: Server to activate
        """
        event = {
            "type": "server_activated",
            "data": {
                "id": server.id,
                "name": server.name,
                "enabled": True,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_server_deactivated(self, server: DbServer) -> None:
        """
        Notify subscribers that a server has been deactivated.

        Args:
            server: Server to deactivate
        """
        event = {
            "type": "server_deactivated",
            "data": {
                "id": server.id,
                "name": server.name,
                "enabled": False,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    async def _notify_server_deleted(self, server_info: Dict[str, Any]) -> None:
        """
        Notify subscribers that a server has been deleted.

        Args:
            server_info: Dictionary on server to be deleted
        """
        event = {
            "type": "server_deleted",
            "data": server_info,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._publish_event(event)

    # --- Metrics ---
    async def aggregate_metrics(self, db: Session) -> ServerMetrics:
        """
        Aggregate metrics for all server invocations across all servers.

        Combines recent raw metrics (within retention period) with historical
        hourly rollups for complete historical coverage. Uses in-memory caching
        (10s TTL) to reduce database load under high request rates.

        Args:
            db: Database session

        Returns:
            ServerMetrics: Aggregated metrics from raw + hourly rollup tables.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> service = ServerService()
            >>> # Method exists and is callable
            >>> callable(service.aggregate_metrics)
            True
        """
        # Check cache first (if enabled)
        # First-Party
        from mcpgateway.cache.metrics_cache import is_cache_enabled, metrics_cache  # pylint: disable=import-outside-toplevel

        if is_cache_enabled():
            cached = metrics_cache.get("servers")
            if cached is not None:
                return ServerMetrics(**cached)

        # Use combined raw + rollup query for full historical coverage
        # First-Party
        from mcpgateway.services.metrics_query_service import aggregate_metrics_combined  # pylint: disable=import-outside-toplevel

        result = aggregate_metrics_combined(db, "server")

        metrics = ServerMetrics(
            total_executions=result.total_executions,
            successful_executions=result.successful_executions,
            failed_executions=result.failed_executions,
            failure_rate=result.failure_rate,
            min_response_time=result.min_response_time,
            max_response_time=result.max_response_time,
            avg_response_time=result.avg_response_time,
            last_execution_time=result.last_execution_time,
        )

        # Cache the result as dict for serialization compatibility (if enabled)
        if is_cache_enabled():
            metrics_cache.set("servers", metrics.model_dump())

        return metrics

    async def reset_metrics(self, db: Session) -> None:
        """
        Reset all server metrics by deleting raw and hourly rollup records.

        Args:
            db: Database session

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> from unittest.mock import MagicMock
            >>> service = ServerService()
            >>> db = MagicMock()
            >>> db.execute = MagicMock()
            >>> db.commit = MagicMock()
            >>> import asyncio
            >>> asyncio.run(service.reset_metrics(db))
        """
        db.execute(delete(ServerMetric))
        db.execute(delete(ServerMetricsHourly))
        db.commit()

        # Invalidate metrics cache
        # First-Party
        from mcpgateway.cache.metrics_cache import metrics_cache  # pylint: disable=import-outside-toplevel

        metrics_cache.invalidate("servers")
        metrics_cache.invalidate_prefix("top_servers:")

    @staticmethod
    def _instructions_visible(db: Session, visibility: str, team_id: Optional[str], owner_email: Optional[str], user_email: Optional[str], token_teams: Optional[Sequence[str]]) -> bool:
        """Apply the Layer-1 visibility rule of ``_check_server_access`` to a server or gateway row.

        Admin bypass comes from ``is_admin_bypass_granted()``. A caller with
        ``token_teams=None`` who is not an admin gets no team access, because the
        resolver does not look up team membership.

        Args:
            db: Database session, used to resolve admin status.
            visibility: Row visibility (``public``, ``team`` or ``private``).
            team_id: Team that owns the row.
            owner_email: Owner of the row.
            user_email: Authenticated caller, or None.
            token_teams: ``None`` is admin bypass, ``[]`` is public-only, a list is team-scoped.

        Returns:
            bool: True when the caller can see the row.
        """
        if visibility == "public":
            return True
        if is_admin_bypass_granted(db, user_email, list(token_teams) if token_teams is not None else None):
            if visibility == "private":
                return bool(user_email) and owner_email == user_email
            return True
        if not user_email or not token_teams:
            return False
        if visibility == "private":
            return owner_email == user_email
        return bool(team_id) and team_id in token_teams

    @staticmethod
    def _resolve_instructions_sync(server_id: str, user_email: Optional[str] = None, token_teams: Optional[Sequence[str]] = ()) -> Optional[str]:
        """Choose the ``instructions`` text for a virtual server (blocking database read).

        An operator override wins when it is not NULL. An empty override sends nothing.
        Without an override, a virtual server is single-upstream when every tool,
        resource and prompt has the same non-null ``gateway_id`` and the server has
        no A2A agent. Such a server sends the text of that upstream server, or the
        default text when the upstream has no text. Every other server sends the
        default text.

        A server that the caller cannot see returns the default text instead of
        leaking operator or upstream text (CWE-639 / CWE-200). The upstream text
        needs the same check on the upstream gateway, as ``tools/list`` does for
        tools. The visibility rule matches ``_check_server_access``. Admin bypass
        sees public rows, team rows and the caller's own private rows, never
        another user's private row. ``token_teams=[]`` sees public rows only.
        A caller that passes no scope gets the public-only rule.

        Args:
            server_id: Identifier of the virtual server.
            user_email: Email of the authenticated caller.
            token_teams: Team IDs from the caller's token. ``None`` is admin bypass.

        Returns:
            Optional[str]: The text to send, or None when the server sends no ``instructions``.
        """
        db: Session = SessionLocal()
        try:
            row = db.execute(select(DbServer.visibility, DbServer.team_id, DbServer.owner_email).where(DbServer.id == server_id)).one_or_none()
            if row is None or not ServerService._instructions_visible(db, row.visibility, row.team_id, row.owner_email, user_email, token_teams):
                logger.debug("Server %s not visible to caller; sending default instructions", server_id)
                return DEFAULT_SERVER_INSTRUCTIONS

            override = db.execute(select(DbServer.instructions).where(DbServer.id == server_id)).scalar_one_or_none()
            if override is not None:
                # Empty string override: suppress instructions entirely.
                winning_rule = "override"
                result = override or None
                logger.debug("Instructions for server %s: rule=%s", server_id, winning_rule)
                return result
            gateway_ids = (
                db.execute(
                    union(
                        select(DbTool.gateway_id).join(server_tool_association, server_tool_association.c.tool_id == DbTool.id).where(server_tool_association.c.server_id == server_id),
                        select(DbResource.gateway_id)
                        .join(server_resource_association, server_resource_association.c.resource_id == DbResource.id)
                        .where(server_resource_association.c.server_id == server_id),
                        select(DbPrompt.gateway_id).join(server_prompt_association, server_prompt_association.c.prompt_id == DbPrompt.id).where(server_prompt_association.c.server_id == server_id),
                    )
                )
                .scalars()
                .all()
            )
            if len(gateway_ids) != 1 or gateway_ids[0] is None:
                logger.debug("Instructions for server %s: rule=default (multi-upstream or no items)", server_id)
                return DEFAULT_SERVER_INSTRUCTIONS
            has_a2a_agent = db.execute(select(server_a2a_association.c.a2a_agent_id).where(server_a2a_association.c.server_id == server_id).limit(1)).first() is not None
            if has_a2a_agent:
                logger.debug("Instructions for server %s: rule=default (a2a agent present)", server_id)
                return DEFAULT_SERVER_INSTRUCTIONS
            gateway_row = db.execute(select(DbGateway.visibility, DbGateway.team_id, DbGateway.owner_email, DbGateway.upstream_instructions).where(DbGateway.id == gateway_ids[0])).one_or_none()
            if gateway_row is not None and not ServerService._instructions_visible(db, gateway_row.visibility, gateway_row.team_id, gateway_row.owner_email, user_email, token_teams):
                logger.debug("Instructions for server %s: rule=default (upstream gateway not visible to caller)", server_id)
                return DEFAULT_SERVER_INSTRUCTIONS
            upstream_instructions = gateway_row.upstream_instructions if gateway_row is not None else None
            if upstream_instructions:
                logger.debug("Instructions for server %s: rule=upstream", server_id)
                return upstream_instructions
            # Single upstream with no text: return the default so clients keep the hint.
            logger.debug("Instructions for server %s: rule=default (upstream has no text)", server_id)
            return DEFAULT_SERVER_INSTRUCTIONS
        finally:
            db.close()

    async def resolve_instructions(self, server_id: str, user_email: Optional[str] = None, token_teams: Optional[Sequence[str]] = ()) -> Optional[str]:
        """Choose the ``instructions`` text for a virtual server.

        Call this only after the request passed server authorization.

        Args:
            server_id: Identifier of the virtual server.
            user_email: Email of the authenticated caller.
            token_teams: Team IDs from the caller's token. ``None`` is admin bypass; the default is public-only.

        Returns:
            Optional[str]: The text to send, or None when the server sends no ``instructions``.
            A lookup failure returns the default text.
        """
        try:
            return await asyncio.to_thread(self._resolve_instructions_sync, server_id, user_email, token_teams)
        except Exception:  # noqa: BLE001 — instructions are advisory; never fail a handshake over them
            logger.warning("Could not resolve instructions for server %s; sending the default text", server_id, exc_info=True)
            return DEFAULT_SERVER_INSTRUCTIONS

    def get_oauth_protected_resource_metadata(self, db: Session, server_id: str, resource_base_url: str) -> Dict[str, Any]:
        """
        Get RFC 9728 OAuth 2.0 Protected Resource Metadata for a server.

        This method retrieves the OAuth configuration for a server and formats it
        according to RFC 9728 Protected Resource Metadata specification, enabling
        MCP clients to discover OAuth authorization servers for browser-based SSO.

        Args:
            db: Database session.
            server_id: The ID of the server.
            resource_base_url: The base URL for the resource (e.g., "https://gateway.example.com/servers/abc123/mcp").

        Returns:
            Dict containing RFC 9728 Protected Resource Metadata:
            - resource: The protected resource identifier (URL with /mcp suffix)
            - authorization_servers: JSON array of authorization server issuer URIs (RFC 9728 Section 2)
            - bearer_methods_supported: Supported bearer token methods (always ["header"])
            - scopes_supported: Optional list of supported scopes

        Raises:
            ServerNotFoundError: If server doesn't exist, is disabled, or is non-public.
            ServerError: If OAuth is not enabled or not properly configured.

        Examples:
            >>> from mcpgateway.services.server_service import ServerService
            >>> service = ServerService()
            >>> # Method exists and is callable
            >>> callable(service.get_oauth_protected_resource_metadata)
            True
        """
        server = db.get(DbServer, server_id)

        # Return not found for non-existent, disabled, or non-public servers
        # (avoids leaking information about private/team servers)
        if not server:
            raise ServerNotFoundError(f"Server not found: {server_id}")

        if not server.enabled:
            raise ServerNotFoundError(f"Server not found: {server_id}")

        if getattr(server, "visibility", "public") != "public":
            raise ServerNotFoundError(f"Server not found: {server_id}")

        # Check OAuth configuration
        if not getattr(server, "oauth_enabled", False):
            raise ServerError(f"OAuth not enabled for server: {server_id}")

        if not server_oauth_is_approved(server):
            raise ServerError(f"OAuth configuration requires administrator approval for server: {server_id}")

        oauth_config = getattr(server, "oauth_config", None)
        if not oauth_config:
            raise ServerError(f"OAuth not configured for server: {server_id}")

        # Extract authorization server(s) - support both list and single value in config
        authorization_servers = oauth_config.get("authorization_servers", [])
        if not authorization_servers:
            auth_server = oauth_config.get("authorization_server")
            if auth_server:
                authorization_servers = [auth_server] if isinstance(auth_server, str) else auth_server

        if not authorization_servers:
            raise ServerError(f"OAuth authorization_server not configured for server: {server_id}")

        # Build RFC 9728 Protected Resource Metadata response
        response_data: Dict[str, Any] = {
            "resource": resource_base_url,
            "authorization_servers": authorization_servers,
            "bearer_methods_supported": ["header"],
        }

        # Add optional scopes if configured (never include secrets from oauth_config)
        scopes = oauth_config.get("scopes_supported") or oauth_config.get("scopes")
        if scopes:
            response_data["scopes_supported"] = scopes

        logger.debug("Returning OAuth protected resource metadata for server %s", server_id)
        return response_data


# Lazy singleton - created on first access, not at module import time.
# This avoids instantiation when only exception classes are imported.
_server_service_instance = None  # pylint: disable=invalid-name


def __getattr__(name: str):
    """Module-level __getattr__ for lazy singleton creation.

    Args:
        name: The attribute name being accessed.

    Returns:
        The server_service singleton instance if name is "server_service".

    Raises:
        AttributeError: If the attribute name is not "server_service".
    """
    global _server_service_instance  # pylint: disable=global-statement
    if name == "server_service":
        if _server_service_instance is None:
            _server_service_instance = ServerService()
        return _server_service_instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
