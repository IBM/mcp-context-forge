# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_entra_obo.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the Microsoft Entra On-Behalf-Of (``entra_obo``) token-exchange profile.
"""

# Standard
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import httpx
import jwt
import pytest

# First-Party
from mcpgateway.common.oauth import token_exchange_profile
from mcpgateway.schemas import GatewayCreate
from mcpgateway.services.gateway_service import GatewayConnectionError, GatewayService
from mcpgateway.services.oauth_manager import OAuthError, OAuthManager, OAuthTokenExchangeError
from mcpgateway.services.token_exchange_actor import exchange_cache_audience, exchange_cache_variant, exchange_mode
from mcpgateway.services.token_exchange_cache import TokenExchangeCache
from mcpgateway.services.tool_service import ToolInvocationError, ToolService
from mcpgateway.utils.oauth_errors import entra_obo_failure_code, oauth_failure
from mcpgateway.utils.subject_token import (
    entra_issuers_from_token_url,
    entra_subject_audiences,
    ENTRA_SUBJECT_TOKEN_ERROR,
    is_entra_issued_subject,
    resolve_entra_subject_token,
    SubjectTokenError,
)

TENANT = "contoso-tenant"
TOKEN_URL = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
GATEWAY_APP = "11111111-1111-1111-1111-111111111111"
UPSTREAM_SCOPE = "api://upstream-app/mcp.access"
_SIGNING_KEY = "k" * 32  # pragma: allowlist secret


def _entra_token(**claims) -> str:
    payload = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": GATEWAY_APP, "oid": "user-oid", "jti": "inbound-1"}
    payload.update(claims)
    return jwt.encode(payload, _SIGNING_KEY, algorithm="HS256")


def _obo_config(**overrides) -> dict:
    config = {
        "grant_type": "token-exchange",
        "token_exchange_profile": "entra_obo",
        "token_url": TOKEN_URL,
        "client_id": GATEWAY_APP,
        "client_secret": "gateway-client-secret",  # pragma: allowlist secret
        "token_endpoint_auth_method": "client_secret_post",
        "scopes": [UPSTREAM_SCOPE],
    }
    config.update(overrides)
    return config


def _success_response(**body):
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.status_code = 200
    response.json.return_value = {"access_token": "obo-token", "token_type": "Bearer", "expires_in": 3599, **body}
    return response


def _status_error(status: int, body: dict) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", TOKEN_URL)
    return httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status, json=body, request=request))


@pytest.fixture
def oauth_manager():
    with patch("mcpgateway.services.oauth_manager.get_settings") as mock_settings:
        mock_settings.return_value = MagicMock(auth_encryption_secret=MagicMock(get_secret_value=MagicMock(return_value="test-secret")), cache_type="memory", redis_url=None)
        return OAuthManager(request_timeout=10, max_retries=3)


def _cache():
    cache = MagicMock()
    cache.get = AsyncMock(return_value=None)
    cache.set = AsyncMock()
    cache.invalidate = AsyncMock()
    cache.is_failed = AsyncMock(return_value=False)
    cache.set_failure = AsyncMock()
    cache.lock = MagicMock(return_value=asyncio.Lock())
    return cache


class TestProfileHelpers:
    def test_profile_defaults_to_rfc8693(self):
        assert token_exchange_profile({"grant_type": "token-exchange"}) == "rfc8693"
        assert token_exchange_profile(_obo_config()) == "entra_obo"

    def test_exchange_mode_and_cache_audience_follow_the_profile(self):
        config = _obo_config(scopes=["api://a/x", "api://a/y"])
        assert exchange_mode(config) == "entra_obo"
        assert exchange_cache_audience(config) == "api://a/x api://a/y"
        assert exchange_cache_audience({"target_audience": "mcp"}) == "mcp"

    def test_cache_variant_isolates_profile_client_and_scopes(self):
        base = _obo_config()
        variant = exchange_cache_variant(base)
        assert variant.startswith("entra_obo:")
        assert exchange_cache_variant({**base, "client_id": "other"}) != variant
        assert exchange_cache_variant({**base, "scopes": ["api://other/scope"]}) != variant
        assert exchange_cache_variant({**base, "token_url": "https://login.microsoftonline.com/other/oauth2/v2.0/token"}) != variant
        assert exchange_cache_variant({"grant_type": "token-exchange", "target_audience": "x"}) == ""


class TestSubjectTokenValidation:
    def test_issuers_from_token_url(self):
        assert entra_issuers_from_token_url(TOKEN_URL) == [f"https://login.microsoftonline.com/{TENANT}/v2.0", f"https://sts.windows.net/{TENANT}"]
        assert entra_issuers_from_token_url(f"https://login.microsoftonline.us/{TENANT}/oauth2/v2.0/token") == [f"https://login.microsoftonline.us/{TENANT}/v2.0"]

    @pytest.mark.parametrize(
        "url",
        [
            None,
            "",
            "http://login.microsoftonline.com/t/oauth2/v2.0/token",
            "https://login.microsoftonline.com/t/oauth2/token",
            "https://login.microsoftonline.com/t/oauth2/v2.0/token/extra",
            "https://idp.example.com/token",
        ],
    )
    def test_issuers_fail_closed_for_non_entra_urls(self, url):
        assert entra_issuers_from_token_url(url) == []

    def test_audiences_include_client_id_application_uri_and_extra(self):
        assert entra_subject_audiences({"client_id": "app", "subject_token_audience": ["api://custom", "api://other"]}) == ["app", "api://app", "api://custom", "api://other"]
        assert entra_subject_audiences({}) == []

    def test_accepts_v2_and_v1_issuer_and_application_uri_audience(self):
        config = _obo_config()
        assert is_entra_issued_subject(_entra_token(), config)
        assert is_entra_issued_subject(_entra_token(iss=f"https://sts.windows.net/{TENANT}/"), config)
        assert is_entra_issued_subject(_entra_token(aud=f"api://{GATEWAY_APP}"), config)
        assert is_entra_issued_subject(_entra_token(aud=["other", GATEWAY_APP]), config)
        assert is_entra_issued_subject(_entra_token(aud="api://custom"), _obo_config(subject_token_audience="api://custom"))

    @pytest.mark.parametrize(
        "claims",
        [
            {"iss": "https://gateway.example.com"},
            {"iss": "https://login.microsoftonline.com/other-tenant/v2.0"},
            {"aud": "another-app"},
            {"aud": None},
        ],
    )
    def test_rejects_wrong_issuer_or_audience(self, claims):
        assert not is_entra_issued_subject(_entra_token(**claims), _obo_config())

    def test_rejects_malformed_token_and_misconfiguration(self):
        assert not is_entra_issued_subject("not-a-jwt", _obo_config())
        assert not is_entra_issued_subject(_entra_token(), _obo_config(token_url="https://idp.example.com/token"))
        assert not is_entra_issued_subject(_entra_token(), _obo_config(client_id=""))

    def test_resolve_reads_only_the_bearer_header(self):
        token = _entra_token()
        assert resolve_entra_subject_token({"Authorization": f"Bearer {token}"}, _obo_config()) == token

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {},
            {"authorization": "Bearer opaque-token"},
            {"authorization": f"Bearer {_entra_token(iss='https://gateway.example.com')}"},
            {"cookie": f"jwt_token={_entra_token()}"},
        ],
    )
    def test_resolve_rejects_missing_opaque_foreign_and_cookie_credentials(self, headers):
        with pytest.raises(SubjectTokenError, match=ENTRA_SUBJECT_TOKEN_ERROR):
            resolve_entra_subject_token(headers, _obo_config())


class TestEntraFailureCode:
    def test_consent_required_is_classified_from_provider_evidence(self):
        assert entra_obo_failure_code("invalid_grant", "AADSTS65001: The user or administrator has not consented") == "consent_required"
        assert entra_obo_failure_code("invalid_grant", "AADSTS50013: Assertion failed signature validation") is None
        assert entra_obo_failure_code("invalid_client", "AADSTS65001") is None
        assert entra_obo_failure_code(None, None) is None

    def test_consent_message_is_fixed_guidance(self):
        assert "grant consent" in oauth_failure("consent_required").message


class TestConfigValidation:
    def test_valid_config_needs_no_target_audience_and_keeps_scopes(self):
        out = GatewayService._validate_token_exchange_config(_obo_config())
        assert out["token_exchange_profile"] == "entra_obo"
        assert out["subject_token_source"] == "inbound_user_jwt"
        assert "target_audience" not in out
        assert "requested_token_type" not in out
        assert "subject_token_type" not in out

    def test_empty_rfc8693_keys_are_dropped(self):
        out = GatewayService._validate_token_exchange_config(_obo_config(target_audience="", actor_token_source="none"))
        assert "target_audience" not in out
        assert "actor_token_source" not in out

    @pytest.mark.parametrize(
        "overrides,message",
        [
            ({"token_exchange_profile": "okta"}, "token_exchange_profile must be one of"),
            ({"token_url": "https://idp.example.com/oauth/token"}, "Entra v2.0 token endpoint"),
            ({"token_url": f"https://login.microsoftonline.com/{TENANT}/oauth2/token"}, "Entra v2.0 token endpoint"),
            ({"client_id": ""}, "client_id is required"),
            ({"scopes": []}, "scopes must be a non-empty list"),
            ({"scopes": None}, "scopes must be a non-empty list"),
            ({"scopes": [""]}, "scopes must be a non-empty list"),
            ({"token_endpoint_auth_method": "none"}, "none is not supported"),
            ({"target_audience": "https://upstream"}, "target_audience not supported"),
            ({"audience": "https://upstream"}, "audience not supported"),
            ({"subject_token_type": "urn:ietf:params:oauth:token-type:jwt"}, "subject_token_type not supported"),
            ({"requested_token_type": "urn:ietf:params:oauth:token-type:access_token"}, "requested_token_type not supported"),
            ({"actor_token_source": "client_credentials"}, "actor_token_source not supported"),
            ({"actor": {"client_id": "x"}}, "actor not supported"),
            ({"subject_token_audience": 5}, "subject_token_audience must be a string"),
            ({"subject_token_audience": ["ok", 5]}, "subject_token_audience must be a string"),
            ({"subject_token_source": "user_oauth_token"}, "subject_token_source"),
        ],
    )
    def test_invalid_config_is_rejected(self, overrides, message):
        with pytest.raises(ValueError, match=message):
            GatewayService._validate_token_exchange_config(_obo_config(**overrides))

    def test_token_url_still_passes_ssrf_validation(self):
        with pytest.raises(ValueError):
            GatewayService._validate_token_exchange_config(_obo_config(token_url="http://169.254.169.254/tenant/oauth2/v2.0/token"))

    def test_private_key_jwt_and_discovery_are_allowed(self):
        out = GatewayService._validate_token_exchange_config(_obo_config(token_endpoint_auth_method="private_key_jwt", discovery={"grant_type": "client_credentials"}))
        assert out["token_endpoint_auth_method"] == "private_key_jwt"

    def test_rfc8693_requires_target_audience_as_before(self):
        with pytest.raises(ValueError, match="target_audience is required"):
            GatewayService._validate_token_exchange_config({"grant_type": "token-exchange", "client_id": "cf", "token_url": "https://as/token", "token_exchange_profile": "rfc8693"})

    def test_schema_rejects_unknown_profile_and_misplaced_profile_key(self):
        base = {"name": "g", "url": "https://upstream.example.com/mcp", "auth_type": "oauth"}
        with pytest.raises(ValueError, match="token_exchange_profile"):
            GatewayCreate(**base, oauth_config=_obo_config(token_exchange_profile="okta"))
        with pytest.raises(ValueError):
            GatewayCreate(**base, oauth_config={"grant_type": "client_credentials", "client_id": "c", "token_url": "https://as/token", "token_exchange_profile": "entra_obo"})
        assert GatewayCreate(**base, oauth_config=_obo_config()).oauth_config["token_exchange_profile"] == "entra_obo"


class TestEntraOboRequest:
    @pytest.mark.asyncio
    async def test_request_body_uses_jwt_bearer_and_no_rfc8693_fields(self, oauth_manager):
        token = _entra_token()
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
            post.return_value = _success_response()
            result = await oauth_manager.entra_obo_exchange(_obo_config(), token, UPSTREAM_SCOPE)

        assert result["access_token"] == "obo-token"
        assert post.await_args.args[0] == TOKEN_URL
        body = post.await_args.args[1]
        assert body == {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": token,
            "requested_token_use": "on_behalf_of",
            "scope": UPSTREAM_SCOPE,
            "client_id": GATEWAY_APP,
            "client_secret": "gateway-client-secret",  # pragma: allowlist secret
        }
        for forbidden in ("subject_token", "subject_token_type", "requested_token_type", "audience", "actor_token"):
            assert forbidden not in body

    @pytest.mark.asyncio
    async def test_private_key_jwt_sends_a_signed_assertion_and_no_secret(self, oauth_manager):
        # Third-Party
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        config = _obo_config(token_endpoint_auth_method="private_key_jwt", private_key=pem, key_id="kid-1")
        config.pop("client_secret")
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
            post.return_value = _success_response()
            await oauth_manager.entra_obo_exchange(config, _entra_token(), UPSTREAM_SCOPE)

        body = post.await_args.args[1]
        assert "client_secret" not in body
        assert body["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        assert body["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
        assert jwt.decode(body["client_assertion"], options={"verify_signature": False})["aud"] == TOKEN_URL

    @pytest.mark.asyncio
    async def test_foreign_subject_token_never_reaches_the_network(self, oauth_manager):
        foreign = _entra_token(iss="https://gateway.example.com")
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
            with pytest.raises(OAuthError, match=ENTRA_SUBJECT_TOKEN_ERROR):
                await oauth_manager.entra_obo_exchange(_obo_config(), foreign, UPSTREAM_SCOPE)
        post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_resolved_token_url_fails_closed(self, oauth_manager):
        with patch.object(oauth_manager, "_prepare_runtime_credentials", new_callable=AsyncMock, return_value={}):
            with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
                with pytest.raises(OAuthError, match="missing valid token_url"):
                    await oauth_manager.entra_obo_exchange(_obo_config(), _entra_token(), UPSTREAM_SCOPE)
        post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_scope_fails_closed(self, oauth_manager):
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
            with pytest.raises(OAuthError, match="at least one upstream scope"):
                await oauth_manager.entra_obo_exchange(_obo_config(), _entra_token(), "")
        post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_non_bearer_response_is_rejected(self, oauth_manager):
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock) as post:
            post.return_value = _success_response(token_type="N_A")
            with pytest.raises(OAuthError, match="token_type"):
                await oauth_manager.entra_obo_exchange(_obo_config(), _entra_token(), UPSTREAM_SCOPE)

    @pytest.mark.asyncio
    async def test_final_client_error_is_not_retried_and_keeps_provider_fields(self, oauth_manager):
        response = MagicMock()
        response.raise_for_status.side_effect = _status_error(400, {"error": "invalid_grant", "error_description": "AADSTS65001: consent required"})
        with patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock, return_value=response) as post:
            with pytest.raises(OAuthTokenExchangeError) as raised:
                await oauth_manager.entra_obo_exchange(_obo_config(), _entra_token(), UPSTREAM_SCOPE)

        assert post.await_count == 1
        assert raised.value.error_code == "invalid_grant"
        assert "AADSTS65001" in raised.value.error_description

    @pytest.mark.asyncio
    async def test_throttling_and_server_errors_are_retried(self, oauth_manager):
        failing = MagicMock()
        failing.raise_for_status.side_effect = _status_error(429, {"error": "temporarily_unavailable"})
        with (
            patch.object(oauth_manager, "_post_token_request", new_callable=AsyncMock, side_effect=[failing, _success_response()]) as post,
            patch("mcpgateway.services.oauth_manager.asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await oauth_manager.entra_obo_exchange(_obo_config(), _entra_token(), UPSTREAM_SCOPE)
        assert result["access_token"] == "obo-token"
        assert post.await_count == 2

    @pytest.mark.asyncio
    async def test_get_access_token_dispatches_the_entra_profile(self, oauth_manager):
        token = _entra_token()
        with (
            patch.object(oauth_manager, "entra_obo_exchange", new_callable=AsyncMock, return_value={"access_token": "obo-token"}) as obo,
            patch.object(oauth_manager, "token_exchange", new_callable=AsyncMock) as rfc,
        ):
            assert await oauth_manager.get_access_token(_obo_config(), subject_token=token) == "obo-token"
        obo.assert_awaited_once()
        assert obo.await_args.args == (_obo_config(), token, UPSTREAM_SCOPE)
        rfc.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_access_token_without_subject_fails_closed(self, oauth_manager):
        with pytest.raises(OAuthError):
            await oauth_manager.get_access_token(_obo_config())

    def test_assertion_is_redacted_from_token_responses(self, oauth_manager):
        redacted = oauth_manager._redact_token_response({"assertion": "secret-jwt", "access_token": "x"})
        assert "secret-jwt" not in str(redacted)


@pytest.mark.asyncio
@pytest.mark.parametrize("service_class,error_class", [(ToolService, ToolInvocationError), (GatewayService, GatewayConnectionError)])
class TestServiceResolution:
    def _service(self, service_class, **exchange):
        service = service_class()
        service._token_exchange_cache = TokenExchangeCache(redis_url=None)
        service.oauth_manager = MagicMock()
        service.oauth_manager.entra_obo_exchange = AsyncMock(**({"return_value": {"access_token": "obo-token", "expires_in": 3599}} | exchange))
        service.oauth_manager.token_exchange = AsyncMock()
        return service

    async def test_exchanges_the_inbound_entra_token_and_caches_the_result(self, service_class, error_class):
        service = self._service(service_class)
        token = _entra_token()
        args = (_obo_config(), "gw-1", "upstream", "user@example.com", {"authorization": f"Bearer {token}"})

        first = await service._resolve_token_exchange_header(*args)
        second = await service._resolve_token_exchange_header(*args)

        assert first == second == {"Authorization": "Bearer obo-token"}
        service.oauth_manager.entra_obo_exchange.assert_awaited_once()
        assert service.oauth_manager.entra_obo_exchange.await_args.args == (_obo_config(), token, UPSTREAM_SCOPE)
        service.oauth_manager.token_exchange.assert_not_awaited()

    async def test_forwards_ca_and_mtls_material(self, service_class, error_class):
        service = self._service(service_class)
        await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "u@e", {"authorization": f"Bearer {_entra_token()}"}, ca_certificate="ca", client_cert="cert", client_key="key")
        kwargs = service.oauth_manager.entra_obo_exchange.await_args.kwargs
        assert (kwargs["ca_certificate"], kwargs["client_cert"], kwargs["client_key"]) == ("ca", "cert", "key")

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {"authorization": "Bearer opaque-token"},
            {"authorization": f"Bearer {_entra_token(iss='https://gateway.example.com')}"},
            {"authorization": f"Bearer {_entra_token(iss='https://login.microsoftonline.com/other/v2.0')}"},
            {"authorization": f"Bearer {_entra_token(aud='another-app')}"},
            {"cookie": f"jwt_token={_entra_token()}"},
        ],
    )
    async def test_non_entra_subject_is_denied_before_cache_and_network(self, service_class, error_class, headers):
        service = self._service(service_class)
        cache = service._token_exchange_cache
        cache.get = AsyncMock(wraps=cache.get)

        with pytest.raises(error_class, match="Entra OBO requires an Entra-issued user token"):
            await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "user@example.com", headers)

        cache.get.assert_not_awaited()
        service.oauth_manager.entra_obo_exchange.assert_not_awaited()

    async def test_anonymous_caller_is_denied(self, service_class, error_class):
        service = self._service(service_class)
        with pytest.raises(error_class):
            await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "", {"authorization": f"Bearer {_entra_token()}"})
        service.oauth_manager.entra_obo_exchange.assert_not_awaited()

    async def test_cache_is_isolated_per_subject_and_profile(self, service_class, error_class):
        service = self._service(service_class)
        service.oauth_manager.entra_obo_exchange = AsyncMock(side_effect=[{"access_token": "obo-1", "expires_in": 3599}, {"access_token": "obo-2", "expires_in": 3599}])
        first = await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "u@e", {"authorization": f"Bearer {_entra_token(jti='a')}"})
        second = await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "u@e", {"authorization": f"Bearer {_entra_token(jti='b')}"})
        assert first == {"Authorization": "Bearer obo-1"}
        assert second == {"Authorization": "Bearer obo-2"}

    async def test_consent_failure_returns_actionable_message_and_negative_caches(self, service_class, error_class, caplog):
        error = OAuthTokenExchangeError("Token exchange failed", status_code=400, error_code="invalid_grant", error_description="AADSTS65001: consent for tenant-secret-detail")
        service = self._service(service_class, side_effect=error)
        args = (_obo_config(), "gw-1", "upstream", "user@example.com", {"authorization": f"Bearer {_entra_token()}", "x-correlation-id": "corr-1"})

        with caplog.at_level("DEBUG"), pytest.raises(error_class) as raised:
            await service._resolve_token_exchange_header(*args)

        message = str(raised.value)
        assert "grant consent" in message
        assert "tenant-secret-detail" not in message
        assert "gateway-client-secret" not in caplog.text
        service.oauth_manager.entra_obo_exchange.reset_mock()
        with pytest.raises(error_class, match="unavailable"):
            await service._resolve_token_exchange_header(*args)
        service.oauth_manager.entra_obo_exchange.assert_not_awaited()

    async def test_other_failures_keep_the_generic_message(self, service_class, error_class):
        error = OAuthTokenExchangeError("Token exchange failed", status_code=400, error_code="invalid_grant", error_description="AADSTS50013: bad assertion")
        service = self._service(service_class, side_effect=error)
        with pytest.raises(error_class) as raised:
            await service._resolve_token_exchange_header(_obo_config(), "gw-1", "upstream", "u@e", {"authorization": f"Bearer {_entra_token()}"})
        assert str(raised.value) == "Token exchange failed for gateway 'upstream'. Contact your administrator."

    async def test_rfc8693_profile_still_uses_rfc8693_exchange(self, service_class, error_class):
        service = self._service(service_class)
        service.oauth_manager.token_exchange = AsyncMock(return_value={"access_token": "rfc-token", "expires_in": 60})
        config = {"grant_type": "token-exchange", "token_url": "https://as/token", "target_audience": "aud", "subject_token_source": "inbound_user_jwt"}
        header = await service._resolve_token_exchange_header(config, "gw-1", "upstream", "u@e", {"authorization": "Bearer a.b.c"})
        assert header == {"Authorization": "Bearer rfc-token"}
        service.oauth_manager.entra_obo_exchange.assert_not_awaited()


@pytest.mark.asyncio
class TestToolServiceRetry:
    async def test_401_evicts_the_obo_entry_and_retries_once_with_a_fresh_exchange(self):
        service = ToolService()
        service._token_exchange_cache = TokenExchangeCache(redis_url=None)
        service.oauth_manager = MagicMock()
        service.oauth_manager.entra_obo_exchange = AsyncMock(side_effect=[{"access_token": "obo-1", "expires_in": 3599}, {"access_token": "obo-2", "expires_in": 3599}])
        request_headers = {"authorization": f"Bearer {_entra_token()}"}
        args = (_obo_config(), "gw-1", "upstream", "u@e", request_headers)
        headers = await service._resolve_token_exchange_header(*args)
        sent = []

        async def send(h):
            sent.append(h["Authorization"])
            return MagicMock(status_code=401 if len(sent) == 1 else 200)

        response = await service._send_with_token_exchange_retry(send, headers, *args)

        assert response.status_code == 200
        assert sent == ["Bearer obo-1", "Bearer obo-2"]
        assert service.oauth_manager.entra_obo_exchange.await_count == 2

    async def test_invalidation_uses_the_scope_audience(self):
        service = ToolService()
        service._token_exchange_cache = MagicMock(invalidate=AsyncMock())
        token = _entra_token()
        await service._invalidate_token_exchange_on_unauthorized(401, _obo_config(), "gw-1", "u@e", {"authorization": f"Bearer {token}"})
        call = service._token_exchange_cache.invalidate.await_args
        assert call.args == ("gw-1", "u@e", UPSTREAM_SCOPE)
        assert call.kwargs["variant"] == exchange_cache_variant(_obo_config())
