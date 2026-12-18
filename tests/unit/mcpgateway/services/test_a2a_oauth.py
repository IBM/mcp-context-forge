# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_oauth.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for OAuth token resolution and audience validation on A2A agent calls.
"""

# Standard
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import httpx
import jwt
from pydantic import ValidationError
import pytest

# First-Party
from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate
from mcpgateway.services import a2a_oauth
from mcpgateway.services.a2a_oauth import A2AOAuthError, resolve_a2a_agent_oauth_headers, resolve_a2a_oauth_headers
from mcpgateway.services.a2a_protocol import prepare_a2a_invocation
from mcpgateway.services.a2a_service import A2AAgentError
from mcpgateway.services.gateway_service_token_cache import GatewayServiceTokenCache
from mcpgateway.utils.ssrf_pinning import PinnedTarget

ENDPOINT = "https://agent.example.com/a2a"
CONFIG = {"grant_type": "client_credentials", "client_id": "c", "client_secret": "s", "token_url": "https://idp.example.com/token"}  # pragma: allowlist secret


def _jwt(aud):
    return jwt.encode({"aud": aud, "iss": "https://idp.example.com"}, "k" * 32, algorithm="HS256")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    cache = GatewayServiceTokenCache(redis_url=None)
    monkeypatch.setattr(a2a_oauth, "get_service_token_cache", lambda: cache)
    a2a_oauth._recent_failures.clear()
    return cache


def _manager(token):
    manager = MagicMock()
    manager.get_client_credentials_token_response = AsyncMock(return_value={"access_token": token, "expires_in": 300})
    return manager


@pytest.mark.asyncio
async def test_sends_derived_resource_and_returns_bearer():
    token = _jwt("https://agent.example.com")
    manager = _manager(token)
    headers = await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=manager)
    assert headers == {"Authorization": f"Bearer {token}"}
    sent = manager.get_client_credentials_token_response.call_args
    assert sent.args[0]["resource"] == "https://agent.example.com"
    assert sent.kwargs["send_resource"] is True


@pytest.mark.asyncio
async def test_discovery_only_config_opts_into_oidc_discovery():
    """A discovery-only A2A config must opt into OIDC token-endpoint discovery."""
    token = _jwt("https://agent.example.com")
    manager = _manager(token)
    cfg = {
        "grant_type": "client_credentials",
        "client_id": "c",
        "client_secret": "s",  # pragma: allowlist secret
        "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"},
    }
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, cfg, oauth_manager=manager)
    sent = manager.get_client_credentials_token_response.call_args
    assert sent.kwargs["allow_oidc_discovery"] is True
    assert sent.kwargs["send_resource"] is True


@pytest.mark.asyncio
async def test_resolve_headers_discovers_token_endpoint_with_real_manager(monkeypatch, fresh_cache):
    """resolve_a2a_oauth_headers uses a real OAuthManager to read token_endpoint from openIdConnectUrl."""
    # Standard
    from contextlib import asynccontextmanager
    import json

    # First-Party
    from mcpgateway.services.oauth_manager import clear_oidc_token_endpoint_cache, OAuthManager

    discovery_url = "https://idp.example.com/.well-known/openid-configuration"
    token_url = "https://idp.example.com/oauth/v2/token"
    token = _jwt("https://agent.example.com")
    discovery_body = json.dumps({"token_endpoint": token_url, "issuer": "https://idp.example.com"}).encode("utf-8")

    async def aiter_bytes(chunk_size=65536):
        for index in range(0, len(discovery_body), chunk_size):
            yield discovery_body[index : index + chunk_size]

    discovery_response = MagicMock()
    discovery_response.status_code = 200
    discovery_response.headers = {"content-type": "application/json", "content-length": str(len(discovery_body))}
    discovery_response.aiter_bytes = aiter_bytes
    discovery_response.content = discovery_body

    token_response = MagicMock()
    token_response.status_code = 200
    token_response.json = MagicMock(return_value={"access_token": token, "expires_in": 300})
    token_response.headers = {"content-type": "application/json"}
    token_response.raise_for_status = MagicMock()

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=discovery_response)
    mock_client.post = AsyncMock(return_value=token_response)

    @asynccontextmanager
    async def _cm(*_args, **_kwargs):
        yield mock_client

    clear_oidc_token_endpoint_cache()
    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_isolated_http_client", _cm)
    cfg = {
        "grant_type": "client_credentials",
        "client_id": "c",
        "client_secret": "s",  # pragma: allowlist secret
        "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": discovery_url},
    }
    try:
        headers = await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, cfg, oauth_manager=OAuthManager())
    finally:
        clear_oidc_token_endpoint_cache()

    assert headers == {"Authorization": f"Bearer {token}"}
    mock_client.get.assert_awaited()
    mock_client.post.assert_awaited()
    assert mock_client.post.await_args.args[0].endswith("/oauth/v2/token")
    assert mock_client.post.await_args.kwargs["headers"]["Host"] == "idp.example.com"


@pytest.mark.asyncio
async def test_configured_resource_wins_and_mismatch_blocks():
    manager = _manager(_jwt("https://wrong.example.com"))
    with pytest.raises(A2AOAuthError, match="audience"):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, {**CONFIG, "resource": "https://api.example.com"}, oauth_manager=manager)
    assert manager.get_client_credentials_token_response.call_args.args[0]["resource"] == "https://api.example.com"


@pytest.mark.asyncio
async def test_derived_mismatch_is_advisory_by_default():
    token = _jwt("https://wrong.example.com")
    headers = await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=_manager(token))
    assert headers["Authorization"] == f"Bearer {token}"


@pytest.mark.asyncio
async def test_derived_mismatch_blocks_in_strict_mode(monkeypatch):
    monkeypatch.setattr("mcpgateway.services.token_validation_service.settings.oauth_require_configured_resource", True)
    with pytest.raises(A2AOAuthError, match="audience"):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=_manager(_jwt("https://wrong.example.com")))


@pytest.mark.asyncio
async def test_token_is_cached_and_blocked_token_is_not():
    manager = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=manager)
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=manager)
    assert manager.get_client_credentials_token_response.await_count == 1

    bad = _manager(_jwt("https://wrong.example.com"))
    cfg = {**CONFIG, "resource": "https://api.example.com"}
    with pytest.raises(A2AOAuthError):
        await resolve_a2a_oauth_headers("a2", "agent", ENDPOINT, cfg, oauth_manager=bad)
    assert await a2a_oauth.get_service_token_cache().get(a2a_oauth.A2A_OAUTH_TOKEN_PURPOSE, "a2", a2a_oauth._cache_fingerprint(a2a_oauth._effective_config(cfg, ENDPOINT))) is None


@pytest.mark.asyncio
async def test_rejects_missing_config_unsupported_grant_and_token_failure():
    with pytest.raises(A2AOAuthError, match="no oauth_config"):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, None)
    with pytest.raises(A2AOAuthError, match="unsupported"):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, {**CONFIG, "grant_type": "authorization_code"})
    failing = MagicMock()
    failing.get_client_credentials_token_response = AsyncMock(side_effect=RuntimeError("secret-detail"))
    with pytest.raises(A2AOAuthError) as exc:
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=failing)
    assert "secret-detail" not in str(exc.value)


@pytest.mark.asyncio
async def test_helper_returns_no_headers_for_other_auth_types(monkeypatch):
    resolve = AsyncMock(return_value={"Authorization": "Bearer t"})
    monkeypatch.setattr(a2a_oauth, "resolve_a2a_oauth_headers", resolve)
    assert await resolve_a2a_agent_oauth_headers("a1", "agent", ENDPOINT, None, CONFIG) == {}
    assert await resolve_a2a_agent_oauth_headers("a1", "agent", ENDPOINT, "bearer", CONFIG) == {}
    resolve.assert_not_awaited()
    assert await resolve_a2a_agent_oauth_headers("a1", "agent", ENDPOINT, "oauth", CONFIG) == {"Authorization": "Bearer t"}


@pytest.mark.asyncio
async def test_helper_raises_a2a_agent_error_for_every_oauth_failure():
    assert issubclass(A2AOAuthError, A2AAgentError)
    with pytest.raises(A2AAgentError, match="no oauth_config"):
        await resolve_a2a_agent_oauth_headers("a1", "agent", ENDPOINT, "oauth", None)
    with pytest.raises(A2AAgentError, match="unsupported"):
        await resolve_a2a_agent_oauth_headers("a1", "agent", ENDPOINT, "oauth", {**CONFIG, "grant_type": "authorization_code"})


def test_prepare_invocation_applies_oauth_headers():
    kwargs = {"agent_type": "generic", "endpoint_url": ENDPOINT, "protocol_version": None, "parameters": {}, "interaction_type": "query", "oauth_headers": {"Authorization": "Bearer t"}}
    assert prepare_a2a_invocation(auth_type="oauth", **kwargs).headers["Authorization"] == "Bearer t"


@pytest.mark.asyncio
async def test_client_credentials_resource_is_opt_in():
    # First-Party
    from mcpgateway.services.oauth_manager import OAuthManager

    manager = OAuthManager()
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"access_token": "t"})
    response.headers = {"content-type": "application/json"}
    response.text = '{"access_token": "t"}'
    manager._post_token_request = AsyncMock(return_value=response)
    cfg = {**CONFIG, "resource": "https://agent.example.com"}
    await manager.get_client_credentials_token_response(cfg)
    assert "resource" not in dict(manager._post_token_request.call_args.args[1])
    await manager.get_client_credentials_token_response(cfg, send_resource=True)
    assert dict(manager._post_token_request.call_args.args[1])["resource"] == "https://agent.example.com"


@pytest.mark.asyncio
async def test_invalid_expires_in_falls_back_to_default_ttl(fresh_cache):
    manager = MagicMock()
    manager.get_client_credentials_token_response = AsyncMock(return_value={"access_token": _jwt("https://agent.example.com"), "expires_in": "soon"})
    fresh_cache.set = AsyncMock()
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=manager)
    assert fresh_cache.set.call_args.kwargs["expires_in"] == a2a_oauth._FALLBACK_TTL


@pytest.mark.asyncio
async def test_token_cached_while_waiting_for_lock_skips_token_request(fresh_cache):
    manager = _manager(_jwt("https://agent.example.com"))
    fresh_cache.get = AsyncMock(side_effect=[None, "peer-token"])
    headers = await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=manager)
    assert headers == {"Authorization": "Bearer peer-token"}
    manager.get_client_credentials_token_response.assert_not_awaited()


def test_fingerprint_covers_audience():
    base = {**CONFIG, "resource": "https://agent.example.com"}
    assert a2a_oauth._cache_fingerprint({**base, "audience": "a"}) != a2a_oauth._cache_fingerprint({**base, "audience": "b"})


def test_fingerprint_covers_discovery_url():
    base = {"grant_type": "client_credentials", "client_id": "c", "client_secret": "s"}  # pragma: allowlist secret
    first = {**base, "discovery": {"openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"}}
    second = {**base, "discovery": {"openIdConnectUrl": "https://idp2.example.com/.well-known/openid-configuration"}}
    assert a2a_oauth._cache_fingerprint(first) != a2a_oauth._cache_fingerprint(second)
    assert a2a_oauth._cache_fingerprint(first) == a2a_oauth._cache_fingerprint(dict(first))


def test_fingerprint_without_discovery_keeps_prior_formula():
    import hashlib
    from mcpgateway.services.gateway_service_token_cache import service_token_fingerprint

    base = {"grant_type": "client_credentials", "client_id": "c", "client_secret": "s", "resource": "r", "audience": "a"}  # pragma: allowlist secret
    expected = hashlib.sha256(f"{service_token_fingerprint(base)}|r|a".encode("utf-8")).hexdigest()
    assert a2a_oauth._cache_fingerprint(base) == expected
    assert a2a_oauth._cache_fingerprint({**base, "discovery": {}}) == expected
    assert a2a_oauth._cache_fingerprint({**base, "discovery": {"openIdConnectUrl": ""}}) == expected
    assert a2a_oauth._cache_fingerprint({**base, "discovery": {"openIdConnectUrl": "https://idp.example.com/a"}}) != expected


@pytest.mark.asyncio
async def test_discovery_url_change_does_not_serve_the_old_token():
    first_cfg = {
        "grant_type": "client_credentials",
        "client_id": "c",
        "client_secret": "s",  # pragma: allowlist secret
        "discovery": {"openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"},
    }
    second_cfg = {
        **first_cfg,
        "discovery": {"openIdConnectUrl": "https://idp2.example.com/.well-known/openid-configuration"},
    }
    first = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, first_cfg, oauth_manager=first)
    second = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, second_cfg, oauth_manager=second)
    second.get_client_credentials_token_response.assert_awaited_once()


@pytest.mark.asyncio
async def test_same_discovery_url_reuses_cached_token():
    cfg = {
        "grant_type": "client_credentials",
        "client_id": "c",
        "client_secret": "s",  # pragma: allowlist secret
        "discovery": {"openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"},
    }
    first = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, cfg, oauth_manager=first)
    second = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, cfg, oauth_manager=second)
    second.get_client_credentials_token_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_audience_change_does_not_serve_the_old_token():
    first = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, {**CONFIG, "audience": "one"}, oauth_manager=first)
    second = _manager(_jwt("https://agent.example.com"))
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, {**CONFIG, "audience": "two"}, oauth_manager=second)
    second.get_client_credentials_token_response.assert_awaited_once()


@pytest.mark.asyncio
async def test_idp_outage_costs_one_token_request_for_concurrent_callers():
    failing = MagicMock()
    failing.get_client_credentials_token_response = AsyncMock(side_effect=RuntimeError("idp down"))

    async def call():
        with pytest.raises(A2AOAuthError, match="token request failed"):
            await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=failing)

    await asyncio.gather(*(call() for _ in range(5)))
    assert failing.get_client_credentials_token_response.await_count == 1


@pytest.mark.asyncio
async def test_failure_is_retried_after_the_negative_window(monkeypatch):
    failing = MagicMock()
    failing.get_client_credentials_token_response = AsyncMock(side_effect=RuntimeError("idp down"))
    with pytest.raises(A2AOAuthError):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=failing)
    for key, (_, message) in list(a2a_oauth._recent_failures.items()):
        a2a_oauth._recent_failures[key] = (0.0, message)
    healthy = _manager(_jwt("https://agent.example.com"))
    headers = await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG, oauth_manager=healthy)
    assert headers["Authorization"].startswith("Bearer ")
    assert not a2a_oauth._recent_failures


@pytest.mark.asyncio
async def test_failure_memo_is_bounded(monkeypatch):
    monkeypatch.setattr(a2a_oauth, "_FAILURE_MAX_ENTRIES", 3)
    for index in range(10):
        a2a_oauth._remember_failure(f"a{index}", "f", "boom")
    assert len(a2a_oauth._recent_failures) == 3


@pytest.mark.asyncio
async def test_token_failure_logs_exception_class_and_never_the_token(caplog):
    failing = MagicMock()
    failing.get_client_credentials_token_response = AsyncMock(side_effect=RuntimeError("idp said no"))
    config = {**CONFIG, "client_secret": "distinct-client-secret-value"}  # pragma: allowlist secret
    with caplog.at_level(logging.WARNING, logger=a2a_oauth.logger.name), pytest.raises(A2AOAuthError):
        await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, config, oauth_manager=failing)
    assert "RuntimeError" in caplog.text
    assert "idp said no" in caplog.text
    assert "distinct-client-secret-value" not in caplog.text


def _create(oauth_config):
    return A2AAgentCreate(name="agent", endpoint_url=ENDPOINT, auth_type="oauth", oauth_config=oauth_config)


@pytest.mark.parametrize("build", [_create, lambda cfg: A2AAgentUpdate(oauth_config=cfg)], ids=["create", "update"])
class TestA2AOAuthConfigSchema:
    """The A2A schemas validate the token endpoint that now receives client credentials."""

    @pytest.mark.parametrize("grant", ["authorization_code", "password", "token-exchange"])
    def test_unsupported_grant_is_rejected(self, build, grant):
        with pytest.raises(ValidationError, match="only the client_credentials OAuth grant type"):
            build({**CONFIG, "grant_type": grant})

    def test_client_credentials_and_default_grant_are_accepted(self, build):
        assert build(CONFIG).oauth_config["grant_type"] == "client_credentials"
        without_grant = {key: value for key, value in CONFIG.items() if key != "grant_type"}
        assert build(without_grant).oauth_config["token_url"] == CONFIG["token_url"]

    @pytest.mark.parametrize("token_url", ["http://169.254.169.254/latest/meta-data", "ftp://idp.example.com/token", "javascript:alert(1)"])
    def test_token_url_deny_path(self, build, token_url):
        with pytest.raises(ValidationError, match="token_url"):
            build({**CONFIG, "token_url": token_url})

    def test_private_network_token_url_is_rejected_when_blocked(self, build, monkeypatch):
        monkeypatch.setattr("mcpgateway.common.validators.settings.ssrf_allow_private_networks", False)
        with pytest.raises(ValidationError, match="token_url"):
            build({**CONFIG, "token_url": "http://10.0.0.5/token"})


class TestA2AOAuthCredentialsRequiredOnCreate:
    """Create requires client credentials; an update may omit them and keep the stored ones."""

    @pytest.mark.parametrize("missing", ["client_id", "client_secret"])
    @pytest.mark.parametrize("blank", [None, "", "   "], ids=["absent", "empty", "blank"])
    def test_missing_or_blank_credential_is_rejected(self, missing, blank):
        config = {key: value for key, value in CONFIG.items() if key != missing}
        if blank is not None:
            config[missing] = blank
        with pytest.raises(ValidationError, match=f"oauth_config.{missing} is required"):
            _create(config)

    @pytest.mark.parametrize(
        "config",
        [
            {"grant_type": "client_credentials", "token_url": CONFIG["token_url"], "token_endpoint_auth_method": "none"},
            {"grant_type": "client_credentials", "token_url": CONFIG["token_url"], "client_id": "c", "private_key": "pem", "token_endpoint_auth_method": "private_key_jwt"},  # pragma: allowlist secret
        ],
        ids=["none-no-credentials", "private_key_jwt-client_id-only"],
    )
    def test_methods_that_send_no_secret_do_not_require_one(self, config):
        assert _create(config).oauth_config == config

    @pytest.mark.parametrize("oauth_config", [None, {}], ids=["absent", "empty"])
    def test_oauth_without_config_is_rejected(self, oauth_config):
        with pytest.raises(ValidationError, match="oauth_config.client_id is required"):
            A2AAgentCreate(name="agent", endpoint_url=ENDPOINT, auth_type="oauth", oauth_config=oauth_config)

    @pytest.mark.parametrize("bad", [123, True, [], {}], ids=["int", "bool", "list", "dict"])
    @pytest.mark.parametrize("field", ["client_id", "client_secret"])
    def test_non_string_credential_is_rejected(self, field, bad):
        with pytest.raises(ValidationError, match=f"oauth_config.{field} is required"):
            _create({**CONFIG, field: bad})

    @pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
    @pytest.mark.parametrize("missing", ["client_id", "client_secret"])
    def test_secret_methods_require_both_credentials(self, method, missing):
        config = {**{k: v for k, v in CONFIG.items() if k != missing}, "token_endpoint_auth_method": method}
        with pytest.raises(ValidationError, match=f"oauth_config.{missing} is required"):
            _create(config)

    @pytest.mark.parametrize("method", [" none ", " private_key_jwt "])
    def test_padded_method_follows_its_normalized_policy(self, method):
        config = {"grant_type": "client_credentials", "token_url": CONFIG["token_url"], "client_id": "c", "private_key": "pem", "token_endpoint_auth_method": method}  # pragma: allowlist secret
        assert _create(config).oauth_config == config

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_private_key_jwt_rejects_blank_client_id(self, blank):
        with pytest.raises(ValidationError, match="oauth_config.client_id is required"):
            _create({"grant_type": "client_credentials", "token_url": CONFIG["token_url"], "client_id": blank, "private_key": "pem", "token_endpoint_auth_method": "private_key_jwt"})  # pragma: allowlist secret

    def test_private_key_jwt_still_requires_client_id(self):
        with pytest.raises(ValidationError, match="oauth_config.client_id is required"):
            _create({"grant_type": "client_credentials", "token_url": CONFIG["token_url"], "private_key": "pem", "token_endpoint_auth_method": "private_key_jwt"})  # pragma: allowlist secret

    @pytest.mark.parametrize("auth_type, auth", [("bearer", {"auth_token": "t"}), ("basic", {"auth_username": "u", "auth_password": "p"}), ("none", {})])  # pragma: allowlist secret
    def test_non_oauth_auth_type_ignores_partial_oauth_config(self, auth_type, auth):
        agent = A2AAgentCreate(name="agent", endpoint_url=ENDPOINT, auth_type=auth_type, oauth_config={"grant_type": "client_credentials"}, **auth)
        assert agent.oauth_config == {"grant_type": "client_credentials"}

    def test_update_may_omit_credentials(self):
        assert A2AAgentUpdate(oauth_config={"grant_type": "client_credentials", "token_url": CONFIG["token_url"]}).oauth_config["token_url"] == CONFIG["token_url"]


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_tls", [False, True])
@pytest.mark.parametrize("form_type", [list, tuple])
async def test_repeated_resource_is_sent_as_an_encoded_form_body(monkeypatch, custom_tls, form_type):
    """Preserve repeated form parameters and TLS hostname across pinned address fallback."""
    # First-Party
    from mcpgateway.services.oauth_manager import OAuthManager

    sent = {}
    attempted_urls = []

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            attempted_urls.append(url)
            if len(attempted_urls) == 1:
                raise httpx.ConnectError("Connection refused")
            sent.update(kwargs)
            return MagicMock()

    pinned = PinnedTarget(
        validated_url="https://idp.example.com/token",
        hostname="idp.example.com",
        original_authority="idp.example.com",
        resolved_ips=("203.0.113.1", "203.0.113.2"),
    )
    monkeypatch.setattr("mcpgateway.services.oauth_manager.resolve_pinned_target", AsyncMock(return_value=pinned))
    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_isolated_http_client", lambda **_kwargs: _Client())

    if custom_tls:
        monkeypatch.setattr("mcpgateway.services.oauth_manager.get_cached_ssl_context", lambda *_args, **_kwargs: object())
        monkeypatch.setattr("mcpgateway.services.oauth_manager.httpx.AsyncClient", lambda **_kwargs: _Client())

    await OAuthManager()._post_token_request(
        "https://idp.example.com/token",
        form_type([("grant_type", "client_credentials"), ("resource", "https://a"), ("resource", "https://b")]),
        ca_certificate="custom-ca" if custom_tls else None,
    )

    assert attempted_urls == ["https://203.0.113.1/token", "https://203.0.113.2/token"]
    assert sent["headers"]["Host"] == "idp.example.com"
    assert sent["extensions"] == {"sni_hostname": "idp.example.com"}

    assert sent["content"] == "grant_type=client_credentials&resource=https%3A%2F%2Fa&resource=https%3A%2F%2Fb"
    assert sent["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    assert "data" not in sent


@pytest.mark.asyncio
async def test_client_credentials_sends_every_listed_resource():
    # First-Party
    from mcpgateway.services.oauth_manager import OAuthManager

    manager = OAuthManager()
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"access_token": "t"})
    response.headers = {"content-type": "application/json"}
    response.text = '{"access_token": "t"}'
    manager._post_token_request = AsyncMock(return_value=response)
    cfg = {**CONFIG, "resource": ["https://a.example.com", "", "https://b.example.com"]}
    await manager.get_client_credentials_token_response(cfg, send_resource=True)
    pairs = manager._post_token_request.call_args.args[1]
    assert [value for key, value in pairs if key == "resource"] == ["https://a.example.com", "https://b.example.com"]


@pytest.mark.asyncio
async def test_default_token_client_uses_the_oauth_settings(monkeypatch):
    """Without an injected client, the token request honors OAUTH_REQUEST_TIMEOUT and OAUTH_MAX_RETRIES."""
    seen = {}

    class _Manager:
        def __init__(self, request_timeout, max_retries):
            seen.update(request_timeout=request_timeout, max_retries=max_retries)

        async def get_client_credentials_token_response(self, *_args, **_kwargs):
            return {"access_token": _jwt("https://agent.example.com"), "expires_in": 300}

    monkeypatch.setattr(a2a_oauth, "OAuthManager", _Manager)
    monkeypatch.setattr(a2a_oauth.settings, "oauth_request_timeout", 7)
    monkeypatch.setattr(a2a_oauth.settings, "oauth_max_retries", 5)
    await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, CONFIG)
    assert seen == {"request_timeout": 7, "max_retries": 5}


@pytest.mark.asyncio
async def test_blocked_token_is_not_requested_again_inside_the_negative_window():
    """A token that fails claim validation costs one IdP request for the window, not one per call."""
    bad = _manager(_jwt("https://wrong.example.com"))
    cfg = {**CONFIG, "resource": "https://api.example.com"}
    for _ in range(3):
        with pytest.raises(A2AOAuthError, match="audience"):
            await resolve_a2a_oauth_headers("a1", "agent", ENDPOINT, cfg, oauth_manager=bad)
    assert bad.get_client_credentials_token_response.await_count == 1


def test_forget_failures_drops_only_that_agent():
    a2a_oauth._remember_failure("a1", "f", "boom")
    a2a_oauth._remember_failure("a10", "f", "boom")
    a2a_oauth.forget_a2a_oauth_failures("a1")
    assert list(a2a_oauth._recent_failures) == ["a10:f"]
