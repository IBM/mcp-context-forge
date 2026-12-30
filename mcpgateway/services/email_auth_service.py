# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/email_auth_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Email Authentication Service.
This module provides email-based user authentication services including
user creation, authentication, password management, and security features.

Examples:
    Basic usage (requires async context):
        from mcpgateway.services.email_auth_service import EmailAuthService
        from mcpgateway.db import SessionLocal

        with SessionLocal() as db:
            service = EmailAuthService(db)
            # Use in async context:
            # user = await service.create_user("test@example.com", "password123")
            # authenticated = await service.authenticate_user("test@example.com", "password123")
"""

# Standard
import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
import secrets
import time
from typing import cast, Optional
import warnings

# Third-Party
import meteorjson as orjson
from sqlalchemy import and_, delete, desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.auth_user_helpers import DISABLED_PASSWORD_HASH, is_passwordless_user, PASSWORDLESS_HASH_TYPE
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import (
    EmailApiToken,
    EmailAuthEvent,
    EmailTeam,
    EmailTeamInvitation,
    EmailTeamJoinRequest,
    EmailTeamMember,
    EmailTeamMemberHistory,
    EmailUser,
    Gateway as DbGateway,
    PasswordResetToken,
    PendingUserApproval,
    Role,
    SSOAuthSession,
    SSOProvider,
    TokenRevocation,
    UserRole,
    utc_now,
)
from mcpgateway.schemas import PaginationLinks, PaginationMeta
from mcpgateway.services.argon2_service import Argon2PasswordService
from mcpgateway.services.dataplane_publisher.dataplane_publisher import notify_dataplane
from mcpgateway.services.email_notification_service import AuthEmailNotificationService, build_frontend_url
from mcpgateway.services.logging_service import LoggingService
from mcpgateway.services.metrics import password_reset_completions_counter, password_reset_requests_counter
from mcpgateway.sso_provider_ids import canonicalize_sso_provider_id, SSOProviderValidationError
from mcpgateway.utils.pagination import unified_paginate
from mcpgateway.utils.error_formatter import PublicValidationError

# Initialize logging
logging_service = LoggingService()
logger = logging_service.get_logger(__name__)

_GET_ALL_USERS_LIMIT = 10000
_DUMMY_ARGON2_HASH = "$argon2id$v=19$m=65536,t=3,p=1$9x/nTs9D0R97+BI7BWP2Tg$V/40qCuaGh4i+94HpGpxJESEVs3IDpLzUqtNqRPuty4"


def _user_obj_to_dict(user: EmailUser) -> dict:
    """Serialise an EmailUser ORM object to a plain dict safe for caching.

    password_hash is intentionally excluded — same reasoning as JWT payloads
    (per module docstring): storing credential material in Redis risks exposure
    on a Redis compromise.  Mutation paths (authenticate_user, unlock_user_account)
    always fetch session-attached objects directly from the DB.
    """

    def _iso(v: Optional[datetime]) -> Optional[str]:
        """Render a datetime as ISO-8601 for JSON-safe cache storage; pass through None."""
        return v.isoformat() if v is not None else None

    return {
        "email": user.email,
        "full_name": user.full_name,
        "is_admin": user.is_admin,
        "is_active": user.is_active,
        "auth_provider": user.auth_provider,
        "password_hash_type": user.password_hash_type,
        "password_change_required": user.password_change_required,
        "failed_login_attempts": user.failed_login_attempts,
        "locked_until": _iso(user.locked_until),
        "email_verified_at": _iso(user.email_verified_at),
        "created_at": _iso(user.created_at),
        "updated_at": _iso(user.updated_at),
        "last_login": _iso(user.last_login),
        "admin_origin": user.admin_origin,
        "password_changed_at": _iso(user.password_changed_at),
    }


def _user_dict_to_obj(d: dict) -> EmailUser:
    """Reconstruct a detached EmailUser from a cached dict.

    The returned object is NOT tracked by any SQLAlchemy session.  Use only
    for read-only lookups.  Mutation paths must use session-attached objects
    fetched directly from the DB.
    """

    def _dt(v: Optional[str]) -> Optional[datetime]:
        """Parse an ISO-8601 string back into a datetime; pass through None and existing datetimes."""
        if v is None:
            return None
        if isinstance(v, datetime):
            return v
        return datetime.fromisoformat(v)

    return EmailUser(
        email=d["email"],
        password_hash=d.get("password_hash", ""),  # not cached; empty for read-only paths
        full_name=d.get("full_name"),
        is_admin=d.get("is_admin", False),
        is_active=d.get("is_active", False),  # fail-closed: missing key → inactive
        auth_provider=d.get("auth_provider", "local"),
        password_hash_type=d.get("password_hash_type", "argon2id"),
        password_change_required=d.get("password_change_required", False),
        failed_login_attempts=d.get("failed_login_attempts", 0),
        locked_until=_dt(d.get("locked_until")),
        email_verified_at=_dt(d.get("email_verified_at")),
        created_at=_dt(d.get("created_at")) or datetime.now(timezone.utc),
        updated_at=_dt(d.get("updated_at")) or datetime.now(timezone.utc),
        last_login=_dt(d.get("last_login")),
        admin_origin=d.get("admin_origin"),
        password_changed_at=_dt(d.get("password_changed_at")),
    )


@dataclass(frozen=True)
class UsersListResult:
    """Result for list_users queries."""

    data: list[EmailUser]
    next_cursor: Optional[str] = None
    pagination: Optional[PaginationMeta] = None
    links: Optional[PaginationLinks] = None


@dataclass(frozen=True)
class PasswordResetRequestResult:
    """Result for forgot-password requests."""

    rate_limited: bool
    email_sent: bool


class EmailValidationError(Exception):
    """Raised when email format is invalid.

    Examples:
        >>> try:
        ...     raise EmailValidationError("Invalid email format")
        ... except EmailValidationError as e:
        ...     str(e)
        'Invalid email format'
    """


class PasswordValidationError(Exception):
    """Raised when password doesn't meet policy requirements.

    Examples:
        >>> try:
        ...     raise PasswordValidationError("Password too short")
        ... except PasswordValidationError as e:
        ...     str(e)
        'Password too short'
    """


class UserExistsError(Exception):
    """Raised when attempting to create a user that already exists.

    Examples:
        >>> try:
        ...     raise UserExistsError("User already exists")
        ... except UserExistsError as e:
        ...     str(e)
        'User already exists'
    """


class AuthenticationError(Exception):
    """Raised when authentication fails.

    Examples:
        >>> try:
        ...     raise AuthenticationError("Invalid credentials")
        ... except AuthenticationError as e:
        ...     str(e)
        'Invalid credentials'
    """


class EmailAuthService:
    """Service for email-based user authentication.

    This service handles user registration, authentication, password management,
    and security features like account lockout and failed attempt tracking.

    Attributes:
        db (Session): Database session
        password_service (Argon2PasswordService): Password hashing service

    Examples:
        >>> from mcpgateway.db import SessionLocal
        >>> with SessionLocal() as db:
        ...     service = EmailAuthService(db)
        ...     # Service is ready to use
    """

    get_all_users_deprecated_warned = False

    def __init__(self, db: Session):
        """Initialize the email authentication service.

        Args:
            db: SQLAlchemy database session
        """
        self.db = db
        self.password_service = Argon2PasswordService()
        self.email_notification_service = AuthEmailNotificationService()
        self._role_service = None
        logger.debug("EmailAuthService initialized")

    @property
    def role_service(self):
        """Lazy-initialized RoleService to avoid circular imports.

        Returns:
            RoleService: Instance of RoleService
        """
        if self._role_service is None:
            # First-Party
            from mcpgateway.services.role_service import RoleService  # pylint: disable=import-outside-toplevel

            self._role_service = RoleService(self.db)
        return self._role_service

    def validate_email(self, email: str) -> bool:
        """Validate email address format.

        Args:
            email: Email address to validate

        Returns:
            bool: True if email is valid

        Raises:
            EmailValidationError: If email format is invalid

        Examples:
            >>> service = EmailAuthService(None)
            >>> service.validate_email("user@example.com")
            True
            >>> service.validate_email("test.user+tag@domain.co.uk")
            True
            >>> service.validate_email("user123@test-domain.com")
            True
            >>> try:
            ...     service.validate_email("invalid-email")
            ... except EmailValidationError as e:
            ...     "Invalid email format" in str(e)
            True
            >>> try:
            ...     service.validate_email("")
            ... except EmailValidationError as e:
            ...     "Email is required" in str(e)
            True
            >>> try:
            ...     service.validate_email("user@")
            ... except EmailValidationError as e:
            ...     "Invalid email format" in str(e)
            True
            >>> try:
            ...     service.validate_email("@domain.com")
            ... except EmailValidationError as e:
            ...     "Invalid email format" in str(e)
            True
            >>> try:
            ...     service.validate_email("user@domain")
            ... except EmailValidationError as e:
            ...     "Invalid email format" in str(e)
            True
            >>> try:
            ...     service.validate_email("a" * 250 + "@domain.com")
            ... except EmailValidationError as e:
            ...     "Email address too long" in str(e)
            True
            >>> try:
            ...     service.validate_email(None)
            ... except EmailValidationError as e:
            ...     "Email is required" in str(e)
            True
        """
        if not email or not isinstance(email, str):
            raise EmailValidationError("Email is required and must be a string")

        # Basic email regex pattern
        email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"

        if not re.match(email_pattern, email):
            raise EmailValidationError("Invalid email format")

        if len(email) > 255:
            raise EmailValidationError("Email address too long (max 255 characters)")

        return True

    def validate_password(self, password: str, email: Optional[str] = None, is_privileged: bool = False) -> bool:
        """Validate password against comprehensive policy requirements.

        Args:
            password: Password to validate
            email: User's email address (for username-based validation)
            is_privileged: Whether this is a privileged account

        Returns:
            bool: True if password meets policy

        Raises:
            PasswordValidationError: If password doesn't meet requirements

        Examples:
            >>> service = EmailAuthService(None)
            >>> service.validate_password("SecureP@ssw0rd!", "alice@example.com")
            True
        """
        if not password:
            raise PasswordValidationError("Password is required")

        # Respect global toggle for password policy
        if not getattr(settings, "password_policy_enabled", True):
            return True

        # Use new comprehensive password policy service
        try:
            # First-Party
            from mcpgateway.services.password_policy_service import PasswordPolicyError, PasswordPolicyService  # pylint: disable=import-outside-toplevel

            policy_service = PasswordPolicyService(self.db, self.password_service)
            return policy_service.validate_user_password(password, email, is_privileged)
        except PasswordPolicyError as e:
            # Wrap PasswordPolicyError in PasswordValidationError for consistency
            raise PasswordValidationError(str(e)) from e
        except ImportError:
            # Fallback to legacy validation if new service not available
            logger.warning("PasswordPolicyService not available, using legacy validation")

            # Legacy validation (kept for backward compatibility)
            min_length = getattr(settings, "password_min_length", 8)
            require_uppercase = getattr(settings, "password_require_uppercase", False)
            require_lowercase = getattr(settings, "password_require_lowercase", False)
            require_numbers = getattr(settings, "password_require_numbers", False)
            require_special = getattr(settings, "password_require_special", False)

            if len(password) < min_length:
                raise PasswordValidationError(f"Password must be at least {min_length} characters long")

            if require_uppercase and not re.search(r"[A-Z]", password):
                raise PasswordValidationError("Password must contain at least one uppercase letter")

            if require_lowercase and not re.search(r"[a-z]", password):
                raise PasswordValidationError("Password must contain at least one lowercase letter")

            if require_numbers and not re.search(r"[0-9]", password):
                raise PasswordValidationError("Password must contain at least one number")

            if require_special and not re.search(r'[!@#$%^&*(),.?":{}|<>]', password):
                raise PasswordValidationError("Password must contain at least one special character")

            return True

    @staticmethod
    def _hash_reset_token(token: str) -> str:
        """Hash a plaintext password-reset token using SHA-256.

        Args:
            token: Plaintext reset token.

        Returns:
            str: Hex-encoded SHA-256 digest.
        """
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _minimum_reset_response_seconds() -> float:
        """Get minimum forgot-password response duration.

        Returns:
            float: Minimum response duration in seconds.
        """
        min_ms = max(0, int(getattr(settings, "password_reset_min_response_ms", 250)))
        return min_ms / 1000.0

    @staticmethod
    def _minimum_login_failure_seconds() -> float:
        """Get minimum failed-login response duration.

        Returns:
            float: Minimum failure response duration in seconds.
        """
        min_ms = max(0, int(getattr(settings, "failed_login_min_response_ms", 250)))
        return min_ms / 1000.0

    async def _apply_failed_login_floor(self, start_time: float) -> None:
        """Apply minimum failed-login response duration.

        Args:
            start_time: Monotonic timestamp when login processing started.
        """
        remaining = self._minimum_login_failure_seconds() - (time.monotonic() - start_time)
        if remaining > 0:
            await asyncio.sleep(remaining)

    async def _verify_dummy_password_for_timing(self, password: str) -> None:
        """Run dummy Argon2 verification to reduce observable timing differences.

        Args:
            password: User-supplied password candidate.
        """
        try:
            await self.password_service.verify_password_async(password, _DUMMY_ARGON2_HASH)
        except Exception as exc:  # nosec B110
            logger.debug("Dummy password verification failed: %s", exc)

    @staticmethod
    def _build_forgot_password_url() -> str:
        """Build the absolute forgot-password page URL.

        Returns:
            str: Absolute forgot-password URL.
        """
        return build_frontend_url("/forgot-password")

    @staticmethod
    def _build_reset_password_url(token: str) -> str:
        """Build the absolute reset-password URL for a token.

        Args:
            token: Plaintext reset token.

        Returns:
            str: Absolute reset-password URL.
        """
        return build_frontend_url("/reset-password", token)

    async def _invalidate_user_auth_cache(self, email: str) -> None:
        """Invalidate cached authentication data for a user.

        Args:
            email: User email for cache invalidation.
        """
        try:
            # First-Party
            from mcpgateway.cache.auth_cache import auth_cache  # pylint: disable=import-outside-toplevel

            await asyncio.wait_for(asyncio.shield(auth_cache.invalidate_user(email)), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Auth cache invalidation timed out for %s - continuing", email)
        except Exception as cache_error:  # nosec B110
            logger.debug("Failed to invalidate auth cache for %s: %s", email, cache_error)

    async def _invalidate_user_sessions(self, email: str, reason: str) -> None:
        """Cut off a user's credentials after a password change.

        Session tokens need no revocation row: ``session_predates_password_change`` rejects
        them against ``password_changed_at``. API tokens do not depend on a session, so they
        are revoked here in one transaction: all tokens are revoked or none are.
        Both steps follow ``PASSWORD_RESET_INVALIDATE_SESSIONS``.

        Args:
            email: Email of the user whose password changed.
            reason: Revocation reason recorded for each API token.
        """
        revoked_jtis: list[str] = []
        try:
            if getattr(settings, "password_reset_invalidate_sessions", True):
                tokens = self.db.execute(select(EmailApiToken).where(EmailApiToken.user_email == email, EmailApiToken.is_active.is_(True))).scalars().all()
                for token in tokens:
                    token.is_active = False
                    self.db.add(TokenRevocation(jti=token.jti, revoked_by=email, reason=reason))
                    revoked_jtis.append(token.jti)
                self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        finally:
            try:
                # First-Party
                from mcpgateway.cache.auth_cache import auth_cache  # pylint: disable=import-outside-toplevel

                for jti in revoked_jtis:
                    await auth_cache.invalidate_revocation(jti)
                await self._invalidate_user_auth_cache(email)
            except Exception as cache_error:  # nosec B110 - best effort cache invalidation
                logger.debug("Failed to invalidate auth cache on password change: %s", cache_error)

    async def _invalidate_deleted_user_auth_caches(self, email: str) -> None:
        """Invalidate all auth-cache entries affected by permanent user deletion.

        Args:
            email: User email for cache invalidation.
        """
        try:
            # First-Party
            from mcpgateway.cache.auth_cache import auth_cache  # pylint: disable=import-outside-toplevel

            results = await asyncio.wait_for(
                asyncio.gather(
                    auth_cache.invalidate_user(email),
                    auth_cache.invalidate_user_teams(email),
                    auth_cache.invalidate_team_membership(email),
                    return_exceptions=True,
                ),
                timeout=5.0,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.debug("Failed to invalidate delete-user auth cache for %s: %s", email, result)
        except asyncio.TimeoutError:
            logger.warning("Delete-user auth cache invalidation timed out for %s - continuing", email)
        except Exception as cache_error:  # nosec B110
            logger.debug("Failed to invalidate delete-user auth cache for %s: %s", email, cache_error)

    def _log_auth_event(
        self,
        event_type: str,
        success: bool,
        user_email: Optional[str],
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        failure_reason: Optional[str] = None,
        details: Optional[dict] = None,
    ) -> None:
        """Persist a custom authentication/security event.

        Args:
            event_type: Event type identifier.
            success: Whether the event succeeded.
            user_email: Related user email, if available.
            ip_address: Source IP address.
            user_agent: Source user agent string.
            failure_reason: Failure detail when `success` is False.
            details: Additional structured event payload.
        """
        try:
            event = EmailAuthEvent(
                user_email=user_email,
                event_type=event_type,
                success=success,
                ip_address=ip_address,
                user_agent=user_agent,
                failure_reason=failure_reason,
                details=orjson.dumps(details).decode() if details else None,
            )
            self.db.add(event)
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("Failed to persist auth event %s for %s: %s", event_type, user_email, exc)

    def _recent_password_reset_request_count(self, email: str, now: datetime) -> int:
        """Count recent password-reset requests for rate limiting.

        Args:
            email: Email to count requests for.
            now: Current UTC timestamp.

        Returns:
            int: Number of reset requests in the current rate-limit window.
        """
        window_minutes = int(getattr(settings, "password_reset_rate_window_minutes", 15))
        window_start = now - timedelta(minutes=window_minutes)
        stmt = (
            select(func.count(EmailAuthEvent.id))  # pylint: disable=not-callable
            .where(EmailAuthEvent.event_type == "PASSWORD_RESET_REQUESTED")
            .where(EmailAuthEvent.user_email == email)
            .where(EmailAuthEvent.timestamp >= window_start)
        )
        count = self.db.execute(stmt).scalar()
        return int(count or 0)

    async def get_user_by_email(self, email: str) -> Optional[EmailUser]:
        """Get user by email address.

        Checks the auth cache (L1 → L2) before hitting the DB.

        Args:
            email: Email address to look up

        Returns:
            EmailUser or None if not found

        Examples:
            # Assuming database has user "test@example.com"
            # user = await service.get_user_by_email("test@example.com")
            # user.email if user else None  # Returns: 'test@example.com'
        """
        normalized = email.lower().strip()
        # First-Party
        from mcpgateway.cache.auth_cache import auth_cache  # pylint: disable=import-outside-toplevel

        try:
            cached = await auth_cache.get_user(normalized)
            if cached is not None:
                return _user_dict_to_obj(cached)
        except Exception as e:
            logger.debug("Cache read failed for user %s, falling back to DB: %s", normalized, e)

        try:
            stmt = select(EmailUser).where(EmailUser.email == normalized)
            result = self.db.execute(stmt)
            user = result.scalar_one_or_none()
            if user is not None:
                try:
                    await auth_cache.set_user(normalized, _user_obj_to_dict(user))
                except Exception as e:
                    logger.debug("Cache write failed for user %s: %s", normalized, e)
            return user
        except Exception as e:
            logger.error("Error getting user by email %s: %s", SecurityValidator.sanitize_log_message(email), e)
            return None

    def _fetch_user_from_db(self, email: str) -> Optional[EmailUser]:
        """Fetch a session-attached EmailUser directly from the DB, bypassing cache.

        Required for mutation paths (authenticate_user, unlock_user_account) where
        the returned object must be tracked by self.db so that ORM mutations and
        self.db.commit() are durable.  Never use the cached detached object for writes.
        """
        try:
            stmt = select(EmailUser).where(EmailUser.email == email)
            result = self.db.execute(stmt)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error("Error fetching user from DB %s: %s", SecurityValidator.sanitize_log_message(email), e)
            return None

    async def create_user(
        self,
        email: str,
        password: str,
        full_name: Optional[str] = None,
        is_admin: bool = False,
        is_active: bool = True,
        password_change_required: bool = False,
        auth_provider: str = "local",
        skip_password_validation: bool = False,
        granted_by: Optional[str] = None,
        skip_onboarding: bool = False,
        passwordless: bool = False,
        email_verified: Optional[bool] = None,
        admin_origin_source: Optional[str] = None,
        registration_events_best_effort: bool = False,
    ) -> EmailUser:
        """Create a new user with email authentication.

        Args:
            email: User's email address (primary key)
            password: Plain text password (will be hashed)
            full_name: Optional full name for display
            is_admin: Whether user has admin privileges
            is_active: Whether user account is active (default: True)
            password_change_required: Whether user must change password on next login (default: False)
            auth_provider: Authentication provider ('local', 'github', etc.)
            skip_password_validation: Skip password policy validation (for bootstrap)
            granted_by: Email of user creating this user (for role assignment audit trail)
            skip_onboarding: Skip personal team creation, role assignment, and
                success-path registration event logging (for service accounts /
                synthetic users).  Unexpected-failure audit events (the
                ``except Exception`` path) are always recorded regardless of
                this flag.  Duplicate-user rejections (``UserExistsError``,
                ``IntegrityError``) are not audited by design.
            passwordless: Create a passwordless user with no local password hash.
            email_verified: Explicit email verification state. ``None`` keeps the
                existing granted_by-derived behavior.
            admin_origin_source: Source to record when creating an administrator.
            registration_events_best_effort: Log event-write failures without changing the account creation result. Defaults to existing error propagation.

        Returns:
            EmailUser: The created user object

        Raises:
            ValueError: If passwordless creation is requested with local-password-only fields
            EmailValidationError: If email format is invalid
            PasswordValidationError: If password doesn't meet policy
            UserExistsError: If user already exists

        Examples:
            # user = await service.create_user(
            #     email="new@example.com",
            #     password="secure123",  # pragma: allowlist secret
            #     full_name="New User",
            #     is_active=True,
            #     password_change_required=False
            # )
            # user.email          # Returns: 'new@example.com'
            # user.full_name      # Returns: 'New User'
            # user.is_active      # Returns: True
        """
        if passwordless and password:
            raise ValueError("Password is not allowed for passwordless users")
        if passwordless and password_change_required:
            raise ValueError("Password change cannot be required for passwordless users")

        # Normalize email to lowercase
        email = email.lower().strip()

        # Validate inputs
        self.validate_email(email)
        if not skip_password_validation and not passwordless:
            # Determine if this is a privileged account
            is_privileged_account = is_admin or auth_provider != "local"
            self.validate_password(password, email, is_privileged_account)

        # Hash before the first DB read so PgBouncer transaction pooling does not
        # hold an idle transaction open across the async hashing call.
        # Callers that skip password validation with an empty password (e.g.
        # ensure_user_exists for service accounts) get a non-loginable sentinel;
        # all other callers go through hash_password_async which raises
        # ValueError on empty input.
        if passwordless:
            password_hash = None
            password_hash_type = PASSWORDLESS_HASH_TYPE
            password_changed_at = None
        elif not password and skip_password_validation:
            password_hash = DISABLED_PASSWORD_HASH  # nosec B105 — not a valid Argon2 hash, verify_password always rejects
            password_hash_type = "argon2id"
            password_changed_at = utc_now()
        else:
            password_hash = await self.password_service.hash_password_async(password)
            password_hash_type = "argon2id"
            password_changed_at = utc_now()

        # Check if user already exists
        existing_user = await self.get_user_by_email(email)
        if existing_user:
            raise UserExistsError(f"User with email {email} already exists")

        # Create new user (record password change timestamp)
        user = EmailUser(
            email=email,
            password_hash=password_hash,
            full_name=full_name,
            is_admin=is_admin,
            is_active=is_active,
            password_change_required=password_change_required,
            auth_provider=auth_provider,
            password_hash_type=password_hash_type,
            password_changed_at=password_changed_at,
            admin_origin=(admin_origin_source or "api") if is_admin else None,
        )

        # Admin-created users are implicitly email-verified unless callers explicitly override it.
        if email_verified is not None:
            user.email_verified_at = utc_now() if email_verified else None
        elif granted_by:
            user.email_verified_at = utc_now()

        try:
            self.db.add(user)
            if passwordless:
                self.db.flush()
                user.password_changed_at = None
            self.db.commit()
            self.db.refresh(user)
            notify_dataplane()

            logger.info("Created new user: %s", SecurityValidator.sanitize_log_message(email))

            if not skip_onboarding:
                # Create personal team first if enabled (needed for team-scoped role assignment)
                personal_team_id = None
                if getattr(settings, "auto_create_personal_teams", True):
                    try:
                        # Import here to avoid circular imports
                        # First-Party
                        from mcpgateway.services.personal_team_service import PersonalTeamService  # pylint: disable=import-outside-toplevel

                        personal_team_service = PersonalTeamService(self.db)
                        personal_team = await personal_team_service.create_personal_team(user)
                        personal_team_id = personal_team.id  # Get team_id directly from created team
                        logger.info("Created personal team '%s' (ID: %s) for user %s", personal_team.name, personal_team_id, SecurityValidator.sanitize_log_message(email))
                    except Exception as e:
                        logger.warning("Failed to create personal team for %s: %s", SecurityValidator.sanitize_log_message(email), e)
                        # Don't fail user creation if personal team creation fails

                # Auto-assign dual roles using RoleService (after personal team creation)
                try:
                    granter = granted_by or email  # Use granted_by if provided, otherwise self-granted

                    # Determine global role based on admin status
                    global_role_name = settings.default_admin_role if is_admin else settings.default_user_role
                    global_role = await self.role_service.get_role_by_name(global_role_name, "global")

                    if global_role:
                        try:
                            await self.role_service.assign_role_to_user(user_email=email, role_id=global_role.id, scope="global", scope_id=None, granted_by=granter)
                            logger.info("Assigned %s role (global scope) to user %s", global_role_name, SecurityValidator.sanitize_log_message(email))
                        except ValueError as e:
                            logger.warning("Could not assign %s role to %s: %s", global_role_name, SecurityValidator.sanitize_log_message(email), e)
                    else:
                        logger.warning("%s role not found. User %s created without global role.", global_role_name, SecurityValidator.sanitize_log_message(email))

                    # Assign team owner role with team scope (if personal team exists)
                    if personal_team_id:
                        team_owner_role_name = settings.default_team_owner_role
                        team_owner_role = await self.role_service.get_role_by_name(team_owner_role_name, "team")

                        if team_owner_role:
                            try:
                                await self.role_service.assign_role_to_user(user_email=email, role_id=team_owner_role.id, scope="team", scope_id=personal_team_id, granted_by=granter)
                                logger.info("Assigned %s role (team scope: %s) to user %s", team_owner_role_name, personal_team_id, SecurityValidator.sanitize_log_message(email))
                            except ValueError as e:
                                logger.warning("Could not assign %s role to %s: %s", team_owner_role_name, SecurityValidator.sanitize_log_message(email), e)
                        else:
                            logger.warning("%s role not found. User %s created without team owner role.", team_owner_role_name, SecurityValidator.sanitize_log_message(email))

                except Exception as role_error:
                    logger.error("Failed to assign roles to user %s: %s", SecurityValidator.sanitize_log_message(email), role_error)
                    # Don't fail user creation if role assignment fails
                    # User can be assigned roles manually later

                # Log registration event
                self._record_registration_event(email, success=True, best_effort=registration_events_best_effort)

            return user

        except IntegrityError as e:
            self.db.rollback()
            logger.error("Database error creating user %s: %s", SecurityValidator.sanitize_log_message(email), e)
            raise UserExistsError(f"User with email {email} already exists") from e
        except Exception as e:
            self.db.rollback()
            logger.error("Unexpected error creating user %s: %s", SecurityValidator.sanitize_log_message(email), e)

            # Log failed registration
            self._record_registration_event(email, success=False, failure_reason=str(e), best_effort=registration_events_best_effort)

            raise

    def _record_registration_event(self, user_email: str, success: bool, *, failure_reason: Optional[str] = None, best_effort: bool = False) -> None:
        """Record registration without masking account outcomes when best-effort logging applies.

        Args:
            user_email: Email address of the account.
            success: Whether account creation succeeded.
            failure_reason: Account creation error, when applicable.
            best_effort: Roll back and log event-write failures instead of propagating them.

        Raises:
            Exception: Event creation or persistence fails when best_effort is false.
        """
        try:
            event = EmailAuthEvent.create_registration_event(user_email=user_email, success=success, failure_reason=failure_reason)
            self.db.add(event)
            self.db.commit()
        except Exception:
            if not best_effort:
                raise
            self.db.rollback()
            logger.warning("Registration event write failed for %s", SecurityValidator.sanitize_log_message(user_email), exc_info=True)

    def _validate_enabled_sso_provider_id(self, provider_id: str) -> str:
        """Return the canonical ID for a configured, enabled SSO provider.

        Args:
            provider_id: Inbound provider ID or supported alias.

        Returns:
            Canonical provider ID stored on users.

        Raises:
            SSOProviderValidationError: If the provider ID is invalid, missing,
                or configured but disabled.
        """
        canonical_provider_id = canonicalize_sso_provider_id(provider_id)
        provider = self.db.execute(select(SSOProvider).where(SSOProvider.id == canonical_provider_id)).scalar_one_or_none()
        if not provider:
            raise SSOProviderValidationError(f"SSO provider '{canonical_provider_id}' is not configured")
        if not provider.is_enabled:
            raise SSOProviderValidationError(f"SSO provider '{canonical_provider_id}' is disabled")
        return canonical_provider_id

    async def create_sso_user(
        self,
        email: str,
        auth_provider: str,
        full_name: Optional[str] = None,
        is_admin: bool = False,
        is_active: bool = True,
        granted_by: Optional[str] = None,
    ) -> EmailUser:
        """Create a passwordless SSO/federated user.

        This service method is for explicit administrator-driven provisioning.
        It intentionally does not enforce browser JIT policies such as
        provider ``auto_create_users``, trusted-domain checks, or pending
        approval flows.
        Manually provisioned administrators retain API origin across same-provider logins.
        Registration-event writes are best-effort; account persistence errors still propagate.

        Args:
            email: User's email address.
            auth_provider: SSO provider ID or supported alias.
            full_name: Optional full name.
            is_admin: Whether to create the user as an administrator.
            is_active: Whether the user is active.
            granted_by: Email of the administrator provisioning the user.

        Returns:
            EmailUser: The created user.

        Raises:
            EmailValidationError: If email format is invalid.
            SSOProviderValidationError: If provider ID is invalid, missing, or disabled.
            UserExistsError: If a user with the email already exists.
        """
        normalized_email = email.lower().strip()
        self.validate_email(normalized_email)
        canonical_provider_id = self._validate_enabled_sso_provider_id(auth_provider)

        return await self.create_user(
            email=normalized_email,
            password="",
            full_name=full_name,
            is_admin=is_admin,
            is_active=is_active,
            password_change_required=False,
            auth_provider=canonical_provider_id,
            skip_password_validation=True,
            granted_by=granted_by,
            passwordless=True,
            email_verified=False,
            registration_events_best_effort=True,
        )

    async def ensure_user_exists(
        self,
        email: str,
        full_name: Optional[str] = None,
        is_admin: bool = False,
        auth_provider: str = "local",
        granted_by: Optional[str] = None,
        skip_onboarding: bool = False,
    ) -> tuple[EmailUser, bool]:
        """Idempotent user creation — returns existing user or creates a new one.

        Args:
            email: User's email address
            full_name: Optional display name
            is_admin: Whether user has admin privileges
            auth_provider: Authentication provider
            granted_by: Email of creating user (for audit trail)
            skip_onboarding: Skip personal team, role assignment, and success-path
                audit events (unexpected-failure auditing is always recorded)

        Returns:
            Tuple of (user, created) where created is True if the user was newly created.

        Raises:
            EmailValidationError: If the email format is invalid.
            UserExistsError: If a race-condition insert fails and re-fetch still returns None.
        """
        email = email.lower().strip()
        existing = await self.get_user_by_email(email)
        if existing:
            return existing, False

        try:
            user = await self.create_user(
                email=email,
                password="",  # nosec B106 — intentionally empty for service accounts
                full_name=full_name,
                is_admin=is_admin,
                auth_provider=auth_provider,
                skip_password_validation=True,
                granted_by=granted_by,
                skip_onboarding=skip_onboarding,
                password_change_required=True,
            )
            return user, True
        except UserExistsError:
            # Race condition: another request created the user between our check and insert
            logger.info("Race-condition user creation for %s, re-fetching existing record", SecurityValidator.sanitize_log_message(email))
            user = await self.get_user_by_email(email)
            if user:
                return user, False
            raise  # Should not happen, but don't swallow the error

    async def authenticate_user(self, email: str, password: str, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> Optional[EmailUser]:
        """Authenticate a user with email and password.

        Args:
            email: User's email address
            password: Plain text password
            ip_address: Client IP address for logging
            user_agent: Client user agent for logging

        Returns:
            EmailUser if authentication successful, None otherwise

        Examples:
            # user = await service.authenticate_user("user@example.com", "correct_password")
            # user.email if user else None  # Returns: 'user@example.com'
            # await service.authenticate_user("user@example.com", "wrong_password")  # Returns: None
        """
        email = email.lower().strip()
        start_time = time.monotonic()

        # Fetch session-attached object from DB — mutations (increment_failed_attempts,
        # reset_failed_attempts) must be tracked by self.db; a cached detached object
        # would silently discard those writes.
        user = self._fetch_user_from_db(email)

        # Track authentication attempt
        auth_success = False
        failure_reason = None

        try:
            if not user:
                failure_reason = "User not found"
                logger.info("Authentication failed for %s: user not found", SecurityValidator.sanitize_log_message(email))
                await self._verify_dummy_password_for_timing(password)
                await self._apply_failed_login_floor(start_time)
                return None

            if not user.is_active:
                failure_reason = "Account is disabled"
                logger.info("Authentication failed for %s: account disabled", SecurityValidator.sanitize_log_message(email))
                await self._verify_dummy_password_for_timing(password)
                await self._apply_failed_login_floor(start_time)
                return None

            is_protected_admin = user.is_admin and settings.protect_all_admins

            # Enforce lockout for all accounts.  Protected admins are allowed
            # to continue attempting login (feature-flagged via protect_all_admins)
            # but their failed attempts are still tracked for audit purposes.
            if user.is_account_locked() and not is_protected_admin:
                failure_reason = "Account is locked"
                logger.info("Authentication failed for %s: account locked", SecurityValidator.sanitize_log_message(email))
                await self._verify_dummy_password_for_timing(password)
                await self._apply_failed_login_floor(start_time)
                return None

            if is_passwordless_user(user):
                failure_reason = "Local password authentication disabled"
                logger.info("Authentication failed for %s: local password authentication disabled", SecurityValidator.sanitize_log_message(email))
                await self._verify_dummy_password_for_timing(password)
                await self._apply_failed_login_floor(start_time)
                return None

            current_password_hash = cast(str, user.password_hash)

            # Verify password
            if not await self.password_service.verify_password_async(password, current_password_hash):
                failure_reason = "Invalid password"

                # Always increment failed attempts — including for protected admins
                max_attempts = getattr(settings, "max_failed_login_attempts", 5)
                lockout_duration = getattr(settings, "account_lockout_duration_minutes", 30)

                is_locked = user.increment_failed_attempts(max_attempts, lockout_duration)

                if is_locked:
                    logger.warning("Account locked for %s after %s failed attempts", SecurityValidator.sanitize_log_message(email), max_attempts)
                    failure_reason = "Account locked due to too many failed attempts"
                    lockout_notifications_enabled = getattr(settings, "account_lockout_notification_enabled", True)
                    if isinstance(lockout_notifications_enabled, bool) and lockout_notifications_enabled:
                        locked_until_iso = user.locked_until.isoformat() if user.locked_until else "unknown"
                        try:
                            await self.email_notification_service.send_account_lockout_email(
                                to_email=user.email,
                                full_name=user.full_name,
                                locked_until_iso=locked_until_iso,
                                reset_url=self._build_forgot_password_url(),
                            )
                        except Exception as email_exc:
                            logger.warning("Failed to send lockout notification for %s: %s", email, email_exc)
                    self._log_auth_event(
                        event_type="ACCOUNT_LOCKED",
                        success=True,
                        user_email=email,
                        ip_address=ip_address,
                        user_agent=user_agent,
                        details={"locked_until": user.locked_until.isoformat() if user.locked_until else None},
                    )

                self.db.commit()
                logger.info("Authentication failed for %s: invalid password", SecurityValidator.sanitize_log_message(email))
                await self._apply_failed_login_floor(start_time)
                return None

            # Authentication successful
            user.reset_failed_attempts()
            self.db.commit()

            auth_success = True
            logger.info("Authentication successful for %s", SecurityValidator.sanitize_log_message(email))

            return user

        finally:
            # Log authentication event
            auth_event = EmailAuthEvent.create_login_attempt(user_email=email, success=auth_success, ip_address=ip_address, user_agent=user_agent, failure_reason=failure_reason)
            self.db.add(auth_event)
            self.db.commit()

    async def request_password_reset(self, email: str, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> PasswordResetRequestResult:
        """Create a password reset token and send reset email when user exists.

        The function intentionally returns generic outcomes to avoid account
        enumeration while still allowing rate-limit enforcement.

        Args:
            email: User email requesting password reset.
            ip_address: Source IP address.
            user_agent: Source user agent string.

        Returns:
            PasswordResetRequestResult: Reset request processing outcome.
        """
        start_time = time.monotonic()
        normalized_email = (email or "").lower().strip()
        now = utc_now()
        _ = self._hash_reset_token(secrets.token_urlsafe(32))

        rate_limit = int(getattr(settings, "password_reset_rate_limit", 5))
        is_rate_limited = bool(normalized_email and self._recent_password_reset_request_count(normalized_email, now) >= rate_limit)
        if is_rate_limited:
            password_reset_requests_counter.labels(outcome="rate_limited").inc()
            self._log_auth_event(
                event_type="PASSWORD_RESET_RATE_LIMITED",
                success=False,
                user_email=normalized_email or None,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            remaining = self._minimum_reset_response_seconds() - (time.monotonic() - start_time)
            if remaining > 0:
                await asyncio.sleep(remaining)
            return PasswordResetRequestResult(rate_limited=True, email_sent=False)

        user = self._fetch_user_from_db(normalized_email) if normalized_email else None
        self._log_auth_event(
            event_type="PASSWORD_RESET_REQUESTED",
            success=True,
            user_email=normalized_email or None,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        email_sent = False
        if user and user.is_active and not is_passwordless_user(user):
            token_plaintext = secrets.token_urlsafe(48)
            token_hash = self._hash_reset_token(token_plaintext)
            expires_minutes = int(getattr(settings, "password_reset_token_expiry_minutes", 60))
            expires_at = now + timedelta(minutes=expires_minutes)

            existing_stmt = select(PasswordResetToken).where(PasswordResetToken.user_email == user.email).where(PasswordResetToken.used_at.is_(None)).where(PasswordResetToken.expires_at > now)
            for existing in self.db.execute(existing_stmt).scalars().all():
                existing.used_at = now

            token_record = PasswordResetToken(
                user_email=user.email,
                token_hash=token_hash,
                expires_at=expires_at,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(token_record)
            self.db.commit()

            try:
                email_sent = await self.email_notification_service.send_password_reset_email(
                    to_email=user.email,
                    full_name=user.full_name,
                    reset_url=self._build_reset_password_url(token_plaintext),
                    expires_minutes=expires_minutes,
                )
            except Exception as exc:
                logger.warning("Failed to send password reset email to %s: %s", user.email, exc)

            password_reset_requests_counter.labels(outcome="accepted").inc()
            self._log_auth_event(
                event_type="PASSWORD_RESET_EMAIL_SENT",
                success=True,
                user_email=user.email,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"token_hash": token_hash, "expires_at": expires_at.isoformat(), "email_sent": email_sent},
            )
        else:
            password_reset_requests_counter.labels(outcome="accepted").inc()

        remaining = self._minimum_reset_response_seconds() - (time.monotonic() - start_time)
        if remaining > 0:
            await asyncio.sleep(remaining)
        return PasswordResetRequestResult(rate_limited=False, email_sent=email_sent)

    async def validate_password_reset_token(self, token: str, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> PasswordResetToken:
        """Validate a one-time password reset token.

        Args:
            token: Plaintext password reset token.
            ip_address: Source IP address.
            user_agent: Source user agent string.

        Returns:
            PasswordResetToken: Matching valid reset token record.

        Raises:
            AuthenticationError: If token is missing, invalid, used, or expired.
        """
        if not token:
            password_reset_completions_counter.labels(outcome="invalid_token").inc()
            self._log_auth_event("PASSWORD_RESET_ATTEMPTED", False, None, ip_address, user_agent, failure_reason="Missing token")
            raise AuthenticationError("This reset link is invalid")

        token_hash = self._hash_reset_token(token)
        stmt = select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        reset_token = self.db.execute(stmt).scalar_one_or_none()

        if not reset_token:
            password_reset_completions_counter.labels(outcome="invalid_token").inc()
            self._log_auth_event("PASSWORD_RESET_ATTEMPTED", False, None, ip_address, user_agent, failure_reason="Invalid token hash")
            raise AuthenticationError("This reset link is invalid")

        if not hmac.compare_digest(reset_token.token_hash, token_hash):
            password_reset_completions_counter.labels(outcome="invalid_token").inc()
            self._log_auth_event("PASSWORD_RESET_ATTEMPTED", False, reset_token.user_email, ip_address, user_agent, failure_reason="Token hash mismatch")
            raise AuthenticationError("This reset link is invalid")

        if reset_token.is_used():
            password_reset_completions_counter.labels(outcome="used_token").inc()
            self._log_auth_event("PASSWORD_RESET_ATTEMPTED", False, reset_token.user_email, ip_address, user_agent, failure_reason="Token already used")
            raise AuthenticationError("This reset link has already been used")

        if reset_token.is_expired():
            password_reset_completions_counter.labels(outcome="expired_token").inc()
            self._log_auth_event("PASSWORD_RESET_TOKEN_EXPIRED", False, reset_token.user_email, ip_address, user_agent, details={"token_hash": token_hash})
            self._log_auth_event("PASSWORD_RESET_ATTEMPTED", False, reset_token.user_email, ip_address, user_agent, failure_reason="Token expired")
            raise AuthenticationError("This reset link has expired")

        self._log_auth_event("PASSWORD_RESET_ATTEMPTED", True, reset_token.user_email, ip_address, user_agent)
        return reset_token

    async def reset_password_with_token(self, token: str, new_password: str, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> bool:
        """Complete password reset using a validated one-time token.

        Args:
            token: Plaintext password reset token.
            new_password: New password value.
            ip_address: Source IP address.
            user_agent: Source user agent string.

        Returns:
            bool: True when password reset completed successfully.

        Raises:
            AuthenticationError: If token or associated user is invalid.
            PasswordValidationError: If new password violates policy or reuse checks.
        """
        reset_token = await self.validate_password_reset_token(token, ip_address=ip_address, user_agent=user_agent)
        # Use _fetch_user_from_db to get a session-attached object — mutations
        # (password_hash, password_changed_at, failed_login_attempts) must be
        # tracked by self.db so self.db.commit() is durable.  Also ensures the
        # real password_hash is present for the reuse check (cached objects store "").
        user = self._fetch_user_from_db(reset_token.user_email)
        if not user or not user.is_active:
            password_reset_completions_counter.labels(outcome="invalid_user").inc()
            raise AuthenticationError("This reset link is invalid")

        if is_passwordless_user(user):
            reset_token.used_at = utc_now()
            self.db.commit()
            password_reset_completions_counter.labels(outcome="invalid_user").inc()
            raise AuthenticationError("This reset link is invalid")

        current_password_hash = cast(str, user.password_hash)

        self.validate_password(new_password, user.email, user.is_admin)

        # Check password history (prevents reuse of last N passwords and current password)
        try:
            # First-Party
            from mcpgateway.services.password_policy_service import PasswordPolicyError, PasswordPolicyService  # pylint: disable=import-outside-toplevel

            policy_service = PasswordPolicyService(self.db, self.password_service)
            history_count = getattr(settings, "password_history_count", 5)
            await policy_service.check_password_history(user.email, new_password, history_count, current_password_hash)
        except ImportError:
            # Fallback to simple current password check
            if getattr(settings, "password_prevent_reuse", True) and await self.password_service.verify_password_async(new_password, current_password_hash):
                password_reset_completions_counter.labels(outcome="reused_password").inc()
                raise PasswordValidationError("New password must be different from current password")
        except PasswordPolicyError as e:
            password_reset_completions_counter.labels(outcome="reused_password").inc()
            raise PasswordValidationError(str(e)) from e
        except Exception as e:
            logger.error("Password history check failed unexpectedly: %s", e)
            raise PasswordValidationError("Unable to verify password history. Please try again.") from e

        now = utc_now()

        # Save old password to history before updating
        try:
            # First-Party
            from mcpgateway.services.password_policy_service import PasswordPolicyService  # pylint: disable=import-outside-toplevel

            policy_service = PasswordPolicyService(self.db, self.password_service)
            await policy_service.save_password_to_history(user.email, current_password_hash)
        except Exception as history_error:
            logger.warning("Failed to save password to history for %s: %s", SecurityValidator.sanitize_log_message(user.email), history_error)

        user.password_hash = await self.password_service.hash_password_async(new_password)
        user.password_change_required = False
        user.password_changed_at = now
        user.failed_login_attempts = 0
        user.locked_until = None

        reset_token.used_at = now
        outstanding_stmt = select(PasswordResetToken).where(PasswordResetToken.user_email == user.email).where(PasswordResetToken.id != reset_token.id).where(PasswordResetToken.used_at.is_(None))
        for outstanding in self.db.execute(outstanding_stmt).scalars().all():
            outstanding.used_at = now

        self.db.commit()

        await self._invalidate_user_sessions(user.email, "password_reset")

        email_sent = False
        try:
            email_sent = await self.email_notification_service.send_password_reset_confirmation_email(to_email=user.email, full_name=user.full_name)
        except Exception as exc:
            logger.warning("Failed to send password reset confirmation for %s: %s", user.email, exc)

        password_reset_completions_counter.labels(outcome="success").inc()
        self._log_auth_event(
            event_type="PASSWORD_RESET_COMPLETED",
            success=True,
            user_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"email_sent": email_sent},
        )
        return True

    async def unlock_user_account(self, email: str, unlocked_by: Optional[str] = None, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> EmailUser:
        """Clear lockout state for a user account.

        Args:
            email: User email to unlock.
            unlocked_by: Admin/user identifier who performed unlock.
            ip_address: Source IP address.
            user_agent: Source user agent string.

        Returns:
            EmailUser: Updated user record after unlock.

        Raises:
            ValueError: If the target user cannot be found.
        """
        normalized_email = email.lower().strip()
        # Fetch session-attached object — mutations must be tracked by self.db;
        # a cached detached object would silently discard the unlock.
        user = self._fetch_user_from_db(normalized_email)
        if not user:
            raise PublicValidationError(f"User {normalized_email} not found")

        user.failed_login_attempts = 0
        user.locked_until = None
        user.updated_at = utc_now()
        self.db.commit()
        await self._invalidate_user_auth_cache(normalized_email)
        self._log_auth_event(
            event_type="ACCOUNT_UNLOCKED",
            success=True,
            user_email=user.email,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"unlocked_by": unlocked_by},
        )
        return user

    async def change_password(self, email: str, old_password: Optional[str], new_password: str, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> bool:
        """Change a user's password.

        Args:
            email: User's email address
            old_password: Current password for verification
            new_password: New password to set
            ip_address: Client IP address for logging
            user_agent: Client user agent for logging

        Returns:
            bool: True if password changed successfully

        Raises:
            AuthenticationError: If old password is incorrect
            PasswordValidationError: If new password doesn't meet policy
            Exception: If database operation fails

        Examples:
            # success = await service.change_password(
            #     "user@example.com",
            #     "old_password",
            #     "new_secure_password"
            # )
            # success              # Returns: True
        """
        # Validate old password is provided
        if old_password is None:
            raise AuthenticationError("Current password is required")

        normalized_email = email.lower().strip()

        # First authenticate with old password
        user = await self.authenticate_user(normalized_email, old_password, ip_address, user_agent)
        if not user:
            raise AuthenticationError("Current password is incorrect")

        current_password_hash = cast(str, user.password_hash)

        # Validate new password
        self.validate_password(new_password, normalized_email, user.is_admin)

        # Check password history (prevents reuse of last N passwords and current password)
        try:
            # First-Party
            from mcpgateway.services.password_policy_service import PasswordPolicyError, PasswordPolicyService  # pylint: disable=import-outside-toplevel

            policy_service = PasswordPolicyService(self.db, self.password_service)
            history_count = getattr(settings, "password_history_count", 5)
            await policy_service.check_password_history(normalized_email, new_password, history_count, current_password_hash)
        except ImportError:
            # Fallback to simple current password check
            if getattr(settings, "password_prevent_reuse", True) and await self.password_service.verify_password_async(new_password, current_password_hash):
                raise PasswordValidationError("New password must be different from current password")
        except PasswordPolicyError as e:
            # Wrap PasswordPolicyError in PasswordValidationError for consistency
            raise PasswordValidationError(str(e)) from e
        except Exception as e:
            # Fail closed: if history check fails, reject the password change
            logger.error("Password history check failed unexpectedly: %s", e)
            raise PasswordValidationError("Unable to verify password history. Please try again.") from e

        success = False
        try:
            # Hash new password and update
            new_password_hash = await self.password_service.hash_password_async(new_password)

            # Save old password to history before updating
            try:
                # First-Party
                from mcpgateway.services.password_policy_service import PasswordPolicyService  # pylint: disable=import-outside-toplevel

                policy_service = PasswordPolicyService(self.db, self.password_service)
                await policy_service.save_password_to_history(normalized_email, current_password_hash)
            except Exception as history_error:
                logger.warning("Failed to save password to history for %s: %s", SecurityValidator.sanitize_log_message(normalized_email), history_error)
                # Continue with password change even if history save fails

            user.password_hash = new_password_hash
            # Clear the flag that requires the user to change password
            user.password_change_required = False
            # Record the password change timestamp
            try:
                user.password_changed_at = utc_now()
            except Exception as exc:
                logger.debug("Failed to set password_changed_at for %s: %s", normalized_email, exc)

            self.db.commit()
            success = True
            await self._invalidate_user_sessions(normalized_email, "password_change")

            logger.info("Password changed successfully for %s", SecurityValidator.sanitize_log_message(normalized_email))

        except Exception as e:
            self.db.rollback()
            logger.error("Error changing password for %s: %s", SecurityValidator.sanitize_log_message(normalized_email), e)
            raise
        finally:
            # Log password change event
            password_event = EmailAuthEvent.create_password_change_event(user_email=normalized_email, success=success, ip_address=ip_address, user_agent=user_agent)
            self.db.add(password_event)
            self.db.commit()

        return success

    async def create_platform_admin(self, email: str, password: str, full_name: Optional[str] = None) -> EmailUser:
        """Create or update the platform administrator user.

        This method is used during system bootstrap to create the initial
        admin user from environment variables.

        Args:
            email: Admin email address
            password: Admin password
            full_name: Admin full name

        Returns:
            EmailUser: The admin user

        Examples:
            # admin = await service.create_platform_admin(
            #     "admin@example.com",
            #     "admin_password",
            #     "Platform Administrator"
            # )
            # admin.is_admin       # Returns: True
        """
        normalized_email = email.lower().strip()

        # Check if admin user already exists
        existing_admin = self._fetch_user_from_db(normalized_email)

        if existing_admin:
            # Update existing admin if password or name changed
            if full_name and existing_admin.full_name != full_name:
                existing_admin.full_name = full_name

            # Check if password needs update (verify current password first)
            if is_passwordless_user(existing_admin):
                logger.info("Skipping platform admin password synchronization for passwordless user %s", SecurityValidator.sanitize_log_message(normalized_email))
            else:
                current_password_hash = existing_admin.password_hash
                if current_password_hash is None or not await self.password_service.verify_password_async(password, current_password_hash):
                    existing_admin.password_hash = await self.password_service.hash_password_async(password)
                    try:
                        existing_admin.password_changed_at = utc_now()
                    except Exception as exc:
                        logger.debug("Failed to set password_changed_at for existing admin %s: %s", normalized_email, exc)

            # Ensure admin status
            existing_admin.is_admin = True
            existing_admin.is_active = True

            # Synchronize platform_admin RBAC role with is_admin flag
            # This ensures atomicity: when setting is_admin=True, also assign the platform_admin role
            try:
                platform_admin_role = await self.role_service.get_role_by_name("platform_admin", "global")
                if platform_admin_role:
                    # Check if role assignment already exists
                    existing_assignment = await self.role_service.get_user_role_assignment(user_email=normalized_email, role_id=platform_admin_role.id, scope="global", scope_id=None)

                    if not existing_assignment or not existing_assignment.is_active:
                        await self.role_service.assign_role_to_user(user_email=normalized_email, role_id=platform_admin_role.id, scope="global", scope_id=None, granted_by=normalized_email)
                        logger.info("Assigned platform_admin role to %s during create_platform_admin()", SecurityValidator.sanitize_log_message(normalized_email))
                    else:
                        logger.debug("User %s already has active platform_admin role", SecurityValidator.sanitize_log_message(normalized_email))
                else:
                    logger.warning(
                        "platform_admin role not found. User %s updated with is_admin=True but without platform_admin role assignment.", SecurityValidator.sanitize_log_message(normalized_email)
                    )
            except Exception as role_error:
                logger.error(
                    "Failed to assign platform_admin role to %s: %s. User updated with is_admin=True but role assignment failed.",
                    SecurityValidator.sanitize_log_message(normalized_email),
                    SecurityValidator.sanitize_log_message(str(role_error)),
                )
                # Rollback to clear any failed transaction state (e.g. PendingRollbackError
                # from a failed commit inside assign_role_to_user), then re-apply admin flags
                # so the subsequent commit can persist the admin user update.
                try:
                    self.db.rollback()
                    existing_admin.is_admin = True
                    existing_admin.is_active = True
                except Exception as rollback_error:  # nosec B110
                    logger.debug("Session rollback after role sync failure also failed: %s", rollback_error)
                # bootstrap_default_roles() will sync the role assignment later

            self.db.commit()
            logger.info("Updated platform admin user: %s", SecurityValidator.sanitize_log_message(normalized_email))
            return existing_admin

        # Create new admin user - skip password validation during bootstrap
        admin_user = await self.create_user(email=normalized_email, password=password, full_name=full_name, is_admin=True, auth_provider="local", skip_password_validation=True)

        logger.info("Created platform admin user: %s", SecurityValidator.sanitize_log_message(normalized_email))
        return admin_user

    async def update_last_login(self, email: str) -> None:
        """Update the last login timestamp for a user.

        Args:
            email: User's email address
        """
        user = await self.get_user_by_email(email)
        if user:
            user.reset_failed_attempts()  # This also updates last_login
            self.db.commit()

    @staticmethod
    def _escape_like(value: str) -> str:
        """Escape LIKE wildcards for prefix search.

        Args:
            value: Raw value to escape for LIKE matching.

        Returns:
            Escaped string safe for LIKE patterns.
        """
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def list_users(
        self,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        search: Optional[str] = None,
    ) -> UsersListResult:
        """List all users with cursor or page-based pagination support and optional search.

        This method supports both cursor-based (for API endpoints with large datasets)
        and page-based (for admin UI with page numbers) pagination, with optional
        search filtering by email or full name.

        Note: This method returns ORM objects and cannot be cached since callers
        depend on ORM attributes and methods (e.g., EmailUserResponse.from_email_user).

        Args:
            limit: Maximum number of users to return (for cursor-based pagination)
            cursor: Opaque cursor token for cursor-based pagination
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination
            search: Optional search term to filter by email or full name (case-insensitive)

        Returns:
            UsersListResult with data and optional pagination metadata.

        Examples:
            # Cursor-based pagination (for APIs)
            # result = await service.list_users(cursor=None, limit=50)
            # len(result.data) <= 50     # Returns: True

            # Page-based pagination (for admin UI)
            # result = await service.list_users(page=1, per_page=10)
            # result.data       # Returns: list of users
            # result.pagination # Returns: pagination metadata

            # Search users
            # users = await service.list_users(search="john", page=1, per_page=10)
            # All users with "john" in email or name
        """
        try:
            # Build base query with ordering by created_at, email for consistent pagination
            # Note: EmailUser uses email as primary key, not id
            query = select(EmailUser).order_by(desc(EmailUser.created_at), desc(EmailUser.email))

            # Apply search filter if provided (prefix search for better index usage)
            if search and search.strip():
                search_term = f"{self._escape_like(search.strip())}%"
                # NOTE: For large Postgres datasets, consider citext or functional indexes for case-insensitive search.
                query = query.where(
                    or_(
                        EmailUser.email.ilike(search_term, escape="\\"),
                        EmailUser.full_name.ilike(search_term, escape="\\"),
                    )
                )

            # Page-based pagination: use unified_paginate
            if page is not None:
                pag_result = await unified_paginate(
                    db=self.db,
                    query=query,
                    page=page,
                    per_page=per_page,
                    cursor=None,
                    limit=None,
                    base_url="/admin/users",
                    query_params={},
                )
                return UsersListResult(data=pag_result["data"], pagination=pag_result["pagination"], links=pag_result["links"])

            # Cursor-based pagination: custom implementation for EmailUser
            # EmailUser uses email as PK (not id), so we need custom cursor using (created_at, email)
            page_size = limit if limit and limit > 0 else settings.pagination_default_page_size
            if limit == 0:
                page_size = None  # No limit

            # Decode cursor and apply keyset filter if provided
            if cursor:
                try:
                    cursor_json = base64.urlsafe_b64decode(cursor.encode()).decode()
                    cursor_data = orjson.loads(cursor_json)
                    last_email = cursor_data.get("email")
                    created_str = cursor_data.get("created_at")
                    if last_email and created_str:
                        last_created = datetime.fromisoformat(created_str)
                        # Apply keyset filter (assumes DESC order on created_at, email)
                        query = query.where(
                            or_(
                                EmailUser.created_at < last_created,
                                and_(EmailUser.created_at == last_created, EmailUser.email < last_email),
                            )
                        )
                except (ValueError, TypeError) as e:
                    logger.warning("Invalid cursor for user pagination, ignoring: %s", e)

            # Fetch page_size + 1 to determine if there are more results
            if page_size is not None:
                query = query.limit(page_size + 1)
            result = self.db.execute(query)
            users = list(result.scalars().all())

            if page_size is None:
                return UsersListResult(data=users, next_cursor=None)

            # Check if there are more results
            has_more = len(users) > page_size
            if has_more:
                users = users[:page_size]

            # Generate next cursor using (created_at, email) for EmailUser
            next_cursor = None
            if has_more and users:
                last_user = users[-1]
                cursor_data = {
                    "created_at": last_user.created_at.isoformat() if last_user.created_at else None,
                    "email": last_user.email,
                }
                next_cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

            return UsersListResult(data=users, next_cursor=next_cursor)

        except Exception as e:
            logger.error("Error listing users: %s", e)
            # Return appropriate empty response based on pagination mode
            if page is not None:
                fallback_per_page = per_page or 50
                return UsersListResult(
                    data=[],
                    pagination=PaginationMeta(page=page, per_page=fallback_per_page, total_items=0, total_pages=0, has_next=False, has_prev=False),
                    links=PaginationLinks(  # pylint: disable=kwarg-superseded-by-positional-arg
                        self=f"/admin/users?page=1&per_page={fallback_per_page}",
                        first=f"/admin/users?page=1&per_page={fallback_per_page}",
                        last=f"/admin/users?page=1&per_page={fallback_per_page}",
                    ),
                )

            if cursor is not None:
                return UsersListResult(data=[], next_cursor=None)

            return UsersListResult(data=[])

    async def list_users_not_in_team(
        self,
        team_id: str,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        page: Optional[int] = None,
        per_page: Optional[int] = None,
        search: Optional[str] = None,
    ) -> UsersListResult:
        """List users who are NOT members of the specified team with cursor or page-based pagination.

        Uses a NOT IN subquery to efficiently exclude team members.

        Args:
            team_id: ID of the team to exclude members from
            cursor: Opaque cursor token for cursor-based pagination
            limit: Maximum number of users to return (for cursor-based, default: 50)
            page: Page number for page-based pagination (1-indexed). Mutually exclusive with cursor.
            per_page: Items per page for page-based pagination (default: 30)
            search: Optional search term to filter by email or full name

        Returns:
            UsersListResult with data and either cursor or pagination metadata

        Examples:
            # Page-based (admin UI)
            # result = await service.list_users_not_in_team("team-123", page=1, per_page=30)
            # result.pagination # Returns: pagination metadata

            # Cursor-based (API)
            # result = await service.list_users_not_in_team("team-123", cursor=None, limit=50)
            # result.next_cursor # Returns: next cursor token
        """
        try:
            # Build base query
            query = select(EmailUser)

            # Apply search filter if provided
            if search and search.strip():
                search_term = f"{self._escape_like(search.strip())}%"
                query = query.where(
                    or_(
                        EmailUser.email.ilike(search_term, escape="\\"),
                        EmailUser.full_name.ilike(search_term, escape="\\"),
                    )
                )

            # Exclude team members using NOT IN subquery
            member_emails_subquery = select(EmailTeamMember.user_email).where(EmailTeamMember.team_id == team_id, EmailTeamMember.is_active.is_(True))
            query = query.where(EmailUser.is_active.is_(True), ~EmailUser.email.in_(member_emails_subquery))

            # PAGE-BASED PAGINATION (Admin UI) - use unified_paginate
            if page is not None:
                query = query.order_by(EmailUser.full_name, EmailUser.email)
                pag_result = await unified_paginate(
                    db=self.db,
                    query=query,
                    page=page,
                    per_page=per_page or 30,
                    cursor=None,
                    limit=None,
                    base_url=f"/admin/teams/{team_id}/non-members",
                    query_params={},
                )
                return UsersListResult(data=pag_result["data"], pagination=pag_result["pagination"], links=pag_result["links"])

            # CURSOR-BASED PAGINATION - custom implementation using (created_at, email)
            # unified_paginate uses (created_at, id) but EmailUser uses email as PK
            query = query.order_by(desc(EmailUser.created_at), desc(EmailUser.email))

            # Decode cursor and apply keyset filter
            if cursor:
                try:
                    cursor_json = base64.urlsafe_b64decode(cursor.encode()).decode()
                    cursor_data = orjson.loads(cursor_json)
                    last_email = cursor_data.get("email")
                    created_str = cursor_data.get("created_at")
                    if last_email and created_str:
                        last_created = datetime.fromisoformat(created_str)
                        # Keyset filter: (created_at < last) OR (created_at = last AND email < last_email)
                        query = query.where(
                            or_(
                                EmailUser.created_at < last_created,
                                and_(EmailUser.created_at == last_created, EmailUser.email < last_email),
                            )
                        )
                except (ValueError, TypeError) as e:
                    logger.warning("Invalid cursor for non-members list, ignoring: %s", e)

            # Fetch limit + 1 to check for more results
            page_size = limit or 50
            query = query.limit(page_size + 1)
            users = list(self.db.execute(query).scalars().all())

            # Check if there are more results
            has_more = len(users) > page_size
            if has_more:
                users = users[:page_size]

            # Generate next cursor using (created_at, email)
            next_cursor = None
            if has_more and users:
                last_user = users[-1]
                cursor_data = {
                    "created_at": last_user.created_at.isoformat() if last_user.created_at else None,
                    "email": last_user.email,
                }
                next_cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

            self.db.commit()
            return UsersListResult(data=users, next_cursor=next_cursor)

        except Exception as e:
            logger.error("Error listing non-members for team %s: %s", SecurityValidator.sanitize_log_message(team_id), e)

            # Return appropriate empty response based on mode
            if page is not None:
                return UsersListResult(
                    data=[],
                    pagination=PaginationMeta(page=page, per_page=per_page or 30, total_items=0, total_pages=0, has_next=False, has_prev=False),
                    links=PaginationLinks(  # pylint: disable=kwarg-superseded-by-positional-arg
                        self=f"/admin/teams/{team_id}/non-members?page=1&per_page={per_page or 30}",
                        first=f"/admin/teams/{team_id}/non-members?page=1&per_page={per_page or 30}",
                        last=f"/admin/teams/{team_id}/non-members?page=1&per_page={per_page or 30}",
                    ),
                )

            return UsersListResult(data=[], next_cursor=None)

    async def get_all_users(self) -> list[EmailUser]:
        """Get all users without pagination.

        .. deprecated:: 1.0
            Use :meth:`list_users` with proper pagination instead.
            This method has a hardcoded limit of 10,000 users and will not return
            more than that. For production systems with many users, use paginated
            access with search/filtering.

        Returns:
            List of up to 10,000 EmailUser objects

        Raises:
            ValueError: If total users exceed 10,000

        Examples:
            # users = await service.get_all_users()
            # isinstance(users, list)  # Returns: True

        Warning:
            This method is deprecated and will be removed in a future version.
            Use list_users() with pagination instead:

            # For small datasets
            users = await service.list_users(page=1, per_page=1000).data

            # For searching
            users = await service.list_users(search="john", page=1, per_page=10).data
        """
        if not self.__class__.get_all_users_deprecated_warned:
            warnings.warn(
                "get_all_users() is deprecated and limited to 10,000 users. " + "Use list_users() with pagination instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            self.__class__.get_all_users_deprecated_warned = True

        total_users = await self.count_users()
        if total_users > _GET_ALL_USERS_LIMIT:
            raise PublicValidationError("get_all_users() supports up to 10,000 users. Use list_users() pagination instead.")

        result = await self.list_users(limit=_GET_ALL_USERS_LIMIT)
        return result.data  # Large limit to get all users

    async def count_users(self) -> int:
        """Count total number of users.

        Returns:
            int: Total user count
        """
        try:
            stmt = select(func.count(EmailUser.email))  # pylint: disable=not-callable
            count = self.db.execute(stmt).scalar() or 0
            return count
        except Exception as e:
            logger.error("Error counting users: %s", e)
            return 0

    async def get_auth_events(self, email: Optional[str] = None, limit: int = 100, offset: int = 0) -> list[EmailAuthEvent]:
        """Get authentication events for auditing.

        Args:
            email: Filter by specific user email (optional)
            limit: Maximum number of events to return
            offset: Number of events to skip

        Returns:
            List of EmailAuthEvent objects
        """
        try:
            stmt = select(EmailAuthEvent)
            if email:
                stmt = stmt.where(EmailAuthEvent.user_email == email)
            stmt = stmt.order_by(EmailAuthEvent.timestamp.desc()).offset(offset).limit(limit)

            result = self.db.execute(stmt)
            events = list(result.scalars().all())
            return events
        except Exception as e:
            logger.error("Error getting auth events: %s", e)
            return []

    async def update_user(
        self,
        email: str,
        full_name: Optional[str] = None,
        is_admin: Optional[bool] = None,
        is_active: Optional[bool] = None,
        email_verified: Optional[bool] = None,
        password_change_required: Optional[bool] = None,
        password: Optional[str] = None,
        admin_origin_source: Optional[str] = None,
        requesting_user_email: Optional[str] = None,
    ) -> EmailUser:
        """Update user information.

        Args:
            email: User's email address (primary key)
            full_name: New full name (optional)
            is_admin: New admin status (optional)
            is_active: New active status (optional)
            email_verified: Set email verification status (optional)
            password_change_required: Whether user must change password on next login (optional)
            password: New password (optional, will be hashed)
            admin_origin_source: Source of admin change for tracking (e.g. "api", "ui"). Callers should pass explicitly.
            requesting_user_email: Email of the authenticated user making the change. Required when changing admin status or deactivating an active admin.

        Returns:
            EmailUser: Updated user object

        Raises:
            ValueError: If user doesn't exist, an admin targets their own account, requester identity is missing, or the change would remove the last active admin
            PasswordValidationError: If password doesn't meet policy
        """
        try:
            # Normalize email to match create_user() / get_user_by_email() behavior
            email = email.lower().strip()

            # Get existing user
            stmt = select(EmailUser).where(EmailUser.email == email)
            result = self.db.execute(stmt)
            user = result.scalar_one_or_none()

            if not user:
                raise PublicValidationError(f"User {email} not found")

            normalized_requester_email = requesting_user_email.lower().strip() if requesting_user_email else None

            admin_status_changes = is_admin is not None and is_admin != user.is_admin
            if admin_status_changes and not normalized_requester_email:
                raise PublicValidationError("Requesting user email is required to change administrator privileges")

            # Admin protection guard. Peer-admin changes are allowed; self-removal and
            # removal of the last active admin are always denied.
            if user.is_admin and user.is_active:
                would_lose_admin = (is_admin is not None and not is_admin) or (is_active is not None and not is_active)
                if would_lose_admin:
                    if not normalized_requester_email:
                        raise PublicValidationError("Requesting user email is required to demote or deactivate an admin user")
                    if normalized_requester_email == email:
                        raise PublicValidationError("Administrators cannot demote or deactivate their own account")
                    if await self.is_last_active_admin(email):
                        raise PublicValidationError("Cannot demote or deactivate the last remaining active admin user")

            if is_passwordless_user(user):
                if password is not None:
                    raise PasswordValidationError("Local password updates are not allowed for passwordless users")
                if password_change_required is True:
                    raise PasswordValidationError("Password change cannot be required for passwordless users")

            # Update fields if provided
            if full_name is not None:
                user.full_name = full_name

            if email_verified is not None:
                user.email_verified_at = utc_now() if email_verified else None

            if is_admin is not None:
                # Track admin_origin when status actually changes
                if is_admin != user.is_admin:
                    # Validated before mutation. Keep grant attribution tied to authenticated actor.
                    role_granter = normalized_requester_email
                    if role_granter is None:  # Defensive guard for future refactors.
                        raise PublicValidationError("Requesting user email is required to change administrator privileges")
                    user.is_admin = is_admin
                    user.admin_origin = admin_origin_source if is_admin else None

                    # Sync global role assignment with is_admin flag:
                    # Promotion: revoke default_user_role, assign default_admin_role
                    # Demotion: revoke default_admin_role, assign default_user_role
                    try:
                        admin_role_name = settings.default_admin_role
                        user_role_name = settings.default_user_role
                        admin_role = await self.role_service.get_role_by_name(admin_role_name, "global")
                        user_role = await self.role_service.get_role_by_name(user_role_name, "global")

                        if is_admin:
                            # Promotion: assign admin role, revoke user role
                            if admin_role:
                                existing = await self.role_service.get_user_role_assignment(user_email=email, role_id=admin_role.id, scope="global", scope_id=None)
                                if not existing or not existing.is_active:
                                    await self.role_service.assign_role_to_user(user_email=email, role_id=admin_role.id, scope="global", scope_id=None, granted_by=role_granter, commit=False)
                                    logger.info("Assigned %s role to %s", admin_role_name, SecurityValidator.sanitize_log_message(email))
                            else:
                                logger.warning("%s role not found, cannot assign to %s", admin_role_name, SecurityValidator.sanitize_log_message(email))

                            if user_role:
                                revoked = await self.role_service.revoke_role_from_user(user_email=email, role_id=user_role.id, scope="global", scope_id=None, commit=False)
                                if revoked:
                                    logger.info("Revoked %s role from %s", SecurityValidator.sanitize_log_message(user_role_name), SecurityValidator.sanitize_log_message(email))
                        else:
                            # Demotion: revoke admin role, assign user role
                            if not admin_role:
                                raise PublicValidationError(f"{admin_role_name} role not found; refusing unsafe administrator demotion")

                            existing_admin_assignment = await self.role_service.get_user_role_assignment(user_email=email, role_id=admin_role.id, scope="global", scope_id=None)
                            if existing_admin_assignment:
                                revoked = await self.role_service.revoke_role_from_user(user_email=email, role_id=admin_role.id, scope="global", scope_id=None, commit=False)
                                if not revoked:
                                    raise PublicValidationError(f"Failed to revoke {admin_role_name} role; refusing unsafe administrator demotion")
                                logger.info("Revoked %s role from %s", admin_role_name, SecurityValidator.sanitize_log_message(email))

                            if not user_role:
                                raise PublicValidationError(f"{user_role_name} role not found; refusing unsafe administrator demotion")

                            existing = await self.role_service.get_user_role_assignment(user_email=email, role_id=user_role.id, scope="global", scope_id=None)
                            if not existing or not existing.is_active:
                                await self.role_service.assign_role_to_user(user_email=email, role_id=user_role.id, scope="global", scope_id=None, granted_by=role_granter, commit=False)
                                logger.info("Assigned %s role to %s", SecurityValidator.sanitize_log_message(user_role_name), SecurityValidator.sanitize_log_message(email))

                    except Exception as e:
                        if not is_admin:
                            raise PublicValidationError("Administrator demotion failed because role synchronization did not complete") from e
                        logger.warning("Failed to sync global roles for %s: %s", SecurityValidator.sanitize_log_message(email), e)
                        # Don't fail user update if role sync fails

            if is_active is not None:
                user.is_active = is_active

            if password is not None:
                current_password_hash = cast(str, user.password_hash)

                self.validate_password(password, user.email, user.is_admin)

                # Check password history (prevents reuse of last N passwords and current password)
                try:
                    # First-Party
                    from mcpgateway.services.password_policy_service import PasswordPolicyError, PasswordPolicyService  # pylint: disable=import-outside-toplevel

                    policy_service = PasswordPolicyService(self.db, self.password_service)
                    history_count = getattr(settings, "password_history_count", 5)
                    await policy_service.check_password_history(user.email, password, history_count, current_password_hash)
                except ImportError:
                    # Fallback to simple current password check
                    if getattr(settings, "password_prevent_reuse", True) and await self.password_service.verify_password_async(password, current_password_hash):
                        raise PasswordValidationError("New password must be different from current password")
                except PasswordPolicyError as e:
                    raise PasswordValidationError(str(e)) from e
                except Exception as e:
                    logger.error("Password history check failed unexpectedly: %s", e)
                    raise PasswordValidationError("Unable to verify password history. Please try again.") from e

                # Save old password to history before updating
                try:
                    # First-Party
                    from mcpgateway.services.password_policy_service import PasswordPolicyService  # pylint: disable=import-outside-toplevel

                    policy_service = PasswordPolicyService(self.db, self.password_service)
                    await policy_service.save_password_to_history(user.email, current_password_hash)
                except Exception as history_error:
                    logger.warning("Failed to save password to history for %s: %s", SecurityValidator.sanitize_log_message(user.email), history_error)

                user.password_hash = await self.password_service.hash_password_async(password)
                # Only clear password_change_required if it wasn't explicitly set
                if password_change_required is None:
                    user.password_change_required = False
                user.password_changed_at = utc_now()

            # Set password_change_required after password processing to allow explicit override
            if password_change_required is not None:
                user.password_change_required = password_change_required

            user.updated_at = datetime.now(timezone.utc)

            self.db.commit()
            notify_dataplane()
            if password is not None:
                await self._invalidate_user_sessions(email, "admin_password_reset")
            else:
                await self._invalidate_user_auth_cache(email)

            return user

        except Exception as e:
            self.db.rollback()
            logger.error("Error updating user %s: %s", SecurityValidator.sanitize_log_message(email), e)
            raise

    async def activate_user(self, email: str) -> EmailUser:
        """Activate a user account.

        Args:
            email: User's email address

        Returns:
            EmailUser: Updated user object

        Raises:
            ValueError: If user doesn't exist
        """
        try:
            stmt = select(EmailUser).where(EmailUser.email == email)
            result = self.db.execute(stmt)
            user = result.scalar_one_or_none()

            if not user:
                raise PublicValidationError(f"User {email} not found")

            user.is_active = True
            user.updated_at = datetime.now(timezone.utc)

            self.db.commit()
            notify_dataplane()
            await self._invalidate_user_auth_cache(email)

            logger.info("User %s activated", SecurityValidator.sanitize_log_message(email))
            return user

        except Exception as e:
            self.db.rollback()
            logger.error("Error activating user %s: %s", SecurityValidator.sanitize_log_message(email), e)
            raise

    async def deactivate_user(self, email: str, requesting_user_email: Optional[str] = None) -> EmailUser:
        """Deactivate a user account.

        Args:
            email: User's email address
            requesting_user_email: Email of the authenticated user making the change. Required when deactivating an active admin.

        Returns:
            EmailUser: Updated user object

        Raises:
            ValueError: If user doesn't exist or the admin-removal policy rejects the change
        """
        return await self.update_user(email=email, is_active=False, requesting_user_email=requesting_user_email)

    async def delete_user(self, email: str) -> bool:
        """Delete a user account permanently.

        Args:
            email: User's email address

        Returns:
            bool: True if user was deleted

        Raises:
            ValueError: If user doesn't exist
            ValueError: If user owns teams that cannot be transferred
        """
        try:
            stmt = select(EmailUser).where(EmailUser.email == email)
            result = self.db.execute(stmt)
            user = result.scalar_one_or_none()

            if not user:
                raise PublicValidationError(f"User {email} not found")

            # Check if user owns any teams
            teams_owned_stmt = select(EmailTeam).where(EmailTeam.created_by == email)
            teams_owned = self.db.execute(teams_owned_stmt).scalars().all()

            if teams_owned:
                # For each team, try to transfer ownership to another owner
                for team in teams_owned:
                    # Find other team owners who can take ownership
                    potential_owners_stmt = (
                        select(EmailTeamMember)
                        .join(EmailUser, EmailUser.email == EmailTeamMember.user_email)
                        .where(
                            EmailTeamMember.team_id == team.id,
                            EmailTeamMember.user_email != email,
                            EmailTeamMember.role == "owner",
                            EmailTeamMember.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                            EmailUser.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                        )
                        .order_by(EmailTeamMember.user_email)
                    )

                    potential_owners = self.db.execute(potential_owners_stmt).scalars().all()

                    if potential_owners:
                        # Transfer ownership to the first available owner
                        new_owner = potential_owners[0]
                        team.created_by = new_owner.user_email
                        logger.info(
                            "Transferred team '%s' ownership from %s to %s", SecurityValidator.sanitize_log_message(team.name), SecurityValidator.sanitize_log_message(email), new_owner.user_email
                        )
                    else:
                        # No other owners available - check if it's a single-user team
                        all_members_stmt = select(EmailTeamMember).where(EmailTeamMember.team_id == team.id)
                        all_members = self.db.execute(all_members_stmt).scalars().all()

                        if len(all_members) == 1 and all_members[0].user_email == email:
                            # This is a single-user personal team - cascade delete it
                            logger.info("Deleting personal team '%s' (single member: %s)", SecurityValidator.sanitize_log_message(team.name), SecurityValidator.sanitize_log_message(email))
                            with self.db.begin_nested():
                                # Delete history records first: team_id FK has no ON DELETE CASCADE,
                                # so history must be removed before the team is deleted.
                                self.db.execute(delete(EmailTeamMemberHistory).where(EmailTeamMemberHistory.team_id == team.id))
                                # Delete team members via raw SQL.
                                self.db.execute(delete(EmailTeamMember).where(EmailTeamMember.team_id == team.id))
                                # Expire the members collection so the ORM cascade re-queries the DB
                                # (finding nothing) instead of re-deleting already-gone objects,
                                # which would raise StaleDataError at commit time.
                                self.db.expire(team, ["members"])
                                self.db.delete(team)
                        else:
                            # Multi-member team with no other owners - cannot delete user
                            raise PublicValidationError(f"Cannot delete user {email}: owns team '{team.name}' with {len(all_members)} members but no other owners to transfer ownership to")

            # ----------------------------------------------------------------
            # Transfer owned gateways to prevent orphaned resources
            # ----------------------------------------------------------------
            owned_gateways = self.db.execute(select(DbGateway).where(DbGateway.owner_email == email)).scalars().all()

            for gw in owned_gateways:
                new_owner_email: str | None = None

                # Team gateways: prefer another active team member
                if gw.visibility == "team" and gw.team_id:
                    alternate = (
                        self.db.execute(
                            select(EmailTeamMember)
                            .join(EmailUser, EmailUser.email == EmailTeamMember.user_email)
                            .where(
                                EmailTeamMember.team_id == gw.team_id,
                                EmailTeamMember.user_email != email,
                                EmailTeamMember.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                                EmailUser.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                            )
                            .order_by(EmailTeamMember.user_email)
                        )
                        .scalars()
                        .first()
                    )
                    if alternate:
                        new_owner_email = alternate.user_email

                # Fallback: active platform admin
                if not new_owner_email:
                    admin_email = (settings.platform_admin_email or "").strip()
                    if admin_email and admin_email != email:
                        admin_user = self.db.execute(
                            select(EmailUser).where(
                                EmailUser.email == admin_email,
                                EmailUser.is_active == True,  # noqa: E712  # pylint: disable=singleton-comparison
                            )
                        ).scalar_one_or_none()
                        if admin_user:
                            new_owner_email = admin_user.email

                if not new_owner_email:
                    raise PublicValidationError(f"Cannot delete user {email}: gateway {gw.id} would become orphaned and no fallback owner is available")

                # Transfer gateway ownership
                gw.owner_email = new_owner_email

                # Transfer linked tools, resources, and prompts
                for tool in gw.tools:
                    if tool.owner_email == email:
                        tool.owner_email = new_owner_email
                for resource in gw.resources:
                    if resource.owner_email == email:
                        resource.owner_email = new_owner_email
                for prompt in gw.prompts:
                    if prompt.owner_email == email:
                        prompt.owner_email = new_owner_email

                logger.info(
                    "Transferred gateway '%s' (%s) ownership from %s to %s",
                    SecurityValidator.sanitize_log_message(gw.name),
                    gw.id,
                    SecurityValidator.sanitize_log_message(email),
                    SecurityValidator.sanitize_log_message(new_owner_email),
                )

            # Delete all role assignments for the user
            try:
                await self.role_service.delete_all_user_roles(email)
            except Exception as e:
                logger.warning("Failed to delete role assignments for %s: %s", SecurityValidator.sanitize_log_message(email), e)

            # Reassign non-null audit FKs to another user so deleting this user does not
            # break referential integrity for historical records.
            replacement_row = self.db.query(EmailUser.email).filter(EmailUser.email != email).order_by(EmailUser.is_admin.desc(), EmailUser.created_at.asc()).first()
            replacement_email = replacement_row[0] if replacement_row else None

            if replacement_email:
                self.db.query(EmailTeamInvitation).filter(EmailTeamInvitation.invited_by == email).update({EmailTeamInvitation.invited_by: replacement_email}, synchronize_session=False)
                self.db.query(Role).filter(Role.created_by == email).update({Role.created_by: replacement_email}, synchronize_session=False)
                self.db.query(UserRole).filter(UserRole.granted_by == email).update({UserRole.granted_by: replacement_email}, synchronize_session=False)
                self.db.query(TokenRevocation).filter(TokenRevocation.revoked_by == email).update({TokenRevocation.revoked_by: replacement_email}, synchronize_session=False)

            # Nullify nullable actor references.
            self.db.query(EmailTeamMember).filter(EmailTeamMember.invited_by == email).update({EmailTeamMember.invited_by: None}, synchronize_session=False)
            self.db.query(EmailTeamMemberHistory).filter(EmailTeamMemberHistory.action_by == email).update({EmailTeamMemberHistory.action_by: None}, synchronize_session=False)
            self.db.query(EmailTeamJoinRequest).filter(EmailTeamJoinRequest.reviewed_by == email).update({EmailTeamJoinRequest.reviewed_by: None}, synchronize_session=False)
            self.db.query(PendingUserApproval).filter(PendingUserApproval.approved_by == email).update({PendingUserApproval.approved_by: None}, synchronize_session=False)
            self.db.query(SSOAuthSession).filter(SSOAuthSession.user_email == email).update({SSOAuthSession.user_email: None}, synchronize_session=False)

            # Remove user from all team memberships BEFORE deleting teams
            # This prevents FK constraint issues when teams are deleted
            team_members_stmt = delete(EmailTeamMember).where(EmailTeamMember.user_email == email)
            self.db.execute(team_members_stmt)

            # Remove rows where this user is the primary subject.
            self.db.query(EmailTeamJoinRequest).filter(EmailTeamJoinRequest.user_email == email).delete(synchronize_session=False)

            # Delete related auth events
            auth_events_stmt = delete(EmailAuthEvent).where(EmailAuthEvent.user_email == email)
            self.db.execute(auth_events_stmt)

            # Delete the user
            self.db.delete(user)
            self.db.commit()
            notify_dataplane()

            await self._invalidate_deleted_user_auth_caches(email)

            logger.info("User %s deleted permanently", SecurityValidator.sanitize_log_message(email))
            return True

        except IntegrityError as e:
            self.db.rollback()
            logger.error("FK constraint violation deleting user %s: %s", SecurityValidator.sanitize_log_message(email), str(e))
            raise PublicValidationError("Cannot delete user due to existing references") from e
        except Exception as e:
            self.db.rollback()
            logger.error("Error deleting user %s: %s", SecurityValidator.sanitize_log_message(email), e, exc_info=True)
            raise

    async def count_active_admin_users(self) -> int:
        """Count the number of active admin users.

        Returns:
            int: Number of active admin users
        """
        stmt = select(func.count(EmailUser.email)).where(EmailUser.is_admin.is_(True), EmailUser.is_active.is_(True))  # pylint: disable=not-callable
        result = self.db.execute(stmt)
        return result.scalar() or 0

    async def is_last_active_admin(self, email: str) -> bool:
        """Check if the given user is the last active admin.

        Args:
            email: User's email address

        Returns:
            bool: True if this user is the last active admin
        """
        # Lock every active admin row so concurrent demotion/deactivation requests
        # serialize before checking the last-admin invariant.
        normalized_email = email.lower().strip()
        stmt = select(EmailUser).where(EmailUser.is_admin.is_(True), EmailUser.is_active.is_(True)).with_for_update()
        result = self.db.execute(stmt)
        active_admins = result.scalars().all()
        return len(active_admins) == 1 and active_admins[0].email.lower().strip() == normalized_email
