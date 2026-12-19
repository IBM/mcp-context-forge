# -*- coding: utf-8 -*-
"""Location: ./tests/security/test_outbound_dns_pinning.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for outbound DNS pinning on SSRF-sensitive paths.
"""

# Standard
import asyncio
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import pathlib
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

# Third-Party
import httpx
import httpx2
import pytest

# First-Party
from mcpgateway.common.validators import SecurityValidator


@pytest.fixture
def fake_resolver(monkeypatch):
    """Force the pinning validator to return a chosen address list.

    Args:
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        Callable that installs the chosen address list.
    """

    def _install(addresses):
        async def _resolve(_cls, _hostname, _field_name, _timeout):
            return list(addresses)

        monkeypatch.setattr(
            SecurityValidator,
            "_resolve_hostname_for_connection_pinning",
            classmethod(_resolve),
        )

    return _install


async def test_validator_returns_punycode_hostname(fake_resolver):
    fake_resolver(["93.184.216.34"])

    result = await SecurityValidator.validate_url_for_connection_pinning("https://ünicode.com/mcp", "Gateway URL")

    assert result["hostname"] == "xn--nicode-2ya.com"
    assert result["original_authority"] == "xn--nicode-2ya.com"


async def test_validator_rejects_userinfo_in_url(fake_resolver):
    fake_resolver(["93.184.216.34"])

    with pytest.raises(ValueError, match="credentials"):
        await SecurityValidator.validate_url_for_connection_pinning("https://user:secret@example.com:8443/mcp", "Gateway URL")  # pragma: allowlist secret


async def test_validator_authority_includes_port_without_userinfo(fake_resolver):
    fake_resolver(["93.184.216.34"])

    result = await SecurityValidator.validate_url_for_connection_pinning("https://example.com:8443/mcp", "Gateway URL")

    assert result["original_authority"] == "example.com:8443"
    assert "@" not in result["original_authority"]


async def test_validator_returns_every_validated_address(fake_resolver):
    fake_resolver(["93.184.216.34", "93.184.216.35"])

    result = await SecurityValidator.validate_url_for_connection_pinning("https://example.com/mcp", "Gateway URL")

    assert result["resolved_ips"] == ["93.184.216.34", "93.184.216.35"]
    assert result["resolved_ip"] == "93.184.216.34"


async def test_validator_pins_ipv6_literal_with_bracketed_host_header():
    """An IPv6 literal has no hostname to resolve, so it never reaches ``fake_resolver``.

    ``hostname`` must stay unbracketed (it feeds TLS SNI and is compared against httpx's
    unbracketed ``request.url.raw_host``); ``original_authority`` must carry brackets, since
    that value becomes the outbound ``Host`` header and RFC 3986 requires brackets there.
    """
    result = await SecurityValidator.validate_url_for_connection_pinning("https://[2001:db8::1]:8443/mcp", "Gateway URL")

    assert result["hostname"] == "2001:db8::1"
    assert result["original_authority"] == "[2001:db8::1]:8443"
    assert result["resolved_ips"] == ["2001:db8::1"]


@pytest.mark.parametrize("blocked_ipv6", ["fd00::1", "fe80::1", "169.254.169.254"])
async def test_resolve_pinned_target_blocks_ipv6_literal_in_blocked_range(blocked_ipv6):
    """An IPv6 literal skips DNS, but the SSRF check on the literal address itself must
    still run — this is the test that stops the IPv6-literal carve-out in
    ``validate_url_for_connection_pinning`` from becoming an SSRF hole. ``fd00::1`` and
    ``fe80::1`` are always-blocked IPv6 metadata/link-local ranges; ``169.254.169.254``
    (IPv4 metadata) is included as a non-regression check on the same code path.
    """
    with pytest.raises(ValueError, match="blocked by SSRF protection"):
        await resolve_pinned_target(f"https://[{blocked_ipv6}]:8080/mcp" if ":" in blocked_ipv6 else f"https://{blocked_ipv6}/mcp", "Gateway URL")


def _raise_gaierror(*_args, **_kwargs):
    """Simulate a hostname that DNS cannot resolve.

    Args:
        *_args: Ignored positional arguments matching ``socket.getaddrinfo``.
        **_kwargs: Ignored keyword arguments matching ``socket.getaddrinfo``.

    Returns:
        Never returns.

    Raises:
        socket.gaierror: Always, to simulate an unresolvable hostname.
    """
    raise socket.gaierror("does-not-resolve.invalid")


async def test_validator_passes_through_when_dns_fails_open():
    with patch("mcpgateway.common.validators.settings") as mock_settings, patch("mcpgateway.common.validators.socket.getaddrinfo", side_effect=_raise_gaierror):
        mock_settings.ssrf_protection_enabled = True
        mock_settings.ssrf_dns_fail_closed = False
        mock_settings.gateway_test_dns_timeout = 5.0
        mock_settings.ssrf_blocked_hosts = []
        mock_settings.validation_allowed_url_schemes = ["http://", "https://"]
        result = await SecurityValidator.validate_url_for_connection_pinning("http://does-not-resolve.invalid/mcp", "Gateway URL")

    assert result["resolved_ips"] == []
    assert result["resolved_ip"] is None


async def test_validator_fails_closed_when_configured():
    with patch("mcpgateway.common.validators.settings") as mock_settings, patch("mcpgateway.common.validators.socket.getaddrinfo", side_effect=_raise_gaierror):
        mock_settings.ssrf_protection_enabled = True
        mock_settings.ssrf_dns_fail_closed = True
        mock_settings.gateway_test_dns_timeout = 5.0
        mock_settings.ssrf_blocked_hosts = []
        with pytest.raises(ValueError):
            await SecurityValidator.validate_url_for_connection_pinning("http://does-not-resolve.invalid/mcp", "Gateway URL")


# First-Party
from mcpgateway.utils.ssrf_pinning import PinnedTarget, resolve_pinned_target, SniPinningTransport


async def test_resolve_pinned_target_returns_validated_address(fake_resolver):
    fake_resolver(["93.184.216.34"])

    target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    assert target.is_pinned is True
    assert target.resolved_ips == ("93.184.216.34",)
    assert target.hostname == "example.com"
    with pytest.warns(DeprecationWarning, match="PinnedTarget.pin"):
        assert target.pin("https://example.com:8443/mcp?x=1") == "https://93.184.216.34:8443/mcp?x=1"
    assert target.extensions == {"sni_hostname": "example.com"}


async def test_apply_headers_forces_clean_authority(fake_resolver):
    fake_resolver(["93.184.216.34"])

    target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    headers = target.apply_headers({"host": "evil.test", "X-Keep": "1"})

    assert headers == {"X-Keep": "1", "Host": "example.com"}


@pytest.mark.parametrize("unsafe_authority", ["example.com\r\nX-Injected: 1", "example.com\nX-Injected: 1", "user@example.com"])
def test_apply_headers_refuses_an_unsafe_authority(unsafe_authority):
    target = PinnedTarget(validated_url="https://example.com/mcp", hostname="example.com", original_authority=unsafe_authority, resolved_ips=("93.184.216.34",))

    with pytest.raises(ValueError, match="unsafe authority"):
        target.apply_headers({"X-Keep": "1"})


async def test_resolve_pinned_target_blocks_metadata_address(fake_resolver):
    fake_resolver(["169.254.169.254"])

    with pytest.raises(ValueError):
        await resolve_pinned_target("https://rebind.example/mcp", "Gateway URL")


async def test_no_pinning_when_protection_disabled(fake_resolver):
    fake_resolver(["93.184.216.34"])

    with patch("mcpgateway.utils.ssrf_pinning.settings") as mock_settings:
        mock_settings.ssrf_protection_enabled = False
        target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    assert target.is_pinned is False
    with pytest.warns(DeprecationWarning, match="PinnedTarget.pin"):
        assert target.pin("https://example.com/mcp") == "https://example.com/mcp"
    assert target.extensions == {}
    assert target.apply_headers({"X-Keep": "1"}) == {"X-Keep": "1"}


@pytest.mark.parametrize(
    ("url", "match"),
    [
        ("file:///etc/passwd", "must start with one of"),
        ("https://example.com/<script>alert(1)</script>", "HTML tags"),
    ],
)
async def test_protection_disabled_still_validates_the_url(url, match):
    """Skipping the PIN must never skip the VALIDATION.

    With ``SSRF_PROTECTION_ENABLED=false``, ``resolve_pinned_target`` still runs
    ``SecurityValidator``'s scheme allowlist and XSS checks; only DNS-based SSRF
    checks and address pinning are skipped.
    """
    with patch("mcpgateway.utils.ssrf_pinning.settings") as mock_settings:
        mock_settings.ssrf_protection_enabled = False
        with pytest.raises(ValueError, match=match):
            await resolve_pinned_target(url, "Gateway URL")


async def test_protection_disabled_still_returns_an_unpinned_target_for_a_safe_url():
    with patch("mcpgateway.utils.ssrf_pinning.settings") as mock_settings:
        mock_settings.ssrf_protection_enabled = False
        target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    assert target.is_pinned is False
    assert target.validated_url == "https://example.com/mcp"


async def test_no_pinning_when_egress_proxy_configured(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")

    target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    assert target.is_pinned is False


@pytest.fixture
def clean_proxy_env(monkeypatch):
    """Remove every proxy variable so each test sets only the ones it needs.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
    """
    for name in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("proxy_var", "url", "pinned"),
    [
        # httpx sends an https:// request direct when only HTTP_PROXY is set, so it must stay pinned.
        ("HTTP_PROXY", "https://example.com/mcp", True),
        ("HTTPS_PROXY", "http://example.com/mcp", True),
        ("HTTP_PROXY", "http://example.com/mcp", False),
        ("HTTPS_PROXY", "https://example.com/mcp", False),
        ("ALL_PROXY", "https://example.com/mcp", False),
        ("ALL_PROXY", "http://example.com/mcp", False),
    ],
)
@pytest.mark.usefixtures("clean_proxy_env")
async def test_egress_proxy_only_skips_pinning_for_its_own_scheme(fake_resolver, monkeypatch, proxy_var, url, pinned):
    fake_resolver(["93.184.216.34"])
    monkeypatch.setenv(proxy_var, "http://proxy.internal:3128")

    target = await resolve_pinned_target(url, "Gateway URL")

    assert target.is_pinned is pinned


@pytest.mark.parametrize(
    ("no_proxy", "pinned"),
    [
        ("*", True),
        ("example.com", True),
        (".example.com", True),
        ("other.test, api.example.com", True),
        ("other.test", False),
        ("ample.com", False),
    ],
)
@pytest.mark.usefixtures("clean_proxy_env")
async def test_no_proxy_exemption_keeps_pinning(fake_resolver, monkeypatch, no_proxy, pinned):
    """A host that NO_PROXY exempts is dialled directly, so it must stay pinned."""
    fake_resolver(["93.184.216.34"])
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", no_proxy)

    target = await resolve_pinned_target("https://api.example.com/mcp", "Gateway URL")

    assert target.is_pinned is pinned


async def test_client_kwargs_keeps_env_proxies_when_unpinned():
    target = PinnedTarget(validated_url="https://example.com/mcp", hostname="example.com", original_authority="example.com", resolved_ips=())

    kwargs = target.client_kwargs(verify=True)

    assert kwargs == {"verify": True}
    assert "transport" not in kwargs


async def test_client_kwargs_supplies_transport_when_pinned():
    target = PinnedTarget(validated_url="https://example.com/mcp", hostname="example.com", original_authority="example.com", resolved_ips=("93.184.216.34",))

    kwargs = target.client_kwargs(verify=True)

    assert isinstance(kwargs["transport"], SniPinningTransport)
    assert "verify" not in kwargs
    await kwargs["transport"].aclose()


async def test_transport_dials_pinned_host_and_keeps_identity(monkeypatch):
    seen = {}

    async def _capture(_self, request):
        seen["dialled_host"] = request.url.host
        seen["sni"] = request.extensions.get("sni_hostname")
        seen["host_header"] = request.headers.get("Host")
        return httpx2.Response(200)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _capture)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34"])

    await transport.handle_async_request(httpx2.Request("GET", "https://example.com/mcp"))

    assert seen == {"dialled_host": "93.184.216.34", "sni": "example.com", "host_header": "example.com"}


async def test_transport_falls_back_to_the_next_address(monkeypatch):
    dialled = []

    async def _capture(_self, request):
        dialled.append(request.url.host)
        if request.url.host == "93.184.216.34":
            raise httpx2.ConnectError("no route", request=request)
        return httpx2.Response(200)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _capture)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34", "93.184.216.35"])

    response = await transport.handle_async_request(httpx2.Request("GET", "https://example.com/mcp"))

    assert response.status_code == 200
    assert dialled == ["93.184.216.34", "93.184.216.35"]


async def test_transport_refuses_an_unvalidated_host():
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34"])

    with pytest.raises(httpx2.UnsupportedProtocol):
        await transport.handle_async_request(httpx2.Request("GET", "https://evil.test/mcp"))


@pytest.mark.parametrize("error_type", [httpx2.ConnectError, httpx2.ConnectTimeout])
async def test_transport_raises_the_last_error_when_every_address_fails(monkeypatch, error_type):
    dialled = []

    async def _fail(_self, request):
        dialled.append(request.url.host)
        raise error_type(f"no route to {request.url.host}", request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _fail)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34", "93.184.216.35"])
    request = httpx2.Request("GET", "https://example.com/mcp")

    with pytest.raises(error_type, match="93.184.216.35"):
        await transport.handle_async_request(request)

    assert dialled == ["93.184.216.34", "93.184.216.35"]
    assert request.url.host == "example.com"


# First-Party
from mcpgateway.services.gateway_service import GatewayConnectionError, GatewayService


def _refuse_to_dial(*_args, **_kwargs):
    """Fail loudly if a connector dials a blocked target.

    Raises:
        AssertionError: Always.
    """
    raise AssertionError("connector must not dial a blocked target")


@pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
async def test_gateway_connectors_pin_the_validated_address(fake_resolver, monkeypatch, connector):
    fake_resolver(["93.184.216.34"])
    captured = {}

    def _capture_factory(*_args, **kwargs):
        captured["factory"] = kwargs["httpx_client_factory"]
        raise RuntimeError("stop after the client factory is built")

    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", _capture_factory)
    service = GatewayService()

    try:
        with pytest.raises(Exception):
            await getattr(service, connector)("https://example.com/mcp")

        client = captured["factory"](headers={}, timeout=None, auth=None)
        try:
            assert isinstance(client._transport, SniPinningTransport)
            assert client._transport._pinned_hosts == ("93.184.216.34",)
            assert client._transport._sni_hostname == "example.com"
        finally:
            await client.aclose()
    finally:
        await service._http_client.aclose()


@pytest.mark.parametrize("connector", ["connect_to_sse_server", "connect_to_streamablehttp_server", "_connect_to_sse_server_without_validation"])
async def test_gateway_connectors_refuse_a_rebound_address(fake_resolver, monkeypatch, connector):
    fake_resolver(["169.254.169.254"])
    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", _refuse_to_dial)
    service = GatewayService()

    try:
        with pytest.raises(GatewayConnectionError, match="blocked by URL policy"):
            await getattr(service, connector)("https://rebind.example/mcp")
    finally:
        await service._http_client.aclose()


async def _noop_async(*_args, **_kwargs):
    """Swallow a health-check side effect in tests.

    Returns:
        None: Always.
    """
    return None


def _health_check_gateway(url: str, transport: str):
    """Build the gateway stand-in that a health check reads.

    Args:
        url: Gateway URL under test.
        transport: Gateway transport, "SSE" or "streamablehttp".

    Returns:
        SimpleNamespace: A gateway stand-in.
    """
    return SimpleNamespace(
        id="gw-1",
        name="pinning-test",
        url=url,
        transport=transport,
        enabled=True,
        reachable=True,
        ca_certificate=None,
        ca_certificate_sig=None,
        auth_type=None,
        auth_value=None,
        auth_query_params=None,
        oauth_config=None,
        client_cert=None,
        client_key=None,
        last_refresh_at=None,
        refresh_interval_seconds=None,
    )


def _isolated_client_stub(transport, captured_kwargs):
    """Return a stand-in for get_isolated_http_client that serves a fixed transport.

    Args:
        transport: HTTPX transport that answers every request.
        captured_kwargs: Dict that receives the call's keyword arguments.

    Returns:
        Callable: An async context manager factory.
    """

    @asynccontextmanager
    async def _stub(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        async with httpx.AsyncClient(transport=transport) as client:
            yield client

    return _stub


async def test_health_check_dials_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    seen = {}
    client_kwargs = {}

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200)

    service = GatewayService()
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(_handler), client_kwargs))
    monkeypatch.setattr(service, "_mark_gateway_reachable", _noop_async)
    monkeypatch.setattr(service, "_handle_gateway_failure", _noop_async)

    try:
        await service._check_single_gateway_health(_health_check_gateway("https://example.com/sse", "SSE"))
    finally:
        await service._http_client.aclose()

    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"
    assert seen["sni"] == "example.com"
    assert client_kwargs["follow_redirects"] is False


async def test_health_check_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    failures = []

    async def _record_failure(_gateway, error=None, auth_query_params=None):
        failures.append(error)

    service = GatewayService()
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(lambda _r: httpx.Response(200)), {}))
    monkeypatch.setattr(service, "_handle_gateway_failure", _record_failure)
    monkeypatch.setattr(service, "_mark_gateway_reachable", _noop_async)

    try:
        await service._check_single_gateway_health(_health_check_gateway("https://rebind.example/sse", "SSE"))
    finally:
        await service._http_client.aclose()

    assert failures, "a blocked health-check target must mark the gateway unhealthy"


async def test_streamablehttp_health_check_dials_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    captured = {}

    @asynccontextmanager
    async def _capture_proxy_client(*_args, **kwargs):
        captured["factory"] = kwargs["httpx_client_factory"]
        yield None

    service = GatewayService()
    monkeypatch.setattr("mcpgateway.services.gateway_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(lambda _r: httpx.Response(200)), {}))
    monkeypatch.setattr("mcpgateway.services.gateway_service.mcp_proxy_client", _capture_proxy_client)
    monkeypatch.setattr(service, "_mark_gateway_reachable", _noop_async)
    monkeypatch.setattr(service, "_handle_gateway_failure", _noop_async)

    try:
        await service._check_single_gateway_health(_health_check_gateway("https://example.com/mcp", "streamablehttp"))
    finally:
        await service._http_client.aclose()

    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._sni_hostname == "example.com"
        assert client._transport._pinned_hosts == ("93.184.216.34",)
        assert client.follow_redirects is False
    finally:
        await client.aclose()


# First-Party
from mcpgateway.db import LLMProviderType
from mcpgateway.llm_schemas import ChatCompletionRequest
from mcpgateway.services.llm_proxy_service import LLMProxyRequestError, LLMProxyService


def _llm_provider_and_model(api_base="https://example.com/v1"):
    """Build the provider and model stand-ins an OpenAI-compatible request needs.

    Args:
        api_base: Provider base URL to pin against.

    Returns:
        tuple: A provider stand-in and a model stand-in.
    """
    provider = SimpleNamespace(
        id="p-1",
        name="pinning-test",
        provider_type=LLMProviderType.OPENAI,
        api_base=api_base,
        api_key=None,
        default_temperature=None,
        default_max_tokens=None,
    )
    model = SimpleNamespace(id="m-1", model_id="gpt-test")
    return provider, model


def _llm_service_with(handler, monkeypatch, api_base="https://example.com/v1"):
    """Build an LLM proxy service whose isolated client answers through a mock transport.

    Args:
        handler: Callable that answers each request.
        monkeypatch: Pytest monkeypatch fixture.
        api_base: Provider base URL to pin against.

    Returns:
        LLMProxyService: Service wired to the mock transport via get_isolated_http_client.
    """
    service = LLMProxyService()
    service._client = httpx.AsyncClient()
    monkeypatch.setattr("mcpgateway.services.llm_proxy_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(handler), {}))
    provider, model = _llm_provider_and_model(api_base)
    monkeypatch.setattr(service, "_resolve_model", lambda _db, _name: (provider, model))
    return service


def _chat_request():
    """Build the minimal chat completion request used by the pinning tests.

    Returns:
        ChatCompletionRequest: A one-message request.
    """
    return ChatCompletionRequest(model="gpt-test", messages=[{"role": "user", "content": "hi"}])


async def test_llm_proxy_posts_to_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    seen = {}

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "gpt-test", "choices": [], "usage": {}})

    service = _llm_service_with(_handler, monkeypatch)

    try:
        await service.chat_completion(None, _chat_request())
    except Exception:  # noqa: BLE001 - the stub response shape is not the subject of this test
        pass
    finally:
        await service._client.aclose()

    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"
    assert seen["sni"] == "example.com"


async def test_llm_proxy_streams_from_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    seen = {}

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        return httpx.Response(200, text="data: [DONE]\n\n")

    service = _llm_service_with(_handler, monkeypatch)

    try:
        async for _chunk in service.chat_completion_stream(None, _chat_request()):
            break
    finally:
        await service._client.aclose()

    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"


async def test_llm_proxy_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    service = _llm_service_with(lambda _r: httpx.Response(200, json={}), monkeypatch)

    try:
        with pytest.raises(LLMProxyRequestError):
            await service.chat_completion(None, _chat_request())
    finally:
        await service._client.aclose()


async def test_llm_proxy_uses_an_isolated_client_per_provider(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    clients = []

    payload = {"id": "x", "object": "chat.completion", "created": 0, "model": "gpt-test", "choices": [], "usage": {}}

    @asynccontextmanager
    async def _tracking_isolated_client(*_args, **kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=payload)))
        clients.append((client, kwargs))
        try:
            yield client
        finally:
            await client.aclose()

    monkeypatch.setattr("mcpgateway.services.llm_proxy_service.get_isolated_http_client", _tracking_isolated_client)

    service = LLMProxyService()
    service._client = httpx.AsyncClient()

    try:
        provider_a, model_a = _llm_provider_and_model(api_base="https://provider-a.example/v1")
        monkeypatch.setattr(service, "_resolve_model", lambda _db, _name: (provider_a, model_a))
        await service.chat_completion(None, _chat_request())

        provider_b, model_b = _llm_provider_and_model(api_base="https://provider-b.example/v1")
        monkeypatch.setattr(service, "_resolve_model", lambda _db, _name: (provider_b, model_b))
        await service.chat_completion(None, _chat_request())
    finally:
        await service._client.aclose()

    assert len(clients) == 2, "each provider request must get its own client"
    assert clients[0][0] is not clients[1][0]
    assert clients[0][1].get("follow_redirects") is False, "redirect refusal must be preserved"
    assert clients[1][1].get("follow_redirects") is False, "redirect refusal must be preserved"


async def test_llm_proxy_stream_uses_an_isolated_client(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    clients = []

    @asynccontextmanager
    async def _tracking_isolated_client(*_args, **kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="data: [DONE]\n\n")))
        clients.append((client, kwargs))
        try:
            yield client
        finally:
            await client.aclose()

    monkeypatch.setattr("mcpgateway.services.llm_proxy_service.get_isolated_http_client", _tracking_isolated_client)

    service = LLMProxyService()
    service._client = httpx.AsyncClient()
    provider, model = _llm_provider_and_model()
    monkeypatch.setattr(service, "_resolve_model", lambda _db, _name: (provider, model))

    try:
        async for _chunk in service.chat_completion_stream(None, _chat_request()):
            break
    finally:
        await service._client.aclose()

    assert len(clients) == 1, "the streaming request must use an isolated client that stays open for the body"
    assert clients[0][1].get("follow_redirects") is False, "redirect refusal must be preserved"


# First-Party
from mcpgateway.services.oauth_manager import OAuthError, OAuthManager


async def test_oauth_token_post_uses_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    seen = {}

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        return httpx.Response(200, json={"access_token": "t"})

    manager = OAuthManager()
    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(_handler), {}))

    await manager._post_token_request("https://example.com/token", {"grant_type": "client_credentials"})

    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"


async def test_oauth_token_post_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    manager = OAuthManager()
    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(lambda _r: httpx.Response(200, json={})), {}))

    with pytest.raises(OAuthError):
        await manager._post_token_request("https://rebind.example/token", {"grant_type": "client_credentials"})


async def test_oauth_token_post_uses_an_isolated_client(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    clients = []

    @asynccontextmanager
    async def _tracking_isolated_client(*_args, **kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"access_token": "t"})))
        clients.append((client, kwargs))
        try:
            yield client
        finally:
            await client.aclose()

    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_isolated_http_client", _tracking_isolated_client)
    manager = OAuthManager()

    await manager._post_token_request("https://a.example/token", {"grant_type": "client_credentials"})
    await manager._post_token_request("https://b.example/token", {"grant_type": "client_credentials"})

    assert len(clients) == 2, "each token request must get its own client"
    assert clients[0][0] is not clients[1][0]
    assert clients[0][1].get("follow_redirects") is False, "redirect refusal must be preserved"
    assert clients[1][1].get("follow_redirects") is False, "redirect refusal must be preserved"


async def test_oauth_token_post_with_custom_ca_uses_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    custom_ctx = ssl.create_default_context()
    seen = {}
    real_async_client = httpx.AsyncClient

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        seen["sni"] = request.extensions.get("sni_hostname")
        return httpx.Response(200, json={"access_token": "t"})

    def _custom_ca_client(*_args, **kwargs):
        seen["verify"] = kwargs.get("verify")
        return real_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr("mcpgateway.services.oauth_manager.get_cached_ssl_context", lambda *_a, **_k: custom_ctx)
    monkeypatch.setattr(httpx, "AsyncClient", _custom_ca_client)

    await OAuthManager()._post_token_request("https://example.com/token", {"grant_type": "client_credentials"}, ca_certificate="ca-pem")

    assert seen["verify"] is custom_ctx
    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"
    assert seen["sni"] == "example.com"


# First-Party
from mcpgateway.services.a2a_service import A2AAgentError, A2AAgentService


def _uaid_for(native_id: str) -> str:
    """Build a minimal `aid`-method UAID that routes to the given endpoint.

    Args:
        native_id: Hostname to place in the UAID's `nativeId` component.

    Returns:
        str: A UAID string with `proto=a2a` and the given `nativeId`.
    """
    return f"uaid:aid:9BjK3mP7xQv;uid=0;registry=cf;proto=a2a;nativeId={native_id}"


async def test_uaid_cross_gateway_call_uses_the_pinned_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    seen = {}

    def _handler(request):
        seen["dialled_host"] = request.url.host
        seen["host_header"] = request.headers.get("Host")
        return httpx.Response(200, json={"result": "ok"})

    monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(_handler), {}))
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

    service = A2AAgentService()
    result = await service._invoke_remote_agent(_uaid_for("example.com"), {})

    assert result == {"result": "ok"}
    assert seen["dialled_host"] == "93.184.216.34"
    assert seen["host_header"] == "example.com"


async def test_uaid_cross_gateway_call_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    calls = []

    def _handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"result": "ok"})

    monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", _isolated_client_stub(httpx.MockTransport(_handler), {}))
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["example.com"])

    service = A2AAgentService()
    with pytest.raises(A2AAgentError, match="blocked by URL policy"):
        await service._invoke_remote_agent(_uaid_for("example.com"), {})

    assert calls == [], "a blocked cross-gateway target must never be dialled"


async def test_uaid_cross_gateway_call_uses_an_isolated_client(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    clients = []

    @asynccontextmanager
    async def _tracking_isolated_client(*_args, **kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"result": "ok"})))
        clients.append((client, kwargs))
        try:
            yield client
        finally:
            await client.aclose()

    monkeypatch.setattr("mcpgateway.services.a2a_service.get_isolated_http_client", _tracking_isolated_client)
    monkeypatch.setattr("mcpgateway.services.a2a_service.settings.uaid_allowed_domains", ["a.example", "b.example"])

    service = A2AAgentService()
    await service._invoke_remote_agent(_uaid_for("a.example"), {})
    await service._invoke_remote_agent(_uaid_for("b.example"), {})

    assert len(clients) == 2, "each cross-gateway call must get its own client"
    assert clients[0][0] is not clients[1][0]
    assert clients[0][1].get("follow_redirects") is False, "redirect refusal must be preserved"


# First-Party
from mcpgateway.cache.tool_lookup_cache import tool_lookup_cache
from mcpgateway.services.tool_service import ToolInvocationError, ToolService
from tests.unit.mcpgateway.services.test_tool_service import mock_gateway, mock_tool  # noqa: F401 - fixture re-export


@pytest.fixture(autouse=True)
def _reset_tool_lookup_cache():
    """Clear the process-wide tool lookup cache so MCP-arm tests below don't see a prior test's entry.

    Yields:
        None: Control returns to the test after the cache is cleared.
    """
    tool_lookup_cache.invalidate_all_local()
    yield
    tool_lookup_cache.invalidate_all_local()


def _capture_client_factory(captured):
    """Return a stand-in for ``sse_client``/``streamablehttp_client`` that captures the httpx client factory.

    Args:
        captured: Dict that receives the captured ``httpx_client_factory`` under "factory".

    Returns:
        Callable: Raises immediately after capturing, before any connection is attempted.
    """

    def _stub(*_args, **kwargs):
        captured["factory"] = kwargs["httpx_client_factory"]
        raise RuntimeError("stop after the client factory is built")

    return _stub


def _direct_proxy_gateway(url: str):
    """Build the direct_proxy gateway stand-in that ``invoke_tool_direct`` reads.

    Args:
        url: Remote MCP gateway URL under test.

    Returns:
        MagicMock: A gateway stand-in in direct_proxy mode.
    """
    gateway = MagicMock()
    gateway.id = "gw-direct-1"
    gateway.name = "direct_gateway"
    gateway.slug = "direct-gateway"
    gateway.url = url
    gateway.gateway_mode = "direct_proxy"
    gateway.auth_type = "bearer"
    gateway.auth_value = {"Authorization": "Bearer remote-token"}
    gateway.passthrough_headers = None
    gateway.visibility = "public"
    gateway.team_id = None
    gateway.owner_email = None
    return gateway


def _direct_proxy_db_session(gateway):
    """Build a ``fresh_db_session`` stand-in for invoke_tool_direct's two sequential lookups.

    Args:
        gateway: Gateway stand-in returned by the first lookup; the tool lookup returns None.

    Returns:
        Callable: A zero-argument context manager factory, matching ``fresh_db_session``'s shape.
    """

    @contextmanager
    def _session():
        mock_db = MagicMock()
        gateway_result = MagicMock()
        gateway_result.scalar_one_or_none.return_value = gateway
        tool_result = MagicMock()
        tool_result.scalar_one_or_none.return_value = None
        mock_db.execute.side_effect = [gateway_result, tool_result]
        yield mock_db

    return _session


async def test_tool_invoke_direct_pins_the_validated_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    gateway = _direct_proxy_gateway("http://remote-mcp:8080/mcp")
    captured = {}

    service = ToolService()
    service._http_client = AsyncMock()

    monkeypatch.setattr("mcpgateway.services.tool_service.fresh_db_session", _direct_proxy_db_session(gateway))
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.mcpgateway_direct_proxy_enabled", True)
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.mcpgateway_direct_proxy_timeout", 30)
    monkeypatch.setattr("mcpgateway.services.tool_service.check_gateway_access", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.services.tool_service.build_gateway_auth_headers", lambda _gw: {"Authorization": "Bearer remote-token"})
    monkeypatch.setattr("mcpgateway.services.tool_service.mcp_proxy_client", _capture_client_factory(captured))

    result = await service.invoke_tool_direct(gateway_id="gw-direct-1", name="remote_tool", arguments={"key": "value"}, user_email="user@example.com", token_teams=["team-1"])

    assert result.is_error is True, "the capture stub stops the call, which surfaces as an MCP error result"
    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pinned_hosts == ("93.184.216.34",)
        assert client._transport._sni_hostname == "remote-mcp"
    finally:
        await client.aclose()


async def test_tool_invoke_direct_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    gateway = _direct_proxy_gateway("http://remote-mcp:8080/mcp")

    service = ToolService()
    service._http_client = AsyncMock()

    monkeypatch.setattr("mcpgateway.services.tool_service.fresh_db_session", _direct_proxy_db_session(gateway))
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.mcpgateway_direct_proxy_enabled", True)
    monkeypatch.setattr("mcpgateway.services.tool_service.settings.mcpgateway_direct_proxy_timeout", 30)
    monkeypatch.setattr("mcpgateway.services.tool_service.check_gateway_access", AsyncMock(return_value=True))
    monkeypatch.setattr("mcpgateway.services.tool_service.build_gateway_auth_headers", lambda _gw: {"Authorization": "Bearer remote-token"})
    dial_attempts = []
    monkeypatch.setattr("mcpgateway.services.tool_service.mcp_proxy_client", lambda *a, **k: dial_attempts.append(a) or _refuse_to_dial())

    result = await service.invoke_tool_direct(gateway_id="gw-direct-1", name="remote_tool", arguments={"key": "value"}, user_email="user@example.com", token_teams=["team-1"])

    # invoke_tool_direct returns runtime failures as an MCP error result, which would also absorb
    # the AssertionError from _refuse_to_dial, so assert directly that no dial was attempted.
    assert dial_attempts == []
    assert result.is_error is True
    assert "Outbound URL blocked by URL policy" in result.content[0].text


def _mcp_gateway(url: str, transport: str) -> SimpleNamespace:
    """Build the gateway stand-in ``invoke_tool``'s MCP arm reads.

    Args:
        url: Remote MCP server URL under test.
        transport: Gateway transport, "SSE" or "STREAMABLEHTTP".

    Returns:
        SimpleNamespace: A gateway stand-in.
    """
    return SimpleNamespace(
        id="42",
        name="test_gateway",
        description=None,
        slug="test-gateway",
        url=url,
        enabled=True,
        deprecated=False,
        reachable=True,
        auth_type="bearer",
        auth_value="Bearer abc123",
        capabilities={"prompts": {"listChanged": True}, "resources": {"listChanged": True}, "tools": {"listChanged": True}},
        transport=transport,
        passthrough_headers=[],
        team_id=None,
        owner_email=None,
        visibility="public",
        tags=[],
        gateway_mode="cache",
        client_cert=None,
        client_key=None,
        ca_certificate=None,
        ca_certificate_sig=None,
    )


def _wire_mcp_tool(tool, gateway, request_type):
    """Configure a shared ``mock_tool`` stand-in for an MCP call routed through ``gateway``.

    Args:
        tool: The ``mock_tool`` fixture instance to configure.
        gateway: The gateway stand-in the tool routes through.
        request_type: The tool's MCP request type, "SSE" or "StreamableHTTP".

    Returns:
        The configured tool stand-in (same object as ``tool``).
    """
    tool.integration_type = "MCP"
    tool.request_type = request_type
    tool.jsonpath_filter = ""
    tool.auth_type = None
    tool.auth_value = None
    tool.original_name = "dummy_tool"
    tool.headers = {}
    tool.name = "test-gateway-dummy-tool"
    tool.gateway_slug = "test-gateway"
    tool.gateway_id = gateway.id
    # `_resolve_tool_for_invocation` reads `tool.gateway` directly (no second DB query) to
    # build `gateway_payload`, so the gateway stand-in must be wired through this attribute.
    tool.gateway = gateway
    return tool


def _mcp_db_execute(tool, gateway):
    """Build a ``db.execute`` side effect answering invoke_tool's three sequential MCP lookups.

    Args:
        tool: The tool row returned by the first lookup.
        gateway: The gateway row returned by the second and third lookups.

    Returns:
        Callable: A ``Mock(side_effect=...)``-compatible function.
    """
    returns = [tool, gateway, gateway]

    def _execute(*_args, **_kwargs):
        value = returns.pop(0) if returns else None
        result = Mock()
        result.scalar_one_or_none.return_value = value
        result.scalars.return_value = result
        result.all.return_value = [] if value is None else [value]
        return result

    return _execute


@pytest.mark.parametrize(
    ("tool_request_type", "gateway_transport"),
    [
        ("SSE", "SSE"),
        ("StreamableHTTP", "STREAMABLEHTTP"),
    ],
)
async def test_tool_invoke_mcp_pins_the_validated_address(fake_resolver, monkeypatch, mock_tool, test_db, tool_request_type, gateway_transport):  # noqa: F811 - pytest fixture re-export
    fake_resolver(["93.184.216.34"])
    gateway = _mcp_gateway("http://fake-mcp:8080/mcp", gateway_transport)
    tool = _wire_mcp_tool(mock_tool, gateway, tool_request_type)
    test_db.execute = Mock(side_effect=_mcp_db_execute(tool, gateway))

    service = ToolService()
    service._http_client = AsyncMock()
    captured = {}

    monkeypatch.setattr("mcpgateway.services.tool_service.mcp_proxy_client", _capture_client_factory(captured))
    monkeypatch.setattr("mcpgateway.services.tool_service.decode_auth", lambda *_a, **_k: {"Authorization": "Bearer xyz"})
    monkeypatch.setattr("mcpgateway.services.tool_service.apply_response_filter", lambda data, _filt: data)
    monkeypatch.setattr("mcpgateway.services.tool_service.metrics_buffer", Mock(record_tool_metric=Mock()))

    result = await service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)

    assert result.is_error is True, "the capture stub stops the call, which surfaces as an MCP error result"
    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pinned_hosts == ("93.184.216.34",)
        assert client._transport._sni_hostname == "fake-mcp"
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("tool_request_type", "gateway_transport"),
    [
        ("SSE", "SSE"),
        ("StreamableHTTP", "STREAMABLEHTTP"),
    ],
)
async def test_tool_invoke_mcp_refuses_a_rebound_address(fake_resolver, monkeypatch, mock_tool, test_db, tool_request_type, gateway_transport):  # noqa: F811 - pytest fixture re-export
    fake_resolver(["169.254.169.254"])
    gateway = _mcp_gateway("http://fake-mcp:8080/mcp", gateway_transport)
    tool = _wire_mcp_tool(mock_tool, gateway, tool_request_type)
    test_db.execute = Mock(side_effect=_mcp_db_execute(tool, gateway))

    service = ToolService()
    service._http_client = AsyncMock()

    monkeypatch.setattr("mcpgateway.services.tool_service.mcp_proxy_client", _refuse_to_dial)
    monkeypatch.setattr("mcpgateway.services.tool_service.decode_auth", lambda *_a, **_k: {"Authorization": "Bearer xyz"})
    monkeypatch.setattr("mcpgateway.services.tool_service.metrics_buffer", Mock(record_tool_metric=Mock()))

    with pytest.raises(ToolInvocationError, match="Outbound URL blocked by URL policy"):
        await service.invoke_tool(test_db, "dummy_tool", {"param": "value"}, request_headers=None)


# First-Party
from mcpgateway.services.upstream_session_registry import _default_session_factory, SessionCreateRequest, TransportType
from mcpgateway.utils.ssrf_pinning import wrap_httpx_client_factory as _wrap_httpx_client_factory


def _session_request(url: str, httpx_client_factory=None):
    """Build the request the pooled session factory takes.

    Args:
        url: Upstream URL for the session.
        httpx_client_factory: Optional caller-supplied httpx client factory.

    Returns:
        SessionCreateRequest: A minimal request.
    """
    return SessionCreateRequest(
        url=url,
        transport_type=TransportType.SSE,
        headers={},
        gateway_id="gw-1",
        downstream_session_id="ds-1",
        httpx_client_factory=httpx_client_factory,
        message_handler_factory=None,
        timeout_seconds=5.0,
    )


async def test_pooled_session_pins_the_validated_address(fake_resolver, monkeypatch):
    fake_resolver(["93.184.216.34"])
    captured = {}

    monkeypatch.setattr("mcpgateway.services.upstream_session_registry.sse_client", _capture_client_factory(captured))

    with pytest.raises(Exception):
        await _default_session_factory(_session_request("https://example.com/sse"))

    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pinned_hosts == ("93.184.216.34",)
    finally:
        await client.aclose()


async def test_pooled_session_refuses_a_rebound_address(fake_resolver, monkeypatch):
    fake_resolver(["169.254.169.254"])
    monkeypatch.setattr("mcpgateway.services.upstream_session_registry.sse_client", _refuse_to_dial)

    with pytest.raises(RuntimeError, match="blocked by URL policy"):
        await _default_session_factory(_session_request("https://rebind.example/sse"))


async def test_pooled_session_wraps_caller_httpx_client_factory(fake_resolver, monkeypatch):
    """A caller-supplied httpx_client_factory must be pinned, not replaced — its TLS settings must survive."""
    fake_resolver(["93.184.216.34"])
    marker_ctx = ssl.create_default_context()
    captured = {}

    def _caller_factory(headers=None, timeout=None, auth=None):
        """Stand in for a caller's own factory carrying custom TLS settings.

        Args:
            headers: Unused; matches the HttpxClientFactory signature.
            timeout: Unused; matches the HttpxClientFactory signature.
            auth: Unused; matches the HttpxClientFactory signature.

        Returns:
            httpx.AsyncClient: A client built with a marker SSL context.
        """
        return httpx.AsyncClient(verify=marker_ctx)

    def _capture_factory(*_args, **kwargs):
        captured["factory"] = kwargs["httpx_client_factory"]
        raise RuntimeError("stop after the client factory is built")

    monkeypatch.setattr("mcpgateway.services.upstream_session_registry.sse_client", _capture_factory)

    with pytest.raises(Exception):
        await _default_session_factory(_session_request("https://example.com/sse", httpx_client_factory=_caller_factory))

    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pinned_hosts == ("93.184.216.34",)
        # The caller's own SSL context must survive the wrap, not be silently replaced.
        assert client._transport._pool._ssl_context is marker_ctx
    finally:
        await client.aclose()


async def test_pooled_session_wrap_fails_closed_when_tls_context_missing(fake_resolver, monkeypatch):
    """If the caller's built client carries no discoverable TLS context, refuse to dial rather than fall back to default trust.

    Simulates an httpx/httpcore internals change that renames or removes
    ``_transport._pool._ssl_context``: the wrap must fail closed instead of
    silently downgrading to ``get_default_verify()``, which is ``False`` under
    ``SKIP_SSL_VERIFY=true``.
    """
    fake_resolver(["93.184.216.34"])
    captured = {}

    def _caller_factory(headers=None, timeout=None, auth=None):
        """Stand in for a caller's own factory whose transport exposes no _ssl_context.

        Args:
            headers: Unused; matches the HttpxClientFactory signature.
            timeout: Unused; matches the HttpxClientFactory signature.
            auth: Unused; matches the HttpxClientFactory signature.

        Returns:
            httpx.AsyncClient: A client whose transport pool has no _ssl_context attribute.
        """
        client = httpx.AsyncClient()
        client._transport._pool = object()  # no _ssl_context attribute, unlike the real httpcore pool
        return client

    def _capture_factory(*_args, **kwargs):
        captured["factory"] = kwargs["httpx_client_factory"]
        raise RuntimeError("stop after the client factory is built")

    monkeypatch.setattr("mcpgateway.services.upstream_session_registry.sse_client", _capture_factory)

    with pytest.raises(Exception):
        await _default_session_factory(_session_request("https://example.com/sse", httpx_client_factory=_caller_factory))

    # The real SDK's sse_client was replaced above and never got past building the pinning
    # factory — no transport context was ever entered, so nothing was ever dialled. Calling
    # the captured factory directly, outside that flow, isolates the fail-closed check itself.
    with pytest.raises(RuntimeError, match="TLS context was not found"):
        captured["factory"](headers={}, timeout=None, auth=None)


async def test_wrap_returns_the_caller_client_unchanged_when_unpinned():
    unpinned = PinnedTarget(validated_url="https://example.com/sse", hostname="", original_authority="", resolved_ips=())
    caller_client = httpx2.AsyncClient()
    caller_transport = caller_client._transport

    client = _wrap_httpx_client_factory(unpinned, lambda **_kwargs: caller_client)(headers={}, timeout=None, auth=None)
    try:
        assert client is caller_client
        assert client._transport is caller_transport
    finally:
        await client.aclose()


async def test_wrap_returns_the_caller_client_unchanged_when_its_transport_has_no_pool():
    """A transport with no connection pool never dials the network, so there is nothing to pin."""
    pinned = PinnedTarget(validated_url="https://example.com/sse", hostname="example.com", original_authority="example.com", resolved_ips=("93.184.216.34",))
    in_process_transport = httpx2.MockTransport(lambda _r: httpx2.Response(200))
    caller_client = httpx2.AsyncClient(transport=in_process_transport)

    client = _wrap_httpx_client_factory(pinned, lambda **_kwargs: caller_client)(headers={}, timeout=None, auth=None)
    try:
        assert client is caller_client
        assert client._transport is in_process_transport
    finally:
        await client.aclose()


async def test_transport_restores_the_request_url_after_success(monkeypatch):
    seen = {}

    async def _capture(_self, request):
        seen["dialled_host"] = request.url.host
        return httpx2.Response(200, request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _capture)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34"])
    request = httpx2.Request("GET", "https://example.com/mcp")

    response = await transport.handle_async_request(request)

    assert seen["dialled_host"] == "93.184.216.34", "the bytes must still go to the pinned address"
    assert request.url.host == "example.com", "the request object must not keep the pinned address"
    assert response.request.url.host == "example.com"


async def test_transport_restores_the_request_url_after_fallback(monkeypatch):
    dialled = []

    async def _capture(_self, request):
        dialled.append(request.url.host)
        if request.url.host == "93.184.216.34":
            raise httpx2.ConnectError("no route", request=request)
        return httpx2.Response(200, request=request)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _capture)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34", "93.184.216.35"])
    request = httpx2.Request("GET", "https://example.com/mcp")

    await transport.handle_async_request(request)

    assert dialled == ["93.184.216.34", "93.184.216.35"]
    assert request.url.host == "example.com"


class _MultiChunkAsyncStream(httpx2.AsyncByteStream):
    """A real multi-chunk async byte stream, standing in for a live SSE/streaming body."""

    def __init__(self, chunks: list) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


async def test_transport_restores_the_request_url_while_a_stream_is_still_open(monkeypatch):
    """The `finally` URL restore must not corrupt or block a still-open response stream.

    `request.url` is mutated back to the validated hostname in `finally`, which runs as
    soon as `handle_async_request` returns -- before the caller has necessarily read the
    response body. httpx/httpcore only read `request.url` at connection setup time, inside
    `super().handle_async_request()`, which has already completed by then; the response's
    byte stream is held by httpcore independently of the request object. Restoring the URL
    early must not affect chunks that are still in flight.
    """
    chunks = [b"chunk-one-", b"chunk-two-", b"chunk-three"]
    seen = {}

    async def _capture(_self, request):
        seen["dialled_host"] = request.url.host
        return httpx2.Response(200, request=request, stream=_MultiChunkAsyncStream(chunks))

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _capture)
    transport = SniPinningTransport(sni_hostname="example.com", pinned_hosts=["93.184.216.34"])
    request = httpx2.Request("GET", "https://example.com/mcp")

    response = await transport.handle_async_request(request)

    # The finally block has already restored the URL by the time handle_async_request
    # returns, while the body above is still an unread multi-chunk stream.
    assert seen["dialled_host"] == "93.184.216.34", "the bytes must still go to the pinned address"
    assert request.url.host == "example.com", "the request object must not keep the pinned address"
    assert response.url.host == "example.com", "the response must report the validated hostname, not the pinned address"

    received = [chunk async for chunk in response.aiter_bytes()]

    assert received == chunks, "every chunk must arrive intact and in order after the URL was restored"
    assert request.url.host == "example.com", "reading the still-open stream must not re-pin the request url"


async def test_resolved_ips_retain_every_validated_address(fake_resolver):
    """Every policy-checked address stays a dial target; none is hidden from callers."""
    fake_resolver(["::1", "127.0.0.1"])

    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")

    assert target.resolved_ips == ("::1", "127.0.0.1")


async def test_connect_async_falls_back_to_ipv6_when_ipv4_refuses(fake_resolver):
    """A peer bound to ::1 only is reached after the IPv4 attempt is refused.

    Regression: ``pin()`` dialled ``resolved_ips[0]`` once and gave up, so an IPv6-only peer
    behind a dual-family hostname was unreachable.
    """
    fake_resolver(["127.0.0.1", "::1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    dialled = []

    class _Client:
        async def post(self, url, headers=None, **kwargs):
            dialled.append(url)
            if "127.0.0.1" in url:
                raise httpx.ConnectError("ipv4 refused")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    response = await target.connect_async(_Client(), "POST", "http://localhost:8034/token", data={"grant_type": "x"})

    assert response.status_code == 200
    assert dialled == ["http://127.0.0.1:8034/token", "http://[::1]:8034/token"], "IPv4 first, then the IPv6 fallback"


async def test_connect_async_falls_back_to_ipv4_when_ipv6_refuses(fake_resolver):
    """The reported bug: localhost resolves to ::1 first and the peer listens on IPv4 only."""
    fake_resolver(["::1", "127.0.0.1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    dialled = []

    class _Client:
        async def post(self, url, headers=None, **kwargs):
            dialled.append(url)
            if "[::1]" in url:
                raise httpx.ConnectError("ipv6 refused")
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    response = await target.connect_async(_Client(), "POST", "http://localhost:8034/token")

    assert response.status_code == 200
    assert dialled == ["http://[::1]:8034/token", "http://127.0.0.1:8034/token"]


async def test_connect_async_raises_when_every_address_refuses(fake_resolver):
    """All validated addresses are tried before the connection error surfaces."""
    fake_resolver(["::1", "127.0.0.1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    dialled = []

    class _Client:
        async def post(self, url, headers=None, **kwargs):
            dialled.append(url)
            raise httpx.ConnectError("refused")

    with pytest.raises(httpx.ConnectError):
        await target.connect_async(_Client(), "POST", "http://localhost:8034/token")

    assert len(dialled) == 2, "every validated address must be attempted"


async def test_connect_async_keeps_validated_host_header_on_every_attempt(fake_resolver):
    """Fallback attempts keep the validated authority in Host, never the dialled address."""
    fake_resolver(["127.0.0.1", "::1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    seen = []

    class _Client:
        async def post(self, url, headers=None, **kwargs):
            seen.append(headers.get("Host"))
            if "127.0.0.1" in url:
                raise httpx.ConnectError("ipv4 refused")
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    await target.connect_async(_Client(), "POST", "http://localhost:8034/token")

    assert seen == ["localhost:8034", "localhost:8034"]


async def test_connect_async_without_pinning_passes_through(fake_resolver):
    """An unpinned target sends the original URL and caller headers unchanged."""
    fake_resolver(["93.184.216.34"])
    seen = {}

    class _Client:
        async def get(self, url, headers=None, **kwargs):
            seen["url"] = url
            seen["headers"] = headers
            return httpx.Response(200, json={}, request=httpx.Request("GET", url))

    with patch("mcpgateway.utils.ssrf_pinning.settings") as mock_settings:
        mock_settings.ssrf_protection_enabled = False
        target = await resolve_pinned_target("https://example.com/mcp", "Gateway URL")

    await target.connect_async(_Client(), "GET", "https://example.com/mcp", headers={"X-Keep": "1"})

    assert seen["url"] == "https://example.com/mcp"
    assert seen["headers"] == {"X-Keep": "1"}


async def test_connect_async_passes_sni_hostname_on_every_attempt(fake_resolver):
    """Every pinned attempt must carry sni_hostname so TLS verifies the hostname, not the IP.

    Regression: the helpers dialled the IP literal without the extension, so httpcore used the
    address as the TLS server name and any CA-issued certificate without an IP SAN failed
    verification. MockTransport does no TLS, so this asserts the extension directly.
    """
    fake_resolver(["127.0.0.1", "::1"])
    target = await resolve_pinned_target("https://example.com/token", "OAuth token URL")
    seen = []

    class _Client:
        async def post(self, url, headers=None, extensions=None, **kwargs):
            seen.append((url, (extensions or {}).get("sni_hostname")))
            if "127.0.0.1" in url:
                raise httpx.ConnectError("ipv4 refused")
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    await target.connect_async(_Client(), "POST", "https://example.com/token")

    assert [sni for _url, sni in seen] == ["example.com", "example.com"], "sni_hostname must survive the retry"


async def test_connect_async_does_not_retry_a_tls_failure(fake_resolver):
    """A certificate failure is raised at once; the next address would fail the same way."""
    fake_resolver(["127.0.0.1", "::1"])
    target = await resolve_pinned_target("https://example.com/token", "OAuth token URL")
    attempts = []

    def _tls_error() -> httpx.ConnectError:
        exc = httpx.ConnectError("certificate verify failed")
        exc.__cause__ = ssl.SSLCertVerificationError("IP address mismatch")
        return exc

    class _Client:
        async def post(self, url, headers=None, extensions=None, **kwargs):
            attempts.append(url)
            raise _tls_error()

    with pytest.raises(httpx.ConnectError):
        await target.connect_async(_Client(), "POST", "https://example.com/token")

    assert len(attempts) == 1, "a TLS failure must not be retried against another address"


@pytest.mark.parametrize("streaming", [False, True])
async def test_helpers_reach_a_hostname_only_tls_peer(streaming):
    """Verify a hostname-only certificate while dialing an IP through either helper.

    Args:
        streaming: Whether to use the streaming helper.
    """
    cert_dir = tempfile.mkdtemp()
    cert, key = pathlib.Path(cert_dir, "c.pem"), pathlib.Path(cert_dir, "k.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
        check=True,
        capture_output=True,
    )

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib hook name
            self.send_response(200)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):  # noqa: D102 - silence the access log
            return

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        target = await resolve_pinned_target(f"https://localhost:{port}/token", "OAuth token URL")
        # Pin the validated address to the IPv4 loopback the test server actually binds.
        target = PinnedTarget(validated_url=target.validated_url, hostname=target.hostname, original_authority=target.original_authority, resolved_ips=("127.0.0.1",))

        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=str(cert))) as client:
            if streaming:
                async with target.stream_async(client, "POST", f"https://localhost:{port}/token", data={"a": "b"}) as response:
                    await response.aread()
            else:
                response = await target.connect_async(client, "POST", f"https://localhost:{port}/token", data={"a": "b"})

        assert response.status_code == 200
        assert response.text == "ok"
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(cert_dir, ignore_errors=True)


@pytest.mark.parametrize("addresses", [("127.0.0.1", "::1"), ("::1", "127.0.0.1")])
@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_stream_async_retries_connection_setup(fake_resolver, addresses, error_type):
    """Retry connection setup while preserving the validated Host and TLS hostname."""
    fake_resolver(addresses)
    url = "http://localhost:8034/token"
    target = await resolve_pinned_target(url, "OAuth token URL")
    requests = []

    async def handle(request):
        requests.append(request)
        if len(requests) == 1:
            raise error_type("unreachable", request=request)
        return httpx.Response(200, content=b"ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        async with target.stream_async(client, "POST", url, headers={"host": "untrusted.example", "X-Keep": "1"}, data={"grant_type": "authorization_code"}) as response:
            assert await response.aread() == b"ok"
        assert response.is_closed

    assert [request.url.host for request in requests] == list(addresses)
    assert all(request.headers["host"] == "localhost:8034" for request in requests)
    assert all(request.headers["x-keep"] == "1" for request in requests)
    assert all(request.extensions["sni_hostname"] == "localhost" for request in requests)
    assert all(request.content == b"grant_type=authorization_code" for request in requests)


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_stream_async_raises_final_connection_error(fake_resolver, error_type):
    """Try every validated address and propagate the final connection error."""
    fake_resolver(["::1", "127.0.0.1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    errors = []

    async def handle(request):
        error = error_type("unreachable", request=request)
        errors.append(error)
        raise error

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(error_type) as caught:
            async with target.stream_async(client, "POST", target.validated_url):
                pytest.fail("No address accepts the connection")

    assert len(errors) == 2
    assert caught.value is errors[-1]


async def test_stream_async_does_not_retry_certificate_failure(fake_resolver):
    """Reject certificate verification failure without trying another address."""
    fake_resolver(["93.184.216.34", "93.184.216.35"])
    target = await resolve_pinned_target("https://example.com/token", "OAuth token URL")
    requests = []
    error = httpx.ConnectError("certificate verification failed")
    error.__cause__ = ssl.SSLCertVerificationError("hostname mismatch")

    async def handle(request):
        requests.append(request)
        raise error

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(httpx.ConnectError) as caught:
            async with target.stream_async(client, "POST", target.validated_url):
                pytest.fail("An invalid certificate must reject the connection")

    assert caught.value is error
    assert len(requests) == 1
    assert requests[0].extensions["sni_hostname"] == "example.com"


async def test_stream_async_without_pinning_passes_through():
    """Preserve the logical URL, headers, extensions, and timeout when unpinned."""
    url = "https://example.com/token"
    target = PinnedTarget(validated_url=url, hostname="", original_authority="", resolved_ips=())
    requests = []

    async def handle(request):
        requests.append(request)
        return httpx.Response(200, content=b"ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        async with target.stream_async(client, "POST", url, headers={"X-Keep": "1"}, extensions={"custom": "value"}, timeout=3, content=b"payload") as response:
            assert await response.aread() == b"ok"
        assert response.is_closed

    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == url
    assert request.headers["host"] == "example.com"
    assert request.headers["x-keep"] == "1"
    assert request.extensions["custom"] == "value"
    assert "sni_hostname" not in request.extensions
    assert request.extensions["timeout"]["connect"] == 3
    assert request.content == b"payload"


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
@pytest.mark.parametrize("failure_site", ["caller", "read", "close"])
async def test_stream_async_never_retries_after_headers(fake_resolver, error_type, failure_site):
    """Propagate caller, read, and cleanup errors without replaying the request."""
    fake_resolver(["::1", "127.0.0.1"])
    target = await resolve_pinned_target("http://localhost:8034/token", "OAuth token URL")
    error = error_type("failure after headers")
    requests = []
    closed = []

    class ResponseStream(httpx.AsyncByteStream):
        """Record stream cleanup and inject failures after connection setup."""

        async def __aiter__(self):
            """Yield response bytes or propagate the injected read error."""
            if failure_site == "read":
                raise error
            yield b"ok"

        async def aclose(self):
            """Record cleanup and propagate the injected cleanup error."""
            closed.append(True)
            if failure_site == "close":
                raise error

    async def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=ResponseStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(error_type) as caught:
            async with target.stream_async(client, "POST", target.validated_url) as response:
                if failure_site == "caller":
                    raise error
                await response.aread()

    assert caught.value is error
    assert len(requests) == 1
    assert closed == [True]
    assert response.is_closed


async def test_connect_async_dispatches_methods_without_verb_helpers():
    """Forward methods without dedicated client helpers through client.request()."""
    target = PinnedTarget(validated_url="https://example.com", hostname="", original_authority="", resolved_ips=())
    client = SimpleNamespace(request=AsyncMock(return_value=httpx.Response(200)))

    response = await target.connect_async(client, "OPTIONS", target.validated_url)

    assert response.status_code == 200
    client.request.assert_awaited_once_with("OPTIONS", target.validated_url, headers={})


# First-Party
from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client


@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
async def test_mcp_proxy_client_refuses_a_rebound_address(fake_resolver, monkeypatch, transport):
    """The prompt, resource, listener and relay fallbacks reach this client with no pinning of their own."""
    fake_resolver(["169.254.169.254"])

    def _refuse_to_dial(*_args, **_kwargs):
        raise AssertionError("must not dial a blocked address")

    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.sse_client", _refuse_to_dial)
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.streamable_http_client", _refuse_to_dial)

    with pytest.raises(RuntimeError, match="blocked by URL policy"):
        async with mcp_proxy_client("https://rebind.example/mcp", transport=transport):
            pass


async def test_mcp_proxy_client_sse_pins_the_validated_address(fake_resolver, monkeypatch):
    """The SSE client dials only the address that passed validation."""
    fake_resolver(["93.184.216.34"])
    captured = {}
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.sse_client", _capture_client_factory(captured))

    with pytest.raises(RuntimeError, match="stop after"):
        async with mcp_proxy_client("https://example.com/sse", transport="sse"):
            pass

    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pinned_hosts == ("93.184.216.34",)
    finally:
        await client.aclose()


async def test_mcp_proxy_client_streamable_http_pins_the_validated_address(fake_resolver, monkeypatch):
    """The streamable-http client dials only the address that passed validation."""
    fake_resolver(["93.184.216.34"])
    captured = {}

    def _capture_http_client(*_args, **kwargs):
        captured["client"] = kwargs["http_client"]
        raise RuntimeError("stop after the client is built")

    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.streamable_http_client", _capture_http_client)

    with pytest.raises(RuntimeError, match="stop after"):
        async with mcp_proxy_client("https://example.com/mcp"):
            pass

    assert isinstance(captured["client"]._transport, SniPinningTransport)
    assert captured["client"]._transport._pinned_hosts == ("93.184.216.34",)


async def test_mcp_proxy_client_pins_a_caller_factory_and_keeps_its_tls_context(fake_resolver, monkeypatch):
    """Pinning a caller's factory swaps the transport and keeps the caller's TLS context."""
    fake_resolver(["93.184.216.34"])
    marker_ctx = ssl.create_default_context()
    captured = {}
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.sse_client", _capture_client_factory(captured))

    with pytest.raises(RuntimeError, match="stop after"):
        async with mcp_proxy_client("https://example.com/sse", transport="sse", httpx_client_factory=lambda headers=None, timeout=None, auth=None: httpx2.AsyncClient(verify=marker_ctx)):
            pass

    client = captured["factory"](headers={}, timeout=None, auth=None)
    try:
        assert isinstance(client._transport, SniPinningTransport)
        assert client._transport._pool._ssl_context is marker_ctx
    finally:
        await client.aclose()


async def test_listener_and_relay_refuse_a_rebound_address(fake_resolver, monkeypatch):
    """The listener and relay streams never dial a hostname that now resolves to a blocked address."""
    # First-Party
    from mcpgateway.services.modern_listener_service import _GatewaySnapshot, ModernListenerService
    from mcpgateway.services.resource_subscription_relay import ResourceSubscriptionRelay, UpstreamResourceTarget

    fake_resolver(["169.254.169.254"])
    dial = Mock()
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.sse_client", dial)
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.streamable_http_client", dial)
    # The reconnect backoff is only reached after the connection attempt failed; cancel there.
    monkeypatch.setattr(ModernListenerService, "_backoff_with_jitter", staticmethod(Mock(side_effect=asyncio.CancelledError)))

    with pytest.raises(asyncio.CancelledError):
        await ResourceSubscriptionRelay()._relay_forever(UpstreamResourceTarget(gateway_id="gw-1", url="https://rebind.example/mcp", uri="test://note"))
    with pytest.raises(asyncio.CancelledError):
        await ModernListenerService(MagicMock())._listen_forever(_GatewaySnapshot(id="gw-1", name="gw", url="https://rebind.example/mcp"))

    dial.assert_not_called()


@pytest.mark.parametrize("transport", ["streamable_http", "sse"])
async def test_prompt_fallback_refuses_a_rebound_address(fake_resolver, monkeypatch, transport):
    """A prompt fetched with no downstream session reaches the gateway through mcp_proxy_client()."""
    # First-Party
    from mcpgateway.services.prompt_service import PromptError, PromptService

    fake_resolver(["169.254.169.254"])
    dial = Mock()
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.sse_client", dial)
    monkeypatch.setattr("mcpgateway.utils.mcp_proxy_client.streamable_http_client", dial)
    gateway = MagicMock(id="gw-1", url="https://rebind.example/mcp", transport=transport, auth_type=None, auth_query_params=None)
    prompt = SimpleNamespace(gateway_id="gw-1", gateway=gateway, original_name="p", name="p", description="d")

    with pytest.raises(PromptError, match="blocked by URL policy"):
        await PromptService()._fetch_gateway_prompt_result(prompt, None)

    dial.assert_not_called()
