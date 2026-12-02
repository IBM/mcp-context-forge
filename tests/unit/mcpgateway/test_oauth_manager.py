# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_oauth_manager.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for OAuth Manager and Token Storage Service.
"""

# Standard
from contextlib import asynccontextmanager
import json
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, Mock, patch

# Third-Party
import httpx
from pydantic import SecretStr
import pytest

# First-Party
from mcpgateway.services.oauth_manager import OAuthError, OAuthManager


def _isolated_client(mock_client):
    """Build a stand-in for get_isolated_http_client that yields a fixed mock client.

    Args:
        mock_client: Mock async client the context manager yields to the caller.

    Returns:
        An async context manager factory matching get_isolated_http_client's call shape.
    """

    @asynccontextmanager
    async def _cm(*_args, **_kwargs):
        yield mock_client

    return _cm


class TestOAuthManager:
    """Test cases for OAuthManager class."""

    def test_init(self):
        """Test OAuthManager initialization."""
        manager = OAuthManager(request_timeout=45, max_retries=5)
        assert manager.request_timeout == 45
        assert manager.max_retries == 5

    def test_init_defaults(self):
        """Test OAuthManager initialization with defaults."""
        manager = OAuthManager()
        assert manager.request_timeout == 30
        assert manager.max_retries == 3

    @pytest.mark.asyncio
    async def test_get_access_token_client_credentials_success(self):
        """Test successful client credentials flow."""
        manager = OAuthManager()
        credentials = {"grant_type": "client_credentials", "client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "scopes": ["read", "write"]} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"access_token": "test_token_123"})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.get_access_token(credentials)
            assert result == "test_token_123"

    @pytest.mark.asyncio
    async def test_get_access_token_password_flow_success(self):
        """Test successful password grant flow (Resource Owner Password Credentials)."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "password",
            "client_id": "test_client",
            "client_secret": "test_secret", # pragma: allowlist secret
            "token_url": "https://keycloak.example.com/auth/realms/myrealm/protocol/openid-connect/token",
            "username": "systemadmin@system.com",
            "password": "test_password",  # pragma: allowlist secret
            "scopes": ["openid", "profile"],
        }

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        mock_response.json = MagicMock(return_value={"access_token": "password_token_456", "token_type": "Bearer", "expires_in": 3600})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.get_access_token(credentials)
            assert result == "password_token_456"

            # Verify the request was made with correct form data
            mock_client.post.assert_called_once()
            call_args = mock_client.post.call_args
            # DNS pinning dials the resolved address (the global test stub in tests/conftest.py
            # resolves every hostname to 93.184.215.14) while the Host header keeps the original
            # authority, so the token endpoint's TLS identity still checks out upstream.
            assert call_args[0][0] == "https://93.184.215.14/auth/realms/myrealm/protocol/openid-connect/token"
            assert call_args[1]["headers"]["Host"] == "keycloak.example.com"
            assert call_args[1]["data"]["grant_type"] == "password"
            assert call_args[1]["data"]["username"] == "systemadmin@system.com"
            assert call_args[1]["data"]["password"] == "test_password"
            assert call_args[1]["data"]["client_id"] == "test_client"

    @pytest.mark.asyncio
    async def test_get_access_token_password_flow_missing_credentials(self):
        """Test password grant flow fails when username or password is missing."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "password",
            "client_id": "test_client",
            "token_url": "https://keycloak.example.com/token",
            # Missing username and password
        }

        with pytest.raises(OAuthError, match="Username and password are required"):
            await manager.get_access_token(credentials)

    @pytest.mark.asyncio
    async def test_get_access_token_password_flow_form_urlencoded_response(self):
        """Test password grant flow with form-urlencoded response."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "password",
            "token_url": "https://oauth.example.com/token",
            "username": "user@example.com",
            "password": "secret",
        }

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/x-www-form-urlencoded"}
        mock_response.text = "access_token=encoded_token_789&token_type=Bearer&expires_in=7200"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.get_access_token(credentials)
            assert result == "encoded_token_789"

    @pytest.mark.asyncio
    async def test_get_access_token_unsupported_grant_type(self):
        """Test error handling for unsupported grant type."""
        manager = OAuthManager()
        credentials = {"grant_type": "unsupported", "client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        with pytest.raises(ValueError, match="Unsupported grant type: unsupported"):
            await manager.get_access_token(credentials)

    @pytest.mark.asyncio
    async def test_get_authorization_url_success(self):
        """Test successful authorization URL generation."""
        manager = OAuthManager()
        credentials = {"client_id": "test_client", "redirect_uri": "https://gateway.example.com/callback", "authorization_url": "https://oauth.example.com/authorize", "scopes": ["read", "write"]}

        result = await manager.get_authorization_url(credentials)

        assert "authorization_url" in result
        assert "state" in result
        assert "https://oauth.example.com/authorize" in result["authorization_url"]
        assert result["state"] is not None

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_success(self):
        """Test successful code exchange for token."""
        manager = OAuthManager()
        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"access_token": "exchanged_token_456"})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.exchange_code_for_token(credentials, "auth_code_123", "state_456")
            assert result == "exchanged_token_456"

    def test_oauth_error_inheritance(self):
        """Test that OAuthError inherits from Exception."""
        error = OAuthError("Test error")
        assert isinstance(error, Exception)
        assert str(error) == "Test error"

    @pytest.mark.asyncio
    async def test_get_access_token_authorization_code_requires_consent(self):
        """Test authorization_code grant is rejected for automatic token retrieval."""
        manager = OAuthManager()
        credentials = {"grant_type": "authorization_code", "client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "scopes": ["read", "write"]} # pragma: allowlist secret

        with patch.object(manager, "_get_client", new_callable=AsyncMock) as mock_get_client:
            with pytest.raises(OAuthError, match="requires user consent"):
                await manager.get_access_token(credentials)
        mock_get_client.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_access_token_authorization_code_fallback_failure(self):
        """Legacy fallback path remains disabled even when token endpoint details exist."""
        manager = OAuthManager(max_retries=1)
        credentials = {"grant_type": "authorization_code", "client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        with patch.object(manager, "_get_client", new_callable=AsyncMock) as mock_get_client:
            with pytest.raises(OAuthError, match="requires user consent"):
                await manager.get_access_token(credentials)
        mock_get_client.assert_not_called()

    @pytest.mark.asyncio
    async def test_client_credentials_flow_with_encrypted_secret(self):
        """Test client credentials flow with encrypted client secret."""
        manager = OAuthManager()

        # Create a long secret that would be considered encrypted
        encrypted_secret = "a" * 60  # Longer than 50 chars

        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "scopes": ["read", "write"]}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                mock_encryption.decrypt_secret_async = AsyncMock(return_value="decrypted_secret")
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json = MagicMock(return_value={"access_token": "decrypted_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager._client_credentials_flow(credentials)
                    assert result == "decrypted_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_encryption_error(self):
        """Test client credentials flow when decryption fails."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret

        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_get_settings.side_effect = ImportError("No encryption")

            # Should fallback to using encrypted secret directly
            # Create mock response
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json = MagicMock(return_value={"access_token": "direct_token"})
            mock_response.raise_for_status = MagicMock()

            # Create mock client
            mock_client = AsyncMock()
            mock_client.post = AsyncMock(return_value=mock_response)

            with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                result = await manager._client_credentials_flow(credentials)
                assert result == "direct_token"

    @pytest.mark.asyncio
    async def test_client_credentials_flow_decryption_returns_none(self):
        """Test client credentials flow when decryption returns None (line 108)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret

        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption returns None - line 108
                mock_encryption.decrypt_secret_async = AsyncMock(return_value=None)
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "fallback_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager._client_credentials_flow(credentials)
                    assert result == "fallback_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_form_encoded_response(self):
        """Test client credentials flow with form-encoded response (lines 133-138)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/x-www-form-urlencoded"}
        # Form-encoded response that hits lines 133-138
        mock_response.text = "access_token=test_form_token&token_type=bearer&expires_in=3600"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager._client_credentials_flow(credentials)
            assert result == "test_form_token"

    @pytest.mark.asyncio
    async def test_client_credentials_flow_json_parse_failure(self):
        """Test client credentials flow when JSON parsing fails (lines 143-147)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # JSON parsing fails, should fallback to text parsing (lines 143-147)
        mock_response.json = MagicMock(side_effect=ValueError("Invalid JSON"))
        mock_response.text = "malformed response but contains access_token=fallback_token"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should raise an error because access_token won't be parsed from raw response
            with pytest.raises(OAuthError, match="OAuth token endpoint response did not contain access_token"):
                await manager._client_credentials_flow(credentials)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_missing_access_token(self):
        """Test client credentials flow when response missing access_token (line 150)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # Response without access_token - line 150
        mock_response.json = MagicMock(return_value={"token_type": "bearer", "expires_in": 3600})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="OAuth token endpoint response did not contain access_token"):
                await manager._client_credentials_flow(credentials)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_final_fallback_error(self):
        """Test client credentials flow final fallback error (line 162)."""
        manager = OAuthManager(max_retries=0)  # Zero retries to force fallback

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        # Create mock client that raises RuntimeError
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=RuntimeError("Unexpected error"))

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should reach the final fallback error on line 162
            with pytest.raises(OAuthError, match="Failed to obtain access token after all retry attempts"):
                await manager._client_credentials_flow(credentials)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_with_retries(self):
        """Test client credentials flow with retry logic."""
        manager = OAuthManager(max_retries=3)

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        # First two calls fail, third succeeds
        fail_response = MagicMock()
        fail_response.status_code = 500
        fail_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=500)))

        success_response = MagicMock()
        success_response.status_code = 200
        success_response.json = MagicMock(return_value={"access_token": "retry_success_token"})
        success_response.raise_for_status = MagicMock()

        # Create mock client with side_effect for multiple calls
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=[fail_response, fail_response, success_response])

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with patch("asyncio.sleep") as mock_sleep:
                result = await manager._client_credentials_flow(credentials)
                assert result == "retry_success_token"
                assert mock_sleep.call_count == 2  # Should sleep before retries

    @pytest.mark.asyncio
    async def test_client_credentials_flow_max_retries_exceeded(self):
        """Test client credentials flow when all retries are exhausted."""
        manager = OAuthManager(max_retries=1)

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token"} # pragma: allowlist secret

        fail_response = MagicMock()
        fail_response.status_code = 500
        fail_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=500)))

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=fail_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with patch("asyncio.sleep"):
                with pytest.raises(OAuthError, match="Failed to obtain access token after 1 attempts"):
                    await manager._client_credentials_flow(credentials)

    @pytest.mark.asyncio
    async def test_initiate_authorization_code_flow_success(self):
        """Test successful initiation of authorization code flow with PKCE."""
        # Third-Party
        from pydantic import SecretStr

        # Mock settings to provide proper secret for HMAC
        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = SecretStr("test-secret-key-for-hmac")
            mock_get_settings.return_value = mock_settings

            mock_token_storage = Mock()
            manager = OAuthManager(token_storage=mock_token_storage)

            gateway_id = "gateway123"
            credentials = {"client_id": "test_client", "authorization_url": "https://oauth.example.com/authorize", "redirect_uri": "https://gateway.example.com/callback", "scopes": ["read", "write"]}

            result = await manager.initiate_authorization_code_flow(gateway_id, credentials, app_user_email="test@example.com", browser_binding="test-browser-binding")

            # With PKCE, the authorization URL now includes code_challenge and code_challenge_method
            assert "authorization_url" in result
            assert "state" in result
            assert "gateway_id" in result
            assert result["gateway_id"] == "gateway123"

            # Verify PKCE parameters are in the URL
            assert "code_challenge=" in result["authorization_url"]
            assert "code_challenge_method=S256" in result["authorization_url"]

    @pytest.mark.asyncio
    async def test_complete_authorization_code_flow_success(self):
        """Test successful completion of authorization code flow."""
        # Standard
        import base64
        import hashlib
        import hmac
        import json
        from unittest.mock import patch

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = SecretStr("test-secret-key")
            mock_get_settings.return_value = mock_settings

            mock_token_storage = Mock()
            manager = OAuthManager(token_storage=mock_token_storage)

            gateway_id = "gateway123"
            code = "auth_code_123"
            # Create state with new format and HMAC signature
            # Standard
            from datetime import datetime, timezone

            state_data = {"gateway_id": "gateway123", "app_user_email": "test@example.com", "nonce": "state456", "timestamp": datetime.now(timezone.utc).isoformat()}
            state_json = json.dumps(state_data, separators=(",", ":"))
            state_bytes = state_json.encode()

            # Create HMAC signature using the mocked secret
            secret_key = b"test-secret-key"
            signature = hmac.new(secret_key, state_bytes, hashlib.sha256).digest()

            # Combine state and signature
            state_with_sig = state_bytes + signature
            state = base64.urlsafe_b64encode(state_with_sig).decode()

            credentials = {"client_id": "test_client", "redirect_uri": "https://gateway.example.com/oauth/callback"}

            token_response = {"access_token": "access123", "refresh_token": "refresh123", "expires_in": 3600}

            # Store the state with code_verifier (PKCE) and app_user_email to make it valid
            await manager._store_authorization_state(
                gateway_id, state, code_verifier="test_code_verifier_123", app_user_email="test@example.com", browser_binding_hash=hashlib.sha256(b"test-browser-binding").hexdigest()
            )

            with patch.object(manager, "_exchange_code_for_tokens") as mock_exchange:
                mock_exchange.return_value = token_response

                with patch.object(manager, "_extract_user_id") as mock_extract_user:
                    mock_extract_user.return_value = "user123"

                    with patch.object(mock_token_storage, "store_tokens", new_callable=AsyncMock) as mock_store_tokens:
                        mock_token_record = Mock()
                        mock_token_record.expires_at = None
                        mock_store_tokens.return_value = mock_token_record

                        result = await manager.complete_authorization_code_flow(
                            gateway_id, code, state, credentials, validated_state=await manager.consume_and_validate_authorization_state(gateway_id, state, "test-browser-binding")
                        )

                        expected = {"user_id": "user123", "expires_at": None, "success": True}  # None because we set it to None in mock
                        assert result["user_id"] == expected["user_id"]
                        assert result["success"] == expected["success"]
                        assert result["expires_at"] == expected["expires_at"]

                        # PKCE: Now includes code_verifier parameter and CA certificate parameters
                        mock_exchange.assert_called_once_with(credentials, code, code_verifier="test_code_verifier_123", ca_certificate=None, client_cert=None, client_key=None)
                        mock_extract_user.assert_called_once_with(token_response, credentials)
                        mock_store_tokens.assert_called_once()

    @pytest.mark.asyncio
    async def test_complete_authorization_code_flow_omitted_expires_in_passes_none(self):
        """Provider responses without ``expires_in`` flow through as ``expires_in=None`` to store_tokens."""
        # Standard
        import base64
        import hashlib
        import hmac
        import json
        from unittest.mock import patch

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = SecretStr("test-secret-key")
            mock_get_settings.return_value = mock_settings

            mock_token_storage = Mock()
            manager = OAuthManager(token_storage=mock_token_storage)

            gateway_id = "gateway123"
            code = "auth_code_123"
            # Standard
            from datetime import datetime, timezone

            state_data = {"gateway_id": gateway_id, "app_user_email": "test@example.com", "nonce": "state-no-exp", "timestamp": datetime.now(timezone.utc).isoformat()}
            state_bytes = json.dumps(state_data, separators=(",", ":")).encode()
            secret_key = b"test-secret-key"
            signature = hmac.new(secret_key, state_bytes, hashlib.sha256).digest()
            state = base64.urlsafe_b64encode(state_bytes + signature).decode()

            credentials = {"client_id": "test_client"}
            # Provider response intentionally omits expires_in (e.g. GitHub OAuth Apps).
            token_response = {"access_token": "access123", "refresh_token": "refresh123"}

            await manager._store_authorization_state(
                gateway_id, state, code_verifier="cv-no-exp", app_user_email="test@example.com", browser_binding_hash=hashlib.sha256(b"test-browser-binding").hexdigest()
            )

            with patch.object(manager, "_exchange_code_for_tokens", return_value=token_response):
                with patch.object(manager, "_extract_user_id", return_value="user123"):
                    with patch.object(mock_token_storage, "store_tokens", new_callable=AsyncMock) as mock_store_tokens:
                        mock_store_tokens.return_value = Mock(expires_at=None)
                        await manager.complete_authorization_code_flow(
                            gateway_id, code, state, credentials, validated_state=await manager.consume_and_validate_authorization_state(gateway_id, state, "test-browser-binding")
                        )

            mock_store_tokens.assert_called_once()
            assert mock_store_tokens.call_args.kwargs["expires_in"] is None

    @pytest.mark.asyncio
    async def test_complete_authorization_code_flow_invalid_state(self):
        """Test authorization code flow completion with invalid state."""
        # Standard
        import base64
        import json

        mock_token_storage = Mock()
        manager = OAuthManager(token_storage=mock_token_storage)

        # Create state with mismatched gateway ID
        state_data = {"gateway_id": "wrong_gateway", "app_user_email": "test@example.com", "nonce": "state456"}
        state = base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/oauth/callback"} # pragma: allowlist secret

        with pytest.raises(OAuthError):
            await manager.complete_authorization_code_flow("gateway123", "code", state, credentials, validated_state={"gateway_id": "wrong_gateway", "state": state, "code_verifier": "verifier"})

    @pytest.mark.asyncio
    async def test_get_access_token_for_user_success(self):
        """Test getting access token for specific user."""
        mock_token_storage = Mock()
        mock_token_storage.get_user_token = AsyncMock(return_value="user_token_123")

        manager = OAuthManager(token_storage=mock_token_storage)

        result = await manager.get_access_token_for_user("gateway123", "test@example.com")

        assert result == "user_token_123"
        mock_token_storage.get_user_token.assert_called_once_with("gateway123", "test@example.com")

    @pytest.mark.asyncio
    async def test_get_access_token_for_user_not_found(self):
        """Test getting access token when user token not found."""
        mock_token_storage = Mock()
        mock_token_storage.get_user_token = AsyncMock(return_value=None)

        manager = OAuthManager(token_storage=mock_token_storage)

        result = await manager.get_access_token_for_user("gateway123", "test@example.com")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_access_token_for_user_no_token_storage(self):
        """Test getting access token when no token storage is available."""
        manager = OAuthManager()  # No token_storage

        # Note: app_user_email is now used as the user identifier
        result = await manager.get_access_token_for_user("gateway123", "user@example.com")

        assert result is None

    def test_generate_state_format(self):
        """Test state generation uses opaque random tokens without embedded PII."""
        manager = OAuthManager()

        state = manager._generate_state("gateway123", "test@example.com")
        state2 = manager._generate_state("gateway123", "test@example.com")

        assert isinstance(state, str)
        assert len(state) >= 43
        assert state != state2
        assert "gateway123" not in state
        assert "test@example.com" not in state
        assert all(ch.isalnum() or ch in "-_" for ch in state)

    @pytest.mark.asyncio
    async def test_store_authorization_state(self):
        """Test authorization state storage with expiration."""
        manager = OAuthManager()

        # Store a state
        await manager._store_authorization_state("gateway123", "state123")

        # Verify it can be validated
        result = await manager._validate_authorization_state("gateway123", "state123")
        assert result is True

        # Verify single-use: second validation should fail
        result = await manager._validate_authorization_state("gateway123", "state123")
        assert result is False

    @pytest.mark.asyncio
    async def test_validate_authorization_state_not_found(self):
        """Test authorization state validation for non-existent state."""
        manager = OAuthManager()

        # Try to validate a state that was never stored
        result = await manager._validate_authorization_state("gateway123", "nonexistent")
        assert result is False

    def test_create_authorization_url(self):
        """Test authorization URL creation."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "authorization_url": "https://oauth.example.com/authorize", "redirect_uri": "https://gateway.example.com/callback", "scopes": ["read", "write"]}
        state = "test_state"

        auth_url, returned_state = manager._create_authorization_url(credentials, state)

        assert returned_state == state
        assert "https://oauth.example.com/authorize" in auth_url
        assert "client_id=test_client" in auth_url
        assert "redirect_uri=" in auth_url
        assert "scope=read+write" in auth_url
        assert "state=test_state" in auth_url
        assert "response_type=code" in auth_url

    def test_create_authorization_url_no_scopes(self):
        """Test authorization URL creation without scopes."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "authorization_url": "https://oauth.example.com/authorize", "redirect_uri": "https://gateway.example.com/callback"}
        state = "test_state"

        auth_url, returned_state = manager._create_authorization_url(credentials, state)

        assert returned_state == state
        assert "scope=" not in auth_url  # No scope parameter when no scopes provided

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_success(self):
        """Test successful code exchange for tokens."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret
        code = "auth_code_123"

        expected_response = {"access_token": "access123", "refresh_token": "refresh123", "expires_in": 3600}

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value=expected_response)
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager._exchange_code_for_tokens(credentials, code)

            assert result == expected_response

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_error(self):
        """Test code exchange when server returns error."""
        manager = OAuthManager(max_retries=1)  # Reduce retries for faster test execution

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret
        code = "invalid_code"

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=400)))

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="OAuth token exchange fails") as exc_info:
                await manager._exchange_code_for_tokens(credentials, code)

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_decryption_returns_none(self):
        """Test _exchange_code_for_tokens when decryption returns None (lines 431-439)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption returns None - lines 438-439
                mock_encryption.decrypt_secret_async = AsyncMock(return_value=None)
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "internal_exchange_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager._exchange_code_for_tokens(credentials, "auth_code")
                    assert result["access_token"] == "internal_exchange_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    def test_extract_user_id_from_sub(self):
        """Test user ID extraction from token response 'sub' field."""
        manager = OAuthManager()

        token_response = {"sub": "user123", "access_token": "token"}
        credentials = {}

        result = manager._extract_user_id(token_response, credentials)
        assert result == "user123"

    def test_extract_user_id_from_user_id(self):
        """Test user ID extraction from token response 'user_id' field."""
        manager = OAuthManager()

        token_response = {"user_id": "user456", "access_token": "token"}
        credentials = {}

        result = manager._extract_user_id(token_response, credentials)
        assert result == "user456"

    def test_extract_user_id_from_id(self):
        """Test user ID extraction from token response 'id' field."""
        manager = OAuthManager()

        token_response = {"id": "user789", "access_token": "token"}
        credentials = {}

        result = manager._extract_user_id(token_response, credentials)
        assert result == "user789"

    def test_extract_user_id_fallback_to_client_id(self):
        """Test user ID extraction fallback to client_id."""
        manager = OAuthManager()

        token_response = {"access_token": "token"}
        credentials = {"client_id": "fallback_client"}

        result = manager._extract_user_id(token_response, credentials)
        assert result == "fallback_client"

    def test_extract_user_id_fallback_to_default(self):
        """Test user ID extraction fallback to default."""
        manager = OAuthManager()

        token_response = {"access_token": "token"}
        credentials = {}

        result = manager._extract_user_id(token_response, credentials)
        assert result == "unknown_user"

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_decryption_returns_none(self):
        """Test exchange code for token when decryption returns None (lines 209-219)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption returns None - lines 216-217
                mock_encryption.decrypt_secret_async = AsyncMock(return_value=None)
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "exchange_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager.exchange_code_for_token(credentials, "auth_code", "state")
                    assert result == "exchange_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_form_encoded_response(self):
        """Test exchange code for token with form-encoded response (lines 241-246)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/x-www-form-urlencoded"}
        # Form-encoded response that hits lines 241-246
        mock_response.text = "access_token=exchange_form_token&refresh_token=refresh123"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.exchange_code_for_token(credentials, "auth_code", "state")
            assert result == "exchange_form_token"

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_json_parse_failure(self):
        """Test exchange code for token when JSON parsing fails (lines 251-255)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # JSON parsing fails, should fallback to text parsing (lines 251-255)
        mock_response.json = MagicMock(side_effect=ValueError("Invalid JSON"))
        mock_response.text = "malformed exchange response"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should raise an error because access_token won't be found in raw response
            with pytest.raises(OAuthError, match=r"^No access_token in token response\.$") as exc_info:
                await manager.exchange_code_for_token(credentials, "auth_code", "state")

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_missing_access_token(self):
        """Test exchange code for token when response missing access_token (line 258)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # Response without access_token - line 258
        mock_response.json = MagicMock(return_value={"refresh_token": "refresh123", "expires_in": 3600})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match=r"^No access_token in token response\.$") as exc_info:
                await manager.exchange_code_for_token(credentials, "auth_code", "state")

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_retry_logic(self):
        """Test exchange code for token retry logic with backoff (lines 263-267)."""
        manager = OAuthManager(max_retries=2)

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # First call fails with ClientError
        fail_response = MagicMock()
        fail_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=500)))

        # Second call succeeds
        success_response = MagicMock()
        success_response.status_code = 200
        success_response.headers = {"content-type": "application/json"}
        success_response.json = MagicMock(return_value={"access_token": "retry_success_token"})
        success_response.raise_for_status = MagicMock()

        # Create mock client with side_effect for multiple calls
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=[fail_response, success_response])

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with patch("asyncio.sleep") as mock_sleep:
                result = await manager.exchange_code_for_token(credentials, "auth_code", "state")
                assert result == "retry_success_token"
                assert mock_sleep.call_count == 1  # Should sleep before retry

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_max_retries_exceeded(self):
        """Test exchange code for token when all retries are exhausted (lines 265-266)."""
        manager = OAuthManager(max_retries=1)

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        fail_response = MagicMock()
        fail_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=500)))

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=fail_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with patch("asyncio.sleep"):
                with pytest.raises(OAuthError, match="OAuth token exchange fails") as exc_info:
                    await manager.exchange_code_for_token(credentials, "auth_code", "state")

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_final_fallback_error(self):
        """Test exchange code for token final fallback error (line 270)."""
        manager = OAuthManager(max_retries=0)  # Zero retries to force fallback

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock client that raises RuntimeError
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=RuntimeError("Unexpected error"))

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should reach the final fallback error on line 270
            with pytest.raises(OAuthError, match="Failed to exchange code for token after all retry attempts"):
                await manager.exchange_code_for_token(credentials, "auth_code", "state")

    @pytest.mark.asyncio
    async def test_complete_authorization_code_flow_no_token_storage(self):
        """Test complete authorization code flow without token storage with PKCE."""
        # Standard
        import base64
        import hashlib
        import hmac
        import json

        # Third-Party
        from pydantic import SecretStr

        # Mock settings to provide proper secret for HMAC
        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = SecretStr("test-secret-key-for-hmac")
            mock_get_settings.return_value = mock_settings

            manager = OAuthManager()  # No token storage

            gateway_id = "gateway123"
            code = "auth_code_123"

            # Create state with HMAC signature using the mocked secret
            # Standard
            from datetime import datetime, timezone

            state_data = {"gateway_id": "gateway123", "app_user_email": "test@example.com", "nonce": "state456", "timestamp": datetime.now(timezone.utc).isoformat()}
            state_json = json.dumps(state_data, separators=(",", ":"))
            state_bytes = state_json.encode()

            # Create HMAC signature using the same secret
            secret_key = b"test-secret-key-for-hmac"
            signature = hmac.new(secret_key, state_bytes, hashlib.sha256).digest()

            # Combine state and signature
            state_with_sig = state_bytes + signature
            state = base64.urlsafe_b64encode(state_with_sig).decode()

            credentials = {"client_id": "test_client", "token_url": "https://oauth.example.com/token", "redirect_uri": "http://localhost:4444/callback"}

            token_response = {"access_token": "access123", "refresh_token": "refresh123", "expires_in": 3600}

            # Completion receives validated context and must not consume state again.
            with patch.object(manager, "_validate_and_retrieve_state") as mock_validate:
                mock_validate.side_effect = AssertionError("Completion must not consume state")

                with patch.object(manager, "_exchange_code_for_tokens") as mock_exchange:
                    mock_exchange.return_value = token_response

                    with patch.object(manager, "_extract_user_id") as mock_extract_user:
                        mock_extract_user.return_value = "user123"

                        # This should work without token storage
                        result = await manager.complete_authorization_code_flow(
                            gateway_id, code, state, credentials, validated_state={"state": state, "gateway_id": gateway_id, "code_verifier": "test_verifier_abc123"}
                        )

                        # When no token storage, result includes state_data and token_response for caller to handle
                        assert result["success"] is True
                        assert result["user_id"] == "user123"
                        assert result["expires_at"] is None
                        assert result["token_aud"] is None
                        assert "state_data" in result
                        assert "token_response" in result
                        assert result["token_response"] == token_response

                        # PKCE: Now includes code_verifier parameter and CA certificate parameters
                        mock_exchange.assert_called_once_with(credentials, code, code_verifier="test_verifier_abc123", ca_certificate=None, client_cert=None, client_key=None)
                        mock_extract_user.assert_called_once_with(token_response, credentials)

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_decryption_success(self):
        """Test _exchange_code_for_tokens when decryption succeeds (lines 435-437)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption succeeds - lines 435-437
                mock_encryption.decrypt_secret_async = AsyncMock(return_value="decrypted_secret")
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "success_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager._exchange_code_for_tokens(credentials, "auth_code")
                    assert result["access_token"] == "success_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_decryption_exception(self):
        """Test _exchange_code_for_tokens when decryption throws exception (lines 440-441)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption throws exception - lines 440-441
                mock_encryption.decrypt_secret_async = AsyncMock(side_effect=ValueError("Decryption failed"))
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "exception_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager._exchange_code_for_tokens(credentials, "auth_code")
                    assert result["access_token"] == "exception_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_form_encoded_response(self):
        """Test _exchange_code_for_tokens with form-encoded response (lines 463-468)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/x-www-form-urlencoded"}
        # Form-encoded response that hits lines 463-468
        mock_response.text = "access_token=internal_form_token&refresh_token=refresh123&expires_in=3600"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager._exchange_code_for_tokens(credentials, "auth_code")
            assert result["access_token"] == "internal_form_token"
            assert result["refresh_token"] == "refresh123"

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_json_parse_failure(self):
        """Test _exchange_code_for_tokens when JSON parsing fails (lines 473-477)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # JSON parsing fails, should fallback to text parsing (lines 473-477)
        mock_response.json = MagicMock(side_effect=ValueError("Invalid JSON"))
        mock_response.text = "malformed internal response"
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should raise an error because access_token won't be found in raw response
            with pytest.raises(OAuthError, match=r"^No access_token in token response\.$") as exc_info:
                await manager._exchange_code_for_tokens(credentials, "auth_code")

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_missing_access_token(self):
        """Test _exchange_code_for_tokens when response missing access_token (line 480)."""
        manager = OAuthManager()

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        # Response without access_token - line 480
        mock_response.json = MagicMock(return_value={"refresh_token": "refresh123", "expires_in": 3600})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match=r"^No access_token in token response\.$") as exc_info:
                await manager._exchange_code_for_tokens(credentials, "auth_code")

        assert exc_info.value.error_code == "token_exchange_failed"

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_final_fallback_error(self):
        """Test _exchange_code_for_tokens final fallback error (line 492)."""
        manager = OAuthManager(max_retries=0)  # Zero retries to force fallback

        credentials = {"client_id": "test_client", "client_secret": "test_secret", "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"} # pragma: allowlist secret

        # Create mock client that raises RuntimeError
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=RuntimeError("Unexpected error"))

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # This should reach the final fallback error on line 492
            with pytest.raises(OAuthError, match="Failed to exchange code for token after all retry attempts"):
                await manager._exchange_code_for_tokens(credentials, "auth_code")

    @staticmethod
    def _make_ca_cert_mocks(token_response=None):
        """Build mock SSL context, httpx client, and response for CA cert tests.

        Returns (mock_response, mock_ssl_context, mock_client, ca_cert, client_cert, client_key).
        """
        if token_response is None:
            token_response = {"access_token": "ssl_token_123", "token_type": "Bearer"}

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers.get = MagicMock(return_value="application/json")
        mock_response.json = MagicMock(return_value=token_response)
        mock_response.raise_for_status = MagicMock()

        mock_ssl_context = MagicMock()
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        ca_cert = "-----BEGIN CERTIFICATE-----\nMIIC...\n-----END CERTIFICATE-----"
        client_cert = "-----BEGIN CERTIFICATE-----\nCLIENT...\n-----END CERTIFICATE-----"
        client_key = "-----BEGIN PRIVATE KEY-----\nKEY...\n-----END PRIVATE KEY-----"  # pragma: allowlist secret

        return mock_response, mock_ssl_context, mock_client, ca_cert, client_cert, client_key

    @pytest.mark.asyncio
    async def test_exchange_code_for_tokens_with_ca_certificate(self):
        """Test _exchange_code_for_tokens with CA certificate (lines 1271-1277)."""
        manager = OAuthManager()
        credentials = {
            "client_id": "test_client",
            "client_secret": "test_secret", # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
            "redirect_uri": "https://gateway.example.com/callback",
        }
        _, mock_ssl_context, mock_client, ca_cert, client_cert, client_key = self._make_ca_cert_mocks()

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", return_value=mock_client):
                result = await manager._exchange_code_for_tokens(credentials, "auth_code_123", ca_certificate=ca_cert, client_cert=client_cert, client_key=client_key)
                assert result["access_token"] == "ssl_token_123"
                mock_get_ssl.assert_called_once_with(ca_cert, client_cert=client_cert, client_key=client_key)

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_decryption_success(self):
        """Test exchange code for token when decryption succeeds (lines 213-215)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption succeeds - lines 213-215
                mock_encryption.decrypt_secret_async = AsyncMock(return_value="decrypted_secret")
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "exchange_success_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager.exchange_code_for_token(credentials, "auth_code", "state")
                    assert result == "exchange_success_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_exchange_code_for_token_decryption_exception(self):
        """Test exchange code for token when decryption throws exception (lines 218-219)."""
        manager = OAuthManager()

        encrypted_secret = "a" * 60  # Long secret
        credentials = {"client_id": "test_client", "client_secret": encrypted_secret, "token_url": "https://oauth.example.com/token", "redirect_uri": "https://gateway.example.com/callback"}

        with patch("mcpgateway.services.oauth_manager.get_settings") as mock_get_settings:
            mock_settings = Mock()
            mock_settings.auth_encryption_secret = "test_key"  # pragma: allowlist secret
            mock_settings.oauth_token_backend = "database"
            mock_get_settings.return_value = mock_settings

            with patch("mcpgateway.services.oauth_manager.get_encryption_service") as mock_get_encryption:
                mock_encryption = Mock()
                # Decryption throws exception - lines 218-219
                mock_encryption.decrypt_secret_async = AsyncMock(side_effect=ValueError("Decryption failed"))
                mock_get_encryption.return_value = mock_encryption

                # Create mock response
                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.headers = {"content-type": "application/json"}
                mock_response.json = MagicMock(return_value={"access_token": "exchange_exception_token"})
                mock_response.raise_for_status = MagicMock()

                # Create mock client
                mock_client = AsyncMock()
                mock_client.post = AsyncMock(return_value=mock_response)

                with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
                    result = await manager.exchange_code_for_token(credentials, "auth_code", "state")
                    assert result == "exchange_exception_token"
                    mock_encryption.decrypt_secret_async.assert_called_once_with(encrypted_secret)

    @pytest.mark.asyncio
    async def test_refresh_token_success(self):
        """Test successful token refresh."""
        manager = OAuthManager()

        credentials = {"token_url": "https://oauth.example.com/token", "client_id": "test_client", "client_secret": "test_secret"} # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"access_token": "new_access_token", "refresh_token": "new_refresh_token", "expires_in": 7200})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await manager.refresh_token("old_refresh_token", credentials)

            assert result == {"access_token": "new_access_token", "refresh_token": "new_refresh_token", "expires_in": 7200}

            # Verify the correct data was sent
            mock_client.post.assert_called_once()
            call_args = mock_client.post.call_args
            # DNS pinning dials the resolved address (the global test stub in tests/conftest.py
            # resolves every hostname to 93.184.215.14) while the Host header keeps the original
            # authority, so the token endpoint's TLS identity still checks out upstream.
            assert call_args[0][0] == "https://93.184.215.14/token"
            assert call_args[1]["headers"]["Host"] == "oauth.example.com"
            assert call_args[1]["data"]["grant_type"] == "refresh_token"
            assert call_args[1]["data"]["refresh_token"] == "old_refresh_token"
            assert call_args[1]["data"]["client_id"] == "test_client"

    @pytest.mark.asyncio
    async def test_refresh_token_with_client_secret(self):
        """Test token refresh with client secret included."""
        manager = OAuthManager()

        credentials = {"token_url": "https://oauth.example.com/token", "client_id": "test_client", "client_secret": "test_secret"}  # pragma: allowlist secret

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"access_token": "new_token"})
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            await manager.refresh_token("refresh_token", credentials)

            # Verify client secret was included
            call_args = mock_client.post.call_args
            assert call_args[1]["data"]["client_secret"] == "test_secret" # pragma: allowlist secret

    @pytest.mark.asyncio
    async def test_refresh_token_error_handling(self):
        """Test token refresh error handling."""
        # First-Party
        from mcpgateway.services.oauth_manager import OAuthInvalidGrantError

        manager = OAuthManager()

        credentials = {"token_url": "https://oauth.example.com/token", "client_id": "test_client"}

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.headers = {"content-type": "application/json"}
        mock_response.json = MagicMock(return_value={"error": "invalid_grant"})
        mock_response.text = '{"error": "invalid_grant"}'
        mock_response.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("HTTP Error", request=MagicMock(), response=MagicMock(status_code=400)))

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            # OAuthInvalidGrantError is a subclass of OAuthError — both assertions hold
            with pytest.raises(OAuthInvalidGrantError) as exc_info:
                await manager.refresh_token("invalid_token", credentials)

            assert isinstance(exc_info.value, OAuthError)
            assert "invalid_grant" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_refresh_token_missing_access_token(self):
        """Test token refresh when access_token is missing from response."""
        manager = OAuthManager()

        credentials = {"token_url": "https://oauth.example.com/token", "client_id": "test_client"}

        # Create mock response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"expires_in": 3600})  # Missing access_token
        mock_response.raise_for_status = MagicMock()

        # Create mock client
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError) as exc_info:
                await manager.refresh_token("refresh_token", credentials)
            assert "No access_token in refresh response" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_with_ca_certificate(self):
        """Test client credentials flow with custom CA certificate."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "client_credentials",
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
            "scopes": ["read", "write"],
        }
        _, mock_ssl_context, mock_client, ca_cert, _, _ = self._make_ca_cert_mocks({"access_token": "ca_cert_token"})

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", return_value=mock_client):
                result = await manager.get_access_token(credentials, ca_certificate=ca_cert)
                assert result == "ca_cert_token"
                mock_get_ssl.assert_called_once_with(ca_cert, client_cert=None, client_key=None)

    @pytest.mark.asyncio
    async def test_password_flow_with_ca_certificate(self):
        """Test password flow with custom CA certificate."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "password",
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
            "username": "user@example.com",
            "password": "secret",
        }
        _, mock_ssl_context, mock_client, ca_cert, client_cert, client_key = self._make_ca_cert_mocks({"access_token": "password_ca_token"})

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", return_value=mock_client):
                result = await manager.get_access_token(credentials, ca_certificate=ca_cert, client_cert=client_cert, client_key=client_key)
                assert result == "password_ca_token"
                mock_get_ssl.assert_called_once_with(ca_cert, client_cert=client_cert, client_key=client_key)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_with_client_certificate_only(self):
        """Test client credentials flow still uses mTLS when no custom CA is configured."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "client_credentials",
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist  # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
        }
        _, mock_ssl_context, mock_client, _, client_cert, client_key = self._make_ca_cert_mocks({"access_token": "mtls_token"})

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", return_value=mock_client):
                result = await manager.get_access_token(credentials, client_cert=client_cert, client_key=client_key)
                assert result == "mtls_token"
                mock_get_ssl.assert_called_once_with(None, client_cert=client_cert, client_key=client_key)

    @pytest.mark.asyncio
    async def test_client_credentials_flow_with_partial_mtls_config_raises(self):
        """Test mTLS validation runs when only one client certificate field is configured."""
        manager = OAuthManager()
        credentials = {
            "grant_type": "client_credentials",
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
        }
        _, _, _, _, client_cert, _ = self._make_ca_cert_mocks()

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", side_effect=ValueError("mTLS requires both client_cert and client_key")):
            with patch.object(manager, "_get_client", side_effect=RuntimeError("shared client should not be used")):
                with pytest.raises(ValueError, match="mTLS requires both"):
                    await manager.get_access_token(credentials, client_cert=client_cert)

    @pytest.mark.asyncio
    async def test_refresh_token_with_ca_certificate(self):
        """Test refresh token with custom CA certificate."""
        manager = OAuthManager()
        credentials = {
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist secret
            "token_url": "https://oauth.example.com/token",
        }
        _, mock_ssl_context, mock_client, ca_cert, client_cert, client_key = self._make_ca_cert_mocks({"access_token": "refreshed_token", "refresh_token": "new_refresh_token"})

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", return_value=mock_client):
                result = await manager.refresh_token("old_refresh_token", credentials, ca_certificate=ca_cert, client_cert=client_cert, client_key=client_key)
                assert result["access_token"] == "refreshed_token"
                assert result["refresh_token"] == "new_refresh_token"
                mock_get_ssl.assert_called_once_with(ca_cert, client_cert=client_cert, client_key=client_key)


# Module-level alias so discovery tests do not instantiate TestOAuthManager.
make_ca_cert_mocks = TestOAuthManager._make_ca_cert_mocks


class TestClientCredentialsOidcDiscovery:
    """Resolve token_url from discovery.openIdConnectUrl when it is not typed."""

    _DISCOVERY_URL = "https://idp.example.com/.well-known/openid-configuration"
    _TOKEN_URL = "https://idp.example.com/oauth/v2/token"

    @pytest.fixture(autouse=True)
    def _clear_discovery_cache(self):
        # First-Party
        from mcpgateway.services.oauth_manager import clear_oidc_token_endpoint_cache

        clear_oidc_token_endpoint_cache()
        yield
        clear_oidc_token_endpoint_cache()

    def _credentials(self, **overrides):
        credentials = {
            "grant_type": "client_credentials",
            "client_id": "test_client",
            "client_secret": "test_secret",  # pragma: allowlist secret
            "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": self._DISCOVERY_URL},
        }
        credentials.update(overrides)
        return credentials

    def _token_response(self):
        response = MagicMock()
        response.status_code = 200
        response.json = MagicMock(return_value={"access_token": "discovered_token", "expires_in": 3600})
        response.headers = {"content-type": "application/json"}
        response.raise_for_status = MagicMock()
        return response

    def _discovery_response(self, payload=None, status_code=200, *, body=None, content_length="auto"):
        if body is None:
            if payload is None:
                payload = {"token_endpoint": self._TOKEN_URL, "issuer": "https://idp.example.com"}
            if isinstance(payload, (bytes, bytearray)):
                body = bytes(payload)
            else:
                body = json.dumps(payload).encode("utf-8")

        async def aiter_bytes(chunk_size=65536):
            for index in range(0, len(body), chunk_size):
                yield body[index : index + chunk_size]

        response = MagicMock()
        response.status_code = status_code
        response.headers = {"content-type": "application/json"}
        if content_length == "auto":
            response.headers["content-length"] = str(len(body))
        elif content_length is not None:
            response.headers["content-length"] = str(content_length)
        response.aiter_bytes = aiter_bytes
        response.content = body
        return response

    def _discover(self, credentials=None, manager=None, **kwargs):
        manager = manager or OAuthManager()
        return manager.get_client_credentials_token_response(
            self._credentials() if credentials is None else credentials,
            allow_oidc_discovery=True,
            **kwargs,
        )

    @pytest.mark.asyncio
    async def test_discovery_is_off_by_default(self):
        """A shared caller does not fetch OIDC metadata unless it opts in."""
        mock_client = AsyncMock()
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="missing valid token_url"):
                await OAuthManager().get_client_credentials_token_response(self._credentials())
        mock_client.get.assert_not_called()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolves_token_url_from_openid_connect_discovery(self):
        """A config with only openIdConnectUrl fetches token_endpoint and uses it."""
        manager = OAuthManager()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        mock_client.post = AsyncMock(return_value=self._token_response())

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover(manager=manager)

        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_awaited()
        get_kwargs = mock_client.get.await_args.kwargs
        assert get_kwargs["headers"]["Host"] == "idp.example.com"
        assert get_kwargs["extensions"] == {"sni_hostname": "idp.example.com"}
        mock_client.post.assert_awaited()
        post_url = mock_client.post.await_args.args[0]
        assert post_url.endswith("/oauth/v2/token")
        headers = mock_client.post.await_args.kwargs.get("headers") or {}
        assert headers.get("Host") == "idp.example.com"

    @pytest.mark.asyncio
    async def test_typed_token_url_is_not_replaced_by_discovery(self):
        """An explicit token_url is used and the discovery document is not fetched."""
        manager = OAuthManager()
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=self._token_response())

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover(self._credentials(token_url="https://oauth.example.com/token"), manager=manager)

        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_not_called()
        mock_client.post.assert_awaited()
        headers = mock_client.post.await_args.kwargs.get("headers") or {}
        assert headers.get("Host") == "oauth.example.com"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("empty_discovery", [None, {}, {"grant_type": "client_credentials"}, {"openIdConnectUrl": "  "}, {"openIdConnectUrl": 123}, "not-a-dict"])
    async def test_missing_token_url_without_discovery_raises(self, empty_discovery):
        """A client-credentials config still requires a token URL when discovery cannot supply one."""
        credentials = {"grant_type": "client_credentials", "client_id": "test_client"}
        if empty_discovery is not None:
            credentials["discovery"] = empty_discovery
        manager = OAuthManager()
        mock_client = AsyncMock()
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="missing valid token_url"):
                await self._discover(credentials, manager=manager)
        mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token_url", ["", 123])
    async def test_blank_or_non_string_token_url_falls_back_to_discovery(self, token_url):
        """An empty or non-string token_url is ignored so discovery can still run."""
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover(self._credentials(token_url=token_url))
        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_awaited()
        assert mock_client.post.await_args.args[0].endswith("/oauth/v2/token")

    @pytest.mark.asyncio
    async def test_discovered_token_endpoint_on_another_origin_is_rejected(self):
        """A discovery document cannot send the client secret to a different host."""
        manager = OAuthManager()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response({"token_endpoint": "https://evil.example.net/token", "issuer": "https://evil.example.net"}))
        mock_client.post = AsyncMock()

        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="token_endpoint was rejected"):
                await self._discover(manager=manager)
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decryption_fails", [False, True])
    async def test_discovery_does_not_mutate_stored_credentials(self, decryption_fails):
        """Keep the stored config unchanged, including when runtime decryption fails."""
        manager = OAuthManager()
        credentials = self._credentials(token_endpoint_auth_method="private_key_jwt")
        original = deepcopy(credentials)
        mock_client = AsyncMock()
        mock_client.get.return_value = self._discovery_response()
        mock_client.post.return_value = self._token_response()

        async def decrypt(config, **_kwargs):
            if decryption_fails:
                raise ValueError("decryption unavailable")
            return deepcopy(config)

        with (
            patch("mcpgateway.services.oauth_manager.decrypt_oauth_config_for_runtime", side_effect=decrypt),
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
            patch.object(manager, "_build_client_assertion", new_callable=AsyncMock, return_value="signed-assertion") as assertion,
        ):
            result = await self._discover(credentials, manager=manager)

        assert result["access_token"] == "discovered_token"
        assert credentials == original
        assert assertion.await_count >= 1
        assert all(call.args[0]["token_url"] == self._TOKEN_URL for call in assertion.await_args_list)
        assert mock_client.post.await_args.kwargs["data"]["client_assertion"] == "signed-assertion"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [301, 302, 307, 308, 400, 401, 403, 404, 500])
    async def test_discovery_http_status_fails_without_sending_credentials(self, status_code):
        """Refuse redirects and unsuccessful responses before a token request."""
        mock_client = AsyncMock()
        response = self._discovery_response(status_code=status_code)
        mock_client.get.return_value = response
        if 300 <= status_code < 400:
            message = "redirect refused"
        else:
            message = rf"request failed \(status: {status_code}\)"
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match=message):
                await self._discover()
        assert mock_client.get.await_args.kwargs["follow_redirects"] is False
        get_kwargs = mock_client.get.await_args.kwargs
        assert "test_secret" not in repr(get_kwargs)
        headers = get_kwargs.get("headers") or {}
        assert "Authorization" not in headers
        assert "Cookie" not in headers
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            ([], "not a JSON object"),
            ("text", "not a JSON object"),
            ({}, "did not contain token_endpoint"),
            ({"token_endpoint": ""}, "did not contain token_endpoint"),
            ({"token_endpoint": 123}, "did not contain token_endpoint"),
        ],
    )
    async def test_discovery_invalid_metadata_fails_without_sending_credentials(self, payload, message):
        """Require an object with a nonempty string token_endpoint."""
        mock_client = AsyncMock()
        mock_client.get.return_value = self._discovery_response(payload)
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match=message):
                await self._discover()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_non_json_fails_without_sending_credentials(self):
        """Reject a successful response whose body cannot be decoded as JSON."""
        mock_client = AsyncMock()
        mock_client.get.return_value = self._discovery_response(body=b"not-json")
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="not valid JSON"):
                await self._discover()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_body_over_size_limit_is_rejected(self):
        """Refuse an oversized discovery document before parsing it."""
        # First-Party
        from mcpgateway.services.oauth_manager import _MAX_OIDC_DISCOVERY_BODY_BYTES

        mock_client = AsyncMock()
        mock_client.get.return_value = self._discovery_response(body=b"{" + b"x" * (_MAX_OIDC_DISCOVERY_BODY_BYTES + 1) + b"}")
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="size limit"):
                await self._discover()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_invalid_content_length_is_ignored_and_body_is_read(self):
        """An unparsable Content-Length must not abort a valid discovery document."""
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response(content_length="not-a-number"))
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover()
        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_awaited()
        mock_client.post.assert_awaited()

    @pytest.mark.asyncio
    async def test_discovery_streamed_body_over_size_limit_is_rejected(self):
        """Refuse a body that exceeds the cap after an omitted or underestimated Content-Length."""
        # First-Party
        from mcpgateway.services.oauth_manager import _MAX_OIDC_DISCOVERY_BODY_BYTES

        mock_client = AsyncMock()
        oversized = b"{" + b"x" * (_MAX_OIDC_DISCOVERY_BODY_BYTES + 1) + b"}"
        mock_client.get.return_value = self._discovery_response(body=oversized, content_length=None)
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="size limit"):
                await self._discover()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_cached_token_endpoint_skips_a_second_discovery_fetch(self):
        """A still-valid cache entry is used without contacting the discovery endpoint."""
        # Standard
        import time

        # First-Party
        from mcpgateway.services import oauth_manager as oauth_manager_module

        oauth_manager_module._oidc_token_endpoint_cache[self._DISCOVERY_URL] = (time.monotonic() + 60, self._TOKEN_URL)
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover()
        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_not_called()
        mock_client.post.assert_awaited()

    @pytest.mark.asyncio
    async def test_successful_discovery_is_cached_for_a_second_call(self):
        """A successful discovery write is reused so a second call does not fetch again."""
        # Standard
        import time

        # First-Party
        from mcpgateway.services import oauth_manager as oauth_manager_module

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            await self._discover()
            await self._discover()
        assert mock_client.get.await_count == 1
        assert mock_client.post.await_count == 2
        expires_at, cached_endpoint = oauth_manager_module._oidc_token_endpoint_cache[self._DISCOVERY_URL]
        assert cached_endpoint == self._TOKEN_URL
        assert expires_at > time.monotonic()

    @pytest.mark.asyncio
    async def test_zero_ttl_does_not_cache_the_token_endpoint(self):
        """dcr_metadata_cache_ttl=0 skips the cache write, so each call fetches discovery."""
        # First-Party
        from mcpgateway.config import get_settings
        from mcpgateway.services import oauth_manager as oauth_manager_module

        real_settings = get_settings()

        class _ZeroTtlSettings:
            def __getattr__(self, name):
                if name == "dcr_metadata_cache_ttl":
                    return 0
                return getattr(real_settings, name)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        mock_client.post = AsyncMock(return_value=self._token_response())
        with (
            patch("mcpgateway.services.oauth_manager.get_settings", return_value=_ZeroTtlSettings()),
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
        ):
            await self._discover()
            await self._discover()
        assert mock_client.get.await_count == 2
        assert oauth_manager_module._oidc_token_endpoint_cache == {}

    @pytest.mark.asyncio
    async def test_expired_cached_token_endpoint_is_fetched_again(self):
        """An expired cache entry is dropped so discovery runs again."""
        # Standard
        import time

        # First-Party
        from mcpgateway.services import oauth_manager as oauth_manager_module

        oauth_manager_module._oidc_token_endpoint_cache[self._DISCOVERY_URL] = (time.monotonic() - 1, self._TOKEN_URL)
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            result = await self._discover()
        assert result["access_token"] == "discovered_token"
        mock_client.get.assert_awaited()
        mock_client.post.assert_awaited()

    @pytest.mark.asyncio
    async def test_discovery_url_pinning_failure_is_wrapped(self):
        """A URL-policy rejection after syntax validation is reported as a blocked discovery URL."""
        mock_client = AsyncMock()
        with (
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
            patch("mcpgateway.services.oauth_manager.resolve_pinned_target", new_callable=AsyncMock, side_effect=ValueError("blocked host")),
        ):
            with pytest.raises(OAuthError, match="blocked by URL policy"):
                await self._discover()
        mock_client.get.assert_not_called()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_body_read_errors_are_retried(self):
        """A transport error while streaming the discovery body is retried like a GET failure."""
        failed = self._discovery_response()

        async def failing_aiter_bytes(chunk_size=65536):
            raise httpx.ReadError("truncated")
            yield  # pragma: no cover - make this an async generator

        failed.aiter_bytes = failing_aiter_bytes
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[failed, self._discovery_response()])
        mock_client.post = AsyncMock(return_value=self._token_response())
        manager = OAuthManager(max_retries=2)
        with (
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
            patch("mcpgateway.services.oauth_manager.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await self._discover(manager=manager)
        assert result["access_token"] == "discovered_token"
        assert mock_client.get.await_count == 2
        mock_client.post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_discovery_body_read_error_is_exhausted(self):
        """The last transport error while reading the discovery body is wrapped as OAuthError."""
        failed = self._discovery_response()

        async def failing_aiter_bytes(chunk_size=65536):
            raise httpx.ReadError("truncated")
            yield  # pragma: no cover - make this an async generator

        failed.aiter_bytes = failing_aiter_bytes
        mock_client = AsyncMock()
        mock_client.get.return_value = failed
        manager = OAuthManager(max_retries=1)
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="Failed to fetch OAuth discovery document"):
                await self._discover(manager=manager)
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreachable_discovery_fails_without_sending_credentials(self):
        """Wrap transport errors and do not attempt to send credentials."""
        mock_client = AsyncMock()
        mock_client.get.side_effect = httpx.ConnectError("unreachable")
        manager = OAuthManager(max_retries=1)
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="Failed to fetch OAuth discovery document"):
                await self._discover(manager=manager)
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_transport_errors_are_retried(self):
        """Transient discovery GET failures are retried before the request is abandoned."""
        mock_client = AsyncMock()
        mock_client.get.side_effect = [httpx.ConnectError("unreachable"), self._discovery_response()]
        mock_client.post = AsyncMock(return_value=self._token_response())
        manager = OAuthManager(max_retries=2)
        with (
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
            patch("mcpgateway.services.oauth_manager.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await self._discover(manager=manager)
        assert result["access_token"] == "discovered_token"
        assert mock_client.get.await_count == 2
        mock_client.post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_token_retries_reuse_a_single_discovery_fetch(self):
        """A later token POST retry must not fetch the discovery document again."""
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        failed = self._token_response()
        failed.raise_for_status.side_effect = httpx.HTTPStatusError(
            "server error",
            request=MagicMock(),
            response=MagicMock(status_code=500),
        )
        mock_client.post = AsyncMock(side_effect=[failed, self._token_response()])
        manager = OAuthManager(max_retries=2)
        with (
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
            patch("mcpgateway.services.oauth_manager.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await self._discover(manager=manager)
        assert result["access_token"] == "discovered_token"
        assert mock_client.get.await_count == 1
        assert mock_client.post.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["file:///etc/hosts", "javascript:alert(1)"])
    async def test_discovery_url_validation_fails_before_network(self, url):
        """Validate URL syntax before fetching discovery metadata."""
        mock_client = AsyncMock()
        credentials = self._credentials()
        credentials["discovery"]["openIdConnectUrl"] = url
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="URL is invalid"):
                await self._discover(credentials)
        mock_client.get.assert_not_called()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["https://169.254.169.254/latest/meta-data", "https://169.254.169.254/.well-known/openid-configuration"])
    async def test_private_discovery_url_is_rejected_by_core_url_validation(self, url):
        """validate_core_url blocks private, loopback, and link-local discovery hosts."""
        mock_client = AsyncMock()
        credentials = self._credentials()
        credentials["discovery"]["openIdConnectUrl"] = url
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            with pytest.raises(OAuthError, match="URL is invalid"):
                await self._discover(credentials)
        mock_client.get.assert_not_called()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_private_discovery_url_is_rejected_by_pinned_target_policy(self):
        """After syntax validation, resolve_pinned_target still blocks a policy-rejected host."""
        mock_client = AsyncMock()
        credentials = self._credentials()
        credentials["discovery"]["openIdConnectUrl"] = "https://169.254.169.254/.well-known/openid-configuration"
        with (
            patch("mcpgateway.services.oauth_manager.validate_core_url", side_effect=lambda url, _field: url),
            patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)),
        ):
            with pytest.raises(OAuthError, match="blocked by URL policy"):
                await self._discover(credentials)
        mock_client.get.assert_not_called()
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "accepted"),
        [
            ("https://idp.example.com/oauth/v2/token", True),
            ("https://idp.example.com:443/token", True),
            ("https://IDP.EXAMPLE.COM/token", True),
            ("https://evil.idp.example.com/token", False),
            ("https://idp.example.com@evil.example.net/token", False),
            ("https://idp.example.com:8443/token", False),
            ("http://idp.example.com/token", False),
            ("https://oauth2.googleapis.com/token", False),
        ],
    )
    async def test_discovered_token_endpoint_origin_scope(self, endpoint, accepted):
        """Accept only same-origin token endpoints, including the default https port."""
        mock_client = AsyncMock()
        mock_client.get.return_value = self._discovery_response({"issuer": endpoint.rsplit("/", 1)[0], "token_endpoint": endpoint})
        mock_client.post = AsyncMock(return_value=self._token_response())
        with patch("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client(mock_client)):
            if accepted:
                result = await self._discover()
                assert result["access_token"] == "discovered_token"
                mock_client.post.assert_awaited()
                posted = mock_client.post.await_args.args[0]
                assert posted.endswith("/token") or posted.endswith("/oauth/v2/token")
                host = mock_client.post.await_args.kwargs["headers"]["Host"]
                assert host.lower().split(":", 1)[0] == "idp.example.com"
            else:
                with pytest.raises(OAuthError, match="token_endpoint was rejected"):
                    await self._discover()
                mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_get_uses_ca_certificate(self):
        """Discovery GET uses the same custom CA / mTLS client as the token POST."""
        manager = OAuthManager()
        _, mock_ssl_context, mock_client, ca_cert, client_cert, client_key = make_ca_cert_mocks({"access_token": "discovered_token"})
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        constructed = []

        def _client(*_args, **kwargs):
            constructed.append(kwargs)
            return mock_client

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", side_effect=_client):
                result = await self._discover(manager=manager, ca_certificate=ca_cert, client_cert=client_cert, client_key=client_key)

        assert result["access_token"] == "discovered_token"
        assert mock_get_ssl.call_count == 2
        mock_get_ssl.assert_called_with(ca_cert, client_cert=client_cert, client_key=client_key)
        assert len(constructed) == 2
        assert all(call.get("verify") is mock_ssl_context for call in constructed)
        mock_client.get.assert_awaited()
        mock_client.post.assert_awaited()
        assert mock_client.get.await_args.kwargs["follow_redirects"] is False

    @pytest.mark.asyncio
    async def test_discovery_get_uses_mtls_without_custom_ca(self):
        """mTLS material is applied to the discovery client even when no CA is supplied."""
        manager = OAuthManager()
        _, mock_ssl_context, mock_client, _ca_cert, client_cert, client_key = make_ca_cert_mocks({"access_token": "discovered_token"})
        mock_client.get = AsyncMock(return_value=self._discovery_response())
        constructed = []

        def _client(*_args, **kwargs):
            constructed.append(kwargs)
            return mock_client

        with patch("mcpgateway.services.oauth_manager.get_cached_ssl_context", return_value=mock_ssl_context) as mock_get_ssl:
            with patch("mcpgateway.services.oauth_manager.httpx.AsyncClient", side_effect=_client):
                result = await self._discover(manager=manager, client_cert=client_cert, client_key=client_key)

        assert result["access_token"] == "discovered_token"
        mock_get_ssl.assert_called_with(None, client_cert=client_cert, client_key=client_key)
        assert len(constructed) == 2
        assert all(call.get("verify") is mock_ssl_context for call in constructed)
