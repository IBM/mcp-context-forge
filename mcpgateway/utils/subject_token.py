# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/subject_token.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Extract the inbound user bearer to use as RFC 8693 subject_token.
"""

# Standard
from http.cookies import CookieError, SimpleCookie
import logging
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Third-Party
import jwt

logger = logging.getLogger(__name__)


def extract_inbound_bearer(request_headers: Optional[Dict[str, str]]) -> Optional[str]:
    """Return the bearer credential from request headers, or None.

    Case-insensitive header lookup and scheme match.

    Args:
        request_headers: Inbound request headers, or None.

    Returns:
        The bearer credential string if an ``Authorization: Bearer <token>``
        header is present (case-insensitive), otherwise None.
    """
    if not request_headers:
        return None
    for k, v in request_headers.items():
        if k.lower() == "authorization" and isinstance(v, str):
            parts = v.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1]:
                return parts[1]
    return None


def looks_like_jwt(token: Optional[str]) -> bool:
    """Cheap structural check that ``token`` is a compact-serialization JWT.

    Guards H2: an opaque inbound bearer (e.g. a CF session/API token) must not
    be shipped to an external authorization server as a subject_token. This is a
    shape check only, not signature verification.

    Args:
        token: The token string to check, or None.

    Returns:
        True if ``token`` has the three-segment, non-empty-segment shape of a
        compact-serialization JWT, otherwise False.
    """
    if not token or not isinstance(token, str):
        return False
    parts = token.split(".")
    return len(parts) == 3 and all(parts)


def extract_subject_jwt(request_headers: Optional[Dict[str, str]]) -> Optional[str]:
    """Resolve the RFC 8693 subject token from a bearer header or the ``jwt_token`` cookie.

    Resolution order: ``Authorization: Bearer`` header first, then the
    ``jwt_token`` cookie parsed from the raw ``Cookie`` header. Admin UI
    sessions authenticate with an HttpOnly ``jwt_token`` cookie and cannot
    attach a bearer header, so the cookie path is the primary UI route.
    Each candidate must structurally be a compact-serialization JWT (H2:
    an opaque CF session/API token is never forwarded to an external AS).

    Fail-closed on a mixed credential: if a bearer credential is present at
    all, it is the one the auth dependency already authenticated the request
    against, so a non-JWT-shaped bearer must not fall back to the cookie --
    that cookie may belong to a different principal than the one the bearer
    authenticated (CWE-287/CWE-346). The cookie is only consulted when no
    bearer credential was presented.

    Args:
        request_headers: Inbound request headers, or None.

    Returns:
        The JWT string to use as ``subject_token``, or None if no
        structurally valid JWT is present.
    """
    token = extract_inbound_bearer(request_headers)
    if token is not None:
        return token if looks_like_jwt(token) else None
    if not request_headers:
        return None
    raw_cookie = None
    for k, v in request_headers.items():
        if k.lower() == "cookie" and isinstance(v, str):
            raw_cookie = v
            break
    if not raw_cookie:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw_cookie)
    except CookieError:
        return None
    except (AttributeError, TypeError) as e:
        logger.debug("Unexpected cookie parsing error: %s: %s", type(e).__name__, e)
        return None
    morsel = jar.get("jwt_token")
    cookie_token = morsel.value if morsel is not None else None
    if cookie_token and looks_like_jwt(cookie_token):
        return cookie_token
    return None


ENTRA_SUBJECT_TOKEN_ERROR = "Entra OBO requires an Entra-issued user token"
_ENTRA_PUBLIC_CLOUD_HOST = "login.microsoftonline.com"
_ENTRA_V1_ISSUER_HOST = "sts.windows.net"


class SubjectTokenError(ValueError):
    """Raised when the inbound credential is not a valid Entra OBO subject token."""


def entra_issuers_from_token_url(token_url: Optional[str]) -> List[str]:
    """Return the ``iss`` values an Entra access token for the tenant of ``token_url`` may carry.

    Only a v2.0 token endpoint of the form ``https://<host>/<tenant>/oauth2/v2.0/token``
    names a tenant. Any other URL returns an empty list, so a caller fails closed.
    The v2.0 issuer is accepted for every host. The v1.0 issuer
    (``https://sts.windows.net/<tenant>/``) is accepted for the public cloud only.

    Args:
        token_url: The Entra token endpoint URL, or None.

    Returns:
        The accepted issuer strings without a trailing slash, or an empty list.

    Examples:
        >>> entra_issuers_from_token_url("https://login.microsoftonline.com/contoso/oauth2/v2.0/token")
        ['https://login.microsoftonline.com/contoso/v2.0', 'https://sts.windows.net/contoso']
        >>> entra_issuers_from_token_url("https://login.microsoftonline.us/contoso/oauth2/v2.0/token")
        ['https://login.microsoftonline.us/contoso/v2.0']
        >>> entra_issuers_from_token_url("https://idp.example.com/oauth/token")
        []
        >>> entra_issuers_from_token_url(None)
        []
    """
    if not isinstance(token_url, str) or not token_url:
        return []
    parsed = urlparse(token_url)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.scheme != "https" or not parsed.netloc or len(parts) != 4 or parts[1:] != ["oauth2", "v2.0", "token"]:
        return []
    tenant = parts[0]
    issuers = [f"https://{parsed.netloc}/{tenant}/v2.0"]
    if parsed.netloc.lower() == _ENTRA_PUBLIC_CLOUD_HOST:
        issuers.append(f"https://{_ENTRA_V1_ISSUER_HOST}/{tenant}")
    return issuers


def entra_subject_audiences(oauth_config: Dict[str, Any]) -> List[str]:
    """Return the ``aud`` values that identify the gateway app on an inbound Entra token.

    The audiences are the gateway ``client_id``, ``api://<client_id>``, and any value of the
    optional ``subject_token_audience`` key (a string or a list of strings). Use that key
    when the gateway app uses a custom Application ID URI.

    Args:
        oauth_config: Gateway ``oauth_config`` of an ``entra_obo`` profile.

    Returns:
        The accepted audience strings.

    Examples:
        >>> entra_subject_audiences({"client_id": "app-1"})
        ['app-1', 'api://app-1']
        >>> entra_subject_audiences({"client_id": "app-1", "subject_token_audience": "api://mcp-gw"})
        ['app-1', 'api://app-1', 'api://mcp-gw']
        >>> entra_subject_audiences({})
        []
    """
    audiences: List[str] = []
    client_id = oauth_config.get("client_id")
    if isinstance(client_id, str) and client_id:
        audiences.extend([client_id, f"api://{client_id}"])
    extra = oauth_config.get("subject_token_audience")
    extra_values = extra if isinstance(extra, list) else [extra]
    audiences.extend(value for value in extra_values if isinstance(value, str) and value)
    return audiences


def is_entra_issued_subject(token: str, oauth_config: Dict[str, Any]) -> bool:
    """Report whether ``token`` carries the configured Entra tenant ``iss`` and the gateway app ``aud``.

    This is a fail-fast guard that stops a ContextForge-issued credential from reaching
    Entra. It reads the claims without checking the signature. The inbound request is
    already authenticated, and Entra validates the signature of the assertion.

    Args:
        token: Compact-serialization JWT.
        oauth_config: Gateway ``oauth_config`` of an ``entra_obo`` profile.

    Returns:
        True when ``iss`` and ``aud`` both match the configuration.

    Examples:
        >>> cfg = {"client_id": "app-1", "token_url": "https://login.microsoftonline.com/t1/oauth2/v2.0/token"}
        >>> good = jwt.encode({"iss": "https://login.microsoftonline.com/t1/v2.0", "aud": "app-1"}, "k" * 32, algorithm="HS256")
        >>> is_entra_issued_subject(good, cfg)
        True
        >>> other = jwt.encode({"iss": "https://gateway.example.com", "aud": "app-1"}, "k" * 32, algorithm="HS256")
        >>> is_entra_issued_subject(other, cfg)
        False
        >>> is_entra_issued_subject("not-a-jwt", cfg)
        False
    """
    issuers = entra_issuers_from_token_url(oauth_config.get("token_url"))
    audiences = entra_subject_audiences(oauth_config)
    if not issuers or not audiences:
        return False
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or issuer.rstrip("/") not in issuers:
        return False
    token_audience = claims.get("aud")
    token_audiences = token_audience if isinstance(token_audience, list) else [token_audience]
    return any(value in audiences for value in token_audiences)


def resolve_entra_subject_token(request_headers: Optional[Dict[str, str]], oauth_config: Dict[str, Any]) -> str:
    """Return the inbound Entra access token to use as the OBO ``assertion``.

    Only the ``Authorization: Bearer`` header is read. The ``jwt_token`` cookie is never
    used, because it holds a ContextForge-issued token. The token must be a JWT with the
    configured Entra tenant ``iss`` and the gateway app ``aud``.

    Args:
        request_headers: Inbound request headers, or None.
        oauth_config: Gateway ``oauth_config`` of an ``entra_obo`` profile.

    Returns:
        The inbound bearer JWT.

    Raises:
        SubjectTokenError: If no Entra-issued bearer JWT is present.

    Examples:
        >>> try:
        ...     resolve_entra_subject_token({}, {"client_id": "a", "token_url": "https://login.microsoftonline.com/t/oauth2/v2.0/token"})
        ... except SubjectTokenError as exc:
        ...     print(exc)
        Entra OBO requires an Entra-issued user token
    """
    token = extract_inbound_bearer(request_headers)
    if not token or not looks_like_jwt(token) or not is_entra_issued_subject(token, oauth_config):
        raise SubjectTokenError(ENTRA_SUBJECT_TOKEN_ERROR)
    return token
