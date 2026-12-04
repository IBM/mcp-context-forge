# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/oauth_errors.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Safe OAuth failure classification from explicit provider evidence.
"""

# Standard
from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True)
class OAuthFailure:
    """An allowlisted OAuth code and safe corrective guidance."""

    code: str
    message: str
    reauthorization_required: bool = False


_FAILURES = {
    "invalid_state": OAuthFailure("invalid_state", "Invalid OAuth state parameter. Restart authorization.", True),
    "authorization_missing": OAuthFailure("authorization_missing", "Authorize this gateway before testing the connection.", True),
    "token_expired": OAuthFailure("token_expired", "The stored token has expired. Authorize this gateway again.", True),
    "invalid_token": OAuthFailure("invalid_token", "The stored token is invalid. Authorize this gateway again.", True),
    "insufficient_scope": OAuthFailure("insufficient_scope", "The provider reports insufficient scope. Review the requested scopes and authorize again.", True),
    "invalid_scope": OAuthFailure("invalid_scope", "The provider rejects the requested scope. Review the scopes and authorize again.", True),
    "redirect_uri_mismatch": OAuthFailure("redirect_uri_mismatch", "The provider rejects the redirect URI. Check the registered callback URL.", True),
    "issuer_mismatch": OAuthFailure("issuer_mismatch", "Authorization response issuer mismatch. Check the issuer configuration and authorize again.", True),
    "invalid_client": OAuthFailure("invalid_client", "The provider rejects the OAuth client. Check the client configuration."),
    "invalid_request": OAuthFailure("invalid_request", "The provider rejects the authorization request. Check the OAuth configuration."),
    "unauthorized_client": OAuthFailure("unauthorized_client", "The client cannot use this authorization method. Check the provider's client configuration."),
    "unsupported_response_type": OAuthFailure("unsupported_response_type", "The provider does not support the requested response type. Check the OAuth configuration."),
    "server_error": OAuthFailure("server_error", "The authorization server encountered an error. Try again later."),
    "temporarily_unavailable": OAuthFailure("temporarily_unavailable", "The authorization server is temporarily unavailable. Try again later."),
    "token_exchange_failed": OAuthFailure("token_exchange_failed", "OAuth token exchange fails. Check the configuration and authorize again.", True),
    "token_url_unreachable": OAuthFailure("token_url_unreachable", "The token endpoint is unreachable. Check its URL and network access."),
    "access_denied": OAuthFailure("access_denied", "The provider denies authorization. Authorize this gateway again.", True),
    "consent_required": OAuthFailure("consent_required", "Entra consent is missing for the upstream scope. An administrator must grant consent for the scope."),
    "oauth_error": OAuthFailure("oauth_error", "OAuth authorization failed. Check the configuration and try again."),
}

_ENTRA_CONSENT_REQUIRED_MARKER = "AADSTS65001"


def oauth_failure(code: Any) -> OAuthFailure:
    """Select fixed guidance without copying provider text.

    Args:
        code: Provider error code or internal stable code.

    Returns:
        An allowlisted failure, or a generic OAuth failure.
    """
    return _FAILURES.get(code, _FAILURES["oauth_error"]) if isinstance(code, str) else _FAILURES["oauth_error"]


def response_oauth_code(response: Any) -> str | None:
    """Extract an explicit OAuth error from JSON or a Bearer challenge.

    Args:
        response: Upstream HTTP response.

    Returns:
        An allowlisted code, or None when the evidence is ambiguous.
    """
    try:
        body = response.json()
    except (ValueError, TypeError):
        body = None
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, dict):
        data = code.get("data")
        code = data.get("error") if isinstance(data, dict) else None
    if isinstance(code, str) and code in _FAILURES:
        return oauth_failure(code).code
    challenge = response.headers.get("www-authenticate", "")
    if isinstance(challenge, str) and re.match(r"^\s*Bearer\s", challenge, re.IGNORECASE):
        match = re.search(r'\berror\s*=\s*"(invalid_token|insufficient_scope)"', challenge, re.IGNORECASE)
        if match:
            return match.group(1).lower()
    return None


def entra_obo_failure_code(error_code: Any, error_description: Any) -> str | None:
    """Classify a failed Entra OBO response from explicit provider evidence.

    Entra reports missing consent as ``invalid_grant`` with ``AADSTS65001`` in the
    description. Only this fixed code leaves the function. The description text never does.

    Args:
        error_code: RFC 6749 ``error`` value of the token endpoint response.
        error_description: ``error_description`` value of the token endpoint response.

    Returns:
        ``consent_required``, or None when the evidence does not match.

    Examples:
        >>> entra_obo_failure_code("invalid_grant", "AADSTS65001: The user or administrator has not consented")
        'consent_required'
        >>> entra_obo_failure_code("invalid_grant", "AADSTS50013: bad assertion") is None
        True
        >>> entra_obo_failure_code(None, None) is None
        True
    """
    if error_code == "invalid_grant" and isinstance(error_description, str) and _ENTRA_CONSENT_REQUIRED_MARKER in error_description:
        return "consent_required"
    return None
