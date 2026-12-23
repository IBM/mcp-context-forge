# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_dcr_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Test DCR Service (RFC 7591 Dynamic Client Registration).

This test suite validates the DCR service implementation following TDD Red Phase.
Tests will FAIL until implementation is complete.
"""

# Standard
from contextlib import contextmanager
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway.services.dcr_service import DcrError, DcrService, validate_issuer_scoped_endpoint

PUBLIC_TEST_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def clear_as_metadata_cache():
    """Clear the module-global AS metadata cache around every test.

    ``_metadata_cache`` in ``dcr_service`` lives for the process, so a cached
    document from another test module leaks into these tests and makes them
    order-dependent.

    Yields:
        None: The cache is empty for the test and cleared again afterwards.
    """
    # First-Party
    from mcpgateway.services.dcr_service import _metadata_cache

    _metadata_cache.clear()
    yield
    _metadata_cache.clear()


@pytest.fixture(autouse=True)
def stub_dns_for_pinning(monkeypatch):
    """Resolve every hostname in this module to one public address.

    Connection pinning resolves DNS for real. The test hostnames do not exist,
    so without this stub every pinned request fails to resolve.

    This patches the global ``socket`` module, because ``validators.py`` uses a
    plain ``import socket``. Every consumer of ``getaddrinfo`` in the process is
    redirected while a test runs.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """

    def _fake_getaddrinfo(_host, port, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_TEST_IP, port or 443))]

    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _fake_getaddrinfo)


@contextmanager
def patch_isolated_client(mock_client):
    """Patch the isolated HTTP client factory so it yields ``mock_client``.

    Args:
        mock_client: Mock standing in for ``httpx.AsyncClient``.

    Yields:
        MagicMock: Patched isolated HTTP client factory.
    """
    context_manager = MagicMock()
    context_manager.__aenter__ = AsyncMock(return_value=mock_client)
    context_manager.__aexit__ = AsyncMock(return_value=False)
    with patch("mcpgateway.services.dcr_service.get_isolated_http_client", return_value=context_manager) as client_factory:
        yield client_factory


class TestDiscoverASMetadata:
    """Test AS metadata discovery (RFC 8414)."""

    @pytest.mark.asyncio
    async def test_discover_as_metadata_success(self):
        """Test successful AS metadata discovery."""
        dcr_service = DcrService()

        mock_metadata = {
            "issuer": "https://as.example.com",
            "authorization_endpoint": "https://as.example.com/authorize",
            "token_endpoint": "https://as.example.com/token",
            "registration_endpoint": "https://as.example.com/register",
            "code_challenge_methods_supported": ["S256", "plain"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=mock_metadata)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            result = await dcr_service.discover_as_metadata("https://as.example.com")

            assert result["issuer"] == "https://as.example.com"
            assert "registration_endpoint" in result
            assert result["registration_endpoint"] == "https://as.example.com/register"

    @pytest.mark.asyncio
    async def test_discover_as_metadata_tries_rfc8414_first(self):
        """Test that RFC 8414 path is tried first."""

        dcr_service = DcrService()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"issuer": "https://as.example.com"})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata("https://as.example.com")

            # First call should be RFC 8414 path
            first_call_url = mock_client.get.call_args_list[0][0][0]
            assert "/.well-known/oauth-authorization-server" in first_call_url
            assert first_call_url.startswith(f"https://{PUBLIC_TEST_IP}")

    @pytest.mark.asyncio
    async def test_discover_as_metadata_normalizes_trailing_slash(self):
        """Test that trailing slashes are normalized for discovery and validation.

        This tests the fix for MCP Python SDK issue #1919 where Pydantic's AnyHttpUrl
        adds trailing slashes to bare hostnames, causing issuer mismatch errors.
        """

        dcr_service = DcrService()

        # Server returns issuer WITHOUT trailing slash (common behavior)
        mock_metadata = {"issuer": "https://as.example.com"}

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=mock_metadata)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            # Call with trailing slash (simulating MCP SDK behavior)
            result = await dcr_service.discover_as_metadata("https://as.example.com/")

            # Should succeed without raising issuer mismatch error
            assert result["issuer"] == "https://as.example.com"

            # Verify the discovery URL was constructed correctly (no double slashes)
            call_url = mock_client.get.call_args_list[0][0][0]
            assert call_url == f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server"
            assert "//.well-known" not in call_url

    @pytest.mark.asyncio
    async def test_discover_as_metadata_cache_uses_normalized_issuer(self):
        """Test that cache lookup uses normalized issuer to avoid cache misses."""

        dcr_service = DcrService()

        mock_metadata = {"issuer": "https://as.example.com"}

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=mock_metadata)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            # First call with trailing slash
            await dcr_service.discover_as_metadata("https://as.example.com/")

            # Second call without trailing slash should hit cache
            await dcr_service.discover_as_metadata("https://as.example.com")

            # Should only have made one HTTP request (second call used cache)
            assert mock_client.get.call_count == 1

    @pytest.mark.asyncio
    async def test_discover_as_metadata_falls_back_to_oidc(self):
        """Test fallback to OIDC discovery if RFC 8414 fails."""

        dcr_service = DcrService()

        # First call (RFC 8414) fails
        mock_response_404 = MagicMock()
        mock_response_404.status_code = 404

        # Second call (OIDC) succeeds
        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200
        mock_response_200.json = MagicMock(return_value={"issuer": "https://as.example.com"})

        # Mock get to return different responses
        call_count = [0]

        async def get_side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return mock_response_404
            else:
                return mock_response_200

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=get_side_effect)

        with patch_isolated_client(mock_client):
            result = await dcr_service.discover_as_metadata("https://as.example.com")

            # Should have tried both paths
            assert mock_client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_discover_as_metadata_not_found(self):
        """Test when metadata endpoints return 404."""

        dcr_service = DcrService()

        # Both RFC 8414 and OIDC return 404
        mock_response_404 = MagicMock()
        mock_response_404.status_code = 404

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response_404)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="not found|Failed to discover"):
                await dcr_service.discover_as_metadata("https://as.example.com")

    @pytest.mark.asyncio
    async def test_discover_as_metadata_caches_result(self):
        """Test that metadata is cached to avoid repeated requests."""

        dcr_service = DcrService()

        mock_metadata = {"issuer": "https://as.example.com"}

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=mock_metadata)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            # First call
            result1 = await dcr_service.discover_as_metadata("https://as.example.com")

            # Second call should use cache
            result2 = await dcr_service.discover_as_metadata("https://as.example.com")

            # Should only have called API once
            assert mock_client.get.call_count == 1
            assert result1 == result2

    @pytest.mark.asyncio
    async def test_discover_as_metadata_validates_issuer(self):
        """Test that discovered metadata validates issuer matches."""

        dcr_service = DcrService()

        mock_metadata = {
            "issuer": "https://different-issuer.com",  # Doesn't match
            "authorization_endpoint": "https://as.example.com/authorize",
        }

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=mock_metadata)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="issuer mismatch"):
                await dcr_service.discover_as_metadata("https://as.example.com")

    @pytest.mark.asyncio
    async def test_discover_as_metadata_rfc8414_path_construction(self):
        """Test correct RFC 8414 URL construction for issuers with path components.

        Per RFC 8414 Section 3.1, the well-known suffix MUST be inserted between
        the host and the path.
        """

        dcr_service = DcrService()

        # Issuer with a path
        issuer = "https://as.example.com/tenant1"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"issuer": issuer})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata(issuer)

            # Verify the discovery URL was constructed correctly (suffix between host and path)
            call_url = mock_client.get.call_args_list[0][0][0]
            expected_url = f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server/tenant1"
            assert call_url == expected_url

    @pytest.mark.asyncio
    async def test_discover_as_metadata_rfc8414_multi_level_path(self):
        """Test RFC 8414 URL construction for issuers with multi-level paths."""

        dcr_service = DcrService()
        issuer = "https://as.example.com/tenant1/realm1"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"issuer": issuer})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata(issuer)

            call_url = mock_client.get.call_args_list[0][0][0]
            expected_url = f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server/tenant1/realm1"
            assert call_url == expected_url

    @pytest.mark.asyncio
    async def test_discover_as_metadata_rfc8414_path_with_semicolon_params(self):
        """Test RFC 8414 URL preserves semicolon path parameters.

        urlparse() strips ;params from the last path segment into a separate
        attribute, losing data. urlsplit() preserves the full path.
        """

        dcr_service = DcrService()
        issuer = "https://as.example.com/tenant;v=1"

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"issuer": issuer})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata(issuer)

            call_url = mock_client.get.call_args_list[0][0][0]
            expected_url = f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server/tenant;v=1"
            assert call_url == expected_url

    @pytest.mark.asyncio
    async def test_discover_as_metadata_oidc_fallback_appends_for_path_issuer(self):
        """Test that OIDC fallback appends (not inserts) for path-based issuers.

        RFC 8414 inserts between host and path, but OIDC Discovery 1.0 Section 4.1
        appends to the issuer. Verify both URLs are constructed correctly when the
        RFC 8414 attempt fails and falls back to OIDC.
        """

        dcr_service = DcrService()
        issuer = "https://as.example.com/tenant1"

        mock_response_404 = MagicMock()
        mock_response_404.status_code = 404

        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200
        mock_response_200.json = MagicMock(return_value={"issuer": issuer})

        call_count = [0]

        async def get_side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return mock_response_404
            return mock_response_200

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=get_side_effect)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata(issuer)

            calls = mock_client.get.call_args_list
            assert len(calls) == 2

            # RFC 8414: inserted between host and path
            assert calls[0][0][0] == f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server/tenant1"
            # OIDC: appended to issuer
            assert calls[1][0][0] == f"https://{PUBLIC_TEST_IP}/tenant1/.well-known/openid-configuration"

    @pytest.mark.asyncio
    async def test_discover_as_metadata_does_not_follow_redirects_rfc8414(self):
        """RFC 8414 discovery must not follow redirects (SSRF protection)."""

        dcr_service = DcrService()

        mock_response = MagicMock()
        mock_response.status_code = 302
        mock_response.headers = {"location": "http://169.254.169.254/latest/meta-data/"}

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError):
                await dcr_service.discover_as_metadata("https://as.example.com")

            # Verify follow_redirects=False was passed
            call_kwargs = mock_client.get.call_args[1]
            assert call_kwargs.get("follow_redirects") is False

    @pytest.mark.asyncio
    async def test_discover_as_metadata_does_not_follow_redirects_oidc(self):
        """OIDC fallback discovery must not follow redirects (SSRF protection)."""

        dcr_service = DcrService()

        # First request (RFC 8414) returns 404
        not_found = MagicMock()
        not_found.status_code = 404

        # Second request (OIDC) returns redirect
        redirect = MagicMock()
        redirect.status_code = 307
        redirect.headers = {"location": "http://localhost:8080/internal"}

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[not_found, redirect])

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError):
                await dcr_service.discover_as_metadata("https://as.example.com")

            calls = mock_client.get.call_args_list
            assert len(calls) == 2
            assert calls[1][1].get("follow_redirects") is False


class TestRegisterClient:
    """Test client registration (RFC 7591)."""

    @pytest.mark.asyncio
    async def test_register_client_success(self, test_db):
        """Test successful client registration."""
        dcr_service = DcrService()

        mock_metadata = {"registration_endpoint": "https://as.example.com/register"}

        mock_registration_response = {
            "client_id": "dcr-generated-client-123",
            "client_secret": "dcr-generated-secret-xyz",  # pragma: allowlist secret
            "client_id_issued_at": 1234567890,
            "redirect_uris": ["http://localhost:4444/oauth/callback"],
            "grant_types": ["authorization_code"],
            "token_endpoint_auth_method": "client_secret_basic",
            "registration_client_uri": "https://as.example.com/register/dcr-generated-client-123",
            "registration_access_token": "registration-token-abc",
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value=mock_registration_response)

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            result = await dcr_service.register_client(
                gateway_id="test-gw-123",
                gateway_name="Test Gateway",
                issuer="https://as.example.com",
                redirect_uri="http://localhost:4444/oauth/callback",
                scopes=["mcp:read", "mcp:tools"],
                db=test_db,
            )

            assert result.client_id == "dcr-generated-client-123"
            assert result.issuer == "https://as.example.com"
            assert result.gateway_id == "test-gw-123"
            # Secret should be encrypted (not plaintext)
            assert result.client_secret_encrypted != "dcr-generated-secret-xyz"
            # Should be base64-encoded (Fernet encryption)
            assert len(result.client_secret_encrypted) > 50

    @pytest.mark.asyncio
    async def test_register_client_builds_correct_request(self, test_db):
        """Test that registration request has correct RFC 7591 fields."""
        dcr_service = DcrService()

        # AS does not advertise refresh_token support
        mock_metadata = {"registration_endpoint": "https://as.example.com/register"}

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test", "redirect_uris": []})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            await dcr_service.register_client(
                gateway_id="test-gw", gateway_name="Test Gateway", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            # Verify request payload
            call_kwargs = mock_client.post.call_args[1]
            request_json = call_kwargs["json"]

            assert request_json["client_name"] == "ContextForge (Test Gateway)"
            assert request_json["redirect_uris"] == ["http://localhost:4444/callback"]
            # Only authorization_code when AS doesn't advertise refresh_token support
            assert request_json["grant_types"] == ["authorization_code"]
            assert request_json["response_types"] == ["code"]
            assert request_json["scope"] == "mcp:read"

    @pytest.mark.asyncio
    async def test_register_client_includes_refresh_token_when_supported(self, test_db):
        """Test that refresh_token is included when AS advertises support."""
        dcr_service = DcrService()

        # AS advertises refresh_token support
        mock_metadata = {
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test", "redirect_uris": []})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            await dcr_service.register_client(
                gateway_id="test-gw-refresh", gateway_name="Test Gateway", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            # Verify request payload includes refresh_token
            call_kwargs = mock_client.post.call_args[1]
            request_json = call_kwargs["json"]

            assert request_json["grant_types"] == ["authorization_code", "refresh_token"]

    @pytest.mark.asyncio
    async def test_register_client_stores_requested_grant_types_as_fallback(self, test_db):
        """Test that requested grant_types are stored when AS response omits them."""
        dcr_service = DcrService()

        mock_metadata = {
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }

        # AS response omits grant_types
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test-fallback", "redirect_uris": []})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            result = await dcr_service.register_client(
                gateway_id="test-gw-fallback", gateway_name="Test Gateway", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            # Stored grant_types should be the requested ones, not hardcoded fallback
            # Third-Party
            import meteorjson as orjson

            stored_grant_types = orjson.loads(result.grant_types)
            assert stored_grant_types == ["authorization_code", "refresh_token"]

    @pytest.mark.asyncio
    async def test_register_client_handles_null_grant_types_supported(self, test_db):
        """Test that explicit null grant_types_supported doesn't cause TypeError.

        Some AS servers return {"grant_types_supported": null} instead of omitting the field.
        This should be handled gracefully without raising TypeError.
        """
        dcr_service = DcrService()

        # AS returns explicit null for grant_types_supported
        mock_metadata = {
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": None,  # Explicit null, not missing
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test-null", "redirect_uris": []})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            # Should not raise TypeError
            result = await dcr_service.register_client(
                gateway_id="test-gw-null", gateway_name="Test", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            # Should only request authorization_code (strict mode)
            call_kwargs = mock_client.post.call_args[1]
            request_json = call_kwargs["json"]
            assert request_json["grant_types"] == ["authorization_code"]

    @pytest.mark.asyncio
    async def test_register_client_permissive_refresh_token_mode(self, test_db):
        """Test that permissive mode requests refresh_token when AS omits grant_types_supported."""
        dcr_service = DcrService()

        # AS omits grant_types_supported entirely
        mock_metadata = {
            "registration_endpoint": "https://as.example.com/register",
            # No grant_types_supported field
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test-permissive", "redirect_uris": []})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        # Enable permissive mode
        with (
            patch.object(dcr_service.settings, "dcr_request_refresh_token_when_unsupported", True),
            patch.object(dcr_service, "discover_as_metadata") as mock_discover,
            patch_isolated_client(mock_client),
        ):
            mock_discover.return_value = mock_metadata

            result = await dcr_service.register_client(
                gateway_id="test-gw-permissive", gateway_name="Test", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            # Should request both authorization_code and refresh_token in permissive mode
            call_kwargs = mock_client.post.call_args[1]
            request_json = call_kwargs["json"]
            assert request_json["grant_types"] == ["authorization_code", "refresh_token"]

    @pytest.mark.asyncio
    async def test_register_client_no_registration_endpoint(self, test_db):
        """Test registration failure when AS doesn't support DCR."""
        dcr_service = DcrService()

        mock_metadata = {
            "issuer": "https://as.example.com",
            # No registration_endpoint
        }

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover:
            mock_discover.return_value = mock_metadata

            with pytest.raises(DcrError, match="does not support Dynamic Client Registration"):
                await dcr_service.register_client(
                    gateway_id="test-gw", gateway_name="Test", issuer="https://as.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
                )

    @pytest.mark.asyncio
    async def test_register_client_handles_registration_error(self, test_db):
        """Test handling of registration errors (invalid_redirect_uri, etc.)."""
        dcr_service = DcrService()

        mock_metadata = {"registration_endpoint": "https://as.example.com/register"}

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.json = MagicMock(return_value={"error": "invalid_redirect_uri", "error_description": "Redirect URI not allowed"})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            with pytest.raises(DcrError, match="invalid_redirect_uri"):
                await dcr_service.register_client(gateway_id="test-gw", gateway_name="Test", issuer="https://as.example.com", redirect_uri="http://invalid", scopes=["mcp:read"], db=test_db)

    @pytest.mark.asyncio
    async def test_register_client_stores_encrypted_secret(self, test_db):
        """Test that client_secret is encrypted before storage."""
        dcr_service = DcrService()

        mock_metadata = {"registration_endpoint": "https://as.example.com/register"}
        mock_registration = {"client_id": "test-client-encrypt", "client_secret": "plaintext-secret", "redirect_uris": ["http://localhost:4444/callback"]}  # pragma: allowlist secret

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value=mock_registration)

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata

            result = await dcr_service.register_client(
                gateway_id="test-gw-encrypt",  # Unique gateway ID
                gateway_name="Test",
                issuer="https://as.example.com",
                redirect_uri="http://localhost:4444/callback",
                scopes=["mcp:read"],
                db=test_db,
            )

            # Secret should NOT be stored as plaintext
            assert result.client_secret_encrypted != "plaintext-secret"
            # Should be encrypted (base64-encoded)
            assert len(result.client_secret_encrypted) > 50


class TestGetOrRegisterClient:
    """Test get-or-create pattern for DCR."""

    @pytest.mark.asyncio
    async def test_get_or_register_client_returns_existing(self, test_db):
        """Test that existing client is returned if found."""
        dcr_service = DcrService()

        # Mock existing client in database
        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        # Add gateway first
        gateway = Gateway(id="test-gw-existing", name="Test", slug="test", url="http://test.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        existing_client = RegisteredOAuthClient(
            id="existing-id",
            gateway_id="test-gw-existing",
            issuer="https://as-existing.example.com",
            client_id="existing-client",
            client_secret_encrypted="encrypted",
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
            is_active=True,
        )
        test_db.add(existing_client)
        test_db.commit()

        result = await dcr_service.get_or_register_client(
            gateway_id="test-gw-existing", gateway_name="Test", issuer="https://as-existing.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
        )

        assert result.id == "existing-id"
        assert result.client_id == "existing-client"

    @pytest.mark.asyncio
    async def test_get_or_register_client_registers_if_not_found(self, test_db):
        """Test that new client is registered if not found."""
        dcr_service = DcrService()

        with patch.object(dcr_service, "register_client") as mock_register:
            # First-Party
            from mcpgateway.db import RegisteredOAuthClient

            mock_register.return_value = RegisteredOAuthClient(
                id="new-id", gateway_id="test-gw-new-reg", issuer="https://as-new.example.com", client_id="new-client", client_secret_encrypted="encrypted", redirect_uris="[]", grant_types="[]"
            )

            result = await dcr_service.get_or_register_client(
                gateway_id="test-gw-new-reg", gateway_name="Test", issuer="https://as-new.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
            )

            mock_register.assert_called_once()
            assert result.client_id == "new-client"

    @pytest.mark.asyncio
    async def test_get_or_register_client_respects_auto_register_flag(self, test_db):
        """Test that auto-register flag is respected."""
        dcr_service = DcrService()

        # Patch the settings on the dcr_service instance
        with patch.object(dcr_service.settings, "dcr_auto_register_on_missing_credentials", False):
            with pytest.raises(DcrError, match="Auto-register is disabled|auto-register is disabled"):
                await dcr_service.get_or_register_client(
                    gateway_id="test-gw-autoreg", gateway_name="Test", issuer="https://as-autoreg.example.com", redirect_uri="http://localhost:4444/callback", scopes=["mcp:read"], db=test_db
                )

    @pytest.mark.asyncio
    async def test_get_or_register_client_skips_expired_registration(self, test_db):
        """An expired registration must not be reused; a new client is registered instead."""
        # Standard
        from datetime import datetime, timedelta, timezone

        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        dcr_service = DcrService()
        gateway = Gateway(id="test-gw-expired", name="Test", slug="test-expired", url="http://test.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        expired_client = RegisteredOAuthClient(
            id="expired-id",
            gateway_id="test-gw-expired",
            issuer="https://as-expired.example.com",
            client_id="expired-client",
            client_secret_encrypted="encrypted",
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
            is_active=True,
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        test_db.add(expired_client)
        test_db.commit()

        with patch.object(dcr_service, "register_client") as mock_register:
            mock_register.return_value = RegisteredOAuthClient(
                id="replacement-id",
                gateway_id="test-gw-expired",
                issuer="https://as-expired.example.com",
                client_id="replacement-client",
                client_secret_encrypted="encrypted",
                redirect_uris="[]",
                grant_types="[]",
            )
            result = await dcr_service.get_or_register_client(
                gateway_id="test-gw-expired",
                gateway_name="Test",
                issuer="https://as-expired.example.com",
                redirect_uri="http://localhost:4444/callback",
                scopes=["mcp:read"],
                db=test_db,
            )

        mock_register.assert_called_once()
        assert result.client_id == "replacement-client"
        test_db.refresh(expired_client)
        assert expired_client.is_active is False

    @pytest.mark.asyncio
    async def test_get_or_register_client_keeps_unexpired_and_no_expiry(self, test_db):
        """A future expires_at, or no expires_at, still reuses the active registration."""
        # Standard
        from datetime import datetime, timedelta, timezone

        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        dcr_service = DcrService()
        gateway = Gateway(id="test-gw-unexpired", name="Test", slug="test-unexpired", url="http://test.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        unexpired = RegisteredOAuthClient(
            id="unexpired-id",
            gateway_id="test-gw-unexpired",
            issuer="https://as-unexpired.example.com",
            client_id="unexpired-client",
            client_secret_encrypted="encrypted",
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
            is_active=True,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        test_db.add(unexpired)
        test_db.commit()

        result = await dcr_service.get_or_register_client(
            gateway_id="test-gw-unexpired",
            gateway_name="Test",
            issuer="https://as-unexpired.example.com",
            redirect_uri="http://localhost:4444/callback",
            scopes=["mcp:read"],
            db=test_db,
        )
        assert result.id == "unexpired-id"
        assert result.is_active is True


class TestUpdateClientRegistration:
    """Test updating client registration (RFC 7591 section 4.2)."""

    @pytest.mark.asyncio
    async def test_update_client_registration_success(self, test_db):
        """Test successful client registration update."""
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.services.encryption_service import get_encryption_service

        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        # Add gateway first
        gateway = Gateway(id="test-gw-update", name="Test", slug="test-update", url="http://test-update.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        # Encrypt the registration access token properly
        encryption = get_encryption_service(get_settings().auth_encryption_secret)
        encrypted_token = encryption.encrypt_secret("registration-access-token")

        client_record = RegisteredOAuthClient(
            id="client-id-update",
            gateway_id="test-gw-update",
            issuer="https://as-update.example.com",
            client_id="test-client-update",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as-update.example.com/register/test-client",
            registration_access_token_encrypted=encrypted_token,
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
        )
        test_db.add(client_record)
        test_db.commit()

        mock_response = {
            "client_id": "test-client-update",
            "client_secret": "updated-secret",  # pragma: allowlist secret
            "redirect_uris": ["http://localhost:4444/callback", "http://localhost:4444/callback2"],
        }  # pragma: allowlist secret

        mock_response_obj = MagicMock()
        mock_response_obj.status_code = 200
        mock_response_obj.json = MagicMock(return_value=mock_response)

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response_obj)

        with patch_isolated_client(mock_client):
            result = await dcr_service.update_client_registration(client_record, test_db)

            assert result.client_id == "test-client-update"

    @pytest.mark.asyncio
    async def test_update_client_registration_uses_access_token(self, test_db):
        """Test that update uses registration_access_token."""
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.services.encryption_service import get_encryption_service

        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        # Add gateway first
        gateway = Gateway(id="test-gw-update-auth", name="Test", slug="test-update-auth", url="http://test-update-auth.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        # Encrypt the registration access token properly
        encryption = get_encryption_service(get_settings().auth_encryption_secret)
        encrypted_token = encryption.encrypt_secret("registration-access-token")

        client_record = RegisteredOAuthClient(
            id="client-id-auth",
            gateway_id="test-gw-update-auth",
            issuer="https://as-update-auth.example.com",
            client_id="test-client-auth",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as-update-auth.example.com/register/test-client",
            registration_access_token_encrypted=encrypted_token,
            redirect_uris="[]",
            grant_types="[]",
        )
        test_db.add(client_record)
        test_db.commit()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"client_id": "test-client-auth"})

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.update_client_registration(client_record, test_db)

            # Verify Bearer token was used
            call_kwargs = mock_client.put.call_args[1]
            assert "Authorization" in call_kwargs["headers"]
            assert call_kwargs["headers"]["Authorization"].startswith("Bearer ")

    @pytest.mark.asyncio
    async def test_update_client_registration_decryption_failure(self, test_db):
        """Test that update raises DcrError when token decryption fails."""
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.services.encryption_service import EncryptionService

        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import Gateway, RegisteredOAuthClient

        # Add gateway first
        gateway = Gateway(id="test-gw-update-decrypt-fail", name="Test", slug="test-update-decrypt-fail", url="http://test-update-decrypt-fail.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        client_record = RegisteredOAuthClient(
            id="client-id-decrypt-fail",
            gateway_id="test-gw-update-decrypt-fail",
            issuer="https://as-update-decrypt-fail.example.com",
            client_id="test-client-decrypt-fail",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as-update-decrypt-fail.example.com/register/test-client",
            registration_access_token_encrypted="v2:{invalid_json}",  # Will fail decryption
            redirect_uris="[]",
            grant_types="[]",
        )
        test_db.add(client_record)
        test_db.commit()

        # Mock decrypt to return None (failure)
        with patch.object(EncryptionService, "decrypt_secret_async", return_value=None):
            with pytest.raises(DcrError, match="Failed to decrypt registration access token for update operation"):
                await dcr_service.update_client_registration(client_record, test_db)


class TestDeleteClientRegistration:
    """Test deleting/revoking client registration (RFC 7591 section 4.3)."""

    @pytest.mark.asyncio
    async def test_delete_client_registration_success(self, test_db):
        """Test successful client deletion."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted="encrypted-token",
            redirect_uris="[]",
            grant_types="[]",
        )

        mock_response = MagicMock()
        mock_response.status_code = 204

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            result = await dcr_service.delete_client_registration(client_record, test_db)

            assert result is True

    @pytest.mark.asyncio
    async def test_delete_client_registration_handles_404(self, test_db):
        """Test that 404 (already deleted) is handled gracefully."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted="encrypted-token",
            redirect_uris="[]",
            grant_types="[]",
        )

        mock_response = MagicMock()
        mock_response.status_code = 404

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            # Should still return True (client is gone)
            result = await dcr_service.delete_client_registration(client_record, test_db)

            assert result is True

    @pytest.mark.asyncio
    async def test_delete_client_registration_missing_uri(self, test_db):
        """Test that deletion returns False when registration_client_uri is missing."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri=None,  # Missing URI
            registration_access_token_encrypted="encrypted-token",
            redirect_uris="[]",
            grant_types="[]",
        )

        result = await dcr_service.delete_client_registration(client_record, test_db)
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_client_registration_missing_token(self, test_db):
        """Test that deletion returns False when registration_access_token_encrypted is missing."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted=None,  # Missing token
            redirect_uris="[]",
            grant_types="[]",
        )

        result = await dcr_service.delete_client_registration(client_record, test_db)
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_client_registration_decryption_failure(self, test_db):
        """Test that deletion returns False when token decryption fails."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient
        from mcpgateway.services.encryption_service import EncryptionService

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted="v2:{invalid_json}",  # Will fail decryption
            redirect_uris="[]",
            grant_types="[]",
        )

        # Mock decrypt to return None (failure)
        with patch.object(EncryptionService, "decrypt_secret_async", return_value=None):
            result = await dcr_service.delete_client_registration(client_record, test_db)
            assert result is False

    @pytest.mark.asyncio
    async def test_delete_client_registration_unexpected_status(self, test_db):
        """Test that deletion returns False for unexpected HTTP status."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted="encrypted-token",
            redirect_uris="[]",
            grant_types="[]",
        )

        mock_response = MagicMock()
        mock_response.status_code = 500  # Unexpected status

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            result = await dcr_service.delete_client_registration(client_record, test_db)
            assert result is False

    @pytest.mark.asyncio
    async def test_delete_client_registration_network_error(self, test_db):
        """Test that deletion returns False on network error."""
        dcr_service = DcrService()

        # Third-Party
        import httpx

        # First-Party
        from mcpgateway.db import RegisteredOAuthClient

        client_record = RegisteredOAuthClient(
            id="client-id",
            gateway_id="test-gw",
            issuer="https://as.example.com",
            client_id="test-client",
            client_secret_encrypted="encrypted",
            registration_client_uri="https://as.example.com/register/test-client",
            registration_access_token_encrypted="encrypted-token",
            redirect_uris="[]",
            grant_types="[]",
        )

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock(side_effect=httpx.HTTPError("Network error"))

        with patch_isolated_client(mock_client):
            result = await dcr_service.delete_client_registration(client_record, test_db)
            assert result is False


class TestIssuerValidation:
    """Test issuer allowlist validation."""

    @pytest.mark.asyncio
    async def test_issuer_validation_allows_when_list_empty(self, test_db):
        """Test that empty allowlist allows all issuers."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.config import get_settings

        with patch.object(get_settings(), "dcr_allowed_issuers", []):
            # Should not raise error
            pass  # Validation happens in register_client

    @pytest.mark.asyncio
    async def test_issuer_validation_blocks_unauthorized(self, test_db):
        """Test that unauthorized issuer is blocked."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.config import get_settings

        with patch.object(get_settings(), "dcr_allowed_issuers", ["https://trusted.com"]):
            with pytest.raises(DcrError, match="not in allowed issuers"):
                await dcr_service.register_client(
                    gateway_id="test-gw",
                    gateway_name="Test",
                    issuer="https://untrusted.com",  # Not in allowlist
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

    @pytest.mark.asyncio
    async def test_issuer_validation_allows_authorized(self, test_db):
        """Test that authorized issuer is allowed."""
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import Gateway

        # Add gateway first
        gateway = Gateway(id="test-gw-issuer-auth", name="Test", slug="test-issuer-auth", url="http://test-issuer-auth.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        # Patch settings on the instance
        with (
            patch.object(dcr_service.settings, "dcr_allowed_issuers", ["https://as-issuer-auth.example.com"]),
            patch.object(dcr_service, "discover_as_metadata") as mock_discover,
        ):
            mock_discover.return_value = {"registration_endpoint": "https://as-issuer-auth.example.com/register"}

            mock_response = MagicMock()
            mock_response.status_code = 201
            mock_response.json = MagicMock(return_value={"client_id": "test-issuer-auth", "redirect_uris": []})

            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_response)

            with patch_isolated_client(mock_client):
                # Should not raise error
                result = await dcr_service.register_client(
                    gateway_id="test-gw-issuer-auth",
                    gateway_name="Test",
                    issuer="https://as-issuer-auth.example.com",  # In allowlist
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

    @pytest.mark.asyncio
    async def test_issuer_validation_normalizes_trailing_slash(self, test_db):
        """Test that allowlist comparison normalizes trailing slashes.

        This ensures that issuer with trailing slash (e.g., from MCP SDK's Pydantic AnyHttpUrl)
        matches an allowlist entry without trailing slash, and vice versa.
        """
        dcr_service = DcrService()

        # First-Party
        from mcpgateway.db import Gateway

        # Add gateway first
        gateway = Gateway(id="test-gw-issuer-slash", name="Test", slug="test-issuer-slash", url="http://test.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        # Allowlist has NO trailing slash, but issuer has trailing slash (MCP SDK behavior)
        with (
            patch.object(dcr_service.settings, "dcr_allowed_issuers", ["https://as-slash.example.com"]),
            patch.object(dcr_service, "discover_as_metadata") as mock_discover,
        ):
            mock_discover.return_value = {"registration_endpoint": "https://as-slash.example.com/register"}

            mock_response = MagicMock()
            mock_response.status_code = 201
            mock_response.json = MagicMock(return_value={"client_id": "test-slash", "redirect_uris": []})

            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_response)

            with patch_isolated_client(mock_client):
                # Should not raise error - trailing slash should be normalized
                result = await dcr_service.register_client(
                    gateway_id="test-gw-issuer-slash",
                    gateway_name="Test",
                    issuer="https://as-slash.example.com/",  # Has trailing slash
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

                # Verify the stored issuer is normalized (no trailing slash)
                assert result.issuer == "https://as-slash.example.com"


class TestDcrError:
    """Test DCR error exception."""

    def test_dcr_error_can_be_raised(self):
        """Test that DcrError can be raised and caught."""
        with pytest.raises(DcrError):
            raise DcrError("Test error")

    def test_dcr_error_preserves_message(self):
        """Test that DcrError preserves error message."""
        try:
            raise DcrError("Custom error message")
        except DcrError as e:
            assert str(e) == "Custom error message"


class TestPreparePinnedRequest:
    """Test the same-origin and connection-pinning gate for AS metadata URLs."""

    @pytest.mark.asyncio
    async def test_rejects_cross_origin_endpoint(self):
        """A metadata URL on another origin is refused."""
        dcr_service = DcrService()

        with pytest.raises(DcrError) as exc_info:
            await dcr_service._prepare_pinned_request(
                "http://169.254.169.254/latest/meta-data/",
                "https://as.example.com",
                "DCR registration_endpoint",
            )

        assert "origin" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_rejects_scheme_downgrade_on_same_host(self):
        """A metadata URL that drops TLS is a different origin and is refused."""
        dcr_service = DcrService()

        with pytest.raises(DcrError):
            await dcr_service._prepare_pinned_request(
                "http://as.example.com/register",
                "https://as.example.com",
                "DCR registration_endpoint",
            )

    @pytest.mark.asyncio
    async def test_rejects_empty_issuer(self):
        """An empty issuer is refused instead of raising TypeError."""
        dcr_service = DcrService()

        with pytest.raises(DcrError):
            await dcr_service._prepare_pinned_request(
                "https://as.example.com/register",
                "",
                "DCR registration_endpoint",
            )

    @pytest.mark.asyncio
    async def test_rejects_none_issuer(self):
        """A None issuer is refused instead of raising TypeError."""
        dcr_service = DcrService()

        with pytest.raises(DcrError):
            await dcr_service._prepare_pinned_request(
                "https://as.example.com/register",
                None,
                "DCR registration_endpoint",
            )

    @pytest.mark.asyncio
    async def test_rejects_same_origin_host_resolving_to_link_local(self, monkeypatch):
        """Same-origin does not exempt a host that resolves into a blocked range."""

        def _link_local_getaddrinfo(_host, port, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 443))]

        monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _link_local_getaddrinfo)
        dcr_service = DcrService()

        with pytest.raises(DcrError) as exc_info:
            await dcr_service._prepare_pinned_request(
                "https://as.example.com/register",
                "https://as.example.com",
                "DCR registration_endpoint",
            )

        assert "url policy" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_pins_same_origin_endpoint(self):
        """A valid metadata URL is dialled at the resolved address."""
        dcr_service = DcrService()

        target = await dcr_service._prepare_pinned_request(
            "https://as.example.com/register",
            "https://as.example.com",
            "DCR registration_endpoint",
        )

        assert target.url == f"https://{PUBLIC_TEST_IP}/register"
        assert target.headers == {"Host": "as.example.com"}
        assert target.extensions == {"sni_hostname": "as.example.com"}

    @pytest.mark.asyncio
    async def test_accepts_default_port_against_explicit_port(self):
        """An explicit default port matches the issuer's implicit one."""
        dcr_service = DcrService()

        target = await dcr_service._prepare_pinned_request(
            "https://as.example.com:443/register",
            "https://as.example.com",
            "DCR registration_endpoint",
        )

        assert target.url == f"https://{PUBLIC_TEST_IP}:443/register"

    @pytest.mark.asyncio
    async def test_preserves_port_and_path_when_pinning(self):
        """Pinning replaces only the host, never the port, path, or query."""
        dcr_service = DcrService()

        target = await dcr_service._prepare_pinned_request(
            "https://as.example.com:8443/oauth/register?v=2",
            "https://as.example.com:8443",
            "DCR registration_endpoint",
        )

        assert target.url == f"https://{PUBLIC_TEST_IP}:8443/oauth/register?v=2"
        assert target.headers == {"Host": "as.example.com:8443"}

    @pytest.mark.asyncio
    async def test_passes_through_when_ssrf_protection_disabled(self, monkeypatch):
        """With SSRF protection off and DNS failing, the URL is used unchanged."""

        def _failing_getaddrinfo(*_args, **_kwargs):
            raise socket.gaierror("stubbed resolution failure")

        monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _failing_getaddrinfo)

        dcr_service = DcrService()
        dcr_service.settings = SimpleNamespace(ssrf_protection_enabled=False)

        permissive = SimpleNamespace(
            ssrf_protection_enabled=False,
            gateway_test_dns_timeout=5.0,
            validation_allowed_url_schemes=["http://", "https://", "ws://", "wss://"],
        )

        with patch("mcpgateway.common.validators.settings", permissive):
            target = await dcr_service._prepare_pinned_request(
                "https://as.example.com/register",
                "https://as.example.com",
                "DCR registration_endpoint",
            )

        assert target.url == "https://as.example.com/register"
        assert target.headers == {}
        assert target.extensions == {}


class TestRegistrationClientUriSsrfDenyPath:
    """Test that a hostile registration_client_uri cannot receive the bearer token."""

    @staticmethod
    def _make_record(test_db, suffix, registration_client_uri, issuer):
        """Create a gateway and a registered client row for these tests.

        Args:
            test_db: Database session fixture.
            suffix: Unique suffix for the generated identifiers.
            registration_client_uri: Value to store for the management URL.
            issuer: Value to store for the issuer.

        Returns:
            RegisteredOAuthClient: The persisted client row.
        """
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.db import Gateway, RegisteredOAuthClient
        from mcpgateway.services.encryption_service import get_encryption_service

        gateway = Gateway(id=f"gw-{suffix}", name=f"GW {suffix}", slug=f"gw-{suffix}", url=f"http://{suffix}.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        encryption = get_encryption_service(get_settings().auth_encryption_secret)
        encrypted_token = encryption.encrypt_secret("registration-access-token")  # pragma: allowlist secret

        client_record = RegisteredOAuthClient(
            id=f"client-{suffix}",
            gateway_id=f"gw-{suffix}",
            issuer=issuer,
            client_id=f"client-id-{suffix}",
            client_secret_encrypted="encrypted",  # pragma: allowlist secret
            registration_client_uri=registration_client_uri,
            registration_access_token_encrypted=encrypted_token,
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
        )
        test_db.add(client_record)
        test_db.commit()
        return client_record

    @pytest.mark.asyncio
    async def test_update_refuses_cross_origin_uri(self, test_db):
        """A cross-origin management URL is refused before the PUT."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "upd-deny", "http://169.254.169.254/register/c", "https://as.example.com")

        mock_client = AsyncMock()
        mock_client.put = AsyncMock()

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError) as exc_info:
                await dcr_service.update_client_registration(client_record, test_db)

        assert "origin" in str(exc_info.value).lower()
        mock_client.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_puts_to_pinned_address_with_bearer_token(self, test_db):
        """A valid update reaches the pinned address and keeps its Authorization header."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "upd-ok", "https://as.example.com/register/c", "https://as.example.com")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"client_id": "client-id-upd-ok"})

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.update_client_registration(client_record, test_db)

        call_args, call_kwargs = mock_client.put.call_args
        assert call_args[0] == f"https://{PUBLIC_TEST_IP}/register/c"
        assert call_kwargs["headers"]["Host"] == "as.example.com"
        assert call_kwargs["headers"]["Authorization"] == "Bearer registration-access-token"
        assert call_kwargs["extensions"] == {"sni_hostname": "as.example.com"}

    @pytest.mark.asyncio
    async def test_delete_refuses_cross_origin_uri(self, test_db):
        """A cross-origin management URL returns False and sends nothing."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "del-deny", "http://169.254.169.254/register/c", "https://as.example.com")

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock()

        with patch_isolated_client(mock_client):
            result = await dcr_service.delete_client_registration(client_record, test_db)

        assert result is False
        mock_client.delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_sends_to_pinned_address(self, test_db):
        """A valid delete reaches the pinned address with the original authority."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "del-ok", "https://as.example.com/register/c", "https://as.example.com")

        mock_response = MagicMock()
        mock_response.status_code = 204

        mock_client = AsyncMock()
        mock_client.delete = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            result = await dcr_service.delete_client_registration(client_record, test_db)

        assert result is True
        call_args, call_kwargs = mock_client.delete.call_args
        assert call_args[0] == f"https://{PUBLIC_TEST_IP}/register/c"
        assert call_kwargs["headers"]["Host"] == "as.example.com"
        assert call_kwargs["extensions"] == {"sni_hostname": "as.example.com"}


class TestDiscoverAsMetadataSsrfDenyPath:
    """Test that metadata discovery refuses an issuer host in a blocked range."""

    @pytest.mark.asyncio
    async def test_discovery_refuses_issuer_resolving_to_link_local(self, monkeypatch):
        """An issuer that resolves into a blocked range sends no request."""

        def _link_local_getaddrinfo(_host, port, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 443))]

        monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _link_local_getaddrinfo)
        dcr_service = DcrService()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock()

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError) as exc_info:
                await dcr_service.discover_as_metadata("https://as.example.com")

        assert "url policy" in str(exc_info.value).lower()
        mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_gets_pinned_address_with_original_authority(self):
        """Discovery dials the resolved address and keeps the original authority."""
        dcr_service = DcrService()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"issuer": "https://as.example.com"})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            await dcr_service.discover_as_metadata("https://as.example.com")

        call_args, call_kwargs = mock_client.get.call_args
        assert call_args[0] == f"https://{PUBLIC_TEST_IP}/.well-known/oauth-authorization-server"
        assert call_kwargs["headers"]["Host"] == "as.example.com"
        assert call_kwargs["extensions"] == {"sni_hostname": "as.example.com"}
        assert call_kwargs["follow_redirects"] is False


class TestRegisterClientSsrfDenyPath:
    """Test that a hostile registration_endpoint cannot drive an outbound request."""

    @pytest.mark.asyncio
    async def test_register_client_refuses_cross_origin_registration_endpoint(self, test_db):
        """A registration_endpoint on another origin is refused before any request."""
        dcr_service = DcrService()

        hostile_metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "http://169.254.169.254/internal/register",
            "grant_types_supported": ["authorization_code"],
        }

        mock_client = AsyncMock()
        mock_client.post = AsyncMock()

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=hostile_metadata)), patch_isolated_client(mock_client):
            with pytest.raises(DcrError) as exc_info:
                await dcr_service.register_client(
                    gateway_id="gw-ssrf",
                    gateway_name="SSRF Gateway",
                    issuer="https://as.example.com",
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

        assert "origin" in str(exc_info.value).lower()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_client_refuses_endpoint_resolving_to_link_local(self, test_db, monkeypatch):
        """A same-origin endpoint that resolves into a blocked range is refused."""

        def _link_local_getaddrinfo(_host, port, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", port or 443))]

        monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _link_local_getaddrinfo)
        dcr_service = DcrService()

        metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code"],
        }

        mock_client = AsyncMock()
        mock_client.post = AsyncMock()

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client):
            with pytest.raises(DcrError):
                await dcr_service.register_client(
                    gateway_id="gw-rebind",
                    gateway_name="Rebind Gateway",
                    issuer="https://as.example.com",
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("registration_endpoint", "resolved_ip", "policy_overrides"),
        [
            ("https://blocked.example/register", PUBLIC_TEST_IP, {"ssrf_blocked_hosts": ["blocked.example"]}),
            ("https://as.example.com/register", "8.8.8.8", {"ssrf_blocked_networks": ["8.8.8.0/24"]}),
            ("https://as.example.com/register", "127.0.0.1", {"ssrf_allow_localhost": False}),
            ("https://as.example.com/register", "10.0.0.8", {"ssrf_allow_private_networks": False}),
        ],
        ids=["blocked-host", "blocked-network", "loopback", "private-network"],
    )
    async def test_register_client_enforces_same_origin_ssrf_policy(self, test_db, monkeypatch, registration_endpoint, resolved_ip, policy_overrides):
        """Same-origin registration endpoints still obey every SSRF deny policy."""

        def _policy_getaddrinfo(_host, port, *_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, port or 443))]

        policy = SimpleNamespace(
            validation_allowed_url_schemes=["http://", "https://", "ws://", "wss://"],
            gateway_test_dns_timeout=5.0,
            ssrf_protection_enabled=True,
            ssrf_blocked_hosts=[],
            ssrf_blocked_networks=[],
            ssrf_allow_localhost=True,
            ssrf_allow_private_networks=True,
            ssrf_allowed_networks=[],
            ssrf_dns_fail_closed=True,
        )
        for setting_name, setting_value in policy_overrides.items():
            setattr(policy, setting_name, setting_value)

        monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", _policy_getaddrinfo)
        dcr_service = DcrService()
        issuer = registration_endpoint.rsplit("/register", maxsplit=1)[0]
        metadata = {"issuer": issuer, "registration_endpoint": registration_endpoint, "grant_types_supported": ["authorization_code"]}
        mock_client = AsyncMock()
        mock_client.post = AsyncMock()

        with patch("mcpgateway.common.validators.settings", policy), patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="URL policy"):
                await dcr_service.register_client(
                    gateway_id="gw-policy-deny",
                    gateway_name="Policy Deny Gateway",
                    issuer=issuer,
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_register_client_does_not_follow_redirect(self, test_db):
        """A registration redirect never causes a request to its target."""
        dcr_service = DcrService()
        metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code"],
        }
        redirect_response = MagicMock()
        redirect_response.status_code = 307
        redirect_response.headers = {"location": "http://169.254.169.254/latest/meta-data/"}
        redirect_response.json = MagicMock(return_value={"error": "redirect_refused"})
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=redirect_response)

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client) as client_factory:
            with pytest.raises(DcrError, match="redirect_refused"):
                await dcr_service.register_client(
                    gateway_id="gw-redirect",
                    gateway_name="Redirect Gateway",
                    issuer="https://as.example.com",
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

        client_factory.assert_called_once_with(follow_redirects=False)
        mock_client.post.assert_awaited_once()
        post_call = mock_client.post.await_args
        assert post_call is not None
        assert post_call.args[0] == f"https://{PUBLIC_TEST_IP}/register"

    @pytest.mark.asyncio
    async def test_register_client_posts_to_pinned_address(self, test_db):
        """A valid registration goes to the pinned address with the original authority."""
        # First-Party
        from mcpgateway.db import Gateway

        gateway = Gateway(id="gw-pinned", name="Pinned", slug="gw-pinned", url="http://pinned.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        dcr_service = DcrService()

        metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code"],
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "pinned-client", "redirect_uris": ["http://localhost:4444/callback"]})

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client):
            await dcr_service.register_client(
                gateway_id="gw-pinned",
                gateway_name="Pinned Gateway",
                issuer="https://as.example.com",
                redirect_uri="http://localhost:4444/callback",
                scopes=["mcp:read"],
                db=test_db,
            )

        call_args, call_kwargs = mock_client.post.call_args
        assert call_args[0] == f"https://{PUBLIC_TEST_IP}/register"
        assert call_kwargs["headers"]["Host"] == "as.example.com"
        assert call_kwargs["extensions"] == {"sni_hostname": "as.example.com"}


class TestPreparePinnedRequestIncompletePinning:
    """Test the defensive guard when validation succeeds but pinning data is incomplete."""

    @pytest.mark.asyncio
    async def test_rejects_incomplete_pinning_data_with_ssrf_enabled(self):
        """SSRF protection on, but the validator returns partial data: refused, not silently accepted."""
        dcr_service = DcrService()
        dcr_service.settings = SimpleNamespace(ssrf_protection_enabled=True)

        incomplete = {"validated_url": "https://as.example.com/register", "hostname": "as.example.com", "original_authority": None, "resolved_ip": None}

        with patch("mcpgateway.services.dcr_service.SecurityValidator.validate_url_for_connection_pinning", AsyncMock(return_value=incomplete)):
            with pytest.raises(DcrError) as exc_info:
                await dcr_service._prepare_pinned_request(
                    "https://as.example.com/register",
                    "https://as.example.com",
                    "DCR registration_endpoint",
                )

        assert "url policy" in str(exc_info.value).lower()


class TestDiscoverAsMetadataNonJsonBody:
    """Test that a non-JSON discovery response raises DcrError instead of an unguarded ValueError."""

    @pytest.mark.asyncio
    async def test_rfc8414_non_json_body_raises_dcr_error(self):
        """A 200 response from the RFC 8414 endpoint with a non-JSON body raises DcrError."""
        # First-Party
        from mcpgateway.services.dcr_service import _metadata_cache

        _metadata_cache.clear()
        dcr_service = DcrService()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="non-JSON"):
                await dcr_service.discover_as_metadata("https://as.example.com")

    @pytest.mark.asyncio
    async def test_oidc_fallback_non_json_body_raises_dcr_error(self):
        """A 200 response from the OIDC fallback endpoint with a non-JSON body raises DcrError."""
        # First-Party
        from mcpgateway.services.dcr_service import _metadata_cache

        _metadata_cache.clear()
        dcr_service = DcrService()

        rfc8414_404 = MagicMock()
        rfc8414_404.status_code = 404

        oidc_bad_json = MagicMock()
        oidc_bad_json.status_code = 200
        oidc_bad_json.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[rfc8414_404, oidc_bad_json])

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="non-JSON"):
                await dcr_service.discover_as_metadata("https://as.example.com")

    @pytest.mark.asyncio
    async def test_oidc_fallback_issuer_mismatch_raises_dcr_error(self):
        """The OIDC fallback path also validates the issuer, independently of the RFC 8414 path."""
        # First-Party
        from mcpgateway.services.dcr_service import _metadata_cache

        _metadata_cache.clear()
        dcr_service = DcrService()

        rfc8414_404 = MagicMock()
        rfc8414_404.status_code = 404

        oidc_mismatch = MagicMock()
        oidc_mismatch.status_code = 200
        oidc_mismatch.json = MagicMock(return_value={"issuer": "https://attacker.example.com"})

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[rfc8414_404, oidc_mismatch])

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="issuer mismatch"):
                await dcr_service.discover_as_metadata("https://as.example.com")


class TestRegisterClientNonJsonBody:
    """Test that a non-JSON registration response raises DcrError instead of an unguarded ValueError."""

    @pytest.mark.asyncio
    async def test_success_status_non_json_body_raises_dcr_error(self, test_db):
        """A 201 response with a non-JSON body raises DcrError instead of escaping as ValueError."""
        # First-Party
        from mcpgateway.services.dcr_service import _metadata_cache

        _metadata_cache.clear()
        dcr_service = DcrService()

        metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code"],
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="not valid JSON"):
                await dcr_service.register_client(
                    gateway_id="gw-badjson",
                    gateway_name="Bad JSON Gateway",
                    issuer="https://as.example.com",
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )

    @pytest.mark.asyncio
    async def test_error_status_non_json_body_raises_dcr_error(self, test_db):
        """A non-2xx response with a non-JSON error body raises DcrError instead of escaping as ValueError."""
        # First-Party
        from mcpgateway.services.dcr_service import _metadata_cache

        _metadata_cache.clear()
        dcr_service = DcrService()

        metadata = {
            "issuer": "https://as.example.com",
            "registration_endpoint": "https://as.example.com/register",
            "grant_types_supported": ["authorization_code"],
        }

        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata", AsyncMock(return_value=metadata)), patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="non-JSON"):
                await dcr_service.register_client(
                    gateway_id="gw-badjson-err",
                    gateway_name="Bad JSON Error Gateway",
                    issuer="https://as.example.com",
                    redirect_uri="http://localhost:4444/callback",
                    scopes=["mcp:read"],
                    db=test_db,
                )


class TestUpdateClientRegistrationErrorPaths:
    """Test the non-200 and non-JSON response paths of update_client_registration."""

    @staticmethod
    def _make_record(test_db, suffix):
        """Create a gateway and a registered client row for these tests.

        Args:
            test_db: Database session fixture.
            suffix: Unique suffix for the generated identifiers.

        Returns:
            RegisteredOAuthClient: The persisted client row.
        """
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.db import Gateway, RegisteredOAuthClient
        from mcpgateway.services.encryption_service import get_encryption_service

        gateway = Gateway(id=f"gw-{suffix}", name=f"GW {suffix}", slug=f"gw-{suffix}", url=f"http://{suffix}.example.com", description="Test", capabilities={})
        test_db.add(gateway)
        test_db.commit()

        encryption = get_encryption_service(get_settings().auth_encryption_secret)
        encrypted_token = encryption.encrypt_secret("registration-access-token")  # pragma: allowlist secret

        client_record = RegisteredOAuthClient(
            id=f"client-{suffix}",
            gateway_id=f"gw-{suffix}",
            issuer="https://as.example.com",
            client_id=f"client-id-{suffix}",
            client_secret_encrypted="encrypted",  # pragma: allowlist secret
            registration_client_uri="https://as.example.com/register/c",
            registration_access_token_encrypted=encrypted_token,
            redirect_uris='["http://localhost:4444/callback"]',
            grant_types='["authorization_code"]',
        )
        test_db.add(client_record)
        test_db.commit()
        return client_record

    @pytest.mark.asyncio
    async def test_success_status_non_json_body_raises_dcr_error(self, test_db):
        """A 200 response with a non-JSON body raises DcrError instead of escaping as ValueError."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "upd-badjson")

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="not valid JSON"):
                await dcr_service.update_client_registration(client_record, test_db)

    @pytest.mark.asyncio
    async def test_error_status_with_json_body_raises_dcr_error(self, test_db):
        """A non-200 response with a valid JSON error body raises DcrError describing it."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "upd-err-json")

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.json = MagicMock(return_value={"error": "invalid_client_metadata"})

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="invalid_client_metadata"):
                await dcr_service.update_client_registration(client_record, test_db)

    @pytest.mark.asyncio
    async def test_error_status_non_json_body_raises_dcr_error(self, test_db):
        """A non-200 response with a non-JSON error body raises DcrError instead of escaping as ValueError."""
        dcr_service = DcrService()
        client_record = self._make_record(test_db, "upd-err-badjson")

        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.json = MagicMock(side_effect=ValueError("not JSON"))

        mock_client = AsyncMock()
        mock_client.put = AsyncMock(return_value=mock_response)

        with patch_isolated_client(mock_client):
            with pytest.raises(DcrError, match="non-JSON"):
                await dcr_service.update_client_registration(client_record, test_db)


class TestValidateIssuerScopedEndpoint:
    """Test the issuer-origin and URL-policy gate for endpoints read from AS metadata."""

    ISSUER = "https://as.example.com"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "issuer"),
        [
            pytest.param("https://evil.example.net/token", ISSUER, id="cross-origin"),
            pytest.param("http://as.example.com/token", ISSUER, id="scheme-downgrade"),
            pytest.param("https://as.example.com:8443/token", ISSUER, id="other-port"),
            pytest.param(None, ISSUER, id="missing"),
            pytest.param(["https://as.example.com/token"], ISSUER, id="non-string"),
            pytest.param("https://as.example.com/token", "", id="empty-issuer"),
        ],
    )
    async def test_rejects_endpoint_outside_issuer_origin(self, url, issuer):
        """An endpoint that is absent, malformed, or on another origin is refused."""
        with pytest.raises(DcrError, match="AS metadata token_endpoint must share the issuer origin"):
            await validate_issuer_scoped_endpoint(url, issuer, "token_endpoint")

    @pytest.mark.asyncio
    async def test_rejects_endpoint_failing_url_policy(self):
        """A same-origin endpoint that the URL policy blocks is refused with the policy error chained."""
        policy_error = ValueError("blocked")
        with patch("mcpgateway.services.dcr_service.SecurityValidator.validate_url_for_connection_pinning", AsyncMock(side_effect=policy_error)):
            with pytest.raises(DcrError, match="AS metadata token_endpoint blocked by URL policy") as exc_info:
                await validate_issuer_scoped_endpoint("https://as.example.com/token", self.ISSUER, "token_endpoint")

        assert exc_info.value.__cause__ is policy_error

    @pytest.mark.asyncio
    async def test_accepts_explicit_default_port(self):
        """An explicit default port is the same origin as the issuer."""
        assert await validate_issuer_scoped_endpoint("https://as.example.com:443/token", self.ISSUER, "token_endpoint") == "https://as.example.com:443/token"

    @pytest.mark.asyncio
    async def test_accepts_endpoint_under_issuer_path(self):
        """An issuer with a path and trailing slash accepts endpoints on its origin."""
        url = "https://as.example.com/realms/x/protocol/openid-connect/token"
        assert await validate_issuer_scoped_endpoint(url, "https://as.example.com/realms/x/", "token_endpoint") == url


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestApplicationType:
    """application_type in DCR requests (MCP 2026-07-28, OpenID Connect Dynamic Client Registration)."""

    def test_auto_picks_native_for_loopback_and_web_otherwise(self):
        dcr_service = DcrService()
        dcr_service.settings = SimpleNamespace(dcr_application_type="auto")
        assert dcr_service._application_type("http://localhost:4444/oauth/callback") == "native"
        assert dcr_service._application_type("http://127.0.0.1:4444/oauth/callback") == "native"
        assert dcr_service._application_type("http://127.1.2.3:4444/oauth/callback") == "native"
        assert dcr_service._application_type("http://[::1]:4444/oauth/callback") == "native"
        assert dcr_service._application_type("http://gateway.localhost/oauth/callback") == "native"
        assert dcr_service._application_type("https://gateway.example.com/oauth/callback") == "web"
        assert dcr_service._application_type("http://10.0.0.5:4444/oauth/callback") == "web"

    def test_configured_value_wins(self):
        dcr_service = DcrService()
        dcr_service.settings = SimpleNamespace(dcr_application_type="web")
        assert dcr_service._application_type("http://localhost:4444/oauth/callback") == "web"

    @pytest.mark.asyncio
    async def test_register_client_sends_application_type(self, test_db):
        dcr_service = DcrService()
        mock_metadata = {"registration_endpoint": "https://as.example.com/register"}
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json = MagicMock(return_value={"client_id": "test", "redirect_uris": []})
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch.object(dcr_service, "discover_as_metadata") as mock_discover, patch_isolated_client(mock_client):
            mock_discover.return_value = mock_metadata
            await dcr_service.register_client(
                gateway_id="test-gw-application-type",
                gateway_name="Test Gateway",
                issuer="https://as.example.com",
                redirect_uri="https://gateway.example.com/oauth/callback",
                scopes=["mcp:read"],
                db=test_db,
            )

        assert mock_client.post.call_args[1]["json"]["application_type"] == "web"
