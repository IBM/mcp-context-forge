# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_email_auth_basic.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Basic tests for Email Authentication Service functionality.
"""

# Standard
import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import meteorjson as orjson
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.auth_user_helpers import is_passwordless_user
from mcpgateway.db import (
    EmailAuthEvent,
    EmailTeam,
    EmailTeamInvitation,
    EmailTeamJoinRequest,
    EmailTeamMember,
    EmailTeamMemberHistory,
    EmailUser,
    Gateway,
    PasswordResetToken,
    PendingUserApproval,
    Role,
    SSOAuthSession,
    TokenRevocation,
    UserRole,
)
from mcpgateway.services.argon2_service import Argon2PasswordService
from mcpgateway.services.email_auth_service import _DUMMY_ARGON2_HASH, AuthenticationError, EmailAuthService, EmailValidationError, PasswordValidationError, UserExistsError


class TestEmailAuthBasic:
    """Basic test suite for Email Authentication Service."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def mock_password_service(self):
        """Create mock password service."""
        mock_service = MagicMock(spec=Argon2PasswordService)
        mock_service.hash_password.return_value = "hashed_password"
        mock_service.verify_password.return_value = True
        return mock_service

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    # =========================================================================
    # Email Validation Tests
    # =========================================================================

    def test_validate_email_success(self, service):
        """Test successful email validation."""
        valid_emails = [
            "test@example.com",
            "user.name@domain.org",
            "admin+tag@company.co.uk",
            "123@numbers.com",
        ]

        for email in valid_emails:
            # Should not raise any exception
            assert service.validate_email(email) is True

    def test_validate_email_invalid_format(self, service):
        """Test email validation with invalid formats."""
        invalid_emails = [
            "notanemail",
            "@example.com",
            "test@",
            "test.example.com",
            "test@.com",
            "",
            None,
        ]

        for email in invalid_emails:
            with pytest.raises(EmailValidationError):
                service.validate_email(email)

    def test_validate_email_too_long(self, service):
        """Test email validation with too long email."""
        long_email = "a" * 250 + "@example.com"  # Over 255 chars
        with pytest.raises(EmailValidationError, match="too long"):
            service.validate_email(long_email)

    # =========================================================================
    # Password Validation Tests
    # =========================================================================

    def test_validate_password_basic_success(self, service):
        """Test basic password validation success."""
        # Should not raise any exception with default settings
        service.validate_password("SecurePass4$x")
        service.validate_password("SimplePass4$")  # 8+ chars with requirements
        service.validate_password("VerylongPasswordString1!")

    def test_validate_password_empty(self, service):
        """Test password validation with empty password."""
        with pytest.raises(PasswordValidationError, match="Password is required"):
            service.validate_password("")

    def test_validate_password_none(self, service):
        """Test password validation with None password."""
        with pytest.raises(PasswordValidationError, match="Password is required"):
            service.validate_password(None)

    def test_validate_password_with_requirements(self, service):
        """Test password validation with comprehensive policy requirements."""
        # Valid password meeting all requirements (12+ chars, 3 of 4 types, no sequential)
        service.validate_password("SecurePass4$x!")

        # Invalid passwords - test complexity requirements (need 3 of 4 types)
        with pytest.raises(PasswordValidationError, match="at least 3"):
            service.validate_password("lowercaseonly!")  # only lowercase + special (2 types)

        with pytest.raises(PasswordValidationError, match="at least 3"):
            service.validate_password("UPPERCASEONLY!")  # only uppercase + special (2 types)

        with pytest.raises(PasswordValidationError, match="at least 3"):
            service.validate_password("PasswordOnly")  # only upper + lower (2 types)

        # Test minimum length requirement
        with pytest.raises(PasswordValidationError, match="12 characters"):
            service.validate_password("Short4$x")  # only 8 chars

    # =========================================================================
    # Service Initialization Tests
    # =========================================================================

    def test_service_initialization(self, mock_db):
        """Test service initialization."""
        service = EmailAuthService(mock_db)

        assert service.db == mock_db
        assert service.password_service is not None
        assert isinstance(service.password_service, Argon2PasswordService)

    def test_password_service_integration(self, service):
        """Test integration with password service."""
        # Test that the service has a password service
        assert hasattr(service, "password_service")
        assert hasattr(service.password_service, "hash_password")
        assert hasattr(service.password_service, "verify_password")

    # =========================================================================
    # Mock Database Integration Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_get_user_by_email_found(self, service, mock_db):
        """Test getting user by email when user exists."""
        # Mock database to return a user
        mock_user = MagicMock()
        mock_user.email = "test@example.com"

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        # Test the method
        result = await service.get_user_by_email("test@example.com")

        assert result == mock_user
        assert result.email == "test@example.com"
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_user_by_email_not_found(self, service, mock_db):
        """Test getting user by email when user doesn't exist."""
        # Mock database to return None
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        # Test the method
        result = await service.get_user_by_email("nonexistent@example.com")

        assert result is None
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_user_by_email_database_error(self, service, mock_db):
        """Test getting user by email with database error."""
        # Mock database to raise an exception
        mock_db.execute.side_effect = Exception("Database connection failed")

        # Test the method - should return None on error
        result = await service.get_user_by_email("test@example.com")

        assert result is None
        mock_db.execute.assert_called_once()

    # =========================================================================
    # Helper Method Tests
    # =========================================================================

    def test_normalize_email(self, service):
        """Test email normalization."""
        test_cases = [
            ("Test@Example.Com", "test@example.com"),
            ("USER+TAG@DOMAIN.ORG", "user+tag@domain.org"),
            ("simple@test.com", "simple@test.com"),
        ]

        for input_email, expected in test_cases:
            # Test via email validation which should normalize
            service.validate_email(input_email)
            # The normalization happens internally but we can't easily test it
            # without exposing the method or checking database calls
            assert True  # Just verify no exception was raised

    @pytest.mark.parametrize(
        ("admin_api_enabled", "expected_forgot_url", "expected_reset_url"),
        [
            (True, "https://gateway.example.com/root/admin/forgot-password", "https://gateway.example.com/root/admin/reset-password/tok%20en"),
            (False, "https://gateway.example.com/root/app/forgot-password", "https://gateway.example.com/root/app/reset-password/tok%20en"),
        ],
    )
    def test_build_password_reset_urls(self, service, admin_api_enabled, expected_forgot_url, expected_reset_url):
        """Unset React base uses Admin UI only when its routes are mounted."""
        with patch("mcpgateway.services.email_notification_service.settings") as mock_settings:
            mock_settings.ui_base_url = None
            mock_settings.app_domain = "https://gateway.example.com/"
            mock_settings.app_root_path = "/root/"
            mock_settings.mcpgateway_admin_api_enabled = admin_api_enabled

            forgot_url = service._build_forgot_password_url()
            reset_url = service._build_reset_password_url("tok en")

        assert forgot_url == expected_forgot_url
        assert reset_url == expected_reset_url

    def test_build_password_reset_urls_use_configured_ui_base(self, service):
        """Configured React base URL preserves its path prefix."""
        with patch("mcpgateway.services.email_notification_service.settings") as mock_settings:
            mock_settings.ui_base_url = "https://ui.example.com/contextforge/"

            forgot_url = service._build_forgot_password_url()
            reset_url = service._build_reset_password_url("tok/en")

        assert forgot_url == "https://ui.example.com/contextforge/app/forgot-password"
        assert reset_url == "https://ui.example.com/contextforge/app/reset-password/tok%2Fen"

    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type", "expected"),
        [
            ("hash", "argon2id", False),
            (None, "argon2id", True),
            ("hash", "none", True),
        ],
    )
    def test_is_passwordless_user_uses_explicit_credential_state(self, password_hash, password_hash_type, expected):
        """Passwordless detection fails closed for either passwordless signal."""
        user = SimpleNamespace(password_hash=password_hash, password_hash_type=password_hash_type)

        assert is_passwordless_user(user) is expected

    @pytest.mark.parametrize("user", [SimpleNamespace(password_hash="hash"), SimpleNamespace(password_hash_type="argon2id"), SimpleNamespace()])
    def test_is_passwordless_user_rejects_missing_credential_fields(self, user):
        """Objects with omitted credential material are not classified as passwordless."""
        with pytest.raises(TypeError, match="credential fields"):
            is_passwordless_user(user)

    def test_recent_password_reset_request_count(self, service, mock_db):
        """Count helper returns integer count from query scalar."""
        mock_db.execute.return_value.scalar.return_value = 3
        now = datetime.now(timezone.utc)
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_window_minutes = 15
            count = service._recent_password_reset_request_count("user@example.com", now)

        assert count == 3
        mock_db.execute.assert_called_once()

    # =========================================================================
    # Integration Test Patterns
    # =========================================================================

    def test_service_has_required_methods(self, service):
        """Test that service has all required methods."""
        required_methods = [
            "validate_email",
            "validate_password",
            "get_user_by_email",
            "create_user",
        ]

        for method_name in required_methods:
            assert hasattr(service, method_name)
            assert callable(getattr(service, method_name))

    def test_password_service_configuration(self, service):
        """Test password service is properly configured."""
        password_service = service.password_service

        # Test basic functionality exists
        assert hasattr(password_service, "hash_password")
        assert hasattr(password_service, "verify_password")

        # Test that it can hash a password (real functionality)
        test_password = "test_password_123"  # pragma: allowlist secret
        hashed = password_service.hash_password(test_password)

        assert hashed != test_password  # Should be different
        assert len(hashed) > 20  # Should be substantial length
        assert hashed.startswith("$argon2id$")  # Should use Argon2id

    def test_database_dependency_injection(self, mock_db):
        """Test that database session is properly injected."""
        service = EmailAuthService(mock_db)

        assert service.db is mock_db
        assert service.db is not None

    # =========================================================================
    # Error Handling Tests
    # =========================================================================

    def test_exception_types_available(self):
        """Test that all expected exception types are available."""
        exception_classes = [
            EmailValidationError,
            PasswordValidationError,
            UserExistsError,
            AuthenticationError,
        ]

        for exc_class in exception_classes:
            # Should be able to instantiate
            exc = exc_class("Test message")
            assert isinstance(exc, Exception)
            assert str(exc) == "Test message"

    def test_service_resilience(self, service):
        """Test service resilience to various inputs."""
        # Test with various edge case inputs that shouldn't crash
        edge_cases = [
            "",  # empty string
            " ",  # whitespace
            "   test@example.com   ",  # with whitespace
            "тест@example.com",  # unicode
        ]

        for case in edge_cases:
            try:
                service.validate_email(case)
            except EmailValidationError:
                # Expected for invalid cases
                pass
            except Exception as e:
                pytest.fail(f"Unexpected exception for input '{case}': {e}")

    # =========================================================================
    # Password Policy Tests with Different Settings
    # =========================================================================

    def test_validate_password_min_length(self, service):
        """Test password validation with minimum length requirement."""
        # New policy requires 12+ chars AND 3 of 4 complexity types
        # Should pass with 12+ chars and complexity
        service.validate_password("passwordLong4$")  # 14 chars, has lower+upper+number+special

        # Should fail with less than 12 chars
        with pytest.raises(PasswordValidationError, match="12 characters"):
            service.validate_password("Short4$x")  # only 8 chars

    def test_validate_password_complex_requirements(self, service):
        """Test password validation with comprehensive policy complexity requirements."""
        # Valid complex passwords (12+ chars, 3 of 4 types, no sequential)
        service.validate_password("ComplexPass4$xy")  # has all 4 types, no "123"
        service.validate_password("AnotherGood@Pass")  # 16 chars, has upper+lower+special (3 types)

    def test_validate_password_policy_disabled_returns_true(self, service):
        """Test password validation returns True when global password policy is disabled."""
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_policy_enabled = False
            # Even a weak password should be accepted when policy is disabled (non-empty is still required).
            assert service.validate_password("x") is True


class TestEmailAuthServiceUserManagement:
    """Tests for user management functionality."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def mock_password_service(self):
        """Create mock password service."""
        mock_service = MagicMock(spec=Argon2PasswordService)
        mock_service.hash_password.return_value = "hashed_password_123"
        mock_service.verify_password.return_value = True
        # Add async versions for use with asyncio.to_thread
        mock_service.hash_password_async = AsyncMock(return_value="hashed_password_123")
        mock_service.verify_password_async = AsyncMock(return_value=True)
        return mock_service

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.fixture
    def mock_user(self):
        """Create a mock user object."""
        user = MagicMock(spec=EmailUser)
        user.email = "test@example.com"
        user.password_hash = "existing_hash"
        user.password_hash_type = "argon2id"
        user.full_name = "Test User"
        user.is_admin = False
        user.is_active = True
        user.failed_login_attempts = 0
        user.account_locked_until = None
        user.is_account_locked.return_value = False
        user.increment_failed_attempts.return_value = False
        user.reset_failed_attempts = MagicMock()
        return user

    # =========================================================================
    # User Creation Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_create_user_success(self, service, mock_db, mock_password_service):
        """Test successful user creation."""
        # Patch the password service
        service.password_service = mock_password_service

        # Mock database operations
        mock_db.execute.return_value.scalar_one_or_none.return_value = None  # No existing user

        # Mock settings for personal team creation and password validation
        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False  # Disable for simplicity
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            # Need to also patch where validate_password imports settings
            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                # Create user
                result = await service.create_user(email="newuser@example.com", password="SecurePass4$x", full_name="New User", is_admin=False, auth_provider="local")  # pragma: allowlist secret

                # Verify user was added to database
                mock_db.add.assert_called()
                mock_db.commit.assert_called()
                mock_db.refresh.assert_called()

                # Verify password was hashed (async version is called via asyncio.to_thread)
                mock_password_service.hash_password_async.assert_called_once_with("SecurePass4$x")

    @pytest.mark.asyncio
    async def test_create_user_hashes_password_before_first_db_lookup(self, service, mock_db):
        """Password hashing happens before the first DB lookup to avoid idle transactions."""
        call_order = []

        async def _hash_password(password):
            call_order.append("hash")
            return "hashed-password"

        async def _get_user_by_email(_email):
            call_order.append("lookup")
            return None

        service.password_service.hash_password_async = AsyncMock(side_effect=_hash_password)
        service.get_user_by_email = AsyncMock(side_effect=_get_user_by_email)

        mock_role_svc = MagicMock()
        mock_role_svc.get_role_by_name = AsyncMock(return_value=None)
        mock_role_svc.assign_role_to_user = AsyncMock()

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.auto_create_personal_teams = False
                mock_settings.password_min_length = 8
                mock_settings.password_policy_enabled = False
                mock_settings.password_require_uppercase = False
                mock_settings.password_require_lowercase = False
                mock_settings.password_require_numbers = False
                mock_settings.password_require_special = False

                await service.create_user(email="ordered@example.com", password="SecurePass4$x")  # pragma: allowlist secret

        assert call_order[:2] == ["hash", "lookup"]
        assert isinstance(mock_db.add.call_args_list[0][0][0], EmailUser)
        assert mock_db.commit.call_count >= 1

    @pytest.mark.asyncio
    async def test_create_user_empty_password_skip_validation_uses_disabled_hash(self, service, mock_db, mock_password_service):
        """Empty bootstrap passwords use a non-loginable sentinel hash."""
        # First-Party
        from mcpgateway.auth_user_helpers import DISABLED_PASSWORD_HASH

        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        user = await service.create_user(
            email="service@example.com",
            password="",
            full_name="Service Account",
            skip_password_validation=True,
            skip_onboarding=True,
        )

        assert user.password_hash == DISABLED_PASSWORD_HASH
        assert user.password_hash_type == "argon2id"
        assert user.password_changed_at is not None
        mock_password_service.hash_password_async.assert_not_called()
        mock_db.add.assert_called_once_with(user)

    @pytest.mark.asyncio
    async def test_create_user_passwordless_rejects_non_empty_password(self, service, mock_db):
        """Passwordless creation cannot silently discard a supplied password."""
        with pytest.raises(ValueError, match="Password is not allowed"):
            await service.create_user(email="passwordless@example.com", password="SecurePass4$x", passwordless=True)  # pragma: allowlist secret

        mock_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_user_passwordless_rejects_password_change_required(self, service, mock_db):
        """Passwordless users cannot be created into a local password-change flow."""
        with pytest.raises(ValueError, match="Password change cannot be required"):
            await service.create_user(email="passwordless@example.com", password="", passwordless=True, password_change_required=True)

        mock_db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_user_email_verified_default_preserves_self_registration(self, service, mock_db, mock_password_service):
        """Without granted_by, create_user preserves the existing unverified default."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        user = await service.create_user(
            email="self-register@example.com",
            password="SecurePass4$x",  # pragma: allowlist secret
            skip_password_validation=True,
            skip_onboarding=True,
        )

        assert user.email_verified_at is None

    @pytest.mark.asyncio
    async def test_create_user_granted_by_still_marks_email_verified(self, service, mock_db, mock_password_service):
        """Admin-vouched users retain the existing verified behavior."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        user = await service.create_user(
            email="admin-created@example.com",
            password="SecurePass4$x",  # pragma: allowlist secret
            skip_password_validation=True,
            skip_onboarding=True,
            granted_by="admin@example.com",
        )

        assert user.email_verified_at is not None

    @pytest.mark.asyncio
    async def test_create_user_explicit_email_verified_false_wins_over_granted_by(self, service, mock_db, mock_password_service):
        """Explicit email_verified=False overrides the granted_by-derived default."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        user = await service.create_user(
            email="explicit-unverified@example.com",
            password="SecurePass4$x",  # pragma: allowlist secret
            skip_password_validation=True,
            skip_onboarding=True,
            granted_by="admin@example.com",
            email_verified=False,
        )

        assert user.email_verified_at is None

    @pytest.mark.asyncio
    async def test_create_user_admin_origin_defaults_to_api_for_admins(self, service, mock_db, mock_password_service):
        """Existing admin creation callers keep admin_origin='api' by default."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        user = await service.create_user(
            email="admin-origin@example.com",
            password="SecurePass4$x",  # pragma: allowlist secret
            is_admin=True,
            skip_password_validation=True,
            skip_onboarding=True,
        )

        assert user.admin_origin == "api"

    @pytest.mark.skip(reason="PersonalTeamService import happens inside method, complex to mock")
    @pytest.mark.asyncio
    async def test_create_user_with_personal_team(self, service, mock_db, mock_password_service):
        """Test user creation with personal team auto-creation."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = True
            mock_settings.password_min_length = 7  # SecurePass4$ is 7 chars
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.PersonalTeamService") as MockPersonalTeamService:
                mock_personal_team_service = MockPersonalTeamService.return_value
                mock_team = MagicMock()
                mock_team.name = "Personal Team"
                mock_personal_team_service.create_personal_team = AsyncMock(return_value=mock_team)

                result = await service.create_user(email="user@example.com", password="SecurePass4$", full_name="User Name")  # pragma: allowlist secret

                # Verify personal team service was called
                MockPersonalTeamService.assert_called_once_with(mock_db)
                mock_personal_team_service.create_personal_team.assert_called_once()

    @pytest.mark.skip(reason="PersonalTeamService import happens inside method, complex to mock")
    @pytest.mark.asyncio
    async def test_create_user_personal_team_failure(self, service, mock_db, mock_password_service):
        """Test user creation when personal team creation fails."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = True
            mock_settings.password_min_length = 7
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.PersonalTeamService") as MockPersonalTeamService:
                # Make personal team creation fail
                mock_personal_team_service = MockPersonalTeamService.return_value
                mock_personal_team_service.create_personal_team = AsyncMock(side_effect=Exception("Team creation failed"))

                # User creation should still succeed
                result = await service.create_user(email="user@example.com", password="SecurePass4$")  # pragma: allowlist secret

                # User should have been created despite team failure
                mock_db.add.assert_called()
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_already_exists(self, service, mock_db, mock_user):
        """Test creating user that already exists."""
        # Mock existing user
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with pytest.raises(UserExistsError, match="already exists"):
            await service.create_user(email="test@example.com", password="SecurePass4$x")  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_create_user_database_integrity_error(self, service, mock_db, mock_password_service):
        """Test user creation with database integrity error."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        # Make database add fail with IntegrityError
        mock_db.commit.side_effect = IntegrityError("Unique constraint", None, None)

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 7
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with pytest.raises(UserExistsError):
                await service.create_user(email="duplicate@example.com", password="SecurePass4$")  # pragma: allowlist secret

            # Verify rollback was called
            mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_unexpected_error(self, service, mock_db, mock_password_service):
        """Test user creation with unexpected database error."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        # Make database commit fail unexpectedly
        mock_db.commit.side_effect = Exception("Database connection lost")

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 7
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with pytest.raises(Exception, match="Database connection lost"):
                await service.create_user(email="user@example.com", password="SecurePass4$")  # pragma: allowlist secret

            # Verify rollback was called
            mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_with_is_active_true(self, service, mock_db, mock_password_service):
        """Test creating user with is_active=True (default behavior)."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                result = await service.create_user(
                    email="active@example.com",
                    password="SecurePass4$x",  # pragma: allowlist secret
                    full_name="Active User",
                    is_admin=False,
                    is_active=True,
                    auth_provider="local",  # pragma: allowlist secret
                )

                # Verify user was added with is_active=True
                mock_db.add.assert_called()
                # Get the first call to add() which should be the user
                first_add_call = mock_db.add.call_args_list[0][0][0]
                assert first_add_call.is_active is True
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_with_is_active_false(self, service, mock_db, mock_password_service):
        """Test creating inactive user with is_active=False."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                result = await service.create_user(
                    email="inactive@example.com",
                    password="SecurePass4$x",  # pragma: allowlist secret
                    full_name="Inactive User",
                    is_admin=False,
                    is_active=False,
                    auth_provider="local",
                )

                # Verify user was added with is_active=False
                mock_db.add.assert_called()
                # Get the first call to add() which should be the user
                first_add_call = mock_db.add.call_args_list[0][0][0]
                assert first_add_call.is_active is False
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_with_password_change_required_true(self, service, mock_db, mock_password_service):
        """Test creating user with password_change_required=True."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                result = await service.create_user(
                    email="pwchange@example.com",
                    password="TempSecurePass4$",  # pragma: allowlist secret
                    full_name="Password Change User",
                    is_admin=False,
                    password_change_required=True,
                    auth_provider="local",  # pragma: allowlist secret
                )

                # Verify user was added with password_change_required=True
                mock_db.add.assert_called()
                # Get the first call to add() which should be the user
                first_add_call = mock_db.add.call_args_list[0][0][0]
                assert first_add_call.password_change_required is True
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_with_password_change_required_false(self, service, mock_db, mock_password_service):
        """Test creating user with password_change_required=False (default)."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                result = await service.create_user(
                    email="nopwchange@example.com",
                    password="SecurePass4$x",  # pragma: allowlist secret
                    full_name="No Password Change User",
                    is_admin=False,
                    password_change_required=False,
                    auth_provider="local",  # pragma: allowlist secret
                )

                # Verify user was added with password_change_required=False
                mock_db.add.assert_called()
                # Get the first call to add() which should be the user
                first_add_call = mock_db.add.call_args_list[0][0][0]
                assert first_add_call.password_change_required is False
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_with_all_new_fields(self, service, mock_db, mock_password_service):
        """Test creating user with both is_active and password_change_required set."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.config.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            with patch("mcpgateway.services.email_auth_service.settings", mock_settings):
                result = await service.create_user(
                    email="combined@example.com",
                    password="TempSecurePass4$",  # pragma: allowlist secret
                    full_name="Combined Fields User",
                    is_admin=False,
                    is_active=False,
                    password_change_required=True,
                    auth_provider="local",  # pragma: allowlist secret
                )

                # Verify user was added with both fields set correctly
                mock_db.add.assert_called()
                # Get the first call to add() which should be the user
                first_add_call = mock_db.add.call_args_list[0][0][0]
                assert first_add_call.is_active is False
                assert first_add_call.password_change_required is True
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_user_email_normalization(self, service, mock_db, mock_password_service):
        """Test that email is normalized to lowercase during user creation."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 7
            mock_settings.password_policy_enabled = False
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            await service.create_user(
                email="  User@EXAMPLE.Com  ",  # Mixed case with whitespace
                password="SecurePass4$",  # pragma: allowlist secret
            )

            # Verify the email was normalized when checking for existing user
            called_stmt = mock_db.execute.call_args[0][0]
            # The actual SQL would have the normalized email
            assert mock_db.add.called

    # =========================================================================
    # Authentication Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_authenticate_user_success(self, service, mock_db, mock_user, mock_password_service):
        """Test successful authentication."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        result = await service.authenticate_user(email="test@example.com", password="correct_password", ip_address="192.168.1.1", user_agent="TestAgent/1.0")  # pragma: allowlist secret

        assert result == mock_user
        mock_user.reset_failed_attempts.assert_called_once()
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_authenticate_user_not_found(self, service, mock_db):
        """Test authentication when user doesn't exist."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        result = await service.authenticate_user(email="nonexistent@example.com", password="password")

        assert result is None
        # Should log auth event even for non-existent users
        assert mock_db.add.called

    @pytest.mark.asyncio
    async def test_authenticate_user_not_found_runs_dummy_verify_and_floor(self, service, mock_db, mock_password_service):
        """Not-found login path runs dummy password verify and timing floor."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        with patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock:
            result = await service.authenticate_user(email="nonexistent@example.com", password="password")

        assert result is None
        floor_mock.assert_awaited_once()
        mock_password_service.verify_password_async.assert_awaited_once()
        verify_args = mock_password_service.verify_password_async.await_args.args
        assert verify_args[0] == "password"
        assert isinstance(verify_args[1], str)
        assert verify_args[1].startswith("$argon2id$")

    @pytest.mark.asyncio
    async def test_authenticate_user_inactive(self, service, mock_db, mock_user, mock_password_service):
        """Inactive-user login path runs dummy verify and failed-login floor."""
        service.password_service = mock_password_service
        mock_user.is_active = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with (
            patch.object(service, "_verify_dummy_password_for_timing", new=AsyncMock()) as dummy_verify_mock,
            patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock,
        ):
            result = await service.authenticate_user(email="test@example.com", password="password")

        assert result is None
        dummy_verify_mock.assert_awaited_once_with("password")
        floor_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_authenticate_user_account_locked(self, service, mock_db, mock_user, mock_password_service):
        """Locked-account login path runs dummy verify and failed-login floor."""
        service.password_service = mock_password_service
        mock_user.is_account_locked.return_value = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with (
            patch.object(service, "_verify_dummy_password_for_timing", new=AsyncMock()) as dummy_verify_mock,
            patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock,
        ):
            result = await service.authenticate_user(email="test@example.com", password="password")

        assert result is None
        dummy_verify_mock.assert_awaited_once_with("password")
        floor_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_authenticate_user_wrong_password(self, service, mock_db, mock_user, mock_password_service):
        """Test authentication with wrong password."""
        service.password_service = mock_password_service
        mock_password_service.verify_password.return_value = False
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.max_failed_login_attempts = 5
            mock_settings.account_lockout_duration_minutes = 30

            result = await service.authenticate_user(email="test@example.com", password="wrong_password")  # pragma: allowlist secret

            assert result is None
            mock_user.increment_failed_attempts.assert_called_once_with(5, 30)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_authenticate_user_rejects_passwordless_without_verifier(self, service, mock_db, mock_user, mock_password_service, password_hash, password_hash_type):
        """Passwordless users cannot authenticate through local password flow."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        mock_user.password_hash = password_hash
        mock_user.password_hash_type = password_hash_type
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock:
            result = await service.authenticate_user(email="test@example.com", password="correct_password")  # pragma: allowlist secret

        assert result is None
        mock_password_service.verify_password_async.assert_awaited_once_with("correct_password", _DUMMY_ARGON2_HASH)
        mock_user.increment_failed_attempts.assert_not_called()
        mock_user.reset_failed_attempts.assert_not_called()
        floor_mock.assert_awaited_once()
        auth_event = mock_db.add.call_args.args[0]
        assert isinstance(auth_event, EmailAuthEvent)
        assert auth_event.failure_reason == "Local password authentication disabled"

    @pytest.mark.asyncio
    async def test_authenticate_user_wrong_password_applies_floor_without_dummy_verify(self, service, mock_db, mock_user, mock_password_service):
        """Wrong-password path applies timing floor and skips dummy hash verification."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with (
            patch("mcpgateway.services.email_auth_service.settings") as mock_settings,
            patch.object(service, "_verify_dummy_password_for_timing", new=AsyncMock()) as dummy_verify_mock,
            patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock,
        ):
            mock_settings.max_failed_login_attempts = 5
            mock_settings.account_lockout_duration_minutes = 30
            mock_settings.failed_login_min_response_ms = 0

            result = await service.authenticate_user(email="test@example.com", password="wrong_password")  # pragma: allowlist secret

        assert result is None
        dummy_verify_mock.assert_not_awaited()
        floor_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_apply_failed_login_floor_sleeps_for_remaining_duration(self, service):
        """Failed-login floor sleeps for remaining budget only."""
        with (
            patch("mcpgateway.services.email_auth_service.settings") as mock_settings,
            patch("mcpgateway.services.email_auth_service.time.monotonic", return_value=0.02),
            patch("mcpgateway.services.email_auth_service.asyncio.sleep", new=AsyncMock()) as sleep_mock,
        ):
            mock_settings.failed_login_min_response_ms = 120
            await service._apply_failed_login_floor(start_time=0.0)

        sleep_mock.assert_awaited_once()
        assert sleep_mock.await_args.args[0] == pytest.approx(0.1, abs=1e-6)

    @pytest.mark.asyncio
    async def test_verify_dummy_password_for_timing_swallows_verify_errors(self, service, mock_password_service):
        """Dummy-verify helper swallows password-service errors for timing hardening."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(side_effect=RuntimeError("verify failed"))

        with patch("mcpgateway.services.email_auth_service.logger") as mock_logger:
            await service._verify_dummy_password_for_timing("pw")

        mock_logger.debug.assert_called_once()

    @pytest.mark.asyncio
    async def test_authenticate_user_lockout_after_failures(self, service, mock_db, mock_user, mock_password_service):
        """Test account lockout after multiple failed attempts."""
        service.password_service = mock_password_service
        mock_password_service.verify_password.return_value = False
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_user.increment_failed_attempts.return_value = True  # Account gets locked
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.max_failed_login_attempts = 3
            mock_settings.account_lockout_duration_minutes = 15

            result = await service.authenticate_user(email="test@example.com", password="wrong_password")  # pragma: allowlist secret

            assert result is None
            mock_user.increment_failed_attempts.assert_called_once_with(3, 15)

    # =========================================================================
    # Admin Lockout Protection Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_authenticate_admin_skips_lockout_when_protected(self, service, mock_db, mock_user, mock_password_service):
        """Test that a protected admin bypasses account lockout."""
        service.password_service = mock_password_service
        mock_user.is_admin = True
        mock_user.is_account_locked.return_value = True
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.protect_all_admins = True

            result = await service.authenticate_user(email="admin@example.com", password="correct_password")  # pragma: allowlist secret

            assert result == mock_user
            mock_user.reset_failed_attempts.assert_called()

    @pytest.mark.asyncio
    async def test_authenticate_admin_increment_tracked_when_protected(self, service, mock_db, mock_user, mock_password_service):
        """Test that a protected admin's failed attempts ARE tracked (hardening) even though lockout bypass is preserved."""
        service.password_service = mock_password_service
        mock_user.is_admin = True
        mock_user.is_account_locked.return_value = False
        mock_user.increment_failed_attempts.return_value = False
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.protect_all_admins = True
            mock_settings.max_failed_login_attempts = 5
            mock_settings.account_lockout_duration_minutes = 30

            result = await service.authenticate_user(email="admin@example.com", password="wrong_password")  # pragma: allowlist secret

            assert result is None
            # Failed attempts are now always tracked for audit purposes
            mock_user.increment_failed_attempts.assert_called_once()

    @pytest.mark.asyncio
    async def test_authenticate_admin_still_locked_when_not_protected(self, service, mock_db, mock_user, mock_password_service):
        """Test that admin is still locked out when protect_all_admins is False."""
        service.password_service = mock_password_service
        mock_user.is_admin = True
        mock_user.is_account_locked.return_value = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.protect_all_admins = False

            result = await service.authenticate_user(email="admin@example.com", password="correct_password")  # pragma: allowlist secret

            assert result is None

    @pytest.mark.asyncio
    async def test_authenticate_non_admin_still_locked_when_protected(self, service, mock_db, mock_user, mock_password_service):
        """Test that non-admin users are still locked out even when protect_all_admins is True."""
        service.password_service = mock_password_service
        mock_user.is_admin = False
        mock_user.is_account_locked.return_value = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.protect_all_admins = True

            result = await service.authenticate_user(email="test@example.com", password="correct_password")  # pragma: allowlist secret

            assert result is None

    # =========================================================================
    # Password Reset Flow Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_request_password_reset_rate_limited(self, service):
        """Test forgot-password rate limiting."""
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 1
            mock_settings.password_reset_min_response_ms = 0
            mock_settings.password_reset_rate_window_minutes = 15

            with patch.object(service, "_recent_password_reset_request_count", return_value=1):
                result = await service.request_password_reset(email="user@example.com")

        assert result.rate_limited is True
        assert result.email_sent is False

    @pytest.mark.asyncio
    async def test_request_password_reset_existing_user_creates_token(self, service, mock_db):
        """Test forgot-password request creates token for active user."""
        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.full_name = "User Test"
        user.is_active = True
        user.password_hash = "old_hash"
        user.password_hash_type = "argon2id"

        existing_result = MagicMock()
        existing_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = existing_result

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 5
            mock_settings.password_reset_min_response_ms = 0
            mock_settings.password_reset_rate_window_minutes = 15
            mock_settings.password_reset_token_expiry_minutes = 60
            mock_settings.app_domain = "http://localhost:4444"
            mock_settings.app_root_path = ""

            with patch.object(service, "_recent_password_reset_request_count", return_value=0):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service.email_notification_service, "send_password_reset_email", new=AsyncMock(return_value=True)):
                        result = await service.request_password_reset(email="user@example.com")

        assert result.rate_limited is False
        assert result.email_sent is True
        added_types = [type(call.args[0]) for call in mock_db.add.call_args_list]
        assert PasswordResetToken in added_types

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_request_password_reset_passwordless_user_skips_token_and_email(self, service, mock_db, password_hash, password_hash_type):
        """Forgot-password remains generic but does not issue local reset credentials."""
        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.full_name = "User Test"
        user.is_active = True
        user.password_hash = password_hash
        user.password_hash_type = password_hash_type

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 5
            mock_settings.password_reset_min_response_ms = 0
            mock_settings.password_reset_rate_window_minutes = 15

            with patch.object(service, "_recent_password_reset_request_count", return_value=0):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service.email_notification_service, "send_password_reset_email", new=AsyncMock()) as send_email_mock:
                        result = await service.request_password_reset(email="user@example.com")

        assert result.rate_limited is False
        assert result.email_sent is False
        send_email_mock.assert_not_awaited()
        added_types = [type(call.args[0]) for call in mock_db.add.call_args_list]
        assert PasswordResetToken not in added_types

    @pytest.mark.asyncio
    async def test_authenticate_user_lockout_notification_failure_is_non_fatal(self, service, mock_db, mock_password_service):
        """Lockout email failures do not interrupt authentication flow."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.full_name = "Locked User"
        user.is_admin = False
        user.is_active = True
        user.is_account_locked.return_value = False
        user.increment_failed_attempts.return_value = True
        user.locked_until = datetime.now(timezone.utc) + timedelta(minutes=10)

        mock_db.execute.return_value.scalar_one_or_none.return_value = user

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.max_failed_login_attempts = 1
            mock_settings.account_lockout_duration_minutes = 15
            mock_settings.account_lockout_notification_enabled = True
            mock_settings.protect_all_admins = False
            with patch.object(service.email_notification_service, "send_account_lockout_email", new=AsyncMock(side_effect=RuntimeError("smtp down"))):
                result = await service.authenticate_user(email="user@example.com", password="bad-password")  # pragma: allowlist secret

        assert result is None

    @pytest.mark.asyncio
    async def test_request_password_reset_rate_limited_applies_min_response_delay(self, service):
        """Rate-limited reset requests respect minimum response delay."""
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 1
            mock_settings.password_reset_min_response_ms = 100
            mock_settings.password_reset_rate_window_minutes = 15

            with patch.object(service, "_recent_password_reset_request_count", return_value=1):
                with patch("mcpgateway.services.email_auth_service.time.monotonic", side_effect=[0.0, 0.0]):
                    with patch("mcpgateway.services.email_auth_service.asyncio.sleep", new=AsyncMock()) as sleep_mock:
                        result = await service.request_password_reset(email="user@example.com")

        assert result.rate_limited is True
        sleep_mock.assert_awaited()

    @pytest.mark.asyncio
    async def test_request_password_reset_existing_tokens_marked_used_and_email_send_failure(self, service, mock_db):
        """Existing active reset tokens are invalidated and email failures are tolerated."""
        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.full_name = "User Test"
        user.is_active = True
        user.password_hash = "old_hash"
        user.password_hash_type = "argon2id"

        existing_token = MagicMock(spec=PasswordResetToken)
        existing_token.used_at = None
        existing_result = MagicMock()
        existing_result.scalars.return_value.all.return_value = [existing_token]
        mock_db.execute.return_value = existing_result

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 5
            mock_settings.password_reset_min_response_ms = 0
            mock_settings.password_reset_rate_window_minutes = 15
            mock_settings.password_reset_token_expiry_minutes = 60
            mock_settings.app_domain = "http://localhost:4444"
            mock_settings.app_root_path = ""

            with patch.object(service, "_recent_password_reset_request_count", return_value=0):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service.email_notification_service, "send_password_reset_email", new=AsyncMock(side_effect=RuntimeError("smtp"))):
                        result = await service.request_password_reset(email="user@example.com")

        assert result.rate_limited is False
        assert result.email_sent is False
        assert existing_token.used_at is not None

    @pytest.mark.asyncio
    async def test_request_password_reset_no_user_still_returns_accepted(self, service):
        """Unknown users return generic accepted response and still respect minimum delay."""
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_rate_limit = 5
            mock_settings.password_reset_min_response_ms = 100
            mock_settings.password_reset_rate_window_minutes = 15

            with patch.object(service, "_recent_password_reset_request_count", return_value=0):
                with patch.object(service, "_fetch_user_from_db", return_value=None):
                    with patch("mcpgateway.services.email_auth_service.time.monotonic", side_effect=[0.0, 0.0]):
                        with patch("mcpgateway.services.email_auth_service.asyncio.sleep", new=AsyncMock()) as sleep_mock:
                            result = await service.request_password_reset(email="nouser@example.com")

        assert result.rate_limited is False
        assert result.email_sent is False
        sleep_mock.assert_awaited()

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_missing_token(self, service):
        """Missing reset token is rejected."""
        with pytest.raises(AuthenticationError, match="invalid"):
            await service.validate_password_reset_token("")

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_not_found(self, service, mock_db):
        """Unknown reset token hash is rejected."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = None
        with pytest.raises(AuthenticationError, match="invalid"):
            await service.validate_password_reset_token("missing-token")

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_hash_mismatch(self, service, mock_db):
        """Hash mismatch is rejected."""
        token = "token123"
        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"
        reset_token.token_hash = service._hash_reset_token(token)
        reset_token.is_used.return_value = False
        reset_token.is_expired.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = reset_token

        with patch("mcpgateway.services.email_auth_service.hmac.compare_digest", return_value=False):
            with pytest.raises(AuthenticationError, match="invalid"):
                await service.validate_password_reset_token(token)

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_used(self, service, mock_db):
        """Already-used tokens are rejected."""
        token = "token123"
        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"
        reset_token.token_hash = service._hash_reset_token(token)
        reset_token.is_used.return_value = True
        reset_token.is_expired.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = reset_token

        with pytest.raises(AuthenticationError, match="already been used"):
            await service.validate_password_reset_token(token)

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_success(self, service, mock_db):
        """Valid token is returned."""
        token = "token123"
        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"
        reset_token.token_hash = service._hash_reset_token(token)
        reset_token.is_used.return_value = False
        reset_token.is_expired.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = reset_token

        result = await service.validate_password_reset_token(token)
        assert result is reset_token

    @pytest.mark.asyncio
    async def test_validate_password_reset_token_expired(self, service, mock_db):
        """Test expired reset token is rejected."""
        token = "token123"
        token_hash = service._hash_reset_token(token)

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"
        reset_token.token_hash = token_hash
        reset_token.is_used.return_value = False
        reset_token.is_expired.return_value = True

        mock_db.execute.return_value.scalar_one_or_none.return_value = reset_token

        with pytest.raises(AuthenticationError, match="expired"):
            await service.validate_password_reset_token(token)

    @pytest.mark.asyncio
    async def test_reset_password_with_token_success(self, service, mock_db, mock_password_service):
        """Test successful password reset with valid token."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.id = "token-id"
        reset_token.user_email = "user@example.com"
        reset_token.used_at = None

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.is_active = True
        user.password_hash = "old_hash"
        user.full_name = "User Name"

        outstanding_result = MagicMock()
        outstanding_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = outstanding_result

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_policy_enabled = False
            mock_settings.password_prevent_reuse = True
            mock_settings.password_reset_invalidate_sessions = True

            with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service, "_invalidate_user_auth_cache", new=AsyncMock(return_value=None)):
                        with patch.object(service.email_notification_service, "send_password_reset_confirmation_email", new=AsyncMock(return_value=True)):
                            result = await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        assert result is True
        assert user.password_hash == "new_hashed_password"
        assert user.password_change_required is False
        assert user.failed_login_attempts == 0
        assert user.locked_until is None
        assert reset_token.used_at is not None

    @pytest.mark.asyncio
    async def test_reset_password_with_token_invalid_user(self, service, mock_password_service):
        """Reset fails when user does not exist or is inactive."""
        service.password_service = mock_password_service
        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"

        with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
            with patch.object(service, "_fetch_user_from_db", return_value=None):
                with pytest.raises(AuthenticationError, match="invalid"):
                    await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x")  # pragma: allowlist secret

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_reset_password_with_token_rejects_passwordless_user_and_marks_token_used(self, service, mock_db, mock_password_service, password_hash, password_hash_type):
        """Password reset cannot make passwordless users locally password-capable."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hash")

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"
        reset_token.used_at = None

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.is_active = True
        user.password_hash = password_hash
        user.password_hash_type = password_hash_type

        with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
            with patch.object(service, "_fetch_user_from_db", return_value=user):
                with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as policy_service_cls:
                    with pytest.raises(AuthenticationError, match="invalid"):
                        await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        assert reset_token.used_at is not None
        mock_db.commit.assert_called()
        mock_password_service.verify_password_async.assert_not_awaited()
        mock_password_service.hash_password_async.assert_not_awaited()
        policy_service_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_reset_password_with_token_reused_password_rejected(self, service, mock_password_service):
        """Reset rejects reused passwords through the import-fallback check."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=True)

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.is_active = True
        user.password_hash = "old-hash"
        user.password_hash_type = "argon2id"

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_policy_enabled = False
                mock_settings.password_prevent_reuse = True
                with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
                    with patch.object(service, "_fetch_user_from_db", return_value=user):
                        with pytest.raises(PasswordValidationError, match="different"):
                            await service.reset_password_with_token(token="token", new_password="same-password")  # pragma: allowlist secret

        mock_password_service.verify_password_async.assert_awaited_once_with("same-password", "old-hash")

    @pytest.mark.asyncio
    async def test_reset_password_with_token_history_uses_current_hash_snapshot(self, service, mock_db, mock_password_service):
        """Reset stores and checks password history against the pre-update hash."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.id = "token-id"
        reset_token.user_email = "user@example.com"

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.full_name = "Test User"
        user.is_active = True
        user.password_hash = "old-hash"
        user.password_hash_type = "argon2id"
        user.failed_login_attempts = 2
        user.locked_until = datetime.now(timezone.utc)
        mock_db.execute.return_value.scalars.return_value.all.return_value = []

        mock_policy_service = AsyncMock()
        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", return_value=mock_policy_service):
            with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service, "_invalidate_user_auth_cache", new=AsyncMock()):
                        with patch.object(service.email_notification_service, "send_password_reset_confirmation_email", new=AsyncMock(return_value=True)):
                            await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        mock_policy_service.check_password_history.assert_awaited_once_with("user@example.com", "NewSecurePass4$x", 5, "old-hash")
        mock_policy_service.save_password_to_history.assert_awaited_once_with("user@example.com", "old-hash")

    @pytest.mark.asyncio
    async def test_change_password_passwordless_user_uses_authenticate_failure_path(self, service, mock_db, mock_user, mock_password_service):
        """Self-service password change delegates passwordless rejection to authenticate_user."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_user.password_hash = "$argon2id$v=19$m=65536,t=3,p=1$valid$hash"
        mock_user.password_hash_type = "none"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock:
            with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as policy_service_cls:
                with pytest.raises(AuthenticationError, match="Current password is incorrect"):
                    await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        mock_password_service.verify_password_async.assert_awaited_once_with("old_password", _DUMMY_ARGON2_HASH)
        floor_mock.assert_awaited_once()
        policy_service_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_reset_password_with_token_history_fail_closed_on_exception(self, service, mock_password_service):
        """Reset password fails closed when history check raises unexpected exception."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.user_email = "user@example.com"

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.is_active = True
        user.password_hash = "old_hash"

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            mock_policy_service.check_password_history = AsyncMock(side_effect=RuntimeError("Database connection failed"))
            mock_policy_service_cls.return_value = mock_policy_service

            with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with pytest.raises(PasswordValidationError, match="Unable to verify password history"):
                        await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x!")  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_reset_password_with_token_confirmation_email_failure_non_fatal_and_outstanding_tokens_invalidated(self, service, mock_db, mock_password_service):
        """Confirmation email failure is tolerated and outstanding tokens are invalidated."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        reset_token = MagicMock(spec=PasswordResetToken)
        reset_token.id = "token-id"
        reset_token.user_email = "user@example.com"
        reset_token.used_at = None

        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.is_active = True
        user.password_hash = "old_hash"
        user.full_name = "User Name"

        outstanding = MagicMock(spec=PasswordResetToken)
        outstanding.used_at = None
        outstanding_result = MagicMock()
        outstanding_result.scalars.return_value.all.return_value = [outstanding]
        mock_db.execute.return_value = outstanding_result

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_policy_enabled = False
            mock_settings.password_prevent_reuse = True
            mock_settings.password_reset_invalidate_sessions = False

            with patch.object(service, "validate_password_reset_token", new=AsyncMock(return_value=reset_token)):
                with patch.object(service, "_fetch_user_from_db", return_value=user):
                    with patch.object(service.email_notification_service, "send_password_reset_confirmation_email", new=AsyncMock(side_effect=RuntimeError("smtp"))):
                        result = await service.reset_password_with_token(token="token", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        assert result is True
        assert outstanding.used_at is not None

    @pytest.mark.asyncio
    async def test_unlock_user_account_not_found(self, service):
        """Unlock raises ValueError for unknown users."""
        with patch.object(service, "_fetch_user_from_db", return_value=None):
            with pytest.raises(ValueError, match="not found"):
                await service.unlock_user_account("missing@example.com")

    @pytest.mark.asyncio
    async def test_unlock_user_account_success(self, service, mock_db):
        """Unlock clears lockout fields and logs event."""
        user = MagicMock(spec=EmailUser)
        user.email = "user@example.com"
        user.failed_login_attempts = 3
        user.locked_until = datetime.now(timezone.utc) + timedelta(minutes=5)

        with patch.object(service, "_fetch_user_from_db", return_value=user):
            with patch.object(service, "_invalidate_user_auth_cache", new_callable=AsyncMock):
                result = await service.unlock_user_account("user@example.com", unlocked_by="admin@example.com")

        assert result is user
        assert user.failed_login_attempts == 0
        assert user.locked_until is None
        mock_db.commit.assert_called()

    # =========================================================================
    # Password Change Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_change_password_requires_old_password(self, service):
        """Test change_password raises when old_password is missing."""
        with pytest.raises(AuthenticationError, match="Current password is required"):
            await service.change_password(email="test@example.com", old_password=None, new_password="NewSecurePass4$x!")  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_change_password_success(self, service, mock_db, mock_user, mock_password_service):
        """Test successful password change."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        # Make verify return True for old password, False for new (different)
        mock_password_service.verify_password.side_effect = [True, False]
        mock_password_service.verify_password_async = AsyncMock(side_effect=[True, False])
        mock_password_service.hash_password.return_value = "new_hashed_password"
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        result = await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!", ip_address="192.168.1.1")  # pragma: allowlist secret

        assert result is True
        assert mock_user.password_hash == "new_hashed_password"
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_change_password_logs_debug_when_password_changed_at_fails(self, service, mock_db, mock_user, mock_password_service):
        """Test change_password continues when setting password_changed_at fails."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        with patch.object(service, "authenticate_user", new=AsyncMock(return_value=mock_user)):
            with patch("mcpgateway.services.email_auth_service.utc_now", side_effect=Exception("utc-now-failure")):
                # Avoid hitting real Redis/cache interactions
                # First-Party
                from mcpgateway.cache.auth_cache import auth_cache

                with patch.object(auth_cache, "invalidate_user", new=AsyncMock(return_value=None)):
                    with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                        mock_settings.password_policy_enabled = True
                        mock_settings.password_min_length = 1
                        mock_settings.password_require_uppercase = False
                        mock_settings.password_require_lowercase = False
                        mock_settings.password_require_numbers = False
                        mock_settings.password_require_special = False
                        mock_settings.password_prevent_reuse = True

                        result = await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!")  # pragma: allowlist secret

        assert result is True
        assert mock_user.password_hash == "new_hashed_password"
        assert mock_db.commit.call_count >= 2  # password update + event logging

    @pytest.mark.asyncio
    async def test_change_password_auth_cache_invalidation_timeout_is_non_fatal(self, service, mock_user, mock_password_service):
        """Test change_password continues when auth cache invalidation times out."""
        # Standard
        import asyncio

        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        async def fake_wait_for(awaitable, timeout):  # noqa: ARG001 - signature must match asyncio.wait_for
            await awaitable
            raise asyncio.TimeoutError()

        with patch.object(service, "authenticate_user", new=AsyncMock(return_value=mock_user)):
            # First-Party
            from mcpgateway.cache.auth_cache import auth_cache

            with patch.object(auth_cache, "invalidate_user", new=AsyncMock(return_value=None)):
                with patch("asyncio.wait_for", new=fake_wait_for):
                    with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                        mock_settings.password_policy_enabled = True
                        mock_settings.password_min_length = 1
                        mock_settings.password_require_uppercase = False
                        mock_settings.password_require_lowercase = False
                        mock_settings.password_require_numbers = False
                        mock_settings.password_require_special = False
                        mock_settings.password_prevent_reuse = True

                        assert await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!") is True  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_change_password_auth_cache_invalidation_exception_is_non_fatal(self, service, mock_user, mock_password_service):
        """Test change_password continues when auth cache invalidation raises."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        with patch.object(service, "authenticate_user", new=AsyncMock(return_value=mock_user)):
            # First-Party
            from mcpgateway.cache.auth_cache import auth_cache

            with patch.object(auth_cache, "invalidate_user", new=AsyncMock(side_effect=RuntimeError("cache-down"))):
                with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                    mock_settings.password_policy_enabled = True
                    mock_settings.password_min_length = 1
                    mock_settings.password_require_uppercase = False
                    mock_settings.password_require_lowercase = False
                    mock_settings.password_require_numbers = False
                    mock_settings.password_require_special = False
                    mock_settings.password_prevent_reuse = True

                    assert await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!") is True  # pragma: allowlist secret

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalidate_sessions, expected_revocations", [(True, 2), (False, 0)])
    async def test_invalidate_user_sessions_revokes_api_tokens(self, service, mock_db, invalidate_sessions, expected_revocations):
        """API tokens are revoked in one commit, and only when session invalidation is enabled."""
        tokens = [SimpleNamespace(jti="jti-1", is_active=True), SimpleNamespace(jti="jti-2", is_active=True)]
        mock_db.execute.return_value.scalars.return_value.all.return_value = tokens

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_invalidate_sessions = invalidate_sessions
            with patch.object(service, "_invalidate_user_auth_cache", new=AsyncMock()) as invalidate_cache:
                await service._invalidate_user_sessions("test@example.com", "password_change")

        revocations = [call.args[0] for call in mock_db.add.call_args_list]
        assert len(revocations) == expected_revocations
        assert [token.is_active for token in tokens] == [expected_revocations == 0] * 2
        assert all(r.revoked_by == "test@example.com" and r.reason == "password_change" for r in revocations)
        assert mock_db.commit.call_count == (1 if expected_revocations else 0)
        invalidate_cache.assert_awaited_once_with("test@example.com")

    @pytest.mark.asyncio
    async def test_invalidate_user_sessions_rolls_back_when_commit_fails(self, service, mock_db):
        """A failed commit leaves no token half-revoked and still clears the auth cache."""
        mock_db.execute.return_value.scalars.return_value.all.return_value = [SimpleNamespace(jti="jti-1", is_active=True)]
        mock_db.commit.side_effect = RuntimeError("db down")

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_reset_invalidate_sessions = True
            with patch.object(service, "_invalidate_user_auth_cache", new=AsyncMock()) as invalidate_cache:
                with pytest.raises(RuntimeError, match="db down"):
                    await service._invalidate_user_sessions("test@example.com", "password_change")

        mock_db.rollback.assert_called_once()
        invalidate_cache.assert_awaited_once_with("test@example.com")

    @pytest.mark.asyncio
    async def test_change_password_outer_cache_invalidation_exception_is_non_fatal(self, service, mock_user, mock_password_service):
        """change_password handles exceptions raised by cache invalidation helper."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        with patch.object(service, "authenticate_user", new=AsyncMock(return_value=mock_user)):
            with patch.object(service, "_invalidate_user_auth_cache", new=AsyncMock(side_effect=RuntimeError("cache fail"))):
                with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                    mock_settings.password_policy_enabled = True
                    mock_settings.password_min_length = 1
                    mock_settings.password_require_uppercase = False
                    mock_settings.password_require_lowercase = False
                    mock_settings.password_require_numbers = False
                    mock_settings.password_require_special = False
                    mock_settings.password_prevent_reuse = True

                    assert await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!") is True  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_change_password_clears_password_change_required_flag(self, service, mock_db, mock_user, mock_password_service):
        """Test that password change clears password_change_required flag (regression test for #1842)."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        # User initially has password_change_required = True
        mock_user.password_change_required = True

        # Make verify return True for old password, False for new (different)
        mock_password_service.verify_password.side_effect = [True, False]
        mock_password_service.verify_password_async = AsyncMock(side_effect=[True, False])
        mock_password_service.hash_password.return_value = "new_hashed_password"
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        result = await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!", ip_address="192.168.1.1")  # pragma: allowlist secret

        assert result is True
        # Verify the flag was cleared - this is the key assertion for #1842
        assert mock_user.password_change_required is False
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_change_password_wrong_old_password(self, service, mock_db, mock_user, mock_password_service):
        """Test password change with incorrect old password."""
        service.password_service = mock_password_service
        mock_password_service.verify_password.return_value = False
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with pytest.raises(AuthenticationError, match="Current password is incorrect"):
            await service.change_password(email="test@example.com", old_password="wrong_old_password", new_password="NewPassword123")  # pragma: allowlist secret

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_change_password_rejects_passwordless_user_without_history(self, service, mock_db, mock_user, mock_password_service, password_hash, password_hash_type):
        """Self-service password change rejects passwordless users through authenticate_user."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        mock_user.password_hash = password_hash
        mock_user.password_hash_type = password_hash_type
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch.object(service, "_apply_failed_login_floor", new=AsyncMock()) as floor_mock:
            with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as policy_service_cls:
                with pytest.raises(AuthenticationError, match="Current password is incorrect"):
                    await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x")  # pragma: allowlist secret

        mock_password_service.verify_password_async.assert_awaited_once_with("old_password", _DUMMY_ARGON2_HASH)
        floor_mock.assert_awaited_once()
        policy_service_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_change_password_same_as_old(self, service, mock_db, mock_user, mock_password_service):
        """Test password change when new password is same as old."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        # Set a password hash on the user
        mock_user.password_hash = "hashed_password"

        # Both old and new passwords verify as True (same password)
        mock_password_service.verify_password.return_value = True
        mock_password_service.verify_password_async = AsyncMock(return_value=True)

        # Mock PasswordPolicyService to raise the error
        # First-Party
        from mcpgateway.services.password_policy_service import PasswordPolicyError

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            mock_policy_service.check_password_history = AsyncMock(side_effect=PasswordPolicyError("New password must be different from current password"))
            mock_policy_service_cls.return_value = mock_policy_service

            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_prevent_reuse = True

                with pytest.raises(PasswordValidationError, match="must be different"):
                    await service.change_password(email="test@example.com", old_password="SecurePass4$x", new_password="SecurePass4$x")  # pragma: allowlist secret

    @pytest.mark.skip(reason="Complex mock interaction with finally block - core functionality covered by other tests")
    @pytest.mark.asyncio
    async def test_change_password_database_error(self, service, mock_db, mock_user, mock_password_service):
        """Test password change with database error."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user
        mock_password_service.verify_password.side_effect = [True, False]

        # Mock settings for password validation
        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.password_min_length = 8
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            # Make the password change commit fail (line 483 in the implementation)
            commit_call_count = 0

            def mock_commit():
                nonlocal commit_call_count
                commit_call_count += 1
                if commit_call_count == 1:  # First commit (password change) fails
                    raise Exception("Database error")
                # Second commit (event logging) succeeds

            mock_db.commit.side_effect = mock_commit

            with pytest.raises(Exception, match="Database error"):
                await service.change_password(email="test@example.com", old_password="old_password", new_password="new_password")  # pragma: allowlist secret

            # Verify rollback was called after the first commit failed
            mock_db.rollback.assert_called_once()

    @pytest.mark.asyncio
    async def test_change_password_rolls_back_on_commit_error(self, service, mock_db, mock_user, mock_password_service):
        """Test change_password rolls back and re-raises when DB commit fails."""
        service.password_service = mock_password_service

        # Set password hash on user
        mock_user.password_hash = "old_hashed_password"

        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")

        # There are 2 commits in change_password:
        # 1. Main password change commit - this is what we want to fail
        # 2. Auth event commit in finally block
        commit_calls = {"count": 0}

        def commit_side_effect():
            commit_calls["count"] += 1
            # First commit (main password change) fails - should raise
            if commit_calls["count"] == 1:
                raise Exception("Database error")
            # Second commit (auth event in finally block) succeeds
            return None

        mock_db.commit.side_effect = commit_side_effect

        with patch.object(service, "authenticate_user", new=AsyncMock(return_value=mock_user)):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_policy_enabled = True
                mock_settings.password_min_length = 1
                mock_settings.password_require_uppercase = False
                mock_settings.password_require_lowercase = False
                mock_settings.password_require_numbers = False
                mock_settings.password_require_special = False
                mock_settings.password_prevent_reuse = True

                with pytest.raises(Exception, match="Database error"):
                    await service.change_password(email="test@example.com", old_password="old_password", new_password="NewSecurePass4$x!")  # pragma: allowlist secret

        # Verify rollback was called after the first commit failed
        mock_db.rollback.assert_called_once()
        # Verify two commits were attempted (main + finally block)
        assert commit_calls["count"] == 2

    # =========================================================================
    # Platform Admin Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_create_platform_admin_new(self, service, mock_db, mock_password_service):
        """Test creating a new platform admin."""
        service.password_service = mock_password_service
        mock_db.execute.return_value.scalar_one_or_none.return_value = None  # No existing admin

        with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
            mock_settings.auto_create_personal_teams = False
            mock_settings.password_min_length = 8
            mock_settings.password_require_uppercase = False
            mock_settings.password_require_lowercase = False
            mock_settings.password_require_numbers = False
            mock_settings.password_require_special = False

            result = await service.create_platform_admin(email="admin@example.com", password="AdminSecurePass4$!", full_name="Platform Admin")  # pragma: allowlist secret

            mock_db.add.assert_called()
            mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_platform_admin_existing_update_password(self, service, mock_db, mock_user, mock_password_service):
        """Test updating existing admin's password."""
        service.password_service = mock_password_service
        mock_user.is_admin = True
        mock_user.full_name = "Admin"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        # Password has changed
        mock_password_service.verify_password.return_value = False
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password.return_value = "new_admin_hash"
        mock_password_service.hash_password_async = AsyncMock(return_value="new_admin_hash")

        result = await service.create_platform_admin(
            email="test@example.com",
            password="NewAdminSecurePass4$!",  # pragma: allowlist secret
            full_name="Admin",  # Same name
        )

        assert result == mock_user
        assert mock_user.password_hash == "new_admin_hash"
        assert mock_user.is_admin is True
        assert mock_user.is_active is True
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_create_platform_admin_existing_passwordless_user_is_not_converted(self, service, mock_db, mock_user, mock_password_service):
        """Bootstrap admin sync must not add a local password to passwordless users."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_password_service.hash_password_async = AsyncMock(return_value="new_admin_hash")
        mock_user.is_admin = True
        mock_user.full_name = "Admin"
        mock_user.password_hash = None
        mock_user.password_hash_type = "none"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        result = await service.create_platform_admin(
            email="test@example.com",
            password="NewAdminSecurePass4$!",  # pragma: allowlist secret
            full_name="Admin",
        )

        assert result == mock_user
        assert mock_user.password_hash is None
        assert mock_user.password_hash_type == "none"
        assert mock_user.is_admin is True
        assert mock_user.is_active is True
        mock_password_service.verify_password_async.assert_not_awaited()
        mock_password_service.hash_password_async.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_platform_admin_existing_password_changed_at_failure_is_non_fatal(self, service, mock_user, mock_password_service):
        """Test create_platform_admin continues when setting password_changed_at fails for existing admin."""
        service.password_service = mock_password_service
        mock_user.is_admin = True

        with patch.object(service, "_fetch_user_from_db", return_value=mock_user):
            mock_password_service.verify_password_async = AsyncMock(return_value=False)
            mock_password_service.hash_password_async = AsyncMock(return_value="new_admin_hash")

            with patch("mcpgateway.services.email_auth_service.utc_now", side_effect=Exception("utc-now-failure")):
                result = await service.create_platform_admin(email="test@example.com", password="NewAdminSecurePass4$!", full_name="Admin")  # pragma: allowlist secret

        assert result == mock_user
        assert mock_user.password_hash == "new_admin_hash"
        assert mock_user.is_admin is True
        assert mock_user.is_active is True

    @pytest.mark.asyncio
    async def test_create_platform_admin_existing_update_name(self, service, mock_db, mock_user, mock_password_service):
        """Test updating existing admin's name."""
        service.password_service = mock_password_service
        mock_user.full_name = "Old Name"
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        # Password unchanged
        mock_password_service.verify_password.return_value = True

        result = await service.create_platform_admin(email="test@example.com", password="SamePassword", full_name="New Admin Name")  # pragma: allowlist secret

        assert result == mock_user
        assert mock_user.full_name == "New Admin Name"
        assert mock_user.is_admin is True
        mock_db.commit.assert_called()

    # =========================================================================
    # User Update Last Login Tests
    # =========================================================================

    @pytest.mark.asyncio
    async def test_update_last_login(self, service, mock_db, mock_user):
        """Test updating last login timestamp."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        await service.update_last_login("test@example.com")

        mock_user.reset_failed_attempts.assert_called_once()
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_last_login_user_not_found(self, service, mock_db):
        """Test updating last login for non-existent user."""
        mock_db.execute.return_value.scalar_one_or_none.return_value = None

        await service.update_last_login("nonexistent@example.com")

        # Should not commit if user doesn't exist
        mock_db.commit.assert_not_called()


class TestEmailAuthServiceUserListing:
    """Tests for user listing and counting functionality."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.fixture
    def mock_users(self):
        """Create mock user list."""
        users = []
        for i in range(5):
            user = MagicMock(spec=EmailUser)
            user.email = f"user{i}@example.com"
            user.full_name = f"User {i}"
            user.is_admin = i == 0  # First user is admin
            user.is_active = i != 4  # Last user is inactive
            users.append(user)
        return users

    @pytest.mark.asyncio
    async def test_list_users_success(self, service, mock_db, mock_users):
        """Test listing users with pagination."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_users[:3]  # Return first 3
        mock_db.execute.return_value = mock_result

        result = await service.list_users(cursor=None, limit=3)

        assert len(result.data) == 3
        assert result.data[0].email == "user0@example.com"
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_database_error(self, service, mock_db):
        """Test listing users with database error."""
        mock_db.execute.side_effect = Exception("Database error")

        result = await service.list_users()

        assert result.data == []

    @pytest.mark.asyncio
    async def test_list_users_generates_cursor_using_email(self, service, mock_db, mock_users):
        """Test that list_users generates cursor using (created_at, email) keyset."""
        # Create mock users with created_at timestamps
        users_with_timestamps = []
        for i, user in enumerate(mock_users[:3]):
            user.created_at = datetime(2024, 1, 15, 10, 0, i, tzinfo=timezone.utc)
            users_with_timestamps.append(user)

        # Return 4 items to trigger has_more (limit=3 + 1)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = users_with_timestamps + [mock_users[3]]
        mock_db.execute.return_value = mock_result

        result = await service.list_users(cursor=None, limit=3)

        # Should return 3 items and a next_cursor
        assert len(result.data) == 3
        assert result.next_cursor is not None

        # Decode and verify cursor uses (created_at, email)
        cursor_json = base64.urlsafe_b64decode(result.next_cursor.encode()).decode()
        cursor_data = orjson.loads(cursor_json)
        assert "created_at" in cursor_data
        assert "email" in cursor_data
        assert cursor_data["email"] == mock_users[2].email  # Last item's email

    @pytest.mark.asyncio
    async def test_list_users_with_cursor_applies_keyset_filter(self, service, mock_db, mock_users):
        """Test that list_users with cursor applies correct keyset filter."""
        # Create a cursor for the second page
        cursor_data = {
            "created_at": "2024-01-15T10:00:02+00:00",
            "email": "user2@example.com",
        }
        cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

        # Mock the result
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_users[3:]  # Remaining users
        mock_db.execute.return_value = mock_result

        result = await service.list_users(cursor=cursor, limit=10)

        # Verify that execute was called (the filter is applied internally)
        mock_db.execute.assert_called_once()
        # Result should contain remaining users
        assert len(result.data) == 2

    @pytest.mark.asyncio
    async def test_list_users_cursor_handles_invalid_cursor(self, service, mock_db, mock_users):
        """Test that list_users handles invalid cursor gracefully."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_users
        mock_db.execute.return_value = mock_result

        # Invalid base64 cursor should be ignored
        result = await service.list_users(cursor="invalid-cursor", limit=10)

        # Should still return results (cursor ignored)
        assert len(result.data) == 5

    @pytest.mark.asyncio
    async def test_list_users_page_based_exception_returns_fallback(self, service):
        """Test list_users returns page-based fallback structure on exception."""
        with patch("mcpgateway.services.email_auth_service.unified_paginate", new=AsyncMock(side_effect=Exception("paginate-failure"))):
            result = await service.list_users(page=2, per_page=10)

        assert result.data == []
        assert result.pagination is not None
        assert result.pagination.page == 2
        assert result.pagination.per_page == 10
        assert result.links is not None

    @pytest.mark.asyncio
    async def test_list_users_cursor_based_exception_returns_fallback(self, service, mock_db):
        """Test list_users returns cursor-based fallback structure on exception."""
        mock_db.execute.side_effect = Exception("Database error")

        result = await service.list_users(cursor="invalid-cursor", limit=10)

        assert result.data == []
        assert result.next_cursor is None

    @pytest.mark.asyncio
    async def test_list_users_cursor_missing_keys_does_not_apply_keyset_filter(self, service, mock_db, mock_users):
        """Test list_users with a cursor missing created_at/email does not apply keyset filter."""
        cursor_data = {
            "email": "user2@example.com",
            # missing created_at on purpose
        }
        cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_users[:2]
        mock_db.execute.return_value = mock_result

        result = await service.list_users(cursor=cursor, limit=10)

        assert len(result.data) == 2

    @pytest.mark.asyncio
    async def test_list_users_limit_zero_returns_all_users_no_cursor(self, service, mock_db, mock_users):
        """Test list_users(limit=0) returns all results without generating a next cursor."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_users
        mock_db.execute.return_value = mock_result

        result = await service.list_users(cursor=None, limit=0)

        assert len(result.data) == 5
        assert result.next_cursor is None

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_page_based_success(self, service):
        """Test list_users_not_in_team page-based mode uses unified_paginate."""
        # First-Party
        from mcpgateway.schemas import PaginationLinks, PaginationMeta

        users = [MagicMock(spec=EmailUser, email="a@example.com"), MagicMock(spec=EmailUser, email="b@example.com")]
        pagination = PaginationMeta(page=1, per_page=30, total_items=2, total_pages=1, has_next=False, has_prev=False)
        links = PaginationLinks(
            self="/admin/teams/team-123/non-members?page=1&per_page=30", first="/admin/teams/team-123/non-members?page=1&per_page=30", last="/admin/teams/team-123/non-members?page=1&per_page=30"
        )

        with patch(
            "mcpgateway.services.email_auth_service.unified_paginate",
            new=AsyncMock(return_value={"data": users, "pagination": pagination, "links": links}),
        ) as mock_paginate:
            result = await service.list_users_not_in_team(team_id="team-123", page=1, per_page=30, search="john")

        assert result.data == users
        assert result.pagination == pagination
        assert result.links == links
        mock_paginate.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_cursor_based_generates_next_cursor_and_commits(self, service, mock_db):
        """Test list_users_not_in_team cursor mode generates next cursor and commits."""
        users = []
        for i in range(3):  # limit=2 + 1
            user = MagicMock(spec=EmailUser)
            user.email = f"user{i}@example.com"
            user.created_at = datetime(2024, 1, 15, 10, 0, i, tzinfo=timezone.utc)
            users.append(user)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = users
        mock_db.execute.return_value = mock_result

        result = await service.list_users_not_in_team(team_id="team-123", cursor=None, limit=2)

        assert len(result.data) == 2
        assert result.next_cursor is not None
        cursor_json = base64.urlsafe_b64decode(result.next_cursor.encode()).decode()
        cursor_data = orjson.loads(cursor_json)
        assert cursor_data["email"] == "user1@example.com"
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_cursor_with_cursor_decodes_and_applies_keyset_filter(self, service, mock_db):
        """Test list_users_not_in_team decodes cursor and still returns results."""
        cursor_data = {
            "created_at": "2024-01-15T10:00:02+00:00",
            "email": "user2@example.com",
        }
        cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "user3@example.com"
        mock_user.created_at = datetime(2024, 1, 15, 10, 0, 3, tzinfo=timezone.utc)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user]
        mock_db.execute.return_value = mock_result

        result = await service.list_users_not_in_team(team_id="team-123", cursor=cursor, limit=50)

        assert len(result.data) == 1
        assert result.data[0].email == "user3@example.com"
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_cursor_invalid_cursor_is_ignored(self, service, mock_db):
        """Test list_users_not_in_team ignores invalid cursor payloads."""
        # Valid base64, invalid JSON => triggers inner (ValueError, TypeError) handling.
        cursor = base64.urlsafe_b64encode(b"not-json").decode()

        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "user3@example.com"
        mock_user.created_at = datetime(2024, 1, 15, 10, 0, 3, tzinfo=timezone.utc)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user]
        mock_db.execute.return_value = mock_result

        result = await service.list_users_not_in_team(team_id="team-123", cursor=cursor, limit=50)

        assert len(result.data) == 1
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_cursor_missing_keys_does_not_apply_keyset_filter(self, service, mock_db):
        """Test list_users_not_in_team cursor missing required keys skips keyset filter."""
        cursor_data = {
            "email": "user2@example.com",
            # missing created_at on purpose
        }
        cursor = base64.urlsafe_b64encode(orjson.dumps(cursor_data)).decode()

        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "user3@example.com"
        mock_user.created_at = datetime(2024, 1, 15, 10, 0, 3, tzinfo=timezone.utc)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user]
        mock_db.execute.return_value = mock_result

        result = await service.list_users_not_in_team(team_id="team-123", cursor=cursor, limit=50)

        assert len(result.data) == 1
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_page_based_exception_returns_fallback(self, service):
        """Test list_users_not_in_team returns page-based fallback on exception."""
        with patch("mcpgateway.services.email_auth_service.unified_paginate", new=AsyncMock(side_effect=Exception("paginate-failure"))):
            result = await service.list_users_not_in_team(team_id="team-123", page=1, per_page=10)

        assert result.data == []
        assert result.pagination is not None
        assert result.pagination.page == 1
        assert result.links is not None

    @pytest.mark.asyncio
    async def test_list_users_not_in_team_cursor_based_exception_returns_fallback(self, service, mock_db):
        """Test list_users_not_in_team returns cursor-based fallback on exception."""
        mock_db.execute.side_effect = Exception("Database error")

        result = await service.list_users_not_in_team(team_id="team-123", cursor=None, limit=10)

        assert result.data == []
        assert result.next_cursor is None

    @pytest.mark.asyncio
    async def test_get_all_users(self, service, mock_db, mock_users):
        """Test getting all users without explicit pagination."""
        EmailAuthService.get_all_users_deprecated_warned = False
        mock_count_result = MagicMock()
        mock_count_result.scalar.return_value = len(mock_users)
        mock_list_result = MagicMock()
        mock_list_result.scalars.return_value.all.return_value = mock_users
        mock_db.execute.side_effect = [mock_count_result, mock_list_result]

        with pytest.deprecated_call():
            result = await service.get_all_users()

        assert len(result) == 5
        assert mock_db.execute.call_count == 2

    @pytest.mark.asyncio
    async def test_get_all_users_no_warning_when_already_warned(self, service, mock_db, mock_users):
        """Test get_all_users does not emit DeprecationWarning after the first call."""
        # Standard
        import warnings

        EmailAuthService.get_all_users_deprecated_warned = True
        mock_count_result = MagicMock()
        mock_count_result.scalar.return_value = len(mock_users)
        mock_list_result = MagicMock()
        mock_list_result.scalars.return_value.all.return_value = mock_users
        mock_db.execute.side_effect = [mock_count_result, mock_list_result]

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = await service.get_all_users()

        assert len(result) == 5
        assert not any(isinstance(w.message, DeprecationWarning) and "get_all_users()" in str(w.message) for w in caught)

    @pytest.mark.asyncio
    async def test_get_all_users_raises_when_exceeds_limit(self, service, mock_db):
        """Test get_all_users raises when total exceeds limit."""
        EmailAuthService.get_all_users_deprecated_warned = False
        mock_count_result = MagicMock()
        mock_count_result.scalar.return_value = 10001
        mock_db.execute.return_value = mock_count_result

        with pytest.deprecated_call(), pytest.raises(ValueError):
            await service.get_all_users()

    @pytest.mark.asyncio
    async def test_count_users_success(self, service, mock_db, mock_users):
        """Test counting total users using func.count()."""
        mock_result = MagicMock()
        mock_result.scalar.return_value = 5  # func.count() returns scalar
        mock_db.execute.return_value = mock_result

        result = await service.count_users()

        assert result == 5

    @pytest.mark.asyncio
    async def test_count_users_database_error(self, service, mock_db):
        """Test counting users with database error."""
        mock_db.execute.side_effect = Exception("Database error")

        result = await service.count_users()

        assert result == 0


class TestEmailAuthServiceAuthEvents:
    """Tests for authentication event tracking."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.fixture
    def mock_events(self):
        """Create mock authentication events."""
        events = []
        for i in range(3):
            event = MagicMock(spec=EmailAuthEvent)
            event.user_email = f"user{i}@example.com"
            event.event_type = "login_attempt"
            event.success = i != 1  # Second event is failure
            event.timestamp = datetime.now(timezone.utc) - timedelta(minutes=i)
            events.append(event)
        return events

    @pytest.mark.asyncio
    async def test_get_auth_events_all(self, service, mock_db, mock_events):
        """Test getting all authentication events."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_events
        mock_db.execute.return_value = mock_result

        result = await service.get_auth_events(limit=100, offset=0)

        assert len(result) == 3
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_auth_events_by_email(self, service, mock_db, mock_events):
        """Test getting authentication events for specific user."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_events[0]]
        mock_db.execute.return_value = mock_result

        result = await service.get_auth_events(email="user0@example.com", limit=10)

        assert len(result) == 1
        assert result[0].user_email == "user0@example.com"

    @pytest.mark.asyncio
    async def test_get_auth_events_database_error(self, service, mock_db):
        """Test getting auth events with database error."""
        mock_db.execute.side_effect = Exception("Database error")

        result = await service.get_auth_events()

        assert result == []


class TestEmailAuthServiceUserUpdates:
    """Tests for user update operations."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def mock_password_service(self):
        """Create mock password service."""
        mock_service = MagicMock(spec=Argon2PasswordService)
        mock_service.hash_password.return_value = "new_hashed_password"
        return mock_service

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.fixture
    def mock_user(self):
        """Create a mock user object."""
        user = MagicMock(spec=EmailUser)
        user.email = "test@example.com"
        user.full_name = "Test User"
        user.is_admin = False
        user.is_active = True
        user.password_hash = "old_hash"
        user.password_hash_type = "argon2id"
        return user

    @pytest.mark.asyncio
    async def test_update_user_full_name(self, service, mock_db, mock_user):
        """Test updating user's full name."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="test@example.com", full_name="Updated Name")

        assert mock_user.full_name == "Updated Name"
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_admin_status(self, service, mock_db, mock_user):
        """Test updating user's admin status."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="test@example.com", is_admin=True, requesting_user_email="admin@example.com")

        assert mock_user.is_admin is True
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_password(self, service, mock_db, mock_user, mock_password_service):
        """Test updating user's password."""
        service.password_service = mock_password_service
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="test@example.com", password="NewSecurePass4$x!")  # pragma: allowlist secret

        assert mock_user.password_hash == "new_hashed_password"
        mock_password_service.hash_password_async.assert_called_once_with("NewSecurePass4$x!")
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_not_found(self, service, mock_db):
        """Test updating non-existent user."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        with pytest.raises(ValueError, match="not found"):
            await service.update_user(email="nonexistent@example.com", full_name="Name")

    @pytest.mark.asyncio
    async def test_update_user_database_error(self, service, mock_db, mock_user):
        """Test updating user with database error."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result
        mock_db.commit.side_effect = Exception("Database error")

        with pytest.raises(Exception, match="Database error"):
            await service.update_user(email="test@example.com", full_name="Name")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_is_active(self, service, mock_db, mock_user):
        """Test updating user's is_active status."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="test@example.com", is_active=False)

        assert mock_user.is_active is False
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_password_change_required(self, service, mock_db, mock_user):
        """Test updating user's password_change_required flag."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="test@example.com", password_change_required=True)

        assert mock_user.password_change_required is True
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_update_user_rejects_password_update_for_passwordless_user(self, service, mock_db, mock_user, mock_password_service, password_hash, password_hash_type):
        """Admin password updates cannot convert passwordless users to local-password users."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_user.password_hash = password_hash
        mock_user.password_hash_type = password_hash_type
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as policy_service_cls:
            with pytest.raises(PasswordValidationError, match="Local password updates"):
                await service.update_user(email="test@example.com", password="NewSecurePass4$x")  # pragma: allowlist secret

        mock_password_service.verify_password_async.assert_not_awaited()
        policy_service_cls.assert_not_called()
        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_history_fallback_rejects_same_password(self, service, mock_db, mock_user, mock_password_service):
        """Admin password updates use the current hash in the import-fallback reuse check."""
        service.password_service = mock_password_service
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        mock_user.password_hash = "old-hash"
        mock_user.password_hash_type = "argon2id"
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with pytest.raises(PasswordValidationError, match="different"):
                await service.update_user(email="test@example.com", password="NewSecurePass4$x")  # pragma: allowlist secret

        mock_password_service.verify_password_async.assert_awaited_once_with("NewSecurePass4$x", "old-hash")
        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password_hash", "password_hash_type"),
        [
            (None, "argon2id"),
            ("$argon2id$v=19$m=65536,t=3,p=1$valid$hash", "none"),
        ],
    )
    async def test_update_user_rejects_force_password_change_for_passwordless_user(self, service, mock_db, mock_user, password_hash, password_hash_type):
        """Admin force-password-change flags are local-password-only behavior."""
        mock_user.password_hash = password_hash
        mock_user.password_hash_type = password_hash_type
        mock_user.password_change_required = False
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        with pytest.raises(PasswordValidationError, match="Password change cannot be required"):
            await service.update_user(email="test@example.com", password_change_required=True)

        assert mock_user.password_change_required is False
        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_partial_update_preserves_other_fields(self, service, mock_db, mock_user):
        """Test that partial updates don't overwrite unspecified fields."""
        # Set initial state
        mock_user.full_name = "Original Name"
        mock_user.is_admin = False
        mock_user.is_active = True
        mock_user.password_change_required = False

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        # Update only is_active
        result = await service.update_user(email="test@example.com", is_active=False)

        # Verify only is_active changed
        assert mock_user.is_active is False
        assert mock_user.full_name == "Original Name"
        assert mock_user.is_admin is False
        assert mock_user.password_change_required is False
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_multiple_fields_including_new_ones(self, service, mock_db, mock_user, mock_password_service):
        """Test updating multiple fields including is_active and password_change_required."""
        service.password_service = mock_password_service
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(
            email="test@example.com",
            full_name="Updated Name",
            is_admin=True,
            is_active=False,
            password_change_required=True,
            password="NewSecurePass4$xVeryLongForAdmin22!",  # pragma: allowlist secret
            requesting_user_email="admin@example.com",
        )  # pragma: allowlist secret

        assert mock_user.full_name == "Updated Name"
        assert mock_user.is_admin is True
        assert mock_user.is_active is False
        assert mock_user.password_change_required is True
        assert mock_user.password_hash == "new_hashed_password"
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("protect_all_admins", [True, False])
    async def test_update_user_allows_peer_admin_demotion(self, service, mock_db, monkeypatch, protect_all_admins):
        """Peer-admin demotion is independent of login lockout protection."""
        # First-Party
        from mcpgateway.config import settings

        monkeypatch.setattr(settings, "protect_all_admins", protect_all_admins)

        admin_user = MagicMock(spec=EmailUser)
        admin_user.email = "admin@example.com"
        admin_user.is_admin = True
        admin_user.is_active = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = admin_user
        mock_db.execute.return_value = mock_result

        admin_role = MagicMock(id="admin-role-123")
        viewer_role = MagicMock(id="viewer-role-456")
        role_service = MagicMock()
        role_service.get_role_by_name = AsyncMock(side_effect=[admin_role, viewer_role])
        role_service.get_user_role_assignment = AsyncMock(side_effect=[MagicMock(is_active=True), None])
        role_service.revoke_role_from_user = AsyncMock(return_value=True)
        role_service.assign_role_to_user = AsyncMock()
        service._role_service = role_service

        with patch.object(service, "is_last_active_admin", new=AsyncMock(return_value=False)):
            result = await service.update_user(email="admin@example.com", is_admin=False, requesting_user_email="other-admin@example.com")

        assert result.is_admin is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["is_admin", "is_active"])
    async def test_update_user_blocks_admin_self_removal_case_insensitive(self, service, mock_db, field):
        """Admins cannot demote or deactivate themselves, regardless of email case."""
        admin_user = MagicMock(spec=EmailUser)
        admin_user.email = "admin@example.com"
        admin_user.is_admin = True
        admin_user.is_active = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = admin_user
        mock_db.execute.return_value = mock_result

        with pytest.raises(ValueError, match="cannot demote or deactivate their own account"):
            await service.update_user(email="Admin@Example.COM", requesting_user_email=" ADMIN@example.com ", **{field: False})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("requesting_user_email", [None, "", "   "])
    async def test_update_user_admin_removal_requires_requester_identity(self, service, mock_db, requesting_user_email):
        """Admin removal fails closed when authenticated requester identity is absent."""
        admin_user = MagicMock(spec=EmailUser)
        admin_user.email = "admin@example.com"
        admin_user.is_admin = True
        admin_user.is_active = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = admin_user
        mock_db.execute.return_value = mock_result

        with pytest.raises(ValueError, match="Requesting user email is required"):
            await service.update_user(email="admin@example.com", is_admin=False, requesting_user_email=requesting_user_email)

    @pytest.mark.asyncio
    async def test_update_user_protect_all_admins_allows_other_updates(self, service, mock_db, monkeypatch):
        """Test that protect_all_admins still allows non-admin-related updates."""
        # First-Party
        from mcpgateway.config import settings

        monkeypatch.setattr(settings, "protect_all_admins", True)

        admin_user = MagicMock(spec=EmailUser)
        admin_user.email = "admin@example.com"
        admin_user.is_admin = True
        admin_user.is_active = True
        admin_user.password_hash = "old_hash"

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = admin_user
        mock_db.execute.return_value = mock_result

        result = await service.update_user(email="admin@example.com", full_name="New Name")
        assert admin_user.full_name == "New Name"
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_update_user_blocks_demote_last_active_admin(self, service, mock_db, monkeypatch):
        """Test update_user blocks demoting/deactivating the last active admin when protection is off."""
        # First-Party
        from mcpgateway.config import settings

        monkeypatch.setattr(settings, "protect_all_admins", False)

        admin_user = MagicMock(spec=EmailUser)
        admin_user.email = "admin@example.com"
        admin_user.is_admin = True
        admin_user.is_active = True

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = admin_user
        mock_db.execute.return_value = mock_result

        with patch.object(service, "is_last_active_admin", new=AsyncMock(return_value=True)):
            with pytest.raises(ValueError, match="last remaining active admin"):
                await service.update_user(email="admin@example.com", is_admin=False, requesting_user_email="other-admin@example.com")

    @pytest.mark.asyncio
    async def test_update_user_password_history_fail_closed_on_exception(self, service, mock_db, mock_user, mock_password_service):
        """Update user password fails closed when history check raises unexpected exception."""
        service.password_service = mock_password_service
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")
        mock_password_service.verify_password_async = AsyncMock(return_value=False)
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            mock_policy_service.check_password_history = AsyncMock(side_effect=RuntimeError("Database connection failed"))
            mock_policy_service_cls.return_value = mock_policy_service

            with pytest.raises(PasswordValidationError, match="Unable to verify password history"):
                await service.update_user(email="test@example.com", password="NewSecurePass4$xVeryLongForAdmin22!")  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_activate_user_success(self, service, mock_db, mock_user):
        """Test activating a user account."""
        mock_user.is_active = False
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.activate_user("test@example.com")

        assert mock_user.is_active is True
        assert result == mock_user
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_activate_user_not_found(self, service, mock_db):
        """Test activating non-existent user."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        with pytest.raises(ValueError, match="not found"):
            await service.activate_user("nonexistent@example.com")

    @pytest.mark.asyncio
    async def test_activate_user_database_error(self, service, mock_db, mock_user):
        """Test activating user with database error."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result
        mock_db.commit.side_effect = Exception("Database error")

        with pytest.raises(Exception, match="Database error"):
            await service.activate_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_deactivate_user_success(self, service, mock_db, mock_user):
        """Test deactivating a user account."""
        mock_user.is_active = True
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result

        result = await service.deactivate_user("test@example.com")

        assert mock_user.is_active is False
        assert result == mock_user
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_deactivate_user_active_admin_requires_requester_identity(self, service, mock_db, mock_user):
        """Direct service calls cannot bypass requester validation for admins."""
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with pytest.raises(ValueError, match="Requesting user email is required"):
            await service.deactivate_user("admin@example.com")

    @pytest.mark.asyncio
    async def test_deactivate_user_blocks_admin_self_deactivation(self, service, mock_db, mock_user):
        """Direct service calls enforce case-insensitive self-deactivation protection."""
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with pytest.raises(ValueError, match="cannot demote or deactivate their own account"):
            await service.deactivate_user("Admin@Example.com", requesting_user_email=" ADMIN@example.com ")

    @pytest.mark.asyncio
    async def test_deactivate_user_blocks_last_active_admin(self, service, mock_db, mock_user):
        """Direct service calls enforce last-active-admin protection."""
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch.object(service, "is_last_active_admin", new=AsyncMock(return_value=True)):
            with pytest.raises(ValueError, match="last remaining active admin"):
                await service.deactivate_user("admin@example.com", requesting_user_email="other-admin@example.com")

    @pytest.mark.asyncio
    async def test_deactivate_user_allows_peer_admin_deactivation(self, service, mock_db, mock_user):
        """Direct service calls allow peer deactivation when another admin remains."""
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch.object(service, "is_last_active_admin", new=AsyncMock(return_value=False)):
            result = await service.deactivate_user("admin@example.com", requesting_user_email="other-admin@example.com")

        assert result is mock_user
        assert mock_user.is_active is False
        mock_db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_deactivate_user_not_found(self, service, mock_db):
        """Test deactivating non-existent user."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        with pytest.raises(ValueError, match="not found"):
            await service.deactivate_user("nonexistent@example.com")

    @pytest.mark.asyncio
    async def test_deactivate_user_database_error(self, service, mock_db, mock_user):
        """Test deactivating user with database error."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_db.execute.return_value = mock_result
        mock_db.commit.side_effect = Exception("Database error")

        with pytest.raises(Exception, match="Database error"):
            await service.deactivate_user("test@example.com")

        mock_db.rollback.assert_called()


class TestEmailAuthServiceUserDeletion:
    """Tests for user deletion functionality."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.fixture(autouse=True)
    def patch_background_task_creation(self, monkeypatch):
        """Close fire-and-forget coroutines to avoid unawaited coroutine warnings."""

        def _close_task(coro):
            coro.close()
            return None

        monkeypatch.setattr("asyncio.create_task", _close_task)

    @pytest.fixture
    def mock_user(self):
        """Create a mock user object."""
        user = MagicMock(spec=EmailUser)
        user.email = "test@example.com"
        return user

    @pytest.fixture
    def mock_team(self):
        """Create a mock team object."""
        team = MagicMock(spec=EmailTeam)
        team.id = 1
        team.name = "Test Team"
        team.created_by = "test@example.com"
        return team

    @pytest.fixture
    def mock_team_member(self):
        """Create a mock team member object."""
        member = MagicMock(spec=EmailTeamMember)
        member.user_email = "other@example.com"
        member.team_id = 1
        member.role = "owner"
        return member

    @pytest.mark.asyncio
    async def test_delete_user_success(self, service, mock_db, mock_user):
        """Test successful user deletion including role cleanup."""
        # Setup mock returns
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_result.scalars.return_value.all.return_value = []  # No teams owned
        mock_db.execute.return_value = mock_result

        # Mock role_service to verify role deletion
        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=2)

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            result = await service.delete_user("test@example.com")

        assert result is True
        mock_role_svc.delete_all_user_roles.assert_called_once_with("test@example.com")
        mock_db.delete.assert_called_once_with(mock_user)
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_cache_invalidation_exception_is_non_fatal(self, service, mock_db, mock_user):
        """Test delete_user continues when auth cache invalidation fails."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_result.scalars.return_value.all.return_value = []  # No teams owned
        mock_db.execute.return_value = mock_result

        from mcpgateway.cache.auth_cache import auth_cache

        with (
            patch.object(auth_cache, "invalidate_user", new=AsyncMock(side_effect=RuntimeError("cache-down"))),
            patch.object(auth_cache, "invalidate_user_teams", new=AsyncMock(return_value=None)),
            patch.object(auth_cache, "invalidate_team_membership", new=AsyncMock(return_value=None)),
        ):
            result = await service.delete_user("test@example.com")

        assert result is True

    @pytest.mark.asyncio
    async def test_delete_user_cleans_join_request_and_related_fk_references(self, service, mock_db, mock_user):
        """Test user deletion clears join-request related FKs to avoid DB integrity errors."""
        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = []

        mock_no_gateways = MagicMock()
        mock_no_gateways.scalars.return_value.all.return_value = []

        mock_db.execute.side_effect = [mock_user_result, mock_teams_result, mock_no_gateways, MagicMock(), MagicMock()]

        query_mocks = {}

        def _build_query():
            q = MagicMock()
            q.filter.return_value = q
            q.order_by.return_value = q
            q.update.return_value = 0
            q.delete.return_value = 0
            q.first.return_value = None
            return q

        def _query(*entities):
            key = tuple(entities)
            if key not in query_mocks:
                query_mocks[key] = _build_query()
            return query_mocks[key]

        mock_db.query.side_effect = _query
        query_mocks[(EmailUser.email,)] = _build_query()
        query_mocks[(EmailUser.email,)].first.return_value = ("admin@example.com",)

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()
            return None

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                result = await service.delete_user("test@example.com")

        assert result is True
        query_mocks[(EmailTeamJoinRequest,)].update.assert_called_once_with({EmailTeamJoinRequest.reviewed_by: None}, synchronize_session=False)
        query_mocks[(EmailTeamJoinRequest,)].delete.assert_called_once_with(synchronize_session=False)
        query_mocks[(EmailTeamInvitation,)].update.assert_called_once_with({EmailTeamInvitation.invited_by: "admin@example.com"}, synchronize_session=False)
        query_mocks[(Role,)].update.assert_called_once_with({Role.created_by: "admin@example.com"}, synchronize_session=False)
        query_mocks[(UserRole,)].update.assert_called_once_with({UserRole.granted_by: "admin@example.com"}, synchronize_session=False)
        query_mocks[(TokenRevocation,)].update.assert_called_once_with({TokenRevocation.revoked_by: "admin@example.com"}, synchronize_session=False)
        query_mocks[(EmailTeamMember,)].update.assert_called_once_with({EmailTeamMember.invited_by: None}, synchronize_session=False)
        query_mocks[(EmailTeamMemberHistory,)].update.assert_called_once_with({EmailTeamMemberHistory.action_by: None}, synchronize_session=False)
        query_mocks[(PendingUserApproval,)].update.assert_called_once_with({PendingUserApproval.approved_by: None}, synchronize_session=False)
        query_mocks[(SSOAuthSession,)].update.assert_called_once_with({SSOAuthSession.user_email: None}, synchronize_session=False)

    @pytest.mark.asyncio
    async def test_delete_user_not_found(self, service, mock_db):
        """Test deleting non-existent user."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        def _close_task(coro):
            coro.close()
            return None

        with pytest.raises(ValueError, match="not found"):
            with patch("asyncio.create_task", side_effect=_close_task):
                await service.delete_user("nonexistent@example.com")

    @pytest.mark.asyncio
    async def test_delete_user_with_team_transfer(self, service, mock_db, mock_user, mock_team, mock_team_member):
        """Test deleting user who owns teams that can be transferred."""
        # First execute: get user
        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        # Second execute: get teams owned
        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = [mock_team]

        # Third execute: get potential new owners
        mock_members_result = MagicMock()
        mock_members_result.scalars.return_value.all.return_value = [mock_team_member]

        # Fourth execute: auth events (empty)
        # Fifth execute: team members (empty)
        mock_empty_result = MagicMock()

        mock_no_gateways = MagicMock()
        mock_no_gateways.scalars.return_value.all.return_value = []

        mock_db.execute.side_effect = [mock_user_result, mock_teams_result, mock_members_result, mock_no_gateways, mock_empty_result, mock_empty_result]

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()
            return None

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                result = await service.delete_user("test@example.com")

        assert result is True
        assert mock_team.created_by == "other@example.com"  # Ownership transferred
        mock_role_svc.delete_all_user_roles.assert_called_once_with("test@example.com")
        mock_db.delete.assert_called_once_with(mock_user)
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_with_personal_team(self, service, mock_db, mock_user, mock_team):
        """Test deleting user with single-member personal team."""
        # Setup single team member (just the user)
        single_member = MagicMock(spec=EmailTeamMember)
        single_member.user_email = "test@example.com"
        single_member.team_id = 1
        single_member.role = "owner"

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = [mock_team]

        # No other owners available
        mock_no_owners = MagicMock()
        mock_no_owners.scalars.return_value.all.return_value = []

        # Single member in team
        mock_single_member = MagicMock()
        mock_single_member.scalars.return_value.all.return_value = [single_member]

        mock_delete_history = MagicMock()
        mock_delete_team_members_for_team = MagicMock()
        mock_delete_team_members_all = MagicMock()
        mock_delete_auth_events = MagicMock()

        mock_no_gateways = MagicMock()
        mock_no_gateways.scalars.return_value.all.return_value = []

        mock_db.execute.side_effect = [
            mock_user_result,
            mock_teams_result,
            mock_no_owners,  # No other owners
            mock_single_member,  # Just the user as member
            mock_delete_history,  # Delete team member history records
            mock_delete_team_members_for_team,  # Delete team members (for the team)
            mock_no_gateways,  # No owned gateways
            mock_delete_team_members_all,  # Delete team members (remove user from all teams)
            mock_delete_auth_events,  # Delete auth events
        ]

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()
            return None

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                result = await service.delete_user("test@example.com")

        assert result is True
        mock_role_svc.delete_all_user_roles.assert_called_once_with("test@example.com")
        mock_db.delete.assert_any_call(mock_team)  # Team should be deleted
        mock_db.delete.assert_any_call(mock_user)  # User should be deleted
        mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_with_team_no_transfer_possible(self, service, mock_db, mock_user, mock_team):
        """Test deleting user who owns team with members but no other owners."""
        # Setup multiple members but no other owners
        members = [MagicMock(user_email="test@example.com", role="owner"), MagicMock(user_email="member1@example.com", role="member"), MagicMock(user_email="member2@example.com", role="member")]

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = [mock_team]

        mock_no_owners = MagicMock()
        mock_no_owners.scalars.return_value.all.return_value = []  # No other owners

        mock_members_result = MagicMock()
        mock_members_result.scalars.return_value.all.return_value = members

        mock_db.execute.side_effect = [mock_user_result, mock_teams_result, mock_no_owners, mock_members_result]

        with pytest.raises(ValueError, match="no other owners to transfer"):
            await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_database_error(self, service, mock_db, mock_user):
        """Test deleting user with database error."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result
        mock_db.commit.side_effect = Exception("Database error")

        with pytest.raises(Exception, match="Database error"):
            await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_integrity_error_raises_value_error(self, service, mock_db, mock_user):
        """FK constraint violation on commit raises ValueError with user-friendly message."""
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_user
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result
        mock_db.commit.side_effect = IntegrityError("fk violation", None, None)

        with pytest.raises(ValueError, match="Cannot delete user due to existing references"):
            await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_cascade_uses_savepoint(self, service, mock_db, mock_user, mock_team):
        """Personal team cascade deletion uses begin_nested() savepoint."""
        single_member = MagicMock(spec=EmailTeamMember)
        single_member.user_email = "test@example.com"
        single_member.team_id = 1

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = [mock_team]

        mock_no_owners = MagicMock()
        mock_no_owners.scalars.return_value.all.return_value = []

        mock_single_member = MagicMock()
        mock_single_member.scalars.return_value.all.return_value = [single_member]

        mock_empty = MagicMock()
        mock_no_gateways = MagicMock()
        mock_no_gateways.scalars.return_value.all.return_value = []

        mock_db.execute.side_effect = [
            mock_user_result,
            mock_teams_result,
            mock_no_owners,
            mock_single_member,
            mock_empty,  # delete history
            mock_empty,  # delete team members
            mock_no_gateways,  # no owned gateways
            mock_empty,  # delete user memberships
            mock_empty,  # delete auth events
        ]

        # begin_nested() must return a context manager
        mock_savepoint = MagicMock()
        mock_savepoint.__enter__ = MagicMock(return_value=mock_savepoint)
        mock_savepoint.__exit__ = MagicMock(return_value=False)
        mock_db.begin_nested.return_value = mock_savepoint

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            result = await service.delete_user("test@example.com")

        assert result is True
        mock_db.begin_nested.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_user_cascade_savepoint_failure_rolls_back(self, service, mock_db, mock_user, mock_team):
        """If cascade savepoint raises, the whole transaction rolls back."""
        single_member = MagicMock(spec=EmailTeamMember)
        single_member.user_email = "test@example.com"
        single_member.team_id = 1

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_teams_result = MagicMock()
        mock_teams_result.scalars.return_value.all.return_value = [mock_team]

        mock_no_owners = MagicMock()
        mock_no_owners.scalars.return_value.all.return_value = []

        mock_single_member = MagicMock()
        mock_single_member.scalars.return_value.all.return_value = [single_member]

        mock_db.execute.side_effect = [mock_user_result, mock_teams_result, mock_no_owners, mock_single_member]

        mock_savepoint = MagicMock()
        mock_savepoint.__enter__ = MagicMock(return_value=mock_savepoint)
        mock_savepoint.__exit__ = MagicMock(side_effect=Exception("savepoint failed"))
        mock_db.begin_nested.return_value = mock_savepoint

        with pytest.raises(Exception):
            await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_transfers_team_gateway_to_alternate_member(self, service, mock_db, mock_user):
        """Gateway owned by deleted user transfers to another active team member."""
        tool_mock = MagicMock(owner_email="test@example.com")
        resource_mock = MagicMock(owner_email="test@example.com")
        prompt_mock = MagicMock(owner_email="test@example.com")

        gw = MagicMock(spec=Gateway)
        gw.id = "gw-1"
        gw.name = "Team GW"
        gw.owner_email = "test@example.com"
        gw.visibility = "team"
        gw.team_id = "t1"
        gw.tools = [tool_mock]
        gw.resources = [resource_mock]
        gw.prompts = [prompt_mock]

        alt_member = MagicMock(spec=EmailTeamMember)
        alt_member.user_email = "alt@x.com"

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_no_teams = MagicMock()
        mock_no_teams.scalars.return_value.all.return_value = []

        mock_gateways = MagicMock()
        mock_gateways.scalars.return_value.all.return_value = [gw]

        mock_alt = MagicMock()
        mock_alt.scalars.return_value.first.return_value = alt_member

        # execute calls: user, teams, gateways, alternate member, team member delete, auth event delete
        mock_db.execute.side_effect = [mock_user_result, mock_no_teams, mock_gateways, mock_alt, MagicMock(), MagicMock()]

        def _build_query():
            q = MagicMock()
            q.filter.return_value = q
            q.order_by.return_value = q
            q.update.return_value = 0
            q.delete.return_value = 0
            q.first.return_value = None
            return q

        mock_db.query.side_effect = lambda *a: _build_query()

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()
            return None

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                result = await service.delete_user("test@example.com")

        assert result is True
        assert gw.owner_email == "alt@x.com"
        assert tool_mock.owner_email == "alt@x.com"
        assert resource_mock.owner_email == "alt@x.com"
        assert prompt_mock.owner_email == "alt@x.com"

    @pytest.mark.asyncio
    async def test_delete_user_transfers_gateway_to_platform_admin_fallback(self, service, mock_db, mock_user):
        """Public gateway falls back to platform_admin_email when no team alternate."""
        gw = MagicMock(spec=Gateway)
        gw.id = "gw-2"
        gw.name = "Public GW"
        gw.owner_email = "test@example.com"
        gw.visibility = "public"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_no_teams = MagicMock()
        mock_no_teams.scalars.return_value.all.return_value = []

        mock_gateways = MagicMock()
        mock_gateways.scalars.return_value.all.return_value = [gw]

        mock_admin_result = MagicMock()
        mock_admin_result.scalar_one_or_none.return_value = MagicMock(email="admin@x.com", is_active=True)

        # execute calls: user, teams, gateways, active platform admin, team member delete, auth event delete
        mock_db.execute.side_effect = [mock_user_result, mock_no_teams, mock_gateways, mock_admin_result, MagicMock(), MagicMock()]

        def _build_query():
            q = MagicMock()
            q.filter.return_value = q
            q.order_by.return_value = q
            q.update.return_value = 0
            q.delete.return_value = 0
            q.first.return_value = None
            return q

        mock_db.query.side_effect = lambda *a: _build_query()

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()
            return None

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                    mock_settings.platform_admin_email = "admin@x.com"
                    result = await service.delete_user("test@example.com")

        assert result is True
        assert gw.owner_email == "admin@x.com"

    @pytest.mark.asyncio
    async def test_delete_user_rejects_missing_platform_admin_fallback(self, service, mock_db, mock_user):
        """Reject deletion when the configured platform admin has no active user row."""
        gw = MagicMock(spec=Gateway)
        gw.id = "gw-4"
        gw.name = "Stale Admin GW"
        gw.owner_email = "test@example.com"
        gw.visibility = "public"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_no_teams = MagicMock()
        mock_no_teams.scalars.return_value.all.return_value = []

        mock_gateways = MagicMock()
        mock_gateways.scalars.return_value.all.return_value = [gw]

        # The active-user lookup returns no row for missing or inactive configured admins.
        mock_missing_admin = MagicMock()
        mock_missing_admin.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [mock_user_result, mock_no_teams, mock_gateways, mock_missing_admin, MagicMock()]

        def _build_query():
            q = MagicMock()
            q.filter.return_value = q
            q.order_by.return_value = q
            q.update.return_value = 0
            q.delete.return_value = 0
            q.first.return_value = None
            return q

        mock_db.query.side_effect = lambda *a: _build_query()

        mock_role_svc = MagicMock()
        mock_role_svc.delete_all_user_roles = AsyncMock(return_value=0)

        def _close_task(coro):
            coro.close()

        with patch.object(type(service), "role_service", new_callable=lambda: property(lambda self: mock_role_svc)):
            with patch("asyncio.create_task", side_effect=_close_task):
                with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                    mock_settings.platform_admin_email = "stale-admin@x.com"
                    with pytest.raises(ValueError, match="orphaned"):
                        await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_delete_user_raises_if_gateway_would_be_orphaned(self, service, mock_db, mock_user):
        """Raise ValueError when gateway would be orphaned (no alternate, no admin)."""
        gw = MagicMock(spec=Gateway)
        gw.id = "gw-3"
        gw.name = "Orphan GW"
        gw.owner_email = "test@example.com"
        gw.visibility = "public"
        gw.team_id = None
        gw.tools = []
        gw.resources = []
        gw.prompts = []

        mock_user_result = MagicMock()
        mock_user_result.scalar_one_or_none.return_value = mock_user

        mock_no_teams = MagicMock()
        mock_no_teams.scalars.return_value.all.return_value = []

        mock_gateways = MagicMock()
        mock_gateways.scalars.return_value.all.return_value = [gw]

        mock_db.execute.side_effect = [mock_user_result, mock_no_teams, mock_gateways]

        def _close_task(coro):
            coro.close()
            return None

        with patch("asyncio.create_task", side_effect=_close_task):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.platform_admin_email = None
                with pytest.raises(ValueError, match="orphaned"):
                    await service.delete_user("test@example.com")

        mock_db.rollback.assert_called()


class TestEmailAuthServiceAdminCounting:
    """Tests for admin user counting functionality."""

    @pytest.fixture
    def mock_db(self):
        """Create mock database session."""
        return MagicMock(spec=Session)

    @pytest.fixture
    def service(self, mock_db):
        """Create email auth service instance."""
        return EmailAuthService(mock_db)

    @pytest.mark.asyncio
    async def test_count_active_admin_users(self, service, mock_db):
        """Test counting active admin users."""
        mock_result = MagicMock()
        mock_result.scalar.return_value = 3
        mock_db.execute.return_value = mock_result

        result = await service.count_active_admin_users()

        assert result == 3
        mock_db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_count_active_admin_users_none(self, service, mock_db):
        """Test counting when no active admins."""
        mock_result = MagicMock()
        mock_result.scalar.return_value = None
        mock_db.execute.return_value = mock_result

        result = await service.count_active_admin_users()

        assert result == 0

    @pytest.mark.asyncio
    async def test_is_last_active_admin_true(self, service, mock_db):
        """Test checking if user is last active admin - true case."""
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user]
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("admin@example.com")

        assert result is True
        stmt = mock_db.execute.call_args.args[0]
        assert stmt._for_update_arg is not None

    @pytest.mark.asyncio
    async def test_is_last_active_admin_false_multiple_admins(self, service, mock_db):
        """Test checking if user is last active admin - false due to multiple admins."""
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "admin@example.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        other_admin = MagicMock(spec=EmailUser)
        other_admin.email = "other@example.com"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user, other_admin]
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("admin@example.com")

        assert result is False

    @pytest.mark.asyncio
    async def test_is_last_active_admin_false_not_admin(self, service, mock_db):
        """Test checking if non-admin user is last active admin."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("user@example.com")

        assert result is False

    @pytest.mark.asyncio
    async def test_is_last_active_admin_false_inactive(self, service, mock_db):
        """Test checking if inactive admin is last active admin."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("admin@example.com")

        assert result is False

    @pytest.mark.asyncio
    async def test_is_last_active_admin_user_not_found(self, service, mock_db):
        """Test checking if non-existent user is last active admin."""
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("nonexistent@example.com")

        assert result is False

    # ---- _escape_like ---- #
    def test_escape_like_backslash(self, service):
        """Backslashes are escaped in LIKE patterns."""
        assert service._escape_like("test\\val") == "test\\\\val"

    def test_escape_like_percent(self, service):
        """Percent signs are escaped in LIKE patterns."""
        assert service._escape_like("100%") == "100\\%"

    def test_escape_like_underscore(self, service):
        """Underscores are escaped in LIKE patterns."""
        assert service._escape_like("user_name") == "user\\_name"

    def test_escape_like_combined(self, service):
        """Combined special characters are all escaped."""
        result = service._escape_like("a\\b%c_d")
        assert result == "a\\\\b\\%c\\_d"

    # ---- count_users ---- #
    @pytest.mark.asyncio
    async def test_count_users_success(self, service, mock_db):
        """count_users returns count from DB."""
        mock_db.execute.return_value.scalar.return_value = 42
        result = await service.count_users()
        assert result == 42

    @pytest.mark.asyncio
    async def test_count_users_none_returns_zero(self, service, mock_db):
        """count_users returns 0 when scalar is None."""
        mock_db.execute.return_value.scalar.return_value = None
        result = await service.count_users()
        assert result == 0

    @pytest.mark.asyncio
    async def test_count_users_error_returns_zero(self, service, mock_db):
        """count_users returns 0 on exception."""
        mock_db.execute.side_effect = Exception("db error")
        result = await service.count_users()
        assert result == 0

    # ---- count_active_admin_users ---- #
    @pytest.mark.asyncio
    async def test_count_active_admin_users_additional_case(self, service, mock_db):
        """count_active_admin_users returns count."""
        mock_db.execute.return_value.scalar.return_value = 3
        result = await service.count_active_admin_users()
        assert result == 3

    @pytest.mark.asyncio
    async def test_count_active_admin_users_none_additional_case(self, service, mock_db):
        """count_active_admin_users returns 0 when None."""
        mock_db.execute.return_value.scalar.return_value = None
        result = await service.count_active_admin_users()
        assert result == 0

    # ---- list_users with search ---- #
    @pytest.mark.asyncio
    async def test_list_users_with_search(self, service, mock_db):
        """list_users with search parameter filters results."""
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "john@test.com"
        mock_user.created_at = datetime(2024, 1, 1, tzinfo=timezone.utc)
        mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_user]

        result = await service.list_users(search="john", limit=50)
        assert len(result.data) == 1

    @pytest.mark.asyncio
    async def test_list_users_page_based(self, service, mock_db):
        """list_users with page parameter returns pagination metadata."""
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "user@test.com"
        mock_user.created_at = datetime(2024, 1, 1, tzinfo=timezone.utc)

        # Mock count for pagination
        count_result = MagicMock()
        count_result.scalar.return_value = 1
        # Mock data query
        data_result = MagicMock()
        data_result.scalars.return_value.all.return_value = [mock_user]

        mock_db.execute.side_effect = [count_result, data_result]

        result = await service.list_users(page=1, per_page=10)
        assert result.data is not None

    # ---- get_auth_events ---- #
    @pytest.mark.asyncio
    async def test_get_auth_events_success(self, service, mock_db):
        """get_auth_events returns events."""
        mock_event = MagicMock(spec=EmailAuthEvent)
        mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_event]
        result = await service.get_auth_events(email="user@test.com")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_auth_events_error(self, service, mock_db):
        """get_auth_events returns empty list on error."""
        mock_db.execute.side_effect = Exception("db error")
        result = await service.get_auth_events()
        assert result == []

    # ---- is_last_active_admin true case ---- #
    @pytest.mark.asyncio
    async def test_is_last_active_admin_true_additional_case(self, service, mock_db):
        """is_last_active_admin returns True when only 1 active admin."""
        mock_user = MagicMock()
        mock_user.email = "admin@test.com"
        mock_user.is_admin = True
        mock_user.is_active = True
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_user]
        mock_db.execute.return_value = mock_result

        result = await service.is_last_active_admin("admin@test.com")
        assert result is True

    # =========================================================================
    # Password Policy Fallback Tests (Coverage for lines 294-320, 1145-1146, 1152-1154)
    # =========================================================================

    def test_validate_password_legacy_fallback_on_import_error(self, service, mock_db):
        """Test legacy password validation when PasswordPolicyService import fails."""
        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_min_length = 10
                mock_settings.password_require_uppercase = True
                mock_settings.password_require_lowercase = True
                mock_settings.password_require_numbers = True
                mock_settings.password_require_special = True

                # Test password too short
                with pytest.raises(PasswordValidationError, match="at least 10 characters"):
                    service.validate_password("Short1!", "user@example.com")

                # Test missing uppercase
                with pytest.raises(PasswordValidationError, match="uppercase letter"):
                    service.validate_password("lowercase123!", "user@example.com")

                # Test missing lowercase
                with pytest.raises(PasswordValidationError, match="lowercase letter"):
                    service.validate_password("UPPERCASE123!", "user@example.com")

                # Test missing numbers
                with pytest.raises(PasswordValidationError, match="number"):
                    service.validate_password("NoNumbers!", "user@example.com")

                # Test missing special characters
                with pytest.raises(PasswordValidationError, match="special character"):
                    service.validate_password("NoSpecial123", "user@example.com")

                # Test valid password passes all checks
                result = service.validate_password("ValidPass123!", "user@example.com")
                assert result is True

    def test_validate_password_legacy_fallback_minimal_requirements(self, service, mock_db):
        """Test legacy validation with minimal requirements (all checks disabled)."""
        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_min_length = 8
                mock_settings.password_require_uppercase = False
                mock_settings.password_require_lowercase = False
                mock_settings.password_require_numbers = False
                mock_settings.password_require_special = False

                # Simple 8-char password should pass
                result = service.validate_password("simple12", "user@example.com")
                assert result is True

    @pytest.mark.asyncio
    async def test_change_password_history_fallback_on_import_error(self, service, mock_db):
        """Test password history fallback when PasswordPolicyService import fails."""
        # Create mock password service
        mock_password_service = MagicMock(spec=Argon2PasswordService)
        mock_password_service.verify_password.side_effect = [True, False]
        mock_password_service.verify_password_async = AsyncMock(side_effect=[True, False])
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")
        service.password_service = mock_password_service

        # Create mock user
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "test@example.com"
        mock_user.password_hash = "old_hashed_password"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                # Configure all settings needed for legacy validation
                mock_settings.password_prevent_reuse = True
                mock_settings.password_policy_enabled = True
                mock_settings.password_min_length = 8
                mock_settings.password_require_uppercase = False
                mock_settings.password_require_lowercase = False
                mock_settings.password_require_numbers = False
                mock_settings.password_require_special = False

                result = await service.change_password(
                    email="test@example.com",
                    old_password="OldSecurePass4$x!",  # pragma: allowlist secret
                    new_password="NewSecurePass4$x!",  # pragma: allowlist secret
                )

                assert result is True
                mock_db.commit.assert_called()

    @pytest.mark.asyncio
    async def test_change_password_history_fallback_rejects_same_password(self, service, mock_db):
        """Test password history fallback rejects same password when PasswordPolicyService import fails."""
        # Create mock password service
        mock_password_service = MagicMock(spec=Argon2PasswordService)
        mock_password_service.verify_password.return_value = True
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        service.password_service = mock_password_service

        # Create mock user
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "test@example.com"
        mock_user.password_hash = "hashed_password"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService", side_effect=ImportError("Module not found")):
            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                # Configure all settings needed for legacy validation
                mock_settings.password_prevent_reuse = True
                mock_settings.password_policy_enabled = True
                mock_settings.password_min_length = 8
                mock_settings.password_require_uppercase = False
                mock_settings.password_require_lowercase = False
                mock_settings.password_require_numbers = False
                mock_settings.password_require_special = False

                with pytest.raises(PasswordValidationError, match="must be different from current password"):
                    await service.change_password(
                        email="test@example.com",
                        old_password="SameSecurePass4$x!",  # pragma: allowlist secret
                        new_password="SameSecurePass4$x!",  # pragma: allowlist secret
                    )

    @pytest.mark.asyncio
    async def test_change_password_history_fail_closed_on_exception(self, service, mock_db):
        """Test password history fails closed when PasswordPolicyService check raises non-policy exception."""
        # Create mock password service
        mock_password_service = MagicMock(spec=Argon2PasswordService)
        mock_password_service.verify_password.side_effect = [True, False]
        mock_password_service.verify_password_async = AsyncMock(side_effect=[True, False])
        mock_password_service.hash_password_async = AsyncMock(return_value="new_hashed_password")
        service.password_service = mock_password_service

        # Create mock user
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "test@example.com"
        mock_user.password_hash = "old_hashed_password"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            # Simulate a non-PasswordPolicyError exception (e.g., database error)
            mock_policy_service.check_password_history = AsyncMock(side_effect=RuntimeError("Database connection failed"))
            mock_policy_service_cls.return_value = mock_policy_service

            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_prevent_reuse = True

                # Should fail closed and reject the password change
                with pytest.raises(PasswordValidationError, match="Unable to verify password history"):
                    await service.change_password(email="test@example.com", old_password="OldSecurePass4$x!", new_password="NewSecurePass4$x!")  # pragma: allowlist secret  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_change_password_history_fail_closed_rejects_same_on_exception(self, service, mock_db):
        """Test password history fails closed even when new password matches current."""
        # Create mock password service
        mock_password_service = MagicMock(spec=Argon2PasswordService)
        mock_password_service.verify_password.side_effect = [True, True]
        mock_password_service.verify_password_async = AsyncMock(side_effect=[True, True])
        service.password_service = mock_password_service

        # Create mock user
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "test@example.com"
        mock_user.password_hash = "old_hashed_password"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            # Simulate a non-PasswordPolicyError exception (e.g., database error)
            mock_policy_service.check_password_history = AsyncMock(side_effect=RuntimeError("Database connection failed"))
            mock_policy_service_cls.return_value = mock_policy_service

            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_prevent_reuse = True

                # Should fail closed and reject the password change
                with pytest.raises(PasswordValidationError, match="Unable to verify password history"):
                    await service.change_password(email="test@example.com", old_password="OldSecurePass4$x!", new_password="OldSecurePass4$x!")  # pragma: allowlist secret  # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_change_password_history_fallback_rejects_same_on_exception(self, service, mock_db):
        """Test password history fallback rejects same password when PasswordPolicyService check raises exception."""
        # Create mock password service
        mock_password_service = MagicMock(spec=Argon2PasswordService)
        mock_password_service.verify_password.return_value = True
        mock_password_service.verify_password_async = AsyncMock(return_value=True)
        service.password_service = mock_password_service

        # Create mock user
        mock_user = MagicMock(spec=EmailUser)
        mock_user.email = "test@example.com"
        mock_user.password_hash = "hashed_password"
        mock_user.is_active = True
        mock_user.is_account_locked.return_value = False

        mock_db.execute.return_value.scalar_one_or_none.return_value = mock_user

        with patch("mcpgateway.services.password_policy_service.PasswordPolicyService") as mock_policy_service_cls:
            mock_policy_service = AsyncMock()
            # Simulate a non-PasswordPolicyError exception
            mock_policy_service.check_password_history = AsyncMock(side_effect=RuntimeError("Database error"))
            mock_policy_service_cls.return_value = mock_policy_service

            with patch("mcpgateway.services.email_auth_service.settings") as mock_settings:
                mock_settings.password_prevent_reuse = True

                with pytest.raises(PasswordValidationError, match="Unable to verify password history"):
                    await service.change_password(
                        email="test@example.com",
                        old_password="SameSecurePass4$x!",  # pragma: allowlist secret
                        new_password="SameSecurePass4$x!",  # pragma: allowlist secret
                    )
