# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/grpc_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

gRPC Service Management

This module implements gRPC service management for ContextForge.
It handles gRPC service registration, reflection-based discovery, listing,
retrieval, updates, activation toggling, and deletion.
"""

# Standard
import asyncio
import base64
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

try:
    # Third-Party
    import grpc
    from grpc_reflection.v1alpha import reflection_pb2, reflection_pb2_grpc

    GRPC_AVAILABLE = True
except ImportError:
    GRPC_AVAILABLE = False
    # grpc module will not be used if not available
    grpc = None  # type: ignore
    reflection_pb2 = None  # type: ignore
    reflection_pb2_grpc = None  # type: ignore

# Third-Party
from pydantic import ValidationError
from sqlalchemy import and_, delete, desc, select, update
from sqlalchemy.orm import Session

# First-Party
from mcpgateway import translate_grpc
from mcpgateway.auth_context import get_user_email
from mcpgateway.config import settings
from mcpgateway.db import EmailTeam
from mcpgateway.db import GrpcService as DbGrpcService
from mcpgateway.db import server_tool_association
from mcpgateway.db import Tool as DbTool
from mcpgateway.db import ToolMetric
from mcpgateway.schemas import GrpcServiceCreate, GrpcServiceRead, GrpcServiceUpdate
from mcpgateway.services.base_service import BaseService
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.team_management_service import TeamManagementService
from mcpgateway.utils.create_slug import slugify
from mcpgateway.utils.display_name import generate_display_name
from mcpgateway.utils.error_formatter import unexpected_error_detail
from mcpgateway.utils.grpc_validation import _validate_grpc_target, _validate_tls_path, _validate_tls_paths, GrpcServiceError, GrpcServiceValidationError
from mcpgateway.utils.pagination import unified_paginate

# Initialize logging
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)


# DoS guards for descriptors returned by ``grpc.reflection`` — intentionally hardcoded
# (not exposed via settings) so a config change cannot silently weaken these limits.
_GRPC_MAX_DESCRIPTOR_BYTES = 1 * 1024 * 1024
_GRPC_MAX_DESCRIPTOR_COUNT = 1024
_GRPC_MAX_TOTAL_DESCRIPTOR_BYTES = 8 * 1024 * 1024
_GRPC_TOOL_NAME_MAX_LENGTH = 256


def _get_tool_cache_targets(db: Session, service_id: str) -> set[tuple[str, Optional[str]]]:
    """Collect child tool names and virtual servers before their rows change.

    Args:
        db: Database session.
        service_id: Parent gRPC service ID.

    Returns:
        Tool names paired with their virtual server IDs, or None for unattached tools.
    """
    query = select(DbTool.name, server_tool_association.c.server_id).where(DbTool.grpc_service_id == service_id)
    query = query.outerjoin(server_tool_association, server_tool_association.c.tool_id == DbTool.id)
    return {(row.name, row.server_id) for row in db.execute(query).all()}


async def _invalidate_tools_cache(targets: set[tuple[str, Optional[str]]]) -> None:
    """Invalidate cached lists and invocation payloads after committed gRPC tool changes.

    Args:
        targets: Child tool names and affected virtual server IDs.
    """
    # First-Party
    from mcpgateway.cache.registry_cache import get_registry_cache  # pylint: disable=import-outside-toplevel
    from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache  # pylint: disable=import-outside-toplevel

    for name in sorted({name for name, _server_id in targets}):
        await tool_lookup_cache.invalidate(name)
    for server_id in sorted({server_id for _name, server_id in targets if server_id}):
        await tool_lookup_cache.invalidate_server(server_id)
    await get_registry_cache().invalidate_tools()


def _enforce_descriptor_limits(file_descriptor_bytes_set: set) -> None:
    """Enforce per-service descriptor count/size limits before storage.

    Args:
        file_descriptor_bytes_set: Set of raw FileDescriptorProto bytes collected during reflection.

    Raises:
        GrpcServiceError: If any limit is exceeded.
    """
    if len(file_descriptor_bytes_set) > _GRPC_MAX_DESCRIPTOR_COUNT:
        raise GrpcServiceError(f"Reflected descriptor count {len(file_descriptor_bytes_set)} exceeds limit {_GRPC_MAX_DESCRIPTOR_COUNT}")
    total = 0
    for blob in file_descriptor_bytes_set:
        if len(blob) > _GRPC_MAX_DESCRIPTOR_BYTES:
            raise GrpcServiceError(f"Reflected descriptor size {len(blob)} bytes exceeds per-descriptor limit {_GRPC_MAX_DESCRIPTOR_BYTES}")
        total += len(blob)
    if total > _GRPC_MAX_TOTAL_DESCRIPTOR_BYTES:
        raise GrpcServiceError(f"Reflected descriptor total size {total} bytes exceeds aggregate limit {_GRPC_MAX_TOTAL_DESCRIPTOR_BYTES}")


def _validate_reflected_tool_name(tool_name: str) -> None:
    """Validate a tool name discovered via gRPC reflection.

    Reuses the same SecurityValidator rules applied to user-registered tools so reflected
    tool names cannot bypass length, character, or content-injection checks.

    Args:
        tool_name: ``service.method`` style identifier discovered via reflection.

    Raises:
        GrpcServiceError: If the name is empty, too long, or fails security validation.
    """
    # First-Party
    from mcpgateway.common.validators import SecurityValidator  # pylint: disable=import-outside-toplevel

    if not tool_name or not tool_name.strip():
        raise GrpcServiceError("Reflected tool name is empty")
    if len(tool_name) > _GRPC_TOOL_NAME_MAX_LENGTH:
        raise GrpcServiceError(f"Reflected tool name length {len(tool_name)} exceeds limit {_GRPC_TOOL_NAME_MAX_LENGTH}")
    try:
        SecurityValidator.validate_tool_name(tool_name)
    except ValueError as exc:
        raise GrpcServiceError(f"Reflected tool name '{tool_name}' rejected: {unexpected_error_detail(exc)}") from exc


class GrpcServiceNotFoundError(GrpcServiceError):
    """Raised when a requested gRPC service is not found."""


class GrpcServiceNameConflictError(GrpcServiceError):
    """Raised when a gRPC service name conflicts with an existing one."""

    def __init__(self, name: str, is_active: bool = True, service_id: Optional[str] = None):
        """Initialize the GrpcServiceNameConflictError.

        Args:
            name: The conflicting gRPC service name
            is_active: Whether the conflicting service is currently active
            service_id: The ID of the conflicting service, if known
        """
        self.name = name
        self.is_active = is_active
        self.service_id = service_id
        msg = f"gRPC service with name '{name}' already exists"
        if not is_active:
            msg += " (inactive)"
        if service_id:
            msg += f" (ID: {service_id})"
        super().__init__(msg)


class GrpcService(BaseService):
    """Manage gRPC services with canonical visibility scopes.

    ``token_teams=None`` permits administrator visibility or resolves a known user's DB teams.
    ``[]`` permits public services only. A nonempty list permits its teams and the caller's private services.
    An absent identity always receives public-only visibility. Routes derive scope with ``get_scoped_resource_access_context()``.
    Management of team-less services requires a global or personal ``admin.grpc`` grant.
    """

    _visibility_model_cls = DbGrpcService

    async def _scoped_query(self, db: Session, user_email: Optional[str], token_teams: Optional[List[str]], team_id: Optional[str] = None) -> Any:
        """Build a service query with public-only visibility for an absent identity.

        Args:
            db: Database session.
            user_email: Authenticated caller email, or None.
            token_teams: Canonical scope described by this service's contract.
            team_id: Optional additional team filter.

        Returns:
            The visibility-filtered service query.
        """
        return await self._apply_access_control(select(DbGrpcService), db, user_email, token_teams if user_email else [], team_id)

    async def _get_service(self, db: Session, service_id: str, user_email: Optional[str], token_teams: Optional[List[str]]) -> DbGrpcService:
        """Fetch a service within the caller's visibility scope.

        Args:
            db: Database session.
            service_id: Requested service ID.
            user_email: Authenticated caller email.
            token_teams: Canonical scope described by this service's contract.

        Returns:
            The visible service row.

        Raises:
            GrpcServiceNotFoundError: If the service is absent or hidden.
        """
        query = (await self._scoped_query(db, user_email, token_teams)).where(DbGrpcService.id == service_id)
        service = db.execute(query).scalar_one_or_none()
        if not service:
            raise GrpcServiceNotFoundError(f"gRPC service with ID '{service_id}' not found")
        return service

    async def _require_management_permission(self, db: Session, user_email: Optional[str], user_context: Optional[Dict[str, Any]], team_id: Optional[str]) -> None:
        """Require management permission within the selected team.

        Args:
            db: Database session.
            user_email: Authenticated caller email.
            user_context: Verified permission context.
            team_id: Stored or selected team ID.

        Raises:
            PermissionError: If identity, token scope, or permission excludes the operation.
        """
        # Service authorization also protects non-HTTP callers. Route decorators provide an additional check.
        # First-Party
        from mcpgateway.middleware.rbac import check_permission_inline  # pylint: disable=import-outside-toplevel

        if not user_context or not user_email or get_user_email(user_context) != user_email:
            raise PermissionError("gRPC management permission required")
        if not await check_permission_inline(user_context, "admin.grpc", team_id=team_id, check_any_team=False, db=db, allow_admin_bypass=False):
            raise PermissionError("gRPC management permission required")

    async def register_service(
        self,
        db: Session,
        service_data: GrpcServiceCreate,
        user_email: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> GrpcServiceRead:
        """Register a new gRPC service.

        Args:
            db: Database session
            service_data: gRPC service creation data
            user_email: Email of the user creating the service
            metadata: Additional metadata (IP, user agent, etc.)
            token_teams: Canonical scope described by this service's contract.
            user_context: Verified permission context.

        Returns:
            GrpcServiceRead: The created service

        Raises:
            GrpcServiceValidationError: If the target, TLS path, or metadata is invalid.
            PermissionError: If the caller lacks management authority.
            GrpcServiceNameConflictError: If service name already exists
        """
        await self._require_management_permission(db, user_email, user_context, service_data.team_id)
        if service_data.team_id and token_teams is not None and service_data.team_id not in token_teams:
            raise PermissionError("gRPC management permission required")
        if service_data.team_id and await TeamManagementService(db).verify_team_for_user(user_email, service_data.team_id) != service_data.team_id:
            raise PermissionError("gRPC management permission required")
        _validate_grpc_target(service_data.target)
        _validate_tls_paths(service_data.tls_cert_path, service_data.tls_key_path)

        # Check for name conflicts
        existing = db.execute(select(DbGrpcService).where(DbGrpcService.name == service_data.name)).scalar_one_or_none()  # pylint: disable=comparison-with-callable

        if existing:
            raise GrpcServiceNameConflictError(name=service_data.name, is_active=existing.enabled, service_id=existing.id)

        # Create service
        db_service = DbGrpcService(
            name=service_data.name,
            target=service_data.target,
            description=service_data.description,
            reflection_enabled=service_data.reflection_enabled,
            tls_enabled=service_data.tls_enabled,
            tls_cert_path=service_data.tls_cert_path,
            tls_key_path=service_data.tls_key_path,
            grpc_metadata=service_data.grpc_metadata or {},
            tags=service_data.tags or [],
            team_id=service_data.team_id,
            owner_email=user_email,
            visibility=service_data.visibility,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

        # Set audit metadata if provided
        if metadata:
            db_service.created_by = user_email
            db_service.created_from_ip = metadata.get("created_from_ip")
            db_service.created_via = metadata.get("created_via")
            db_service.created_user_agent = metadata.get("created_user_agent")

        db.add(db_service)
        db.commit()
        db.refresh(db_service)

        logger.info("Registered gRPC service: %s (target: %s)", db_service.name, db_service.target)

        # Perform initial reflection if enabled
        if db_service.reflection_enabled:
            try:
                await self._perform_reflection(db, db_service)
            except Exception as e:
                logger.warning("Initial reflection failed for %s: %s", db_service.name, e)

        return GrpcServiceRead.model_validate(db_service)

    async def list_services(
        self,
        db: Session,
        cursor: Optional[str] = None,
        include_inactive: bool = False,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        user_email: Optional[str] = None,
        team_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> Union[tuple[List[GrpcServiceRead], Optional[str]], Dict[str, Any]]:
        """List gRPC services with pagination and optional filtering.

        Args:
            db: Database session
            cursor: Pagination cursor for keyset pagination
            include_inactive: Include disabled services
            limit: Maximum number of services to return. None for default, 0 for unlimited
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor
            per_page: Items per page for page-based pagination
            user_email: Authenticated identity for ownership checks, or None for public-only visibility.
            team_id: Filter by team ID
            token_teams: Canonical scope described by this service's contract.

        Returns:
            If page is provided: Dict with {"data": [...], "pagination": {...}, "links": {...}}
            If cursor is provided or neither: tuple of (list of GrpcServiceRead objects, next_cursor)
        """
        query = (await self._scoped_query(db, user_email, token_teams, team_id)).order_by(desc(DbGrpcService.created_at), desc(DbGrpcService.id))

        # Apply active filter
        if not include_inactive:
            query = query.where(DbGrpcService.enabled.is_(True))  # pylint: disable=singleton-comparison

        # Use unified pagination helper - handles both page and cursor pagination
        pag_result = await unified_paginate(
            db=db,
            query=query,
            page=page,
            per_page=per_page,
            cursor=cursor,
            limit=limit,
            base_url="/admin/grpc",
            query_params={"include_inactive": include_inactive} if include_inactive else {},
        )

        next_cursor = None
        # Extract services based on pagination type
        if page is not None:
            # Page-based: pag_result is a dict
            services_db = pag_result["data"]
        else:
            # Cursor-based: pag_result is a tuple
            services_db, next_cursor = pag_result

        # Fetch team names for the services
        team_ids_set = {s.team_id for s in services_db if s.team_id}
        team_map = {}
        if team_ids_set:
            teams = db.execute(select(EmailTeam.id, EmailTeam.name).where(EmailTeam.id.in_(team_ids_set), EmailTeam.is_active.is_(True))).all()
            team_map = {team.id: team.name for team in teams}

        db.commit()  # Release transaction to avoid idle-in-transaction

        # Convert to GrpcServiceRead
        result = []
        for s in services_db:
            try:
                s.team = team_map.get(s.team_id) if s.team_id else None
                result.append(GrpcServiceRead.model_validate(s))
            except (ValidationError, ValueError, KeyError, TypeError) as e:
                logger.exception("Failed to convert gRPC service %s (%s): %s", getattr(s, "id", "unknown"), getattr(s, "name", "unknown"), e)

        # Return appropriate format based on pagination type
        if page is not None:
            # Page-based format
            return {
                "data": result,
                "pagination": pag_result["pagination"],
                "links": pag_result["links"],
            }

        # Cursor-based format (tuple)
        return (result, next_cursor)

    async def get_service(
        self,
        db: Session,
        service_id: str,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> GrpcServiceRead:
        """Get a specific gRPC service by ID.

        Args:
            db: Database session
            service_id: Service ID
            user_email: Email for team access control
            token_teams: Canonical scope described by this service's contract.

        Returns:
            The gRPC service

        Raises:
            GrpcServiceNotFoundError: If service not found or access denied
        """
        service = await self._get_service(db, service_id, user_email, token_teams)

        return GrpcServiceRead.model_validate(service)

    async def update_service(
        self,
        db: Session,
        service_id: str,
        service_data: GrpcServiceUpdate,
        user_email: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> GrpcServiceRead:
        """Update an existing gRPC service.

        Args:
            db: Database session
            service_id: Service ID to update
            service_data: Update data
            user_email: Email of user performing update
            metadata: Audit metadata
            token_teams: Canonical scope described by this service's contract.
            user_context: Verified permission context.

        Returns:
            Updated service

        Raises:
            GrpcServiceValidationError: If the target, TLS path, or metadata is invalid.
            PermissionError: If the caller lacks management authority.
            GrpcServiceNotFoundError: If service not found
            GrpcServiceNameConflictError: If new name conflicts
        """
        service = await self._get_service(db, service_id, user_email, token_teams)
        await self._require_management_permission(db, user_email, user_context, service.team_id)

        # Check name conflict if name is being changed
        if service_data.name and service_data.name != service.name:
            existing = db.execute(select(DbGrpcService).where(and_(DbGrpcService.name == service_data.name, DbGrpcService.id != service_id))).scalar_one_or_none()  # pylint: disable=comparison-with-callable

            if existing:
                raise GrpcServiceNameConflictError(name=service_data.name, is_active=existing.enabled, service_id=existing.id)

        # Update fields
        update_data = service_data.model_dump(exclude_unset=True)
        if "target" in update_data:
            _validate_grpc_target(update_data["target"])
        _validate_tls_paths(update_data.get("tls_cert_path"), update_data.get("tls_key_path"))
        if "grpc_metadata" in update_data:
            metadata_values = update_data["grpc_metadata"]
            if metadata_values is None:
                raise GrpcServiceValidationError("gRPC metadata must be an object")
            stored_metadata = service.grpc_metadata or {}
            if any(value == settings.masked_auth_value and key not in stored_metadata for key, value in metadata_values.items()):
                raise GrpcServiceValidationError("Masked gRPC metadata requires an existing value")
            update_data["grpc_metadata"] = {key: stored_metadata[key] if value == settings.masked_auth_value else value for key, value in metadata_values.items()}
        # Layer 1 invariant: visibility/team/owner changes on the parent service must propagate
        # to every child tool in the same transaction, or already-discovered tools will keep the
        # old token-scoping. Snapshot the previous values before mutation so we know what changed.
        scoping_fields = ("visibility", "team_id", "owner_email")
        previous_scoping = {f: getattr(service, f) for f in scoping_fields}
        for field, value in update_data.items():
            setattr(service, field, value)

        service.updated_at = datetime.now(timezone.utc)

        # Set audit metadata
        if metadata and user_email:
            service.modified_by = user_email
            service.modified_from_ip = metadata.get("modified_from_ip")
            service.modified_via = metadata.get("modified_via")
            service.modified_user_agent = metadata.get("modified_user_agent")

        service.version += 1

        scoping_changed = {f: getattr(service, f) for f in scoping_fields if getattr(service, f) != previous_scoping[f]}
        tool_cache_targets: set[tuple[str, Optional[str]]] = set()
        if scoping_changed:
            tool_cache_targets = _get_tool_cache_targets(db, service.id)
            db.execute(update(DbTool).where(DbTool.grpc_service_id == service.id).values(**scoping_changed))
            logger.info("Propagated %s change(s) on gRPC service %s to child tools", sorted(scoping_changed), service.name)

        db.commit()
        if scoping_changed:
            await _invalidate_tools_cache(tool_cache_targets)
        db.refresh(service)

        logger.info("Updated gRPC service: %s", service.name)

        return GrpcServiceRead.model_validate(service)

    async def set_service_state(
        self,
        db: Session,
        service_id: str,
        activate: Optional[bool],
        *,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> GrpcServiceRead:
        """Set a gRPC service's enabled status.

        Args:
            db: Database session
            service_id: Service ID
            activate: True to enable, False to disable, or None to toggle.
            user_email: Authenticated caller email.
            token_teams: Canonical scope described by this service's contract.
            user_context: Verified permission context.

        Returns:
            Updated service

        Raises:
            PermissionError: If the caller lacks management authority.
            GrpcServiceNotFoundError: If service not found
        """
        service = await self._get_service(db, service_id, user_email, token_teams)
        await self._require_management_permission(db, user_email, user_context, service.team_id)

        service.enabled = not service.enabled if activate is None else activate
        service.updated_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(service)

        action = "activated" if service.enabled else "deactivated"
        logger.info("gRPC service %s %s", service.name, action)

        return GrpcServiceRead.model_validate(service)

    async def delete_service(
        self,
        db: Session,
        service_id: str,
        *,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Delete a gRPC service and its associated tools.

        Explicitly deletes child tool records (metrics, server associations, tools)
        before deleting the service itself, following the same pattern as
        gateway_service.delete_gateway() to avoid FK constraint violations.

        Args:
            db: Database session
            service_id: Service ID to delete
            user_email: Authenticated caller email.
            token_teams: Canonical scope described by this service's contract.
            user_context: Verified permission context.

        Raises:
            PermissionError: If the caller lacks management authority.
            GrpcServiceNotFoundError: If service not found
        """
        service = await self._get_service(db, service_id, user_email, token_teams)
        await self._require_management_permission(db, user_email, user_context, service.team_id)

        # Explicitly delete tool children before deleting the service
        # (mirrors gateway_service.delete_gateway pattern)
        tool_ids = [t.id for t in service.tools]
        tool_cache_targets = _get_tool_cache_targets(db, service.id) if tool_ids else set()
        if tool_ids:
            for i in range(0, len(tool_ids), 500):
                chunk = tool_ids[i : i + 500]
                db.execute(delete(ToolMetric).where(ToolMetric.tool_id.in_(chunk)))
                db.execute(delete(server_tool_association).where(server_tool_association.c.tool_id.in_(chunk)))
                db.execute(delete(DbTool).where(DbTool.id.in_(chunk)))

        db.delete(service)
        db.commit()
        if tool_ids:
            await _invalidate_tools_cache(tool_cache_targets)

        logger.info("Deleted gRPC service: %s (removed %d tools)", service.name, len(tool_ids))

    async def reflect_service(
        self,
        db: Session,
        service_id: str,
        *,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        user_context: Optional[Dict[str, Any]] = None,
    ) -> GrpcServiceRead:
        """Trigger reflection on a gRPC service to discover services and methods.

        Args:
            db: Database session
            service_id: Service ID
            user_email: Authenticated caller email.
            token_teams: Canonical scope described by this service's contract.
            user_context: Verified permission context.

        Returns:
            Updated service with reflection results

        Raises:
            PermissionError: If the caller lacks management authority.
            GrpcServiceNotFoundError: If service not found
            GrpcServiceError: If reflection fails
        """
        service = await self._get_service(db, service_id, user_email, token_teams)
        await self._require_management_permission(db, user_email, user_context, service.team_id)

        try:
            await self._perform_reflection(db, service)
            logger.info("Reflection completed for %s: %s services, %s methods", service.name, service.service_count, service.method_count)
        except GrpcServiceValidationError:
            raise
        except Exception as e:
            logger.error("Reflection failed for %s: %s", service.name, e)
            service.reachable = False
            db.commit()
            raise GrpcServiceError(f"Reflection failed: {unexpected_error_detail(e)}")

        return GrpcServiceRead.model_validate(service)

    async def get_service_methods(
        self,
        db: Session,
        service_id: str,
        *,
        user_email: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Get the list of methods for a gRPC service.

        Args:
            db: Database session
            service_id: Service ID
            user_email: Authenticated caller email.
            token_teams: Canonical scope described by this service's contract.

        Returns:
            List of method descriptors

        Raises:
            GrpcServiceNotFoundError: If service not found
        """
        service = await self._get_service(db, service_id, user_email, token_teams)

        methods = []
        discovered = service.discovered_services or {}

        for service_name, service_desc in discovered.items():
            if service_name.startswith("_"):
                continue
            for method in service_desc.get("methods", []):
                methods.append(
                    {
                        "service": service_name,
                        "method": method["name"],
                        "full_name": f"{service_name}.{method['name']}",
                        "input_type": method.get("input_type"),
                        "output_type": method.get("output_type"),
                        "client_streaming": method.get("client_streaming", False),
                        "server_streaming": method.get("server_streaming", False),
                    }
                )

        return methods

    async def _perform_reflection(
        self,
        db: Session,
        service: DbGrpcService,
    ) -> None:
        """Perform gRPC server reflection to discover services.

        Args:
            db: Database session
            service: GrpcService model instance

        Raises:
            GrpcServiceError: If TLS certificate files not found
            Exception: If reflection or connection fails
        """
        # Validate target address against SSRF
        _validate_grpc_target(service.target)

        # Create gRPC channel
        if service.tls_enabled:
            if service.tls_cert_path and service.tls_key_path:
                # Validate TLS paths against traversal
                cert_path = _validate_tls_path(service.tls_cert_path, "TLS cert path")
                key_path = _validate_tls_path(service.tls_key_path, "TLS key path")
                # Load TLS certificates
                try:
                    cert = await asyncio.to_thread(cert_path.read_bytes)
                    key = await asyncio.to_thread(key_path.read_bytes)
                    credentials = grpc.ssl_channel_credentials(root_certificates=cert, private_key=key)
                except FileNotFoundError as e:
                    raise GrpcServiceError(f"TLS certificate or key file not found: {unexpected_error_detail(e)}")
            else:
                # Use default system certificates
                credentials = grpc.ssl_channel_credentials()

            channel = grpc.secure_channel(service.target, credentials)
        else:
            channel = grpc.insecure_channel(service.target)

        try:  # pylint: disable=too-many-nested-blocks
            # Import here to avoid circular dependency
            # Third-Party
            from google.protobuf.descriptor_pb2 import FileDescriptorProto  # pylint: disable=import-outside-toplevel,no-name-in-module

            # Create reflection stub
            stub = reflection_pb2_grpc.ServerReflectionStub(channel)

            # List services
            request = reflection_pb2.ServerReflectionRequest(list_services="")  # pylint: disable=no-member

            response = stub.ServerReflectionInfo(iter([request]))

            service_names = []
            for resp in response:
                if resp.HasField("list_services_response"):
                    for svc in resp.list_services_response.service:
                        service_name = svc.name
                        # Skip reflection service itself
                        if "ServerReflection" in service_name:
                            continue
                        service_names.append(service_name)

            # Get detailed information for each service
            discovered_services = {}
            file_descriptor_bytes_set: set[bytes] = set()  # Deduplicate across services
            service_count = 0
            method_count = 0

            for service_name in service_names:
                try:
                    # Request file descriptor containing this service
                    file_request = reflection_pb2.ServerReflectionRequest(file_containing_symbol=service_name)  # pylint: disable=no-member

                    file_response = stub.ServerReflectionInfo(iter([file_request]))

                    for resp in file_response:
                        if resp.HasField("file_descriptor_response"):
                            # Process file descriptors
                            for file_desc_proto_bytes in resp.file_descriptor_response.file_descriptor_proto:
                                # Store raw bytes for later descriptor pool population
                                file_descriptor_bytes_set.add(file_desc_proto_bytes)

                                file_desc_proto = FileDescriptorProto()
                                file_desc_proto.ParseFromString(file_desc_proto_bytes)

                                # Extract service and method information
                                for service_desc in file_desc_proto.service:
                                    if service_desc.name in service_name or service_name.endswith(service_desc.name):
                                        full_service_name = f"{file_desc_proto.package}.{service_desc.name}" if file_desc_proto.package else service_desc.name

                                        methods = []
                                        for method_desc in service_desc.method:
                                            methods.append(
                                                {
                                                    "name": method_desc.name,
                                                    "input_type": method_desc.input_type,
                                                    "output_type": method_desc.output_type,
                                                    "client_streaming": method_desc.client_streaming,
                                                    "server_streaming": method_desc.server_streaming,
                                                }
                                            )
                                            method_count += 1

                                        discovered_services[full_service_name] = {
                                            "name": full_service_name,
                                            "methods": methods,
                                            "package": file_desc_proto.package,
                                        }
                                        service_count += 1

                except Exception as detail_error:
                    logger.warning("Failed to get details for %s: %s", service_name, detail_error)
                    # Add basic info even if detailed discovery fails
                    discovered_services[service_name] = {
                        "name": service_name,
                        "methods": [],
                    }
                    service_count += 1

            _enforce_descriptor_limits(file_descriptor_bytes_set)

            # Store base64-encoded file descriptor protos so invoke_method can
            # populate the descriptor pool without a reflection round-trip.
            discovered_services["_file_descriptors"] = [base64.b64encode(b).decode("ascii") for b in file_descriptor_bytes_set]

            service.discovered_services = discovered_services
            service.service_count = service_count
            service.method_count = method_count
            service.last_reflection = datetime.now(timezone.utc)
            service.reachable = True

            # Sync discovered methods as MCP tools
            tool_cache_targets = _get_tool_cache_targets(db, service.id)
            self._sync_tools_from_reflection(db, service)
            tool_cache_targets.update(_get_tool_cache_targets(db, service.id))

            db.commit()

        except Exception as e:
            logger.error("Reflection error for %s: %s", service.target, e)
            service.reachable = False
            db.commit()
            raise

        finally:
            channel.close()

        await _invalidate_tools_cache(tool_cache_targets)

    def _sync_tools_from_reflection(
        self,
        db: Session,
        service: DbGrpcService,
    ) -> None:
        """Sync MCP tools from discovered gRPC methods.

        Removes stale tools and creates/updates tools for each discovered method.
        This follows the same pattern as gateway_service._update_or_create_tools().

        Args:
            db: Database session
            service: GrpcService model instance with populated discovered_services
        """
        discovered = service.discovered_services or {}

        # Build set of expected tool names from discovered methods
        expected_tool_names: set[str] = set()
        for svc_name, svc_desc in discovered.items():
            if svc_name.startswith("_"):
                continue
            for method in svc_desc.get("methods", []):
                expected_tool_names.add(f"{svc_name}.{method['name']}")

        # Fetch existing tools for this gRPC service
        existing_tools = db.execute(select(DbTool).where(DbTool.grpc_service_id == service.id)).scalars().all()
        existing_tools_map = {tool.original_name: tool for tool in existing_tools}

        # Remove stale tools (tools whose names are no longer in discovered methods)
        stale_tool_ids = [tool.id for tool in existing_tools if tool.original_name not in expected_tool_names]
        if stale_tool_ids:
            for i in range(0, len(stale_tool_ids), 500):
                chunk = stale_tool_ids[i : i + 500]
                db.execute(delete(ToolMetric).where(ToolMetric.tool_id.in_(chunk)))
                db.execute(delete(server_tool_association).where(server_tool_association.c.tool_id.in_(chunk)))
                db.execute(delete(DbTool).where(DbTool.id.in_(chunk)))
            logger.info("Removed %d stale tools for gRPC service %s", len(stale_tool_ids), service.name)

        tools_created = 0
        tools_updated = 0
        tools_failed = 0
        for svc_name, svc_desc in discovered.items():
            if svc_name.startswith("_"):
                continue
            for method in svc_desc.get("methods", []):
                tool_name = f"{svc_name}.{method['name']}"
                # Per-tool try/except: a single bad method must not poison the whole sync.
                try:
                    _validate_reflected_tool_name(tool_name)
                    description = f"gRPC method {tool_name}"
                    # ``properties: {}`` is intentional: gRPC argument shape is validated at the
                    # protobuf invocation layer, not at the MCP tool-call layer. The actual proto
                    # types are recorded in the x-grpc-* extensions for tooling/inspection.
                    input_schema = {
                        "type": "object",
                        "properties": {},
                        "x-grpc-input-type": method.get("input_type", ""),
                        "x-grpc-output-type": method.get("output_type", ""),
                        "x-grpc-client-streaming": method.get("client_streaming", False),
                        "x-grpc-server-streaming": method.get("server_streaming", False),
                    }

                    existing_tool = existing_tools_map.get(tool_name)
                    if existing_tool:
                        changed = False
                        if existing_tool.original_description != description:
                            if existing_tool.description == existing_tool.original_description:
                                existing_tool.description = description
                            existing_tool.original_description = description
                            changed = True
                        if existing_tool.input_schema != input_schema:
                            existing_tool.input_schema = input_schema
                            changed = True
                        if existing_tool.url != service.target:
                            existing_tool.url = service.target
                            changed = True
                        # Layer 1 invariant: parent visibility/team/owner must propagate to derived tools
                        # so token-scoping changes on the gRPC service take effect immediately.
                        if existing_tool.visibility != service.visibility:
                            existing_tool.visibility = service.visibility
                            changed = True
                        if existing_tool.team_id != service.team_id:
                            existing_tool.team_id = service.team_id
                            changed = True
                        if existing_tool.owner_email != service.owner_email:
                            existing_tool.owner_email = service.owner_email
                            changed = True
                        if changed:
                            tools_updated += 1
                    else:
                        db_tool = DbTool(
                            original_name=tool_name,
                            custom_name=tool_name,
                            custom_name_slug=slugify(tool_name),
                            display_name=generate_display_name(tool_name),
                            url=service.target,
                            original_description=description,
                            description=description,
                            integration_type="gRPC",
                            input_schema=input_schema,
                            created_by="system",
                            created_via="grpc-reflection",
                            federation_source=service.name,
                            version=1,
                            team_id=service.team_id,
                            owner_email=service.owner_email,
                            visibility=service.visibility,
                            grpc_service_id=service.id,
                        )
                        db.add(db_tool)
                        tools_created += 1
                except Exception as tool_err:  # pylint: disable=broad-except
                    tools_failed += 1
                    logger.warning("Skipping tool %s for gRPC service %s: %s", tool_name, service.name, tool_err, exc_info=True)
                    continue

        logger.info(
            "Synced tools for gRPC service %s: %d created, %d updated, %d failed",
            service.name,
            tools_created,
            tools_updated,
            tools_failed,
        )

    async def invoke_method(
        self,
        db: Session,
        service_id: str,
        method_name: str,
        request_data: Dict[str, Any],
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Invoke a gRPC method on a registered service.

        Args:
            db: Database session
            service_id: Service ID
            method_name: Full method name (service.Method)
            request_data: JSON request data
            timeout: Per-call deadline in seconds. Falls back to ``settings.tool_timeout`` when ``None``.

        Returns:
            JSON response data

        Raises:
            GrpcServiceNotFoundError: If service not found
            GrpcServiceError: If invocation fails
            asyncio.TimeoutError: If the call exceeds ``timeout``
        """
        service = db.execute(select(DbGrpcService).where(DbGrpcService.id == service_id)).scalar_one_or_none()

        if not service:
            raise GrpcServiceNotFoundError(f"gRPC service with ID '{service_id}' not found")

        if not service.enabled:
            raise GrpcServiceError(f"Service '{service.name}' is disabled")

        # Parse method name (service.Method format)
        if "." not in method_name:
            raise GrpcServiceError(f"Invalid method name '{method_name}', expected 'service.Method' format")

        parts = method_name.rsplit(".", 1)
        service_name = ".".join(parts[:-1]) if len(parts) > 1 else parts[0]
        method = parts[-1]

        # Validate target address and TLS paths before connecting
        _validate_grpc_target(service.target)
        if service.tls_cert_path:
            _validate_tls_path(service.tls_cert_path, "TLS cert path")
        if service.tls_key_path:
            _validate_tls_path(service.tls_key_path, "TLS key path")

        # Check if we have stored file descriptors from reflection.
        # If so, we can populate the descriptor pool without a reflection
        # round-trip, which avoids per-call overhead.
        discovered = service.discovered_services or {}
        stored_descriptors = discovered.get("_file_descriptors", [])
        has_stored_descriptors = bool(stored_descriptors)

        endpoint = translate_grpc.GrpcEndpoint(
            target=service.target,
            reflection_enabled=not has_stored_descriptors,
            tls_enabled=service.tls_enabled,
            tls_cert_path=service.tls_cert_path,
            tls_key_path=service.tls_key_path,
            metadata=service.grpc_metadata or {},
        )

        effective_timeout = timeout if timeout is not None else float(settings.tool_timeout)

        try:
            # Both the asyncio wrapper AND the underlying gRPC call get the deadline so a slow
            # upstream cannot keep an executor thread alive after the coroutine is cancelled.
            await asyncio.wait_for(endpoint.start(timeout=effective_timeout, trusted_local=True), timeout=effective_timeout)

            if has_stored_descriptors:
                raw_descriptors = [base64.b64decode(b, validate=True) for b in stored_descriptors]
                endpoint.load_file_descriptors(raw_descriptors)
                # Strip metadata pseudo-keys (e.g. ``_file_descriptors``); they are not real services.
                endpoint._services = {k: v for k, v in discovered.items() if not k.startswith("_")}  # pylint: disable=protected-access

            response = await asyncio.wait_for(
                endpoint.invoke(service_name, method, request_data, timeout=effective_timeout),
                timeout=effective_timeout,
            )

            return response

        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning("gRPC call %s on %s timed out after %ss", method_name, service.name, effective_timeout)
            raise
        except (GrpcServiceNotFoundError, GrpcServiceError):
            raise
        except Exception as e:
            logger.error("Failed to invoke %s on %s: %s", method_name, service.name, e, exc_info=True)
            raise GrpcServiceError(f"Method invocation failed: {unexpected_error_detail(e)}") from e

        finally:
            await endpoint.close()
