# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_forwarded_allow_ips.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for FORWARDED_ALLOW_IPS: forwarded client headers are honored only from configured proxies.
"""

# Third-Party
from fastapi import FastAPI
from pydantic import ValidationError
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

# First-Party
from mcpgateway.config import Settings, settings
from mcpgateway.middleware.forwarded_host import ForwardedOriginMiddleware
from mcpgateway.middleware.header_size_middleware import HeaderSizeMiddleware
from mcpgateway.middleware.rate_limit_middleware import RateLimitMiddleware
from mcpgateway.middleware.request_logging_middleware import RequestLoggingMiddleware
from mcpgateway.middleware.security_headers import SecurityHeadersMiddleware
from mcpgateway.middleware.token_scoping import token_scoping_middleware, TokenScopingMiddleware

UNTRUSTED_PEER = "192.0.2.10"
SPOOFED_IP = "198.51.100.7"


def _client(trusted_hosts: str, peer: str = UNTRUSTED_PEER) -> TestClient:
    """Return a client for an app that reports the resolved client address and IP-restriction verdict."""
    scoping = TokenScopingMiddleware()

    async def whoami(request: Request) -> JSONResponse:
        ip = scoping._get_client_ip(request)  # pylint: disable=protected-access
        allowed = scoping._check_ip_restrictions(ip, [f"{SPOOFED_IP}/32"])  # pylint: disable=protected-access
        return JSONResponse({"host": request.client.host, "scheme": request.url.scheme, "ip": ip, "allowed": allowed})

    app = Starlette(routes=[Route("/", whoami)])
    app.add_middleware(ForwardedOriginMiddleware, trusted_hosts=trusted_hosts)
    return TestClient(app, client=(peer, 1234))


def test_default_forwarded_allow_ips_is_loopback():
    assert Settings.model_fields["forwarded_allow_ips"].default == "127.0.0.1,::1"


@pytest.mark.parametrize("value", ["*", "10.0.0.0/8, 192.0.2.1", "::1"])
def test_forwarded_allow_ips_accepts_valid(value):
    assert Settings(forwarded_allow_ips=value, _env_file=None).forwarded_allow_ips == value


@pytest.mark.parametrize("value", ["10.0.0.1/24", "not-an-ip"])
def test_forwarded_allow_ips_rejects_invalid(value):
    with pytest.raises(ValidationError, match="FORWARDED_ALLOW_IPS"):
        Settings(forwarded_allow_ips=value, _env_file=None)


def _registered_middleware(monkeypatch) -> list:
    """Return ``user_middleware`` (index 0 = outermost) of a fresh app built by ``_register_middleware``."""
    # First-Party
    import mcpgateway.main as main_module  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(settings, "forwarded_allow_ips", "10.1.2.0/24")
    monkeypatch.setattr(settings, "email_auth_enabled", True)
    monkeypatch.setattr(settings, "rate_limiting_enabled", True)
    monkeypatch.setattr(settings, "header_size_validation_enabled", True)
    app = FastAPI()
    main_module._register_middleware(app)  # pylint: disable=protected-access
    return app.user_middleware


def test_app_registers_proxy_headers_with_setting(monkeypatch):
    middleware = _registered_middleware(monkeypatch)
    assert [index for index, entry in enumerate(middleware) if entry.cls is ForwardedOriginMiddleware] == [0]
    assert middleware[0].kwargs["trusted_hosts"] == "10.1.2.0/24"


def test_proxy_headers_wraps_ip_and_origin_consumers(monkeypatch):
    middleware = _registered_middleware(monkeypatch)
    proxy_index = next(i for i, m in enumerate(middleware) if m.cls is ForwardedOriginMiddleware)
    consumers = {
        "TokenScoping": [i for i, m in enumerate(middleware) if m.kwargs.get("dispatch") is token_scoping_middleware],
        "RateLimit": [i for i, m in enumerate(middleware) if m.cls is RateLimitMiddleware],
        "HeaderSize": [i for i, m in enumerate(middleware) if m.cls is HeaderSizeMiddleware],
        "RequestLogging": [i for i, m in enumerate(middleware) if m.cls is RequestLoggingMiddleware],
        "SecurityHeaders": [i for i, m in enumerate(middleware) if m.cls is SecurityHeadersMiddleware],
        "MCPPathRewrite": [i for i, m in enumerate(middleware) if m.cls.__name__ == "MCPPathRewriteMiddleware"],
    }
    for name, indices in consumers.items():
        assert indices, f"{name} middleware not registered"
        assert proxy_index < min(indices), f"ForwardedOriginMiddleware must be outside {name}"


def test_untrusted_peer_xff_ignored():
    body = _client("127.0.0.1,::1").get("/", headers={"X-Forwarded-For": SPOOFED_IP}).json()
    assert body["host"] == UNTRUSTED_PEER


def test_untrusted_peer_proto_ignored():
    body = _client("127.0.0.1,::1").get("/", headers={"X-Forwarded-Proto": "https"}).json()
    assert body["scheme"] == "http"


def test_trusted_peer_xff_honored():
    body = _client(UNTRUSTED_PEER).get("/", headers={"X-Forwarded-For": SPOOFED_IP}).json()
    assert body["host"] == SPOOFED_IP


def test_trusted_proxy_uses_rightmost_untrusted_hop():
    body = _client(f"{UNTRUSTED_PEER}, 192.0.2.11").get("/", headers={"X-Forwarded-For": f"203.0.113.9, {SPOOFED_IP}"}).json()
    assert body["host"] == SPOOFED_IP


def test_token_ip_restriction_not_bypassed_by_untrusted_xff():
    body = _client("127.0.0.1,::1").get("/", headers={"X-Forwarded-For": SPOOFED_IP}).json()
    assert body["ip"] == UNTRUSTED_PEER
    assert body["allowed"] is False


def test_garbage_hop_fails_ip_restriction():
    body = _client(UNTRUSTED_PEER).get("/", headers={"X-Forwarded-For": "evil"}).json()
    assert body["ip"] == "evil"
    assert TokenScopingMiddleware()._check_ip_restrictions("evil", ["0.0.0.0/0"]) is False  # pylint: disable=protected-access
