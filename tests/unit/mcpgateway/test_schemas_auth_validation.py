# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_schemas_auth_validation.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Schema auth validation tests to improve coverage.
"""

# Standard
from unittest.mock import Mock

# Third-Party
from pydantic import SecretStr, ValidationError
import pytest

# First-Party
from mcpgateway.config import settings
from mcpgateway.schemas import (
    _encode_auth_headers_list,
    A2AAgentCreate,
    A2AAgentUpdate,
    AdminCreateUserRequest,
    EmailRegistrationRequest,
    GatewayCreate,
    GatewayUpdate,
    PublicRegistrationRequest,
    ToolCreate,
    ToolRead,
    ToolUpdate,
)
from mcpgateway.utils.services_auth import decode_auth


@pytest.mark.parametrize("value", ["none", "NONE", "NoNe"])
def test_nested_tool_none_auth_normalized(value):
    """Nested tool authentication uses the canonical no-auth value."""
    # First-Party
    from mcpgateway.schemas import AuthenticationValues

    assert AuthenticationValues(auth_type=value).auth_type == ""
    assert AuthenticationValues().auth_type is None
    create = ToolCreate(name="test", url="https://example.com", request_type="POST", auth={"auth_type": value})
    update = ToolUpdate(auth={"auth_type": value})
    assert create.auth.auth_type == ""
    assert update.auth.auth_type == ""
    assert ToolUpdate().auth is None
    with pytest.raises(ValidationError):
        ToolUpdate(auth={"auth_type": "OAuth"})


def test_tool_read_normalizes_legacy_no_auth():
    """Serialize a nested legacy auth type as canonical no-auth."""
    read = ToolRead(
        id="tool-id",
        original_name="tool",
        name="tool",
        custom_name="tool",
        custom_name_slug="tool",
        gateway_slug="",
        url="https://example.com",
        description=None,
        request_type="GET",
        integration_type="REST",
        headers=None,
        input_schema={},
        annotations=None,
        jsonpath_filter=None,
        auth={"auth_type": "none"},
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        enabled=True,
        deprecated=False,
        reachable=True,
        gateway_id=None,
    )
    assert read.model_dump()["auth"]["auth_type"] == ""


def test_gateway_create_authheaders_multi_duplicate(caplog):
    caplog.set_level("WARNING", logger="mcpgateway.schemas")
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="authheaders",
        auth_headers=[{"key": "X-Token", "value": "a"}, {"key": "X-Token", "value": "b"}],
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["X-Token"] == "b"
    assert any("Duplicate header keys detected" in rec.message for rec in caplog.records)


def test_gateway_create_authheaders_invalid_key():
    with pytest.raises(ValueError):
        GatewayCreate(
            name="gw",
            url="https://example.com",
            auth_type="authheaders",
            auth_headers=[{"key": "X:Bad", "value": "v"}],
        )


def test_gateway_create_authheaders_missing_key():
    with pytest.raises(ValueError):
        GatewayCreate(
            name="gw",
            url="https://example.com",
            auth_type="authheaders",
            auth_headers=[{"value": "v"}],
        )


def test_gateway_create_legacy_header():
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="authheaders",
        auth_header_key="X-Api-Key",
        auth_header_value="secret",
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["X-Api-Key"] == "secret"


def test_gateway_create_query_param_disabled(monkeypatch):
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", False)
    with pytest.raises(ValueError):
        GatewayCreate(
            name="gw",
            url="https://example.com",
            auth_type="query_param",
            auth_query_param_key="api_key",
            auth_query_param_value=SecretStr("secret"),
        )


def test_gateway_create_query_param_host_not_allowed(monkeypatch):
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", True)
    monkeypatch.setattr(settings, "insecure_queryparam_auth_allowed_hosts", ["allowed.com"])
    with pytest.raises(ValueError):
        GatewayCreate(
            name="gw",
            url="https://bad.com/path",
            auth_type="query_param",
            auth_query_param_key="api_key",
            auth_query_param_value=SecretStr("secret"),
        )


def test_gateway_create_query_param_valid(monkeypatch):
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", True)
    monkeypatch.setattr(settings, "insecure_queryparam_auth_allowed_hosts", [])
    gateway = GatewayCreate(
        name="gw",
        url="https://good.com/path",
        auth_type="query_param",
        auth_query_param_key="api_key",
        auth_query_param_value=SecretStr("secret"),
    )
    assert gateway.auth_query_param_key == "api_key"


def test_gateway_update_query_param_missing_value():
    with pytest.raises(ValueError):
        GatewayUpdate(auth_type="query_param", auth_query_param_key="api_key")


def test_a2a_agent_create_auth_basic():
    agent = A2AAgentCreate(
        name="agent",
        endpoint_url="https://example.com",
        auth_type="basic",
        auth_username="user",
        auth_password="pass",  # HashiCorpIgnore
    )
    decoded = decode_auth(agent.auth_value)
    assert decoded["Authorization"].startswith("Basic ")


def test_a2a_agent_create_bearer_missing_token():
    with pytest.raises(ValueError):
        A2AAgentCreate(
            name="agent",
            endpoint_url="https://example.com",
            auth_type="bearer",
        )


def test_a2a_agent_create_authheaders_invalid_key():
    with pytest.raises(ValueError):
        A2AAgentCreate(
            name="agent",
            endpoint_url="https://example.com",
            auth_type="authheaders",
            auth_headers=[{"key": "Bad:Key", "value": "v"}],
        )


def test_a2a_agent_create_query_param_disabled(monkeypatch):
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", False)
    with pytest.raises(ValueError):
        A2AAgentCreate(
            name="agent",
            endpoint_url="https://example.com",
            auth_type="query_param",
            auth_query_param_key="api_key",
            auth_query_param_value=SecretStr("secret"),
        )


def test_a2a_agent_create_query_param_host_allowlist(monkeypatch):
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", True)
    monkeypatch.setattr(settings, "insecure_queryparam_auth_allowed_hosts", ["allowed.com"])
    with pytest.raises(ValueError):
        A2AAgentCreate(
            name="agent",
            endpoint_url="https://bad.com",
            auth_type="query_param",
            auth_query_param_key="api_key",
            auth_query_param_value=SecretStr("secret"),
        )


def test_a2a_agent_update_query_param_missing_value():
    with pytest.raises(ValueError):
        A2AAgentUpdate(auth_type="query_param", auth_query_param_key="api_key")


# =========================================================================
# auth_type error message consistency tests (PR #3246)
# Verify error messages reference "authheaders" (not "headers").
# =========================================================================


def test_gateway_create_invalid_auth_type_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(name="gw", url="https://example.com", auth_type="bogus")
    assert "authheaders" in str(exc_info.value)


def test_gateway_create_authheaders_empty_headers_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(name="gw", url="https://example.com", auth_type="authheaders", auth_headers=[{"key": "", "value": "v"}])
    assert "authheaders" in str(exc_info.value).lower()


def test_gateway_create_authheaders_missing_legacy_fields_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(name="gw", url="https://example.com", auth_type="authheaders")
    assert "authheaders" in str(exc_info.value).lower()


def test_gateway_update_invalid_auth_type_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayUpdate(auth_type="bogus")
    assert "authheaders" in str(exc_info.value)


def test_gateway_update_authheaders_empty_headers_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayUpdate(auth_type="authheaders", auth_headers=[{"key": "", "value": "v"}])
    assert "authheaders" in str(exc_info.value).lower()


def test_gateway_update_authheaders_missing_legacy_fields_message():
    with pytest.raises(ValidationError) as exc_info:
        GatewayUpdate(auth_type="authheaders")
    assert "authheaders" in str(exc_info.value).lower()


@pytest.mark.parametrize("field,value", [("auth_token", "tok"), ("auth_password", "pw"), ("auth_header_value", "hv")])
def test_gateway_update_credential_field_without_auth_type_rejected(field, value):
    """issue #6704 follow-up: omitting auth_type while rotating a credential field used to
    silently wipe the gateway's stored credential (GatewayService.update_gateway decoded a
    None auth_value to {}). Reject the ambiguous request instead."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayUpdate(**{field: value})
    assert "auth_type is required" in str(exc_info.value)


def test_gateway_update_credential_rotation_with_auth_type_still_works():
    """Resubmitting auth_type alongside the credential field must still succeed."""
    gateway = GatewayUpdate(auth_type="bearer", auth_token="new-token")  # pragma: allowlist secret
    assert gateway.auth_value is not None


def test_a2a_agent_create_invalid_auth_type_message():
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentCreate(name="agent", endpoint_url="https://example.com", auth_type="bogus")
    assert "authheaders" in str(exc_info.value)


def test_a2a_agent_create_authheaders_missing_legacy_fields_message():
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentCreate(name="agent", endpoint_url="https://example.com", auth_type="authheaders")
    assert "authheaders" in str(exc_info.value).lower()


def test_a2a_agent_update_invalid_auth_type_message():
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentUpdate(auth_type="bogus")
    assert "authheaders" in str(exc_info.value)


def test_a2a_agent_update_authheaders_missing_legacy_fields_message():
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentUpdate(auth_type="authheaders")
    assert "authheaders" in str(exc_info.value).lower()


@pytest.mark.parametrize("field,value", [("auth_token", "tok"), ("auth_password", "pw"), ("auth_header_value", "hv")])
def test_a2a_agent_update_credential_field_without_auth_type_rejected(field, value):
    """issue #6704 follow-up: omitting auth_type while rotating a credential field used to
    silently no-op (A2AAgentService.update_agent never recomputed auth_value). Reject the
    ambiguous request instead."""
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentUpdate(**{field: value})
    assert "auth_type is required" in str(exc_info.value)


def test_a2a_agent_update_credential_rotation_with_auth_type_still_works():
    """Resubmitting auth_type alongside the credential field must still succeed."""
    agent = A2AAgentUpdate(auth_type="bearer", auth_token="new-token")  # pragma: allowlist secret
    assert agent.auth_value is not None


# =========================================================================
# PublicRegistrationRequest Schema Tests
# =========================================================================


def test_public_registration_request_valid():
    """Test PublicRegistrationRequest with valid data."""
    request = PublicRegistrationRequest(
        email="test@example.com",
        password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
        full_name="Test User",
    )
    assert request.email == "test@example.com"
    assert request.password == "SecurePass123!"
    assert request.full_name == "Test User"


def test_public_registration_request_password_required():
    """Test PublicRegistrationRequest requires password (not optional)."""
    with pytest.raises(ValueError):
        PublicRegistrationRequest(
            email="test@example.com",
            full_name="Test User",
        )


def test_public_registration_request_password_too_short():
    """Test PublicRegistrationRequest rejects short password."""
    with pytest.raises(ValueError, match="at least 8 characters"):
        PublicRegistrationRequest(
            email="test@example.com",
            password="Short1!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
        )


def test_public_registration_request_invalid_email():
    """Test PublicRegistrationRequest rejects invalid email."""
    with pytest.raises(ValueError):
        PublicRegistrationRequest(
            email="not-an-email",
            password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
        )


def test_public_registration_request_rejects_admin_fields():
    """Test PublicRegistrationRequest rejects is_admin/is_active/password_change_required (extra=forbid)."""
    with pytest.raises(ValueError):
        PublicRegistrationRequest(
            email="test@example.com",
            password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
            is_admin=True,
        )
    with pytest.raises(ValueError):
        PublicRegistrationRequest(
            email="test@example.com",
            password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
            is_active=False,
        )
    with pytest.raises(ValueError):
        PublicRegistrationRequest(
            email="test@example.com",
            password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
            password_change_required=True,
        )


# =========================================================================
# AdminCreateUserRequest Schema Tests
# =========================================================================


def test_admin_create_user_request_valid():
    """Test AdminCreateUserRequest with password provided."""
    request = AdminCreateUserRequest(
        email="test@example.com",
        password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
        full_name="Test User",
    )
    assert request.email == "test@example.com"
    assert request.password == "SecurePass123!"
    assert request.full_name == "Test User"
    assert request.is_admin is False
    assert request.is_active is True
    assert request.password_change_required is False


def test_admin_create_user_request_password_required():
    """Test AdminCreateUserRequest requires password (not optional)."""
    with pytest.raises(ValueError):
        AdminCreateUserRequest(
            email="test@example.com",
            full_name="Test User",
        )


def test_admin_create_user_request_with_all_fields():
    """Test AdminCreateUserRequest with all fields set."""
    request = AdminCreateUserRequest(
        email="complete@example.com",
        password="CompletePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
        full_name="Complete User",
        is_admin=True,
        is_active=False,
        password_change_required=True,
    )
    assert request.email == "complete@example.com"
    assert request.password == "CompletePass123!"  # pragma: allowlist secret # HashiCorpIgnore
    assert request.full_name == "Complete User"
    assert request.is_admin is True
    assert request.is_active is False
    assert request.password_change_required is True


def test_admin_create_user_request_password_too_short():
    """Test AdminCreateUserRequest rejects short password."""
    with pytest.raises(ValueError, match="at least 8 characters"):
        AdminCreateUserRequest(
            email="test@example.com",
            password="Short1!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
        )


def test_admin_create_user_request_invalid_email():
    """Test AdminCreateUserRequest rejects invalid email."""
    with pytest.raises(ValueError):
        AdminCreateUserRequest(
            email="not-an-email",
            password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
            full_name="Test User",
        )


def test_admin_create_user_request_with_is_active_false():
    """Test AdminCreateUserRequest with is_active=False."""
    request = AdminCreateUserRequest(
        email="inactive@example.com",
        password="SecurePass123!",  # pragma: allowlist secret  # HashiCorpIgnore
        full_name="Inactive User",
        is_active=False,
    )
    assert request.is_active is False


def test_admin_create_user_request_with_pcr_true():
    """Test AdminCreateUserRequest with password_change_required=True."""
    request = AdminCreateUserRequest(
        email="pwchange@example.com",
        password="TempPass123!",  # pragma: allowlist secret  # HashiCorpIgnore
        full_name="PCR User",
        password_change_required=True,
    )
    assert request.password_change_required is True


def test_email_registration_request_deprecated_alias():
    """Test EmailRegistrationRequest is a deprecated alias for AdminCreateUserRequest."""
    assert EmailRegistrationRequest is AdminCreateUserRequest


# =========================================================================
# normalize_auth_type validator tests
# Verify that "none" and "None" strings are converted to Python None
# =========================================================================


def test_gateway_create_auth_type_none_lowercase():
    """Test GatewayCreate converts auth_type='none' to empty string."""
    gateway = GatewayCreate(name="gw", url="https://example.com", auth_type="none")
    assert gateway.auth_type == ""
    assert gateway.auth_value is None


def test_gateway_create_auth_type_none_capitalized():
    """Test GatewayCreate converts auth_type='None' to empty string."""
    gateway = GatewayCreate(name="gw", url="https://example.com", auth_type="None")
    assert gateway.auth_type == ""
    assert gateway.auth_value is None


def test_gateway_update_auth_type_none_lowercase():
    """Test GatewayUpdate converts auth_type='none' to empty string."""
    gateway = GatewayUpdate(auth_type="none")
    assert gateway.auth_type == ""


def test_gateway_update_auth_type_none_capitalized():
    """Test GatewayUpdate converts auth_type='None' to empty string."""
    gateway = GatewayUpdate(auth_type="None")
    assert gateway.auth_type == ""


def test_a2a_agent_create_auth_type_none_lowercase():
    """Test A2AAgentCreate converts auth_type='none' to empty string."""
    agent = A2AAgentCreate(name="agent", endpoint_url="https://example.com", auth_type="none")
    assert agent.auth_type == ""
    assert agent.auth_value is None


def test_a2a_agent_create_auth_type_none_capitalized():
    """Test A2AAgentCreate converts auth_type='None' to empty string."""
    agent = A2AAgentCreate(name="agent", endpoint_url="https://example.com", auth_type="None")
    assert agent.auth_type == ""
    assert agent.auth_value is None


def test_a2a_agent_update_auth_type_none_lowercase():
    """Test A2AAgentUpdate converts auth_type='none' to empty string."""
    agent = A2AAgentUpdate(auth_type="none")
    assert agent.auth_type == ""


def test_a2a_agent_update_auth_type_none_capitalized():
    """Test A2AAgentUpdate converts auth_type='None' to empty string."""
    agent = A2AAgentUpdate(auth_type="None")
    assert agent.auth_type == ""


# =========================================================================
# validate_auth_query_param_key validator tests
# Verify that empty string for auth_query_param_key raises validation error
# =========================================================================


def test_gateway_create_query_param_empty_key(monkeypatch):
    """Test GatewayCreate rejects empty auth_query_param_key."""
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", True)
    with pytest.raises(ValidationError, match="auth_query_param_key is required"):
        GatewayCreate(
            name="gw",
            url="https://example.com",
            auth_type="query_param",
            auth_query_param_key="",
            auth_query_param_value=SecretStr("secret"),
        )


def test_gateway_update_query_param_empty_key(monkeypatch):
    """Test GatewayUpdate rejects empty auth_query_param_key."""
    monkeypatch.setattr(settings, "insecure_allow_queryparam_auth", True)
    with pytest.raises(ValidationError, match="auth_query_param_key is required"):
        GatewayUpdate(
            auth_type="query_param",
            auth_query_param_key="",
            auth_query_param_value=SecretStr("secret"),
        )


# =========================================================================
# _process_auth_fields: auth_type is None branch (lines 3181, 3535, 5004, 5356)
# The auth_value field_validator returns early before calling _process_auth_fields
# when auth_type is None, so these branches are only reachable via direct call.
# =========================================================================


def test_gateway_create_process_auth_fields_none_auth_type():
    """GatewayCreate._process_auth_fields returns None when auth_type is None or empty string."""
    info = Mock()
    info.data = {"auth_type": None}
    assert GatewayCreate._process_auth_fields(info) is None

    # Empty string should also return None (clear auth sentinel)
    info.data = {"auth_type": ""}
    assert GatewayCreate._process_auth_fields(info) is None


def test_gateway_update_process_auth_fields_none_auth_type():
    """GatewayUpdate._process_auth_fields returns None when auth_type is None or empty string."""
    info = Mock()
    info.data = {"auth_type": None}
    assert GatewayUpdate._process_auth_fields(info) is None

    # Empty string should also return None (clear auth sentinel)
    info.data = {"auth_type": ""}
    assert GatewayUpdate._process_auth_fields(info) is None


def test_a2a_agent_create_process_auth_fields_none_auth_type():
    """A2AAgentCreate._process_auth_fields returns None when auth_type is None or empty string."""
    info = Mock()
    info.data = {"auth_type": None}
    assert A2AAgentCreate._process_auth_fields(info) is None

    # Empty string should also return None (clear auth sentinel)
    info.data = {"auth_type": ""}
    assert A2AAgentCreate._process_auth_fields(info) is None


def test_a2a_agent_update_process_auth_fields_none_auth_type():
    """A2AAgentUpdate._process_auth_fields returns None when auth_type is None or empty string."""
    info = Mock()
    info.data = {"auth_type": None}
    assert A2AAgentUpdate._process_auth_fields(info) is None

    # Empty string should also return None (clear auth sentinel)
    info.data = {"auth_type": ""}
    assert A2AAgentUpdate._process_auth_fields(info) is None


def test_a2a_agent_create_invalid_passthrough_header_with_space():
    """A2AAgentCreate should reject invalid RFC 7230 header names in passthrough_headers (line 4815)."""
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentCreate(
            name="test-agent",
            endpoint_url="http://example.com",
            passthrough_headers=["Invalid Header"],  # Space is invalid
        )
    error_str = str(exc_info.value)
    assert "Invalid header names" in error_str or "RFC 7230" in error_str


def test_a2a_agent_update_invalid_passthrough_header_with_colon():
    """A2AAgentUpdate should reject invalid RFC 7230 header names in passthrough_headers (line 5169)."""
    with pytest.raises(ValidationError) as exc_info:
        A2AAgentUpdate(
            passthrough_headers=["X:Invalid"],  # Colon is invalid
        )
    error_str = str(exc_info.value)
    assert "Invalid header names" in error_str or "RFC 7230" in error_str


# =========================================================================
# ToolCreate / ToolUpdate: auth_headers array support (issue #5201)
# Verify that POST /tools and PUT /tools/{id} correctly persist all entries
# in the auth_headers array instead of silently dropping them.
# =========================================================================


def test_tool_create_authheaders_array_multi():
    """ToolCreate encodes all entries from auth_headers list."""
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_headers=[
            {"key": "X-API-Key", "value": "secret"},
            {"key": "X-Tenant", "value": "acme"},
        ],
    )
    assert tool.auth is not None
    assert tool.auth.auth_type == "authheaders"
    assert tool.auth.auth_value is not None
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["X-API-Key"] == "secret"
    assert decoded["X-Tenant"] == "acme"


def test_tool_create_authheaders_array_single():
    """ToolCreate handles a single-entry auth_headers array correctly."""
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_headers=[{"key": "Authorization", "value": "Bearer tok"}],
    )
    assert tool.auth is not None
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["Authorization"] == "Bearer tok"


def test_tool_create_authheaders_legacy_fallback():
    """ToolCreate falls back to auth_header_key/auth_header_value when no array is provided."""
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_header_key="X-API-Key",
        auth_header_value="legacy-secret",
    )
    assert tool.auth is not None
    assert tool.auth.auth_type == "authheaders"
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["X-API-Key"] == "legacy-secret"


def test_tool_create_authheaders_empty_array_gives_null_value():
    """ToolCreate with an empty auth_headers list produces auth_value=None."""
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_headers=[],
    )
    assert tool.auth is not None
    assert tool.auth.auth_value is None


def test_tool_create_authheaders_array_takes_precedence_over_legacy():
    """auth_headers array takes precedence over legacy auth_header_key/value when both supplied."""
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_headers=[{"key": "X-New-Key", "value": "new-value"}],
        auth_header_key="X-Old-Key",
        auth_header_value="old-value",
    )
    decoded = decode_auth(tool.auth.auth_value)
    assert "X-New-Key" in decoded
    assert "X-Old-Key" not in decoded


def test_tool_update_authheaders_array_takes_precedence_over_legacy():
    """ToolUpdate: auth_headers array takes precedence over legacy auth_header_key/value when both supplied."""
    update = ToolUpdate(
        auth_type="authheaders",
        auth_headers=[{"key": "X-New-Key", "value": "new-value"}],
        auth_header_key="X-Old-Key",
        auth_header_value="old-value",
    )
    decoded = decode_auth(update.auth.auth_value)
    assert "X-New-Key" in decoded
    assert "X-Old-Key" not in decoded


def test_tool_update_authheaders_array_multi():
    """ToolUpdate encodes all entries from auth_headers list."""
    update = ToolUpdate(
        auth_type="authheaders",
        auth_headers=[
            {"key": "X-API-Key", "value": "newsecret"},
            {"key": "X-Tenant", "value": "newacme"},
        ],
    )
    assert update.auth is not None
    assert update.auth.auth_type == "authheaders"
    decoded = decode_auth(update.auth.auth_value)
    assert decoded["X-API-Key"] == "newsecret"
    assert decoded["X-Tenant"] == "newacme"


def test_tool_update_authheaders_legacy_fallback():
    """ToolUpdate falls back to auth_header_key/auth_header_value when no array is provided."""
    update = ToolUpdate(
        auth_type="authheaders",
        auth_header_key="X-API-Key",
        auth_header_value="legacy-secret",
    )
    assert update.auth is not None
    decoded = decode_auth(update.auth.auth_value)
    assert decoded["X-API-Key"] == "legacy-secret"


def test_tool_create_authheaders_array_all_empty_keys_raises():
    """ToolCreate with a non-empty auth_headers list where every entry has an empty/missing key is rejected (gateway parity)."""
    with pytest.raises(ValidationError) as exc_info:
        ToolCreate(
            name="my_tool",
            url="https://api.example.com/endpoint",
            request_type="POST",
            auth_type="authheaders",
            auth_headers=[{"key": "", "value": "something"}, {"value": "no-key-field"}],
        )
    assert "at least one valid header with a key must be provided" in str(exc_info.value)


def test_tool_update_authheaders_array_all_empty_keys_raises():
    """ToolUpdate with a non-empty auth_headers list where every entry has an empty/missing key is rejected (gateway parity)."""
    with pytest.raises(ValidationError) as exc_info:
        ToolUpdate(
            auth_type="authheaders",
            auth_headers=[{"key": "", "value": "something"}, {"value": "no-key-field"}],
        )
    assert "at least one valid header with a key must be provided" in str(exc_info.value)


def test_tool_update_authheaders_empty_array_gives_null_value():
    """ToolUpdate with an empty auth_headers list produces auth_value=None (symmetry with ToolCreate)."""
    update = ToolUpdate(
        auth_type="authheaders",
        auth_headers=[],
    )
    assert update.auth is not None
    assert update.auth.auth_value is None


def test_encode_auth_headers_list_skips_non_dict_and_keyless_entries():
    """The shared helper skips non-dict and keyless entries instead of raising AttributeError."""
    # Non-dict entries and entries without a key are ignored (no AttributeError).
    encoded = _encode_auth_headers_list(["not-a-dict", {"value": "no-key"}, {"key": "X-API-Key", "value": "secret"}])
    assert decode_auth(encoded) == {"X-API-Key": "secret"}

    # An all-invalid list raises rather than silently encoding an empty header set (gateway parity).
    with pytest.raises(ValueError, match="at least one valid header with a key must be provided"):
        _encode_auth_headers_list(["not-a-dict", {"value": "no-key"}, {"key": ""}])


def test_encode_auth_headers_list_invalid_key_format_raises():
    """The shared helper rejects header keys with an invalid format."""
    with pytest.raises(ValueError, match="Invalid header key format"):
        _encode_auth_headers_list([{"key": "Bad@Key!", "value": "x"}])


def test_encode_auth_headers_list_too_many_headers_raises():
    """The shared helper rejects more than 100 headers."""
    headers = [{"key": f"Header-{i}", "value": f"value-{i}"} for i in range(101)]
    with pytest.raises(ValueError, match="Maximum of 100 headers allowed"):
        _encode_auth_headers_list(headers)


def test_tool_create_authheaders_non_dict_entry_rejected_cleanly():
    """A non-dict auth_headers entry produces a clean ValidationError, not a 500 AttributeError."""
    with pytest.raises(ValidationError):
        ToolCreate(
            name="my_tool",
            url="https://api.example.com/endpoint",
            request_type="POST",
            auth_type="authheaders",
            auth_headers=["not-a-dict"],
        )


def test_tool_update_authheaders_non_dict_entry_rejected_cleanly():
    """A non-dict auth_headers entry produces a clean ValidationError, not a 500 AttributeError (ToolUpdate)."""
    with pytest.raises(ValidationError):
        ToolUpdate(
            auth_type="authheaders",
            auth_headers=["not-a-dict"],
        )


# =========================================================================
# ToolCreate / ToolUpdate: uncoerced header key/value types.
#
# The tool schemas assemble auth in a mode="before" validator, so auth_headers
# arrives as raw client JSON rather than the coerced List[Dict[str, str]] the
# mode="after" gateway/A2A validators see. Bad key/value types must therefore
# surface as a 422 ValidationError, not an AttributeError/TypeError -> 500.
# =========================================================================


@pytest.mark.parametrize("bad_key", [123, ["X-API-Key"], {"nested": "key"}, True])
def test_tool_create_authheaders_non_string_key_rejected_cleanly(bad_key):
    """A non-string auth_headers key produces a clean ValidationError, not a 500."""
    with pytest.raises(ValidationError):
        ToolCreate(
            name="my_tool",
            url="https://api.example.com/endpoint",
            request_type="POST",
            auth_type="authheaders",
            auth_headers=[{"key": bad_key, "value": "x"}],
        )


@pytest.mark.parametrize("bad_key", [123, ["X-API-Key"], {"nested": "key"}, True])
def test_tool_update_authheaders_non_string_key_rejected_cleanly(bad_key):
    """A non-string auth_headers key produces a clean ValidationError, not a 500 (ToolUpdate)."""
    with pytest.raises(ValidationError):
        ToolUpdate(
            auth_type="authheaders",
            auth_headers=[{"key": bad_key, "value": "x"}],
        )


def test_tool_create_authheaders_non_string_value_rejected_cleanly():
    """A non-string auth_headers value produces a clean ValidationError, not a 500."""
    with pytest.raises(ValidationError):
        ToolCreate(
            name="my_tool",
            url="https://api.example.com/endpoint",
            request_type="POST",
            auth_type="authheaders",
            auth_headers=[{"key": "X-API-Key", "value": {"unexpected": "object"}}],
        )


def test_encode_auth_headers_list_non_string_key_raises_value_error():
    """The shared helper raises ValueError (not AttributeError/TypeError) for non-string keys."""
    with pytest.raises(ValueError, match="Header keys must be strings"):
        _encode_auth_headers_list([{"key": 123, "value": "x"}])

    # An unhashable key would otherwise raise TypeError on dict insertion.
    with pytest.raises(ValueError, match="Header keys must be strings"):
        _encode_auth_headers_list([{"key": ["X-API-Key"], "value": "x"}])


def test_encode_auth_headers_list_non_string_value_raises_value_error():
    """The shared helper raises ValueError for non-string header values."""
    with pytest.raises(ValueError, match="Header values must be strings"):
        _encode_auth_headers_list([{"key": "X-API-Key", "value": 123}])


def test_encode_auth_headers_list_none_value_treated_as_empty():
    """An explicit null header value is stored as an empty string rather than rejected."""
    encoded = _encode_auth_headers_list([{"key": "X-API-Key", "value": None}])
    assert decode_auth(encoded) == {"X-API-Key": ""}


# =========================================================================
# Header key whitespace: surrounding whitespace is trimmed, embedded
# whitespace is rejected (it would otherwise be persisted as an invalid HTTP
# header name and only fail at tool-invocation time).
# =========================================================================


def test_encode_auth_headers_list_strips_surrounding_whitespace():
    """Surrounding whitespace on a header key is trimmed before storage."""
    encoded = _encode_auth_headers_list([{"key": "  X-API-Key  ", "value": "secret"}])
    assert decode_auth(encoded) == {"X-API-Key": "secret"}


def test_encode_auth_headers_list_embedded_whitespace_key_raises():
    """A header key with embedded whitespace is rejected instead of stored."""
    with pytest.raises(ValueError, match="Invalid header key format"):
        _encode_auth_headers_list([{"key": "X Api Key", "value": "secret"}])


def test_encode_auth_headers_list_whitespace_only_key_skipped():
    """A whitespace-only key is skipped like an empty key."""
    with pytest.raises(ValueError, match="at least one valid header with a key must be provided"):
        _encode_auth_headers_list([{"key": "   ", "value": "secret"}])


def test_tool_create_authheaders_embedded_whitespace_key_rejected():
    """ToolCreate rejects a header key with embedded whitespace."""
    with pytest.raises(ValidationError) as exc_info:
        ToolCreate(
            name="my_tool",
            url="https://api.example.com/endpoint",
            request_type="POST",
            auth_type="authheaders",
            auth_headers=[{"key": "X Api Key", "value": "secret"}],
        )
    assert "Invalid header key format" in str(exc_info.value)


def test_gateway_create_embedded_whitespace_key_rejected():
    """GatewayCreate rejects a header key with embedded whitespace (shared helper parity)."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="gw",
            url="https://example.com",
            auth_type="authheaders",
            auth_headers=[{"key": "X Api Key", "value": "secret"}],
        )
    assert "Invalid header key format" in str(exc_info.value)


# --- Invisible Unicode characters in credential values -----------------------
#
# A credential value with an invisible Unicode format character (e.g. U+2060 WORD
# JOINER, a common copy/paste artifact) is silently accepted, encrypted and stored
# today. httpx later raises a bare UnicodeEncodeError when the value is used to
# build an outbound request header, which surfaces as an opaque connection error.

INVISIBLE_CHAR = "⁠"  # WORD JOINER


def test_gateway_create_bearer_token_strips_invisible_char():
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="bearer",
        auth_token="A" * 48 + INVISIBLE_CHAR + "B" * 20,
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["Authorization"] == "Bearer " + "A" * 48 + "B" * 20


def test_gateway_create_bearer_token_leaves_other_non_ascii_untouched():
    """Non-format non-ASCII content (e.g. accented Latin) is legitimate and must not be
    altered or rejected -- only invisible format characters are stripped."""
    gateway = GatewayCreate(name="gw", url="https://example.com", auth_type="bearer", auth_token="café-token")  # pragma: allowlist secret  # HashiCorpIgnore
    decoded = decode_auth(gateway.auth_value)
    assert decoded["Authorization"] == "Bearer café-token"


def test_gateway_create_basic_auth_leaves_other_non_ascii_untouched():
    gateway = GatewayCreate(name="gw", url="https://example.com", auth_type="basic", auth_username="café", auth_password="café")  # pragma: allowlist secret  # HashiCorpIgnore
    decoded = decode_auth(gateway.auth_value)
    assert decoded["Authorization"].startswith("Basic ")


def test_gateway_create_authheaders_legacy_value_strips_invisible_char():
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="authheaders",
        auth_header_key="X-Api-Key",
        auth_header_value="secret" + INVISIBLE_CHAR + "key",
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["X-Api-Key"] == "secretkey"


def test_gateway_create_authheaders_list_value_strips_invisible_char():
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="authheaders",
        auth_headers=[{"key": "X-Api-Key", "value": "secret" + INVISIBLE_CHAR + "key"}],
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["X-Api-Key"] == "secretkey"


def test_gateway_create_authheaders_list_value_leaves_other_non_ascii_untouched():
    """A custom header value carrying international text (e.g. CJK) is legitimate and
    must be preserved unchanged -- matches the project's existing multi-language support
    for header values (only header keys are ASCII-restricted)."""
    gateway = GatewayCreate(
        name="gw",
        url="https://example.com",
        auth_type="authheaders",
        auth_headers=[{"key": "X-Api-Key", "value": "café"}],
    )
    decoded = decode_auth(gateway.auth_value)
    assert decoded["X-Api-Key"] == "café"


def test_gateway_update_bearer_token_leaves_other_non_ascii_untouched():
    gateway = GatewayUpdate(auth_type="bearer", auth_token="café-token")  # pragma: allowlist secret  # HashiCorpIgnore
    decoded = decode_auth(gateway.auth_value)
    assert decoded["Authorization"] == "Bearer café-token"


def test_tool_create_bearer_token_strips_invisible_char():
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="bearer",
        auth_token="A" * 48 + INVISIBLE_CHAR + "B" * 20,
    )
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["Authorization"] == "Bearer " + "A" * 48 + "B" * 20


def test_tool_create_authheaders_legacy_value_leaves_other_non_ascii_untouched():
    tool = ToolCreate(
        name="my_tool",
        url="https://api.example.com/endpoint",
        request_type="POST",
        auth_type="authheaders",
        auth_header_key="X-Api-Key",
        auth_header_value="café",
    )
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["X-Api-Key"] == "café"


def test_tool_update_bearer_token_leaves_other_non_ascii_untouched():
    tool = ToolUpdate(auth_type="bearer", auth_token="café-token")  # pragma: allowlist secret  # HashiCorpIgnore
    decoded = decode_auth(tool.auth.auth_value)
    assert decoded["Authorization"] == "Bearer café-token"


# ---------- private_key_jwt token endpoint auth validation ----------


def _rsa_private_key_stub():
    # Opaque placeholder: schema validation checks structural presence of the
    # key, not its format. Real keys are generated ephemerally in the runtime
    # unit tests.
    return "dummy-private-key-material"  # pragma: allowlist secret  # HashiCorpIgnore


def _oauth_config(**overrides):
    config = {
        "client_id": "client-1",
        "token_url": "https://issuer.example.com/token",
        "token_endpoint_auth_method": "private_key_jwt",
        "private_key": _rsa_private_key_stub(),
    }
    config.update(overrides)
    return config


class TestOauthConfigPrivateKeyJwtValidation:
    def test_valid_private_key_jwt_config_accepted(self):
        gateway = GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config())
        assert gateway.oauth_config["token_endpoint_auth_method"] == "private_key_jwt"
        assert "private_key" in gateway.oauth_config

    def test_custom_alg_and_kid_accepted(self):
        gateway = GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(token_endpoint_auth_signing_alg="ES256", private_key_jwt_kid="kid-1"))
        assert gateway.oauth_config["token_endpoint_auth_signing_alg"] == "ES256"
        assert gateway.oauth_config["private_key_jwt_kid"] == "kid-1"

    @pytest.mark.parametrize("method", ["none", "client_secret_basic", "client_secret_post"])
    def test_all_supported_methods_accepted(self, method):
        gateway = GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(token_endpoint_auth_method=method))
        assert gateway.oauth_config["token_endpoint_auth_method"] == method

    def test_unknown_method_rejected(self):
        with pytest.raises(ValidationError, match="token_endpoint_auth_method"):
            GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(token_endpoint_auth_method="client_secret_digest"))

    def test_hs256_alg_rejected(self):
        with pytest.raises(ValidationError, match="token_endpoint_auth_signing_alg"):
            GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(token_endpoint_auth_signing_alg="HS256"))

    def test_missing_private_key_rejected(self):
        with pytest.raises(ValidationError, match="private_key is required"):
            GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(private_key=None))

    def test_blank_kid_rejected(self):
        with pytest.raises(ValidationError, match="private_key_jwt_kid"):
            GatewayCreate(name="gw", url="https://example.com", oauth_config=_oauth_config(private_key_jwt_kid="  "))

    def test_masked_private_key_placeholder_accepted_for_update(self):
        gateway = GatewayUpdate(oauth_config=_oauth_config(private_key=settings.masked_auth_value))
        assert gateway.oauth_config["private_key"] == settings.masked_auth_value

    def test_encrypted_private_key_value_accepted(self):
        # Must be real ciphertext from the encryption service, not a hand-written
        # prefix. The service emits EncryptionService.FORMAT_MARKER ("v2:"); an
        # "enc:v1:" string is not a format this codebase ever produces, so
        # asserting on it documented a fiction and would not have caught a
        # validator that rejects genuine stored keys.
        # First-Party
        from mcpgateway.services.encryption_service import get_encryption_service

        ciphertext = get_encryption_service(settings.auth_encryption_secret).encrypt_secret("stored-key-material")
        gateway = GatewayUpdate(oauth_config=_oauth_config(private_key=ciphertext))
        assert gateway.oauth_config["private_key"] == ciphertext

    def test_non_private_key_method_ignores_private_key_requirement(self):
        gateway = GatewayUpdate(oauth_config=_oauth_config(token_endpoint_auth_method="client_secret_post"))
        assert gateway.oauth_config["token_endpoint_auth_method"] == "client_secret_post"


@pytest.mark.parametrize("model", [GatewayUpdate, A2AAgentUpdate])
def test_update_empty_credential_without_auth_type_treated_as_unset(model):
    """Empty credential strings count as unset, so they do not require auth_type."""
    assert model(auth_token="", auth_password="", auth_header_value="").auth_type is None


# ---------- token-exchange discovery credential validation ----------


def _token_exchange_config(**overrides):
    config = {
        "grant_type": "token-exchange",
        "client_id": "client-1",
        "token_url": "https://issuer.example.com/token",
        "target_audience": "mcp-upstream",
    }
    config.update(overrides)
    return config


class TestOauthConfigDiscoveryValidation:
    @pytest.mark.parametrize("schema", [GatewayCreate, GatewayUpdate])
    def test_discovery_accepted_on_token_exchange(self, schema):
        kwargs = {"name": "gw", "url": "https://example.com"} if schema is GatewayCreate else {}
        gateway = schema(oauth_config=_token_exchange_config(discovery={"grant_type": "client_credentials", "token_url": "https://issuer.example.com/discovery"}), **kwargs)
        assert gateway.oauth_config["discovery"]["token_url"] == "https://issuer.example.com/discovery"

    @pytest.mark.parametrize("schema", [GatewayCreate, GatewayUpdate])
    @pytest.mark.parametrize("grant_type", ["client_credentials", "authorization_code"])
    def test_discovery_rejected_on_other_grants(self, schema, grant_type):
        kwargs = {"name": "gw", "url": "https://example.com"} if schema is GatewayCreate else {}
        with pytest.raises(ValidationError, match="discovery is only supported for the token-exchange grant type"):
            schema(oauth_config=_token_exchange_config(grant_type=grant_type, discovery={"grant_type": "client_credentials"}), **kwargs)

    @pytest.mark.parametrize("schema", [GatewayCreate, GatewayUpdate])
    def test_discovery_token_url_validated(self, schema):
        kwargs = {"name": "gw", "url": "https://example.com"} if schema is GatewayCreate else {}
        with pytest.raises(ValidationError, match="discovery.token_url"):
            schema(oauth_config=_token_exchange_config(discovery={"grant_type": "client_credentials", "token_url": "javascript:alert(1)"}), **kwargs)

    def test_discovery_token_url_must_be_string(self):
        with pytest.raises(ValidationError, match="discovery.token_url must be a string URL"):
            GatewayUpdate(oauth_config=_token_exchange_config(discovery={"grant_type": "client_credentials", "token_url": 123}))

    def test_discovery_must_be_object(self):
        with pytest.raises(ValidationError, match="discovery must be an object"):
            GatewayUpdate(oauth_config=_token_exchange_config(discovery="client_credentials"))

    @pytest.mark.parametrize("grant_type", [None, "authorization_code", "token-exchange"])
    def test_unsupported_discovery_grant_rejected(self, grant_type):
        with pytest.raises(ValidationError, match="discovery.grant_type"):
            GatewayUpdate(oauth_config=_token_exchange_config(discovery={"grant_type": grant_type}))

    def test_gateway_does_not_validate_openid_connect_url(self):
        """A2A-only discovery keys are ignored on gateway updates and must not fail validation."""
        gateway = GatewayUpdate(oauth_config=_token_exchange_config(discovery={"grant_type": "client_credentials", "a2aOnlyKey": "not-a-url"}))
        assert gateway.oauth_config["discovery"]["a2aOnlyKey"] == "not-a-url"


class TestA2AOauthDiscoveryConfig:
    """A2A agents may carry an OIDC discovery URL on a client_credentials config."""

    def test_a2a_accepts_openid_connect_discovery_without_token_url(self):
        agent = A2AAgentCreate(
            name="agent",
            endpoint_url="https://agent.example.com/rpc",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "c",
                "client_secret": "s",  # pragma: allowlist secret
                "discovery": {
                    "grant_type": "client_credentials",
                    "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration",
                },
            },
        )
        assert agent.oauth_config["discovery"]["openIdConnectUrl"] == "https://idp.example.com/.well-known/openid-configuration"
        assert "token_url" not in agent.oauth_config

    def test_a2a_accepts_empty_openid_connect_url(self):
        """An omitted or empty openIdConnectUrl is ignored on create and update."""
        created = A2AAgentCreate(
            name="agent",
            endpoint_url="https://agent.example.com/rpc",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "token_url": "https://idp.example.com/token",
                "client_id": "c",
                "client_secret": "s",  # pragma: allowlist secret
                "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": ""},
            },
        )
        assert created.oauth_config["discovery"]["openIdConnectUrl"] == ""
        updated = A2AAgentUpdate(
            oauth_config={"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": ""}}
        )
        assert updated.oauth_config["discovery"]["openIdConnectUrl"] == ""

    @pytest.mark.parametrize("schema", [A2AAgentCreate, A2AAgentUpdate])
    @pytest.mark.parametrize(
        ("value", "match"),
        [
            ("javascript:alert(1)", "discovery.openIdConnectUrl"),
            ("file:///etc/hosts", "discovery.openIdConnectUrl"),
            ("https://169.254.169.254/.well-known/openid-configuration", "discovery.openIdConnectUrl"),
            (123, "discovery.openIdConnectUrl must be a string URL"),
            ("  ", "discovery.openIdConnectUrl must be a string URL"),
        ],
    )
    def test_a2a_rejects_invalid_openid_connect_url(self, schema, value, match):
        oauth_config = {
            "grant_type": "client_credentials",
            "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": value},
        }
        kwargs = {"name": "agent", "endpoint_url": "https://agent.example.com/rpc", "auth_type": "oauth", "oauth_config": oauth_config} if schema is A2AAgentCreate else {"oauth_config": oauth_config}
        with pytest.raises(ValidationError, match=match):
            schema(**kwargs)

    @pytest.mark.parametrize("schema", [A2AAgentCreate, A2AAgentUpdate])
    def test_a2a_rejects_non_dict_discovery(self, schema):
        """A malformed discovery value must not reach storage."""
        oauth_config = {"grant_type": "client_credentials", "token_url": "https://idp.example.com/token", "discovery": "x"}
        kwargs = {"name": "agent", "endpoint_url": "https://agent.example.com/rpc", "auth_type": "oauth", "oauth_config": oauth_config} if schema is A2AAgentCreate else {"oauth_config": oauth_config}
        with pytest.raises(ValidationError, match="discovery must be an object"):
            schema(**kwargs)
