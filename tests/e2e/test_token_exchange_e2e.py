# -*- coding: utf-8 -*-
"""Location: ./tests/e2e/test_token_exchange_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

End-to-end test for RFC 8693 token exchange audit logging.

Proves that a transparent token exchange emits a structured audit event
that references the principal and target audience, without leaking the
exchanged token or the inbound user JWT.
"""

# Standard
import logging
from unittest.mock import AsyncMock, MagicMock

# Third-Party
import pytest

pytestmark = pytest.mark.e2e

_FAKE_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1QGUifQ.sig"  # pragma: allowlist secret


@pytest.mark.asyncio
async def test_transparent_exchange_emits_audit_without_token(caplog):
    """A successful token exchange logs an audit event without leaking token material."""
    # First-Party
    from mcpgateway.services.tool_service import ToolService

    svc = ToolService()
    svc.oauth_manager = MagicMock()
    svc.oauth_manager.token_exchange = AsyncMock(return_value={"access_token": "EXCHANGED", "expires_in": 1200})
    cfg = {
        "grant_type": "token-exchange",
        "token_url": "https://as/token",
        "client_id": "cf",
        "target_audience": "https://svc",
        "subject_token_source": "inbound_user_jwt",
    }
    await svc._token_exchange_cache.invalidate("gw1", "u@e", "https://svc", subject_token=_FAKE_JWT)

    with caplog.at_level(logging.INFO):
        header = await svc._resolve_token_exchange_header(cfg, "gw1", "gw", "u@e", {"authorization": f"Bearer {_FAKE_JWT}"})

    assert header == {"Authorization": "Bearer EXCHANGED"}
    svc.oauth_manager.token_exchange.assert_awaited_once()
    # audit event present, references the principal + audience, and leaks no token material
    rec = next(r for r in caplog.records if hasattr(r, "token_exchange"))
    assert rec.token_exchange["user_email"] == "u@e"
    assert rec.token_exchange["target_audience"] == "https://svc"
    assert "EXCHANGED" not in " ".join(r.getMessage() for r in caplog.records)
    assert _FAKE_JWT not in " ".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_entra_obo_exchange_emits_audit_without_token(caplog):
    """A successful Entra OBO exchange logs an audit event without leaking token material."""
    # Third-Party
    import jwt

    # First-Party
    from mcpgateway.services.tool_service import ToolService

    user_jwt = jwt.encode({"iss": "https://login.microsoftonline.com/contoso/v2.0", "aud": "gateway-app", "oid": "u1"}, "k" * 32, algorithm="HS256")  # pragma: allowlist secret
    svc = ToolService()
    svc.oauth_manager = MagicMock()
    svc.oauth_manager.entra_obo_exchange = AsyncMock(return_value={"access_token": "OBO-TOKEN", "expires_in": 1200})
    cfg = {
        "grant_type": "token-exchange",
        "token_exchange_profile": "entra_obo",
        "token_url": "https://login.microsoftonline.com/contoso/oauth2/v2.0/token",
        "client_id": "gateway-app",
        "scopes": ["api://upstream/mcp.access"],
    }
    await svc._token_exchange_cache.invalidate("gw-obo", "u@e", "api://upstream/mcp.access", subject_token=user_jwt)

    with caplog.at_level(logging.INFO):
        header = await svc._resolve_token_exchange_header(cfg, "gw-obo", "gw", "u@e", {"authorization": f"Bearer {user_jwt}"})

    assert header == {"Authorization": "Bearer OBO-TOKEN"}
    svc.oauth_manager.entra_obo_exchange.assert_awaited_once()
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "OBO-TOKEN" not in messages
    assert user_jwt not in messages
