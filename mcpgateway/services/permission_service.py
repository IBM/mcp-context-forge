# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/permission_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Permission Service for RBAC System.

This module provides the core permission checking logic for the RBAC system.
It handles role-based permission validation, permission auditing, and caching.
"""

# Standard
from datetime import datetime
import logging
from typing import Any, Dict, List, Optional, Set

# Third-Party
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import contains_eager, Session

# First-Party
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import PermissionAuditLog, Permissions, Role, UserRole, utc_now

logger = logging.getLogger(__name__)

# SECURITY: User, role and identity-provider administration spans every team.
# A team-scoped role must never grant these permissions, so check_permission()
# evaluates them against global and personal roles only.
GLOBAL_ONLY_PERMISSIONS: frozenset[str] = frozenset(
    {
        Permissions.ADMIN_USER_MANAGEMENT,
        Permissions.ADMIN_SECURITY_AUDIT,
        Permissions.ADMIN_SSO_PROVIDERS_CREATE,
        Permissions.ADMIN_SSO_PROVIDERS_READ,
        Permissions.ADMIN_SSO_PROVIDERS_UPDATE,
        Permissions.ADMIN_SSO_PROVIDERS_DELETE,
    }
)


def restricted_platform_permission(permission: str, token_teams: Optional[List[str]], token_use: Optional[str]) -> bool:
    """Check whether API or legacy token scope excludes a platform permission.

    Args:
        permission: Permission under evaluation.
        token_teams: Normalized token team scope.
        token_use: Verified token provenance.

    Returns:
        True if the token scope excludes the requested permission.
    """
    return token_teams is not None and token_use != "session" and (permission in GLOBAL_ONLY_PERMISSIONS or (permission.startswith("admin.") and permission != Permissions.ADMIN_DASHBOARD))


class PermissionService:
    """Service for checking and managing user permissions.

    Provides role-based permission checking with caching, auditing,
    and support for global, team, and personal scopes.

    Attributes:
        db: Database session
        audit_enabled: Whether to log permission checks
        cache_ttl: Permission cache TTL in seconds

    Examples:
        Basic construction and coroutine checks:
        >>> from unittest.mock import Mock
        >>> service = PermissionService(Mock())
        >>> isinstance(service, PermissionService)
        True
        >>> import asyncio
        >>> asyncio.iscoroutinefunction(service.check_permission)
        True
        >>> asyncio.iscoroutinefunction(service.get_user_permissions)
        True
    """

    def __init__(self, db: Session, audit_enabled: Optional[bool] = None):
        """Initialize permission service.

        Args:
            db: Database session
            audit_enabled: Whether to enable permission auditing (defaults to settings.permission_audit_enabled / PERMISSION_AUDIT_ENABLED)
        """
        self.db = db
        if audit_enabled is None:
            audit_enabled = settings.permission_audit_enabled
        self.audit_enabled = audit_enabled
        self._permission_cache: Dict[str, Set[str]] = {}
        self._roles_cache: Dict[str, List[UserRole]] = {}
        self._cache_timestamps: Dict[str, datetime] = {}
        self.cache_ttl = 300  # 5 minutes

    async def check_permission(
        self,
        user_email: str,
        permission: str,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        team_id: Optional[str] = None,
        token_teams: Optional[List[str]] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        allow_admin_bypass: bool = True,
        check_any_team: bool = False,
        token_use: Optional[str] = None,
    ) -> bool:
        """Check if user has specific permission.

        Checks user's roles across all applicable scopes (global, team, personal)
        and returns True if any role grants the required permission.

        Args:
            user_email: Canonical user_id of the user to check. The phase-1
                       value is the e-mail. The role queries are unchanged.
            permission: Permission to check (e.g., 'tools.create')
            resource_type: Type of resource being accessed
            resource_id: Specific resource ID if applicable
            team_id: Team context for the permission check
            token_teams: Normalized token team scope from auth context.
                        `[]` means public-only scope; `None` means unrestricted
                        admin scope (when allowed by token semantics).
            ip_address: IP address for audit logging
            user_agent: User agent for audit logging
            allow_admin_bypass: If True, admin users bypass all permission checks.
                               If False, admins must have explicit permissions.
                               Default is True for backward compatibility.
            check_any_team: If True, check permission across ALL team-scoped roles
                           (used for list/read endpoints with multi-team session tokens)
            token_use: Verified token provenance.

        ``team_id`` and ``check_any_team`` are ignored for ``GLOBAL_ONLY_PERMISSIONS``.

        Returns:
            bool: True if permission is granted, False otherwise

        Examples:
            Parameter validation helpers:
            >>> permission = "users.read"
            >>> permission.count('.') == 1
            True
            >>> team_id = "team-123"
            >>> isinstance(team_id, str)
            True
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.check_permission)
            True
        """
        try:
            if restricted_platform_permission(permission, token_teams, token_use):
                return False
            # SECURITY: Public-only tokens (teams=[]) must never satisfy ANY permissions
            # via admin bypass or team-scoped roles, even when the backing user identity is an admin.
            # This enforces strict isolation: token_teams=[] means public-only access at both Layer 1 and Layer 2.
            if token_teams is not None and len(token_teams) == 0:
                # Public-only tokens: admin bypass is suppressed entirely
                if allow_admin_bypass and await self._is_user_admin(user_email):
                    logger.warning(f"[RBAC] Admin bypass suppressed for public-only token: user={SecurityValidator.sanitize_log_message(user_email)}, permission={permission}")
                # Continue to permission check without admin bypass
            elif allow_admin_bypass and (token_teams is None or token_use == "session") and await self._is_user_admin(user_email):
                # Check if user is admin (bypass all permission checks if allowed)
                return True

            if permission in GLOBAL_ONLY_PERMISSIONS:
                team_id, check_any_team = None, False

            return await self._check_role_permission(
                user_email,
                permission,
                team_id,
                token_teams,
                check_any_team,
                resource_type=resource_type,
                resource_id=resource_id,
                ip_address=ip_address,
                user_agent=user_agent,
            )

        except Exception as e:
            logger.error("Error checking permission for %s: %s", SecurityValidator.sanitize_log_message(user_email), e)
            # Default to deny on error
            return False

    async def check_a2a_binding_permission(
        self,
        user_email: str,
        team_id: str,
        token_teams: set[str],
        *,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> bool:
        """Check a role grant for an A2A binding in one verified team.

        Args:
            user_email: Authenticated user identity.
            team_id: Requested or stored binding team.
            token_teams: Teams eligible for the authenticated caller.
            ip_address: Client IP address for the permission audit.
            user_agent: Client user agent for the permission audit.

        Returns:
            True when a role grants binding access in the team.
        """
        if not team_id or team_id not in token_teams:
            return False
        try:
            return await self._check_role_permission(
                user_email,
                Permissions.ADMIN_PLUGINS,
                team_id,
                [team_id],
                False,
                ip_address=ip_address,
                user_agent=user_agent,
            )
        except Exception:
            logger.exception("Could not check the Admin UI binding permission")
            return False

    async def _check_role_permission(
        self,
        user_email: str,
        permission: str,
        team_id: Optional[str],
        token_teams: Optional[List[str]],
        check_any_team: bool,
        *,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> bool:
        """Resolve roles and audit the permission decision."""
        user_permissions = await self.get_user_permissions(user_email, team_id, include_all_teams=check_any_team, token_teams=token_teams)
        granted = permission in user_permissions or Permissions.ALL_PERMISSIONS in user_permissions

        if self.audit_enabled:
            await self._log_permission_check(
                user_email=user_email,
                permission=permission,
                resource_type=resource_type,
                resource_id=resource_id,
                team_id=team_id,
                granted=granted,
                roles_checked=self._get_roles_for_audit(user_email, team_id, check_any_team, token_teams),
                ip_address=ip_address,
                user_agent=user_agent,
            )

        logger.debug(
            "Permission check: user=%s, permission=%s, team=%s, granted=%s",
            SecurityValidator.sanitize_log_message(user_email),
            permission,
            SecurityValidator.sanitize_log_message(team_id),
            granted,
        )
        return granted

    async def has_admin_permission(self, user_email: str, team_id: Optional[str] = None, token_teams: Optional[List[str]] = None, token_use: Optional[str] = None) -> bool:
        """Check if user has any admin-level permission.

        This is used by AdminAuthMiddleware to allow access to /admin/* routes
        for users who have admin permissions via RBAC, even if they're not
        marked as is_admin in the database.

        When team_id is provided (team-scoped request), team-scoped roles are
        included in the permission check.  When team_id is None, only global
        and personal roles are evaluated (original behavior).
        Scoped API and legacy tokens require dashboard access in their team scope.

        Args:
            user_email: Email of the user to check
            team_id: Optional team ID for team-scoped permission checks.
                Must be pre-validated against the user's DB-resolved teams
                before passing here.
            token_teams: Optional list of team IDs to scope the permission check (Layer 1 narrowing)
            token_use: Verified token provenance.

        Returns:
            bool: True if the user can access Admin UI routes.
        """
        try:
            if token_teams is not None and token_use != "session":
                if not token_teams or (team_id is not None and team_id not in token_teams):
                    return False
                return await self.check_permission(
                    user_email,
                    Permissions.ADMIN_DASHBOARD,
                    team_id=team_id,
                    token_teams=token_teams,
                    token_use=token_use,
                    allow_admin_bypass=False,
                    check_any_team=team_id is None,
                )
            # SECURITY: Public-only tokens (token_teams=[]) suppress admin bypass
            if token_teams is not None and len(token_teams) == 0:
                user_permissions = await self.get_user_permissions(user_email, team_id=team_id, token_teams=token_teams)
                if Permissions.ALL_PERMISSIONS in user_permissions:
                    return True
                return any(perm.startswith("admin.") for perm in user_permissions)

            # First check if user is a database admin
            if await self._is_user_admin(user_email):
                return True

            # Get user's permissions and check for any admin.* permission.
            # When team_id is provided, this includes team-scoped roles for
            # that team, allowing team members with admin.dashboard to access
            # the admin UI in their team context.
            user_permissions = await self.get_user_permissions(user_email, team_id=team_id, token_teams=token_teams)

            # Check for wildcard or any admin permission
            if Permissions.ALL_PERMISSIONS in user_permissions:
                return True

            # Check for any admin.* permission
            for perm in user_permissions:
                if perm.startswith("admin."):
                    return True

            return False

        except Exception as e:
            logger.error("Error checking admin permission for %s: %s", SecurityValidator.sanitize_log_message(user_email), e)
            return False

    async def get_user_permissions(self, user_email: str, team_id: Optional[str] = None, include_all_teams: bool = False, token_teams: Optional[List[str]] = None) -> Set[str]:
        """Get all effective permissions for a user.

        Collects permissions from all user's roles across applicable scopes.
        Includes role inheritance and handles permission caching.

        Args:
            user_email: Canonical user_id of the user. The phase-1 value is
                       the e-mail. The role queries are unchanged.
            team_id: Optional team context
            include_all_teams: If True, include ALL team-scoped roles (for list/read endpoints)
            token_teams: Optional list of team IDs from token narrowing. When include_all_teams=True
                        and token_teams is non-empty, filters team-scoped roles to only include
                        roles from teams in this list (enforces Layer 1 narrowing at Layer 2)

        Returns:
            Set[str]: All effective permissions for the user

        Examples:
            Key shapes and coroutine check:
            >>> cache_key = f"user@example.com:{'global'}"
            >>> ':' in cache_key
            True
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.get_user_permissions)
            True
        """
        cache_key = self._role_cache_key(user_email, team_id, include_all_teams, token_teams)
        if self._is_cache_valid(cache_key):
            cached_perms = self._permission_cache[cache_key]
            logger.debug("[RBAC] Cache hit for %s (team_id=%s): %s", SecurityValidator.sanitize_log_message(user_email), SecurityValidator.sanitize_log_message(team_id), cached_perms)
            return cached_perms

        permissions = set()

        # Get all active roles for the user (with eager-loaded role relationship)
        user_roles = await self._get_user_roles(user_email, team_id, include_all_teams=include_all_teams, token_teams=token_teams)
        logger.debug("[RBAC] Found %s roles for %s (team_id=%s)", len(user_roles), SecurityValidator.sanitize_log_message(user_email), SecurityValidator.sanitize_log_message(team_id))

        # Collect permissions from all roles
        for user_role in user_roles:
            role_permissions = user_role.role.get_effective_permissions()
            logger.debug("[RBAC] Role '%s' (scope=%s, scope_id=%s) has permissions: %s", user_role.role.name, user_role.scope, user_role.scope_id, role_permissions)
            permissions.update(role_permissions)

        # Cache both permissions and roles
        self._permission_cache[cache_key] = permissions
        self._roles_cache[cache_key] = user_roles
        self._cache_timestamps[cache_key] = utc_now()

        return permissions

    async def get_user_roles(self, user_email: str, scope: Optional[str] = None, team_id: Optional[str] = None, include_expired: bool = False) -> List[UserRole]:
        """Get user's role assignments.

        Args:
            user_email: Email of the user
            scope: Filter by scope ('global', 'team', 'personal')
            team_id: Filter by team ID
            include_expired: Whether to include expired roles

        Returns:
            List[UserRole]: User's role assignments

        Examples:
            Coroutine check:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.get_user_roles)
            True
        """
        query = select(UserRole).join(Role).where(and_(UserRole.user_email == user_email, UserRole.is_active.is_(True), Role.is_active.is_(True)))

        if scope:
            query = query.where(UserRole.scope == scope)

        if team_id:
            query = query.where(UserRole.scope_id == team_id)

        if not include_expired:
            now = utc_now()
            query = query.where((UserRole.expires_at.is_(None)) | (UserRole.expires_at > now))

        result = self.db.execute(query)
        user_roles = result.scalars().all()
        return user_roles

    async def has_permission_on_resource(self, user_email: str, permission: str, resource_type: str, resource_id: str, team_id: Optional[str] = None) -> bool:
        """Check if user has permission on a specific resource.

        This method can be extended to include resource-specific
        permission logic (e.g., resource ownership, sharing rules).

        Args:
            user_email: Email of the user
            permission: Permission to check
            resource_type: Type of resource
            resource_id: Specific resource ID
            team_id: Team context

        Returns:
            bool: True if user has permission on the resource

        Examples:
            Coroutine check and parameter sanity:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.has_permission_on_resource)
            True
            >>> res_type, res_id = "tools", "tool-123"
            >>> all(isinstance(x, str) for x in (res_type, res_id))
            True
        """
        # Basic permission check
        if not await self.check_permission(user_email=user_email, permission=permission, resource_type=resource_type, resource_id=resource_id, team_id=team_id):
            return False

        # NOTE: Add resource-specific logic here in future enhancement
        # For example:
        # - Check resource ownership
        # - Check resource sharing permissions
        # - Check resource team membership

        return True

    async def check_resource_ownership(self, user_email: str, resource: any, allow_team_admin: bool = True) -> bool:
        """Check if user owns a resource or is a team admin for team resources.

        This method checks resource ownership based on the owner_email field
        and optionally allows team admins to modify team-scoped resources.

        Args:
            user_email: Email of the user to check
            resource: Resource object with owner_email, team_id, and visibility attributes
            allow_team_admin: Whether to allow team admins for team-scoped resources

        Returns:
            bool: True if user owns the resource or is authorized team admin

        Examples:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.check_resource_ownership)
            True
        """
        visibility = getattr(resource, "visibility", None)
        owner_email = getattr(resource, "owner_email", None)

        normalized_user = user_email.strip().lower() if isinstance(user_email, str) else ""
        normalized_owner = owner_email.strip().lower() if isinstance(owner_email, str) else ""

        # Private resources belong strictly to their owner, never bypassed by platform admins.
        if visibility == "private":
            if not normalized_user:
                return False
            if normalized_owner:
                return normalized_owner == normalized_user
            # Orphaned private row (owner_email is None or blank): allow platform admins to recover/delete it,
            # while keeping non-admins and team admins denied.
            return await self._is_user_admin(user_email)

        # Platform admins bypass ownership checks for non-private resources.
        if await self._is_user_admin(user_email):
            return True

        # Check direct ownership.
        if normalized_owner and normalized_user and normalized_owner == normalized_user:
            return True

        # Check team admin permission for team resources.
        if allow_team_admin and visibility == "team":
            team_id = getattr(resource, "team_id", None)
            if team_id:
                user_role = await self._get_user_team_role(user_email, team_id)
                if user_role == "owner":
                    return True

        return False

    async def check_admin_permission(self, user_email: str, token_teams: Optional[List[str]] = None, token_use: Optional[str] = None) -> bool:
        """Check if user has any admin permissions.

        Args:
            user_email: Email of the user
            token_teams: Optional list of team IDs to scope the permission check (Layer 1 narrowing)
            token_use: Verified token provenance.

        Returns:
            bool: True if user has admin permissions

        Examples:
            Coroutine check:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> import asyncio
            >>> asyncio.iscoroutinefunction(service.check_admin_permission)
            True
        """
        if token_teams is not None and token_use != "session":
            return False
        # SECURITY: Public-only tokens (token_teams=[]) suppress admin bypass
        if token_teams is not None and len(token_teams) == 0:
            # Public-only token: check permissions without admin bypass
            admin_permissions = [Permissions.ADMIN_SYSTEM_CONFIG, Permissions.ADMIN_USER_MANAGEMENT, Permissions.ADMIN_SECURITY_AUDIT, Permissions.ALL_PERMISSIONS]
            user_permissions = await self.get_user_permissions(user_email, token_teams=token_teams)
            return any(perm in user_permissions for perm in admin_permissions)

        # First check if user is admin (handles platform admin virtual user)
        if await self._is_user_admin(user_email):
            return True

        admin_permissions = [Permissions.ADMIN_SYSTEM_CONFIG, Permissions.ADMIN_USER_MANAGEMENT, Permissions.ADMIN_SECURITY_AUDIT, Permissions.ALL_PERMISSIONS]

        user_permissions = await self.get_user_permissions(user_email, token_teams=token_teams)
        return any(perm in user_permissions for perm in admin_permissions)

    async def check_platform_admin_permission(self, user_email: str, token_teams: Optional[List[str]] = None, token_use: Optional[str] = None) -> bool:
        """Check if user has platform-admin privileges (DB flag or global * role).

        Team-restricted API and legacy tokens cannot use platform-admin privileges.

        Args:
            user_email: Email of the user
            token_teams: Optional list of team IDs to scope the permission check (Layer 1 narrowing)
            token_use: Verified token provenance.

        Returns:
            bool: True if user is a platform admin
        """
        if token_teams is not None and (not token_teams or token_use != "session"):
            return False

        # First check if user is admin (handles DB is_admin and platform_admin_email)
        if await self._is_user_admin(user_email):
            return True

        # Check for global platform_admin role (indicated by '*' permission)
        global_perms = await self.get_user_permissions(user_email, token_teams=token_teams)
        return "*" in global_perms

    def clear_user_cache(self, user_email: str) -> None:
        """Clear cached permissions for a user.

        Should be called when user's roles change.

        Args:
            user_email: Email of the user

        Examples:
            Cache invalidation behavior:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> service._permission_cache = {"alice:global": {"tools.read"}, "bob:team1": {"*"}}
            >>> service._cache_timestamps = {"alice:global": utc_now(), "bob:team1": utc_now()}
            >>> service.clear_user_cache("alice")
            >>> "alice:global" in service._permission_cache
            False
            >>> "bob:team1" in service._permission_cache
            True
        """
        keys_to_remove = [key for key in self._permission_cache if key.startswith(f"{user_email}:")]

        for key in keys_to_remove:
            self._permission_cache.pop(key, None)
            self._roles_cache.pop(key, None)
            self._cache_timestamps.pop(key, None)

        logger.debug("Cleared permission cache for user: %s", SecurityValidator.sanitize_log_message(user_email))

    def clear_cache(self) -> None:
        """Clear all cached permissions.

        Examples:
            Clear all cache:
            >>> from unittest.mock import Mock
            >>> service = PermissionService(Mock())
            >>> service._permission_cache = {"x": {"p"}}
            >>> service._cache_timestamps = {"x": utc_now()}
            >>> service.clear_cache()
            >>> service._permission_cache == {}
            True
            >>> service._cache_timestamps == {}
            True
        """
        self._permission_cache.clear()
        self._roles_cache.clear()
        self._cache_timestamps.clear()
        logger.debug("Cleared all permission cache")

    async def _get_user_roles(self, user_email: str, team_id: Optional[str] = None, include_all_teams: bool = False, token_teams: Optional[List[str]] = None) -> List[UserRole]:
        """Get user roles for permission checking.

        Always includes global and personal roles. Team-scoped role inclusion
        depends on the parameters:

        - team_id provided: includes team roles for that specific team
          (plus team roles with scope_id=NULL which apply to all teams)
        - team_id=None, include_all_teams=True: includes ALL team-scoped roles
          EXCEPT roles on personal teams (which auto-grant team_admin to every user)
        - team_id=None, include_all_teams=False: includes only team-scoped roles
          with scope_id=NULL (roles that apply to all teams, e.g. during login)

        Args:
            user_email: Canonical user_id of the user. The phase-1 value is
                       the e-mail. The UserRole.user_email query is unchanged.
            team_id: Optional team ID to filter to a specific team's roles
            include_all_teams: If True, include ALL team-scoped roles (for list/read with session tokens)
            token_teams: Optional list of team IDs from token narrowing. When include_all_teams=True
                        and token_teams is non-empty, filters team-scoped roles to only include
                        roles from teams in this list (enforces Layer 1 narrowing at Layer 2)

        Returns:
            List[UserRole]: List of active roles for the user
        """
        query = select(UserRole).join(Role).options(contains_eager(UserRole.role)).where(and_(UserRole.user_email == user_email, UserRole.is_active.is_(True), Role.is_active.is_(True)))

        # Include global roles and personal roles
        scope_conditions = [UserRole.scope == "global", UserRole.scope == "personal"]

        if team_id:
            # Security: Verify team_id is within token scope when narrowed.
            # Public-only tokens (token_teams=[]) must never access team-specific roles.
            # When team_id is out of scope, we skip adding team-scoped roles but still
            # return global and personal roles (needed for join endpoint and other operations).
            if token_teams is not None and (len(token_teams) == 0 or team_id not in token_teams):
                logger.debug(
                    "[RBAC] Team %s not in token scope %s for %s: excluding team-scoped roles but keeping global/personal roles",
                    SecurityValidator.sanitize_log_message(team_id),
                    SecurityValidator.sanitize_log_message(token_teams),
                    SecurityValidator.sanitize_log_message(user_email),
                )
            else:
                # Team is in scope: include team-scoped roles for this team
                scope_conditions.append(and_(UserRole.scope == "team", or_(UserRole.scope_id == team_id, UserRole.scope_id.is_(None))))
        elif include_all_teams:
            # Include ALL team-scoped roles EXCEPT personal team roles.
            # Personal teams are auto-created for every user with team_admin permissions,
            # so including them would grant every user full mutate permissions (servers.create,
            # tools.create, etc.) when check_any_team=True, making RBAC ineffective.
            # First-Party
            from mcpgateway.db import EmailTeam  # pylint: disable=import-outside-toplevel

            base_condition = and_(
                UserRole.scope == "team",
                or_(
                    UserRole.scope_id.is_(None),
                    ~UserRole.scope_id.in_(select(EmailTeam.id).where(EmailTeam.is_personal.is_(True))),
                ),
            )

            # SECURITY: Filter team-scoped roles based on token_teams
            # - token_teams=None (un-narrowed): include all team roles
            # - token_teams=[] (public-only): exclude ALL team roles (strict isolation)
            # - token_teams=["team-a", ...]: include only specified teams
            if token_teams is not None:
                if len(token_teams) == 0:
                    # Public-only token: exclude ALL team-scoped roles
                    # Only global and personal roles remain
                    logger.debug("[RBAC] Public-only token for %s: excluding all team-scoped roles", SecurityValidator.sanitize_log_message(user_email))
                    # Do NOT append base_condition - this excludes all team roles
                else:
                    # Narrowed token: include only specified teams
                    base_condition = and_(
                        base_condition,
                        or_(UserRole.scope_id.is_(None), UserRole.scope_id.in_(token_teams)),  # Keep global team roles  # Only roles from narrowed teams
                    )
                    scope_conditions.append(base_condition)
            else:
                # Un-narrowed token: include all team roles (original behavior)
                scope_conditions.append(base_condition)
        else:
            # When team_id is None and include_all_teams is False (e.g., during login),
            # include team-scoped roles with scope_id=None (roles that apply to all teams).
            # SECURITY: Public-only tokens must not access any team-scoped roles.
            if token_teams is None or len(token_teams) > 0:
                scope_conditions.append(and_(UserRole.scope == "team", UserRole.scope_id.is_(None)))

        query = query.where(or_(*scope_conditions))

        # Filter out expired roles
        now = utc_now()
        query = query.where((UserRole.expires_at.is_(None)) | (UserRole.expires_at > now))

        result = self.db.execute(query)
        user_roles = result.unique().scalars().all()
        return user_roles

    async def _log_permission_check(
        self,
        user_email: str,
        permission: str,
        resource_type: Optional[str],
        resource_id: Optional[str],
        team_id: Optional[str],
        granted: bool,
        roles_checked: Dict,
        ip_address: Optional[str],
        user_agent: Optional[str],
    ) -> None:
        """Log permission check for auditing.

        Args:
            user_email: Email address of the user
            permission: Permission being checked
            resource_type: Type of resource being accessed
            resource_id: ID of specific resource
            team_id: ID of team context
            granted: Whether permission was granted
            roles_checked: Dictionary of roles that were checked
            ip_address: IP address of request
            user_agent: User agent of request
        """
        audit_log = PermissionAuditLog(
            user_email=user_email,
            permission=permission,
            resource_type=resource_type,
            resource_id=resource_id,
            team_id=team_id,
            granted=granted,
            roles_checked=roles_checked,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        self.db.add(audit_log)
        self.db.commit()

    @staticmethod
    def _role_cache_key(user_email: str, team_id: Optional[str], include_all_teams: bool, token_teams: Optional[List[str]]) -> str:
        """Return the cache key for one role lookup scope."""
        # Use distinct cache key for any-team lookups to avoid poisoning global cache.
        # token_teams must be encoded in the key: None (unrestricted), [] (public-only),
        # and ["team-a"] (narrowed) all produce different permission sets.
        if token_teams is None:
            tt_suffix = ""
        elif len(token_teams) == 0:
            tt_suffix = ":__public__"
        else:
            tt_suffix = f":{','.join(sorted(set(token_teams)))}"

        if include_all_teams:
            cache_key = f"{user_email}:__anyteam__{tt_suffix}"
        else:
            cache_key = f"{user_email}:{team_id or 'global'}{tt_suffix}"
        return cache_key

    def _get_roles_for_audit(self, user_email: str, team_id: Optional[str], include_all_teams: bool = False, token_teams: Optional[List[str]] = None) -> Dict[str, List[dict[str, Any]]]:
        """Get role information for audit logging from cached roles.

        Uses roles cached by get_user_permissions() to avoid a duplicate DB query.

        Args:
            user_email: Email address of the user.
            team_id: Optional team ID for context.
            include_all_teams: Whether the role check included all eligible teams.
            token_teams: Team scope used by the role check.

        Returns:
            Dict: Role information for audit logging
        """
        cache_key = self._role_cache_key(user_email, team_id, include_all_teams, token_teams)
        user_roles = self._roles_cache.get(cache_key, [])
        return {"roles": [{"id": ur.role_id, "name": ur.role.name, "scope": ur.scope, "permissions": ur.role.permissions} for ur in user_roles]}

    def _is_cache_valid(self, cache_key: str) -> bool:
        """Check if cached permissions are still valid.

        Args:
            cache_key: Cache key to check validity for

        Returns:
            bool: True if cache is valid, False otherwise
        """
        if cache_key not in self._permission_cache:
            return False

        if cache_key not in self._cache_timestamps:
            return False

        age = utc_now() - self._cache_timestamps[cache_key]
        return age.total_seconds() < self.cache_ttl

    async def _is_user_admin(self, user_email: str) -> bool:
        """Check if user is admin for RBAC permission evaluation.

        Delegates to the single shared helper in
        :mod:`mcpgateway.utils.admin_check` to keep Layer 1 (visibility)
        and Layer 2 (RBAC) consistent.  The shared helper is fail-closed
        on DB errors and uses ``user.is_admin is True`` (strict) rather
        than a truthy check, which avoids MagicMock-spec pitfalls in
        tests.

        Args:
            user_email: Email address of the user

        Returns:
            bool: True if user is admin
        """
        # First-Party
        from mcpgateway.utils.admin_check import is_user_admin  # pylint: disable=import-outside-toplevel

        return is_user_admin(self.db, user_email)

    async def _check_team_fallback_permissions(self, user_email: str, permission: str, team_id: Optional[str]) -> bool:
        """Check fallback team permissions for users without explicit RBAC roles.

        This provides basic team management permissions for authenticated users on teams they belong to.

        Args:
            user_email: Email address of the user
            permission: Permission being checked
            team_id: Team ID context

        Returns:
            bool: True if user has fallback permission
        """
        if not team_id:
            # For global team operations, allow authenticated users to read their teams and create new teams
            if permission in ["teams.create", "teams.read"]:
                return True
            return False

        # Get user's role in the team (single query instead of two separate queries)
        user_role = await self._get_user_team_role(user_email, team_id)

        # If user is not a member (role is None), deny access
        if user_role is None:
            return False

        # Define fallback permissions based on team role
        if user_role == "owner":
            # Team owners get full permissions on their teams
            return permission in ["teams.read", "teams.update", "teams.delete", "teams.manage_members", "teams.create"]
        if user_role in ["member"]:
            # Team members get basic read permissions
            return permission in ["teams.read"]

        return False

    async def _is_team_member(self, user_email: str, team_id: str) -> bool:
        """Check if user is a member of the specified team.

        Note: This method delegates to _get_user_team_role to avoid duplicate DB queries.

        Args:
            user_email: Email address of the user
            team_id: Team ID

        Returns:
            bool: True if user is a team member
        """
        # Delegate to _get_user_team_role to avoid duplicate query
        return await self._get_user_team_role(user_email, team_id) is not None

    async def _get_user_team_role(self, user_email: str, team_id: str) -> Optional[str]:
        """Get user's role in the specified team.

        Args:
            user_email: Email address of the user
            team_id: Team ID

        Returns:
            Optional[str]: User's role in the team or None if not a member
        """
        # First-Party
        from mcpgateway.db import EmailTeamMember  # pylint: disable=import-outside-toplevel

        member = self.db.execute(select(EmailTeamMember).where(and_(EmailTeamMember.user_email == user_email, EmailTeamMember.team_id == team_id, EmailTeamMember.is_active))).scalar_one_or_none()
        self.db.commit()  # Release transaction to avoid idle-in-transaction

        return member.role if member else None

    async def _check_token_fallback_permissions(self, _user_email: str, permission: str) -> bool:
        """Check fallback token permissions for authenticated users.

        All authenticated users can manage their own tokens. The token endpoints
        already filter by user_email, so this just grants access to the endpoints.

        Args:
            _user_email: Email address of the user (unused)
            permission: Permission being checked

        Returns:
            bool: True if user has fallback permission for token operations
        """
        # Any authenticated user can create, read, update, and revoke their own tokens
        # The actual filtering by user_email happens in the token service layer
        if permission in ["tokens.create", "tokens.read", "tokens.update", "tokens.revoke"]:
            return True

        return False
