# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/oauth_manager.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

OAuth 2.0 Manager for ContextForge.

This module handles OAuth 2.0 authentication flows including:
- Client Credentials (Machine-to-Machine)
- Authorization Code (User Delegation)
"""

# Standard
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import re
import secrets
import time
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qsl, quote, urlencode, urlparse

# Third-Party
import httpx
import jwt
import orjson
from requests_oauthlib import OAuth2Session

# First-Party
from mcpgateway.common.oauth import (
    CLIENT_ASSERTION_TYPE_JWT_BEARER,
    DEFAULT_TOKEN_ENDPOINT_SIGNING_ALG,
    is_delegation_config,
    load_private_key_for_signing,
    MAX_CLIENT_ASSERTION_TTL_SECONDS,
    normalize_token_endpoint_auth_method,
    SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS,
    SUPPORTED_TOKEN_ENDPOINT_SIGNING_ALGS,
    token_exchange_profile,
    TOKEN_EXCHANGE_PROFILE_ENTRA_OBO,
    validate_loaded_private_key,
)
from mcpgateway.common.validators import SecurityValidator, validate_core_url
from mcpgateway.config import get_settings
from mcpgateway.services.cimd_service import CimdKeyError, CimdService, load_cimd_private_key
from mcpgateway.services.dcr_service import DcrError, DcrIssuerMismatchError, DcrService, validate_issuer_scoped_endpoint
from mcpgateway.services.encryption_service import decrypt_oauth_config_for_runtime, get_encryption_service
from mcpgateway.services.http_client_service import get_http_client, get_isolated_http_client
from mcpgateway.services.security_logger import get_security_logger, SecuritySeverity
from mcpgateway.services.token_validation_service import resolve_expected_token_issuers
from mcpgateway.utils.error_formatter import PublicValidationError, unexpected_error_detail
from mcpgateway.utils.log_sanitizer import sanitize_for_log
from mcpgateway.utils.oauth_errors import oauth_failure, response_oauth_code
from mcpgateway.utils.redis_client import get_redis_client as _get_shared_redis_client
from mcpgateway.utils.ssl_context_cache import get_cached_ssl_context
from mcpgateway.utils.ssrf_pinning import resolve_pinned_target
from mcpgateway.utils.subject_token import ENTRA_SUBJECT_TOKEN_ERROR, is_entra_issued_subject

logger = logging.getLogger(__name__)

# Audience parameter validation pattern (URI or hostname format)
# Allows: alphanumeric, dots, hyphens, underscores, colons, slashes (for URIs)
_AUDIENCE_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\.\-_/:]*$")
_AUDIENCE_MAX_LENGTH = 512

# In-memory storage for OAuth states with expiration (fallback for single-process)
# Format: {state_key: {"state": state, "gateway_id": gateway_id, "expires_at": datetime}}
_oauth_states: Dict[str, Dict[str, Any]] = {}
# Reverse lookup for callback handlers that only receive state.
# Format: {state: gateway_id}
_oauth_state_lookup: Dict[str, str] = {}
# Lock for thread-safe state operations
_state_lock = asyncio.Lock()

# State TTL in seconds (5 minutes)
STATE_TTL_SECONDS = 300

# Cap OIDC discovery documents at 1 MiB (same default as validation_max_content_length).
_MAX_OIDC_DISCOVERY_BODY_BYTES = 1048576
# Successful discovery lookups, keyed by the validated openIdConnectUrl.
# Value is (monotonic deadline, resolved token_endpoint).
_oidc_token_endpoint_cache: Dict[str, Tuple[float, str]] = {}


def clear_oidc_token_endpoint_cache() -> None:
    """Drop cached OIDC token endpoints. Used by unit tests."""
    _oidc_token_endpoint_cache.clear()


# Redis client for distributed state storage (uses shared factory)
_redis_client: Optional[Any] = None
_REDIS_INITIALIZED = False


async def _get_redis_client():
    """Get shared Redis client for distributed state storage.

    Uses the centralized Redis client factory for consistent configuration.

    Returns:
        Redis client instance or None if unavailable
    """
    global _redis_client, _REDIS_INITIALIZED  # pylint: disable=global-statement

    if _REDIS_INITIALIZED:
        return _redis_client

    settings = get_settings()
    if settings.cache_type == "redis" and settings.redis_url:
        try:
            _redis_client = await _get_shared_redis_client()
            if _redis_client:
                logger.info("OAuth manager connected to shared Redis client")
        except Exception as e:
            logger.warning("Failed to get Redis client, falling back to in-memory storage: %s", e)
            _redis_client = None
    else:
        _redis_client = None

    _REDIS_INITIALIZED = True
    return _redis_client


class OAuthManager:
    """Manages OAuth 2.0 authentication flows.

    Examples:
        >>> manager = OAuthManager(request_timeout=30, max_retries=3)
        >>> manager.request_timeout
        30
        >>> manager.max_retries
        3
        >>> manager.token_storage is None
        True
        >>>
        >>> # Test grant type validation
        >>> grant_type = "client_credentials"
        >>> grant_type in ["client_credentials", "authorization_code"]
        True
        >>> grant_type = "invalid_grant"
        >>> grant_type in ["client_credentials", "authorization_code"]
        False
        >>>
        >>> # Test encrypted secret detection heuristic
        >>> short_secret = "secret123"  # pragma: allowlist secret
        >>> len(short_secret) > 50
        False
        >>> encrypted_secret = "gAAAAABh" + "x" * 60  # Simulated encrypted secret  # pragma: allowlist secret
        >>> len(encrypted_secret) > 50
        True
        >>>
        >>> # Test scope list handling
        >>> scopes = ["read", "write"]
        >>> " ".join(scopes)
        'read write'
        >>> empty_scopes = []
        >>> " ".join(empty_scopes)
        ''
    """

    # Known Microsoft Entra login hosts (global + sovereign clouds).
    _ENTRA_HOSTS: frozenset[str] = frozenset(
        {
            "login.microsoftonline.com",
            "login.microsoftonline.us",
            "login.microsoftonline.de",
            "login.partner.microsoftonline.cn",
        }
    )

    def __init__(self, request_timeout: int = 30, max_retries: int = 3, token_storage: Optional[Any] = None):
        """Initialize OAuth Manager.

        Args:
            request_timeout: Timeout for OAuth requests in seconds
            max_retries: Maximum number of retry attempts for token requests
            token_storage: Optional TokenStorageService for storing tokens
        """
        self.request_timeout = request_timeout
        self.max_retries = max_retries
        self.token_storage = token_storage
        self.settings = get_settings()

    async def _get_client(self) -> httpx.AsyncClient:
        """Get the shared singleton HTTP client.

        Returns:
            Shared httpx.AsyncClient instance with connection pooling
        """
        return await get_http_client()

    def _generate_pkce_params(self) -> Dict[str, str]:
        """Generate PKCE parameters for OAuth Authorization Code flow (RFC 7636).

        Returns:
            Dict containing code_verifier, code_challenge, and code_challenge_method
        """
        # Generate code_verifier: 43-128 character random string
        code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("utf-8").rstrip("=")

        # Generate code_challenge: base64url(SHA256(code_verifier))
        code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("utf-8")).digest()).decode("utf-8").rstrip("=")

        return {"code_verifier": code_verifier, "code_challenge": code_challenge, "code_challenge_method": "S256"}

    def _validate_and_extract_audience(self, source: Dict[str, Any]) -> Optional[str]:
        """Validate and extract audience parameter from OAuth configuration.

        Args:
            source: Dictionary containing potential audience parameter

        Returns:
            Validated audience string or None if not present

        Raises:
            ValueError: If audience format is invalid
        """
        audience = source.get("audience")
        if not audience:
            return None

        # Strip whitespace
        audience = str(audience).strip()
        if not audience:
            return None

        # Validate format (URI or hostname)
        if not _AUDIENCE_PATTERN.match(audience):
            raise PublicValidationError(
                f"Invalid audience format: '{sanitize_for_log(audience)}'. Audience must be a URI or hostname (alphanumeric, dots, hyphens, underscores, colons, slashes only)."
            )

        # Validate length
        if len(audience) > _AUDIENCE_MAX_LENGTH:
            raise PublicValidationError(f"Audience parameter too long ({len(audience)} chars, max {_AUDIENCE_MAX_LENGTH}): '{sanitize_for_log(audience[:100])}...'")

        return audience

    async def get_access_token(
        self,
        credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        subject_token: Optional[str] = None,
        *,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
    ) -> str:
        """Get access token based on grant type.

        Args:
            credentials: OAuth configuration containing grant_type and other params
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format)
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)
            subject_token: Optional subject token (e.g. the inbound user's JWT) required
                for the RFC 8693 ``token-exchange`` grant type
            actor_token: Optional RFC 8693 actor token for a ``token-exchange`` delegation config
            actor_token_type: RFC 8693 type identifier for ``actor_token``

        Returns:
            Access token string

        Raises:
            ValueError: If grant type is unsupported
            OAuthError: If token acquisition fails

        Examples:
            Client credentials flow:
            >>> import asyncio
            >>> class TestMgr(OAuthManager):
            ...     async def _client_credentials_flow(self, credentials, ca_certificate=None, client_cert=None, client_key=None):
            ...         return 'tok'
            >>> mgr = TestMgr()
            >>> asyncio.run(mgr.get_access_token({'grant_type': 'client_credentials'}))
            'tok'

            Authorization code flow requires interactive completion:
            >>> def _auth_code_requires_consent():
            ...     try:
            ...         asyncio.run(mgr.get_access_token({'grant_type': 'authorization_code'}))
            ...     except OAuthError:
            ...         return True
            >>> _auth_code_requires_consent()
            True

            Unsupported grant type raises ValueError:
            >>> def _unsupported():
            ...     try:
            ...         asyncio.run(mgr.get_access_token({'grant_type': 'bad'}))
            ...     except ValueError:
            ...         return True
            >>> _unsupported()
            True
        """
        grant_type = credentials.get("grant_type")
        logger.debug("Getting access token for grant type: %s", grant_type)

        if grant_type == "client_credentials":
            return await self._client_credentials_flow(credentials, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)
        if grant_type == "password":
            return await self._password_flow(credentials, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)
        if grant_type == "token-exchange":
            if not subject_token:
                raise OAuthError("Token exchange requires a subject token; the user must be authenticated.")
            scopes = credentials.get("scopes") or []
            if token_exchange_profile(credentials) == TOKEN_EXCHANGE_PROFILE_ENTRA_OBO:
                obo_response = await self.entra_obo_exchange(
                    credentials,
                    subject_token,
                    " ".join(scopes),
                    ca_certificate=ca_certificate,
                    client_cert=client_cert,
                    client_key=client_key,
                )
                return obo_response["access_token"]
            response = await self.token_exchange(
                oauth_config=credentials,
                subject_token=subject_token,
                audience=credentials.get("target_audience"),
                scope=" ".join(scopes) if scopes else None,
                requested_token_type=credentials.get("requested_token_type", "urn:ietf:params:oauth:token-type:access_token"),
                subject_token_type=credentials.get("subject_token_type", "urn:ietf:params:oauth:token-type:jwt"),
                ca_certificate=ca_certificate,
                client_cert=client_cert,
                client_key=client_key,
                actor_token=actor_token,
                actor_token_type=actor_token_type,
            )
            return response["access_token"]
        if grant_type == "authorization_code":
            raise OAuthError("Authorization code flow requires user consent via /oauth/authorize and does not support client_credentials fallback")
        raise PublicValidationError(f"Unsupported grant type: {grant_type}")

    @staticmethod
    async def _prepare_runtime_credentials(credentials: Dict[str, Any], flow_name: str) -> Dict[str, Any]:
        """Return runtime-ready oauth credentials with sensitive fields decrypted.

        Args:
            credentials: Stored oauth_config payload.
            flow_name: Flow label for diagnostic logging.

        Returns:
            Dict[str, Any]: Runtime-ready credentials.
        """
        try:
            settings = get_settings()
            encryption = get_encryption_service(settings.auth_encryption_secret)
            runtime_credentials = await decrypt_oauth_config_for_runtime(credentials, encryption=encryption)
        except Exception as exc:
            logger.warning("Failed to decrypt runtime OAuth credentials for %s flow; falling back to stored values: %s", flow_name, exc)
            return credentials

        if not isinstance(runtime_credentials, dict):
            raise OAuthError(f"Invalid runtime OAuth configuration for {flow_name} flow")

        token_url = runtime_credentials.get("token_url")
        if isinstance(token_url, str) and token_url:
            runtime_credentials["token_url"] = validate_core_url(token_url, "OAuth config token_url")

        auth_server = runtime_credentials.get("authorization_server")
        if isinstance(auth_server, str) and auth_server:
            runtime_credentials["authorization_server"] = validate_core_url(auth_server, "OAuth config authorization_server")

        issuer = runtime_credentials.get("issuer")
        if isinstance(issuer, str) and issuer:
            runtime_credentials["issuer"] = validate_core_url(issuer, "OAuth config issuer")

        for url_key in ("redirect_uri", "jwks_uri"):
            url_value = runtime_credentials.get(url_key)
            if isinstance(url_value, str) and url_value:
                runtime_credentials[url_key] = validate_core_url(url_value, f"OAuth config {url_key}")

        auth_servers = runtime_credentials.get("authorization_servers")
        if auth_servers not in (None, ""):
            if not isinstance(auth_servers, list):
                raise OAuthError("OAuth configuration authorization_servers must be a list")
            validated_servers = []
            for idx, server_url in enumerate(auth_servers):
                if not isinstance(server_url, str):
                    raise OAuthError(f"OAuth configuration authorization_servers[{idx}] must be a string URL")
                if server_url:
                    validated_servers.append(validate_core_url(server_url, f"OAuth config authorization_servers[{idx}]"))
            runtime_credentials["authorization_servers"] = validated_servers

        return runtime_credentials

    def _oauth_http_client(self, ca_certificate: Optional[str] = None, client_cert: Optional[str] = None, client_key: Optional[str] = None) -> Any:
        """Return the HTTP client used for a pinned OAuth token or discovery request.

        When CA or mTLS material is supplied, the client uses a custom SSL context
        so private-CA and mTLS IdPs work the same way for discovery GETs and token
        posts. Otherwise it uses an isolated client with redirects disabled, so the
        request does not share the pooled connections used by other destinations.

        Args:
            ca_certificate: Optional PEM-encoded CA certificate.
            client_cert: Optional client certificate for mTLS.
            client_key: Optional client private key for mTLS.

        Returns:
            An async context manager that yields an HTTP client.
        """
        if ca_certificate or client_cert or client_key:
            ssl_context = get_cached_ssl_context(ca_certificate, client_cert=client_cert, client_key=client_key)
            return httpx.AsyncClient(verify=ssl_context)
        return get_isolated_http_client(follow_redirects=False)

    async def _post_token_request(
        self, url: str, data: Any, ca_certificate: Optional[str] = None, client_cert: Optional[str] = None, client_key: Optional[str] = None, headers: Optional[Dict[str, str]] = None
    ) -> httpx.Response:
        """POST to a token endpoint, using a custom SSL context when CA certs or mTLS are provided.

        When ``ca_certificate``, ``client_cert``, or ``client_key`` is supplied,
        an isolated ``httpx.AsyncClient`` is created with the corresponding SSL
        context so that OAuth token exchange works against self-signed or
        custom-CA upstream servers and/or presents client certificates for mTLS.
        Otherwise a per-call isolated HTTP client (``get_isolated_http_client``)
        is used, not the shared pooled client. A pinned request must not share
        a connection pool with another destination: httpcore keys pooled
        connections by resolved address and ignores which hostname's
        certificate was actually verified, so two token endpoints pinned to
        the same address could otherwise collapse onto one pooled connection
        and reuse a TLS handshake verified for a different hostname.

        Note:
            When only ``client_cert``/``client_key`` are provided (no custom CA),
            the isolated client uses the system's default trust store and does
            not honour ``SKIP_SSL_VERIFY``.

        Args:
            url: Token endpoint URL.
            data: Form-encoded request body (dict or list of tuples for RFC 8707).
            ca_certificate: Optional PEM-encoded CA certificate.
            client_cert: Optional client certificate for mTLS.
            client_key: Optional client private key for mTLS.
            headers: Optional HTTP headers (e.g., Authorization for Basic Auth).

        Returns:
            The HTTP response from the token endpoint.

        Raises:
            OAuthError: If the token endpoint URL is blocked by outbound URL policy.
        """
        # SSRF defense: never follow redirects on token endpoints. get_isolated_http_client
        # defaults follow_redirects to True, which would let a validated public token_url
        # 302-redirect into an internal target (e.g. 169.254.169.254) after pre-fetch SSRF
        # validation has already passed. The redirect-refusal behavior must be requested
        # explicitly, not assumed, so both branches below pass follow_redirects=False.
        try:
            pinned_target = await resolve_pinned_target(url, "OAuth token URL")
            pinned_headers = pinned_target.apply_headers(headers or {})
        except ValueError as exc:
            raise OAuthError(f"Token endpoint blocked by URL policy: {exc}") from exc

        body: Dict[str, Any] = {"data": data}
        if isinstance(data, (list, tuple)):
            # httpx reads a list as a byte stream and fails on an async client. Encode repeated keys (RFC 8707 resource) as the form body.
            body = {"content": urlencode(data)}
            pinned_headers = {**pinned_headers, "Content-Type": "application/x-www-form-urlencoded"}
        # An isolated client keeps this pinned request out of the shared pool. httpcore keys pooled
        # connections by origin and ignores sni_hostname, so a pinned IP shared with another hostname
        # would reuse a connection whose certificate was verified for that other name.
        # Use connect_async so every validated address is tried (#7409), and the
        # same TLS client as discovery GETs (_oauth_http_client).
        async with self._oauth_http_client(ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key) as client:
            return await pinned_target.connect_async(client, "POST", url, headers=pinned_headers, timeout=self.request_timeout, follow_redirects=False, **body)

    # Keys whose values must never be echoed in error messages or logs.
    _SENSITIVE_TOKEN_KEYS = frozenset({"access_token", "refresh_token", "id_token", "client_secret", "password", "subject_token", "actor_token", "client_assertion", "assertion"})

    # Cap on raw_response excerpts and any other string values surfaced via
    # OAuthError / logs (defense-in-depth against unbounded provider bodies).
    _MAX_RAW_RESPONSE_LEN = 256

    # OAuth parameter names per RFC 6749 are token-shaped (alphanumerics plus
    # a few separators). A parsed key outside this shape means parse_qsl picked
    # garbage out of an HTML body (e.g. <meta charset="utf-8">).
    _OAUTH_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")

    # Scrub URL/form-style ``key=value`` leaks inside arbitrary strings so that
    # secrets embedded in HTML error pages or stack traces don't survive the
    # length cap (the value can fit entirely inside the truncation window).
    _LEAKY_PARAM_RE = re.compile(
        r"(?i)\b(access_token|refresh_token|id_token|subject_token|actor_token|token|code|secret|key|password|api[_-]?key|client_assertion|assertion)=[^&\s\"'<>]+",
    )

    @staticmethod
    def _safe_response_text(response: httpx.Response) -> str:
        """Return ``response.text`` or a placeholder if the body is undecodable.

        ``httpx.Response.text`` raises ``UnicodeDecodeError`` (or ``LookupError``
        for an unknown charset) when the body bytes don't match the declared
        encoding. The caller wants a string for diagnostics, not a crash.

        Args:
            response: HTTP response whose body we want as text.

        Returns:
            Decoded body, or a ``"<undecodable body, N bytes>"`` placeholder.
        """
        try:
            return response.text
        except (ValueError, LookupError):
            return f"<undecodable body, {len(response.content)} bytes>"

    @staticmethod
    def _parse_token_response(response: httpx.Response) -> Dict[str, Any]:
        """Parse an OAuth token response that may be JSON or form-encoded.

        Per RFC 7231 §3.1.1.1, media type tokens are case-insensitive.
        Form-encoded values are URL-decoded via ``urllib.parse.parse_qsl``.
        Failures fall back to ``{"raw_response": <text>}`` so operators see
        what the provider actually sent, in three cases: a JSON parse error
        (``ValueError`` covering ``json.JSONDecodeError`` and
        ``UnicodeDecodeError``), ``parse_qsl`` returning ``{}`` from a
        non-empty body (e.g. an HTML error page served with a form-encoded
        content-type), and ``response.text`` failing to decode the body
        bytes.

        Args:
            response: HTTP response from the token endpoint.

        Returns:
            Parsed token payload, or ``{"raw_response": <text>}`` when the
            body is neither valid JSON nor parseable as form-encoded.
        """
        raw_content_type = response.headers.get("content-type", "")
        content_type = raw_content_type.lower()

        if "application/x-www-form-urlencoded" in content_type:
            text = OAuthManager._safe_response_text(response)
            # parse_qsl drops malformed pairs (no "="); we deliberately do not
            # set keep_blank_values=True so that garbage like an HTML error page
            # parses to {} and falls through to the raw_response capture below.
            parsed = dict(parse_qsl(text))
            # An HTML body that happens to contain "=" (e.g. <meta charset="utf-8">)
            # parses to a non-empty dict with garbage keys. Reject anything whose
            # keys aren't OAuth parameter shaped so the leak is bounded by the
            # raw_response truncation in _redact_token_response.
            if parsed and not all(OAuthManager._OAUTH_KEY_RE.match(k) for k in parsed):
                return {"raw_response": text}
            if not parsed and text:
                return {"raw_response": text}
            return parsed

        try:
            return response.json()
        except ValueError as exc:
            # ValueError covers json.JSONDecodeError (malformed JSON) and
            # UnicodeDecodeError (bad charset). Narrower than bare Exception,
            # which would swallow httpx.ResponseNotRead, MemoryError, etc.
            text = OAuthManager._safe_response_text(response)
            logger.warning(
                "Failed to parse OAuth token response as JSON: %s (status=%s, content-type=%r, body_bytes=%d)",
                exc,
                response.status_code,
                raw_content_type,
                len(response.content),
                exc_info=True,
            )
            return {"raw_response": text}

    @staticmethod
    def _redact_token_response(token_response: Dict[str, Any]) -> Dict[str, Any]:
        """Return a log/error-safe copy of a token response.

        Three layers of protection so that misbehaving providers, HTML error
        pages, and verbose stack traces don't leak secrets via OAuthError or
        log lines:

        1. Replace values for known credential-bearing keys with
           ``"[REDACTED]"``.
        2. Scrub URL/form-style ``<key>=<secret>`` patterns inside any string
           value (HTML hrefs, form actions, stack traces).
        3. Cap any string value at ``_MAX_RAW_RESPONSE_LEN`` chars with a
           ``... [truncated, N chars total]`` marker.

        Args:
            token_response: Parsed token payload (possibly containing tokens
                or a captured raw body).

        Returns:
            New dict safe to interpolate into log lines and exception messages.
        """
        cap = OAuthManager._MAX_RAW_RESPONSE_LEN
        redacted: Dict[str, Any] = {}
        for key, value in token_response.items():
            if key in OAuthManager._SENSITIVE_TOKEN_KEYS:
                redacted[key] = "[REDACTED]"
                continue
            if isinstance(value, str):
                # Scrub URL/form-style "<key>=<secret>" patterns first (HTML
                # bodies often carry tokens in href / form action attributes
                # that fit entirely inside the truncation window), then cap.
                scrubbed = OAuthManager._LEAKY_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", value)
                if len(scrubbed) > cap:
                    redacted[key] = f"{scrubbed[:cap]}... [truncated, {len(value)} chars total]"
                else:
                    redacted[key] = scrubbed
            else:
                redacted[key] = value
        return redacted

    @staticmethod
    def _build_basic_auth_header(client_id: str, client_secret: str) -> str:
        """Build an RFC 6749 Section 2.3.1 Basic Auth header value.

        Client credentials are first URL-encoded per RFC 6749 Appendix B,
        then combined as ``client_id:client_secret`` and base64-encoded.
        """
        credentials_str = f"{quote(client_id, safe='')}:{quote(client_secret, safe='')}"
        encoded_credentials = base64.b64encode(credentials_str.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded_credentials}"

    async def build_client_assertion(self, runtime_credentials: Dict[str, Any]) -> str:
        """Sign a JWT bearer client assertion for private_key_jwt (RFC 7523 Section 2.2).

        The same signed shape serves as an RFC 8693 ``actor_token`` for the
        ``client_assertion`` delegation source. Each call carries a fresh ``jti``.

        Args:
            runtime_credentials: Runtime-ready OAuth configuration after decryption.

        Returns:
            Signed ``client_assertion`` for the token request.

        Raises:
            OAuthError: If the signing key, algorithm, or token URL is missing
                or invalid. Never falls back to another authentication method.
        """
        client_id = runtime_credentials.get("client_id")
        token_url = runtime_credentials.get("token_url")
        if not isinstance(client_id, str) or not client_id:
            raise OAuthError("OAuth configuration missing client_id required for private_key_jwt client authentication")
        if not isinstance(token_url, str) or not token_url:
            raise OAuthError("OAuth configuration missing token_url required as the aud claim of the client assertion")

        private_key = runtime_credentials.get("private_key")
        # registration_method is editor-controlled stored config, so the CIMD key is used only
        # when client_id is also the gateway's own CIMD document URL.
        is_cimd = runtime_credentials.get("registration_method") == "cimd" and CimdService().owns_client_id(client_id)

        if is_cimd:
            try:
                private_key = load_cimd_private_key()
            except CimdKeyError as exc:
                raise OAuthError(f"Failed to load CIMD private key for client assertion: {exc}") from exc
        elif not isinstance(private_key, str) or not private_key.strip():
            raise OAuthError("token_endpoint_auth_method is private_key_jwt but no private_key is configured")

        if is_cimd:
            alg = get_settings().cimd_signing_alg.upper()
        else:
            alg = runtime_credentials.get("token_endpoint_auth_signing_alg") or DEFAULT_TOKEN_ENDPOINT_SIGNING_ALG
        if not isinstance(alg, str):
            raise OAuthError("Unsupported token_endpoint_auth_signing_alg - must be a string")
        if alg not in SUPPORTED_TOKEN_ENDPOINT_SIGNING_ALGS:
            raise OAuthError(f"Unsupported token_endpoint_auth_signing_alg. Supported values: {', '.join(sorted(SUPPORTED_TOKEN_ENDPOINT_SIGNING_ALGS))}")

        now = datetime.now(timezone.utc)
        payload = {
            "iss": client_id,
            "sub": client_id,
            "aud": token_url,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=MAX_CLIENT_ASSERTION_TTL_SECONDS)).timestamp()),
            "jti": secrets.token_hex(16),
        }

        # Some identity providers (Entra ID, Keycloak) match the assertion
        # against the client's public JWKS by key ID; the kid is optional.
        headers: Dict[str, str] = {}
        raw_kid = get_settings().cimd_key_id if is_cimd else runtime_credentials.get("private_key_jwt_kid")
        if isinstance(raw_kid, str) and raw_kid.strip():
            headers["kid"] = raw_kid.strip()

        # Parse and validate the key once, then sign with the loaded object.
        #
        # This is the last line of defence for configurations the persistence
        # boundary never saw: rows written before upfront validation existed, and
        # configs imported or edited outside the gateway API. An undersized or
        # mismatched key must fail here rather than produce an assertion the
        # provider rejects, or worse, accepts.
        #
        # Cost is why the key is loaded here rather than validated separately.
        # PyJWT's prepare_key calls load_pem_private_key for a str/bytes key and
        # returns an already-loaded key object unchanged, so passing the object
        # moves that ~69 ms parse out of jwt.encode instead of paying it twice.
        # Validating the loaded object is then free.
        try:
            signing_key = load_private_key_for_signing(private_key)
            validate_loaded_private_key(signing_key, alg)
        except ValueError as exc:
            # The shared validators raise ValueError for the configuration
            # boundary. Nothing between here and the flow handlers catches it, so
            # it has to become OAuthError or it surfaces as a generic failure
            # instead of a clean OAuth error. The messages carry no key material.
            raise OAuthError(f"Invalid private_key for private_key_jwt client authentication: {exc}") from exc

        try:
            return await asyncio.to_thread(jwt.encode, payload, signing_key, algorithm=alg, headers=headers)
        except Exception as exc:
            raise OAuthError("Failed to sign client assertion for private_key_jwt client authentication") from exc

    _build_client_assertion = build_client_assertion

    async def _refresh_client_assertion(self, token_data: Any, runtime_credentials: Dict[str, Any]) -> None:
        """Regenerate the client assertion before a retry when using private_key_jwt.

        A client assertion carries a short ``exp`` (RFC 7523 Section 3), so reusing
        the one built for the first attempt can present an expired assertion on a
        retry. Each attempt therefore gets a freshly signed assertion.

        Normalization must match ``_apply_token_endpoint_auth`` exactly. If this
        function read the method differently, a config the dispatch head signs with
        private_key_jwt could be one this function declines to refresh, which sends
        a stale assertion rather than failing.

        Args:
            token_data: Token request form data to update. Accepts a dict or the
                list-of-tuples form used for repeated form keys.
            runtime_credentials: Runtime-ready OAuth configuration after decryption.
        """
        auth_method = normalize_token_endpoint_auth_method(runtime_credentials.get("token_endpoint_auth_method"))
        if auth_method == "private_key_jwt":
            new_assertion = await self._build_client_assertion(runtime_credentials)
            if isinstance(token_data, dict):
                token_data["client_assertion"] = new_assertion
            elif isinstance(token_data, list):
                # Update existing client_assertion if present, else append
                replaced = False
                for i, item in enumerate(token_data):
                    if isinstance(item, tuple) and len(item) > 0 and item[0] == "client_assertion":
                        token_data[i] = ("client_assertion", new_assertion)
                        replaced = True
                        break
                if not replaced:
                    token_data.append(("client_assertion", new_assertion))

    async def _apply_token_endpoint_auth(
        self,
        token_data: Dict[str, Any],
        headers: Dict[str, str],
        runtime_credentials: Dict[str, Any],
        *,
        require_client_id: bool = True,
    ) -> None:
        """Apply the configured token endpoint client authentication method in place.

        Mutates ``token_data`` (form body) and ``headers`` (request headers)
        with the client mechanism selected by ``token_endpoint_auth_method``.

        ``require_client_id`` controls only whether a *missing* client_id is an
        error. Two methods override it in opposite directions:

        - ``none`` never requires a client_id, even when ``require_client_id`` is
          true. RFC 7591 Section 2 defines it as the public-client method, so the
          id is sent only when one is configured.
        - ``private_key_jwt`` always requires a client_id, even when
          ``require_client_id`` is false, because RFC 7523 Section 3 derives
          ``iss`` and ``sub`` from it. The requirement is enforced in
          ``_build_client_assertion``, so a token-exchange or password-grant
          caller that passes ``require_client_id=False`` still fails without one.

        The password grant (RFC 6749 Section 4.3) historically allowed a client
        without credentials, so it is the caller that passes
        ``require_client_id=False``.

        The method itself is validated before any branch runs. An unsupported or
        non-string value raises rather than falling through to the
        ``client_secret_post`` tail, so a misconfiguration can never be silently
        downgraded to a different mechanism.

        Args:
            token_data: Token request form data to extend.
            headers: Token request headers to extend.
            runtime_credentials: Runtime-ready OAuth configuration after decryption.
            require_client_id: Whether a missing client_id is an error. True for
                every flow except the password grant (RFC 6749 Section 4.3) and
                RFC 8693 token exchange, which both pass False. See the note
                above for the two methods that override this either way.

        Raises:
            OAuthError: If the configured method is unknown or required signing
                material is missing. An unknown method and ``private_key_jwt``
                never fall back to another mechanism; ``client_secret_basic`` with
                a missing secret falls back to POST-body mode for public PKCE
                clients, which ensures the request still carries the client id.
        """
        auth_method = normalize_token_endpoint_auth_method(runtime_credentials.get("token_endpoint_auth_method"))

        # Validate the method before any per-method branch. A structurally invalid
        # method must not be reportable as a missing-client_id problem, and must
        # never reach the client_secret_post tail, which is the fallback the
        # docstring promises an unknown method never gets.
        if auth_method is None:
            raise OAuthError("Unsupported token_endpoint_auth_method - must be a string")
        if auth_method not in SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS:
            raise OAuthError(f"Unsupported token_endpoint_auth_method. Supported values: {', '.join(sorted(SUPPORTED_TOKEN_ENDPOINT_AUTH_METHODS))}")

        client_id = runtime_credentials.get("client_id")
        client_secret = runtime_credentials.get("client_secret")

        if auth_method == "none":
            # RFC 7591 Section 2: public client with no authentication.
            if client_id:
                token_data["client_id"] = client_id
            logger.debug("Using no authentication for token endpoint (public client)")
            return

        if require_client_id and (not isinstance(client_id, str) or not client_id):
            raise OAuthError("OAuth configuration missing client_id required for token endpoint authentication")

        if auth_method == "client_secret_basic":
            if client_id and client_secret:
                headers["Authorization"] = self._build_basic_auth_header(client_id, client_secret)
                logger.debug("Using HTTP Basic Auth for token endpoint authentication")
            else:
                # Public PKCE clients have no secret to encode; POST body mode is the fallback.
                logger.warning("Basic Auth requested but client_secret is missing - falling back to POST body mode")
                if client_id:
                    token_data["client_id"] = client_id
                if client_secret:
                    token_data["client_secret"] = client_secret
            return

        if auth_method == "private_key_jwt":
            token_data["client_assertion_type"] = CLIENT_ASSERTION_TYPE_JWT_BEARER
            token_data["client_assertion"] = await self._build_client_assertion(runtime_credentials)
            if client_id:
                token_data["client_id"] = client_id
            logger.debug("Using private_key_jwt client assertion for token endpoint authentication")
            return

        # Default: client_secret_post with a shared secret (RFC 6749 Section 2.3.1).
        if client_id:
            token_data["client_id"] = client_id
        if client_secret:
            token_data["client_secret"] = client_secret
        logger.debug("Using POST body for token endpoint authentication")

    async def _read_capped_json_object(self, response: httpx.Response, *, what: str, limit: int = _MAX_OIDC_DISCOVERY_BODY_BYTES) -> Dict[str, Any]:
        """Read a JSON object from an HTTP response, refusing bodies larger than ``limit``.

        Args:
            response: The HTTP response to read.
            what: Description used in error messages.
            limit: Maximum body size in bytes.

        Returns:
            The decoded JSON object.

        Raises:
            OAuthError: If the body is larger than ``limit``, is not valid JSON, or is not an object.
            httpx.HTTPError: If reading the body fails.
        """
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    raise OAuthError(f"{what} exceeds the {limit} byte size limit")
            except ValueError:
                pass

        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > limit:
                raise OAuthError(f"{what} exceeds the {limit} byte size limit")
        try:
            metadata = orjson.loads(bytes(body))
        except orjson.JSONDecodeError as exc:
            raise OAuthError(f"{what} is not valid JSON") from exc
        if not isinstance(metadata, dict):
            raise OAuthError(f"{what} is not a JSON object")
        return metadata

    async def _client_credentials_flow(
        self,
        credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> str:
        """Machine-to-machine authentication using client credentials.

        Args:
            credentials: OAuth configuration with client_id, client_secret, token_url
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format)
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)

        Returns:
            Access token string
        """
        token_response = await self.get_client_credentials_token_response(credentials, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)
        return token_response["access_token"]

    async def _resolve_client_credentials_token_url(
        self,
        runtime_credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        allow_oidc_discovery: bool = False,
    ) -> str:
        """Return the token URL, resolving it from OIDC discovery when opted in.

        A2A Agent Cards may advertise an openIdConnectUrl instead of a token URL.
        The stored oauth_config then carries that URL under discovery.openIdConnectUrl,
        and the token endpoint is read from the discovery document at request time.

        This is endpoint discovery, not full OIDC provider validation. It does
        not validate the metadata issuer or use it to widen the configured URL's origin.
        Discovered token endpoints must use the same scheme, host, and port as
        the discovery URL. Cross-origin providers (for example, Google discovery
        on accounts.google.com with tokens on oauth2.googleapis.com) are not
        supported by this fallback. Configure token_url explicitly for them.

        Discovery runs only when ``allow_oidc_discovery`` is true. Other
        client-credentials callers keep the historical "token_url is required"
        behavior. Transport errors are retried with the same ``max_retries``
        and exponential backoff as the token POST. HTTP status failures are
        not retried. A successful lookup is cached by discovery URL for
        ``dcr_metadata_cache_ttl`` seconds. The discovery body is capped at
        1 MiB.

        Args:
            runtime_credentials: Decrypted OAuth configuration.
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format).
            client_cert: Optional client certificate for mTLS (PEM format or file path).
            client_key: Optional client private key for mTLS (PEM format or file path).
            allow_oidc_discovery: When true, fetch ``token_endpoint`` from
                ``discovery.openIdConnectUrl`` if ``token_url`` is absent. Off by default.

        Returns:
            The token endpoint URL to use for the client-credentials grant.

        Raises:
            OAuthError: If no token_url is present and discovery is disabled or cannot supply one.
        """
        token_url = runtime_credentials.get("token_url")
        if isinstance(token_url, str) and token_url:
            return token_url

        if not allow_oidc_discovery:
            raise OAuthError("OAuth configuration missing valid token_url")

        discovery = runtime_credentials.get("discovery")
        oidc_url = discovery.get("openIdConnectUrl") if isinstance(discovery, dict) else None
        if not isinstance(oidc_url, str) or not oidc_url.strip():
            raise OAuthError("OAuth configuration missing valid token_url")

        try:
            oidc_url = validate_core_url(oidc_url, "OAuth config discovery.openIdConnectUrl")
        except ValueError as exc:
            raise OAuthError(f"OAuth discovery URL is invalid: {exc}") from exc

        cached = _oidc_token_endpoint_cache.get(oidc_url)
        if cached is not None:
            expires_at, cached_endpoint = cached
            if expires_at > time.monotonic():
                logger.debug("Using cached OIDC token endpoint for discovery URL %s", sanitize_for_log(oidc_url))
                return cached_endpoint
            _oidc_token_endpoint_cache.pop(oidc_url, None)

        attempts = max(self.max_retries, 1)
        token_endpoint: Optional[str] = None
        for attempt in range(attempts):
            try:
                pinned_target = await resolve_pinned_target(oidc_url, "OAuth discovery URL")
                pinned_headers = pinned_target.apply_headers({})
            except ValueError as exc:
                raise OAuthError(f"OAuth discovery URL blocked by URL policy: {exc}") from exc

            try:
                async with self._oauth_http_client(ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key) as client:
                    # connect_async tries every validated address (#7409); pin() would dial only the first.
                    response = await pinned_target.connect_async(
                        client,
                        "GET",
                        oidc_url,
                        headers=pinned_headers,
                        timeout=self.request_timeout,
                        follow_redirects=False,
                    )
            except httpx.HTTPError as exc:
                logger.warning("OAuth discovery request attempt %s failed: %s", attempt + 1, unexpected_error_detail(exc))
                if attempt == attempts - 1:
                    raise OAuthError(f"Failed to fetch OAuth discovery document: {unexpected_error_detail(exc)}") from exc
                await asyncio.sleep(2**attempt)
                continue

            if 300 <= response.status_code < 400:
                raise OAuthError(f"OAuth discovery redirect refused (status: {response.status_code})")
            if response.status_code != 200:
                raise OAuthError(f"OAuth discovery document request failed (status: {response.status_code})")
            try:
                metadata = await self._read_capped_json_object(response, what="OAuth discovery document")
            except httpx.HTTPError as exc:
                logger.warning("OAuth discovery request attempt %s failed: %s", attempt + 1, unexpected_error_detail(exc))
                if attempt == attempts - 1:
                    raise OAuthError(f"Failed to fetch OAuth discovery document: {unexpected_error_detail(exc)}") from exc
                await asyncio.sleep(2**attempt)
                continue

            token_endpoint = metadata.get("token_endpoint")
            if not isinstance(token_endpoint, str) or not token_endpoint:
                raise OAuthError("OAuth discovery document did not contain token_endpoint")

            # Scope the discovered token endpoint to the configured discovery URL origin so a
            # hostile document cannot send the client secret to another host.
            try:
                await validate_issuer_scoped_endpoint(token_endpoint, oidc_url, "token_endpoint")
                token_endpoint = validate_core_url(token_endpoint, "OAuth config token_url")
            except (DcrError, ValueError) as exc:
                raise OAuthError(f"Discovered token_endpoint was rejected: {exc}") from exc
            break

        # The loop always raises or breaks with a validated token_endpoint; the
        # for-else path was unreachable because attempts >= 1 and the last
        # iteration raises or breaks.
        ttl = get_settings().dcr_metadata_cache_ttl
        if ttl > 0:
            _oidc_token_endpoint_cache[oidc_url] = (time.monotonic() + ttl, token_endpoint)
        logger.debug(
            "Resolved OAuth token endpoint host %s from discovery URL %s",
            sanitize_for_log(urlparse(token_endpoint).netloc),
            sanitize_for_log(oidc_url),
        )
        return token_endpoint

    async def get_client_credentials_token_response(
        self,
        credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        send_resource: bool = False,
        allow_oidc_discovery: bool = False,
    ) -> Dict[str, Any]:
        """Run the client-credentials grant and return the parsed token response, including ``expires_in``.

        Callers that cache the token use this instead of ``get_access_token()`` to learn its lifetime.
        If token_url is absent, discovery.openIdConnectUrl can supply a same-origin
        endpoint when ``allow_oidc_discovery`` is true. The flag is off by default
        so existing callers keep a typed ``token_url`` requirement.

        Args:
            credentials: OAuth configuration with client_id, client_secret, and token_url or discovery.openIdConnectUrl
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format)
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)
            send_resource: Send the RFC 8707 ``resource`` from ``credentials`` on the token request. Off by default so existing callers keep their request shape.
            allow_oidc_discovery: Allow resolving a missing token_url from ``discovery.openIdConnectUrl``. Pass true only from A2A token resolution.

        Returns:
            Parsed token endpoint response containing at least ``access_token``.

        Raises:
            OAuthError: If token_url and discovery are absent, discovery is disabled, discovery fails validation, or token acquisition fails after all retries
        """
        # Decryption failure can return the caller's original dict. Keep the resolved
        # URL local, including for private_key_jwt assertion audiences and retries.
        runtime_credentials = dict(await self._prepare_runtime_credentials(credentials, "client_credentials"))
        token_url = await self._resolve_client_credentials_token_url(
            runtime_credentials,
            ca_certificate=ca_certificate,
            client_cert=client_cert,
            client_key=client_key,
            allow_oidc_discovery=allow_oidc_discovery,
        )
        runtime_credentials["token_url"] = token_url
        scopes = runtime_credentials.get("scopes", [])

        # Prepare token request data and apply the configured client
        # authentication method (RFC 6749 Section 2.3.1 / RFC 7523).
        token_data: Dict[str, Any] = {"grant_type": "client_credentials"}
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials)

        if scopes:
            token_data["scope"] = " ".join(scopes) if isinstance(scopes, list) else scopes

        # Add audience parameter if configured (for Atlassian, Auth0, and other non-RFC-8707 providers)
        audience = self._validate_and_extract_audience(runtime_credentials)
        if audience:
            token_data["audience"] = audience
            logger.debug("Including audience parameter in client credentials request: %s", sanitize_for_log(audience))

        resource = runtime_credentials.get("resource")
        if send_resource and resource and self._should_include_resource_parameter(runtime_credentials, scopes):
            if isinstance(resource, list):
                token_data = list(token_data.items()) + [("resource", item) for item in resource if item]  # type: ignore[assignment]
            else:
                token_data["resource"] = resource

        # Fetch token with retries
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(token_url, token_data, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key, headers=headers)
                response.raise_for_status()

                token_response = self._parse_token_response(response)

                if "access_token" not in token_response:
                    raise OAuthError("OAuth token endpoint response did not contain access_token")

                logger.info("""Successfully obtained access token via client credentials""")
                return token_response

            except httpx.HTTPError as e:
                logger.warning("Token request attempt %s failed: %s", attempt + 1, str(e))
                if attempt == self.max_retries - 1:
                    raise OAuthError(f"Failed to obtain access token after {self.max_retries} attempts: {unexpected_error_detail(e)}")
                await asyncio.sleep(2**attempt)  # Exponential backoff

        # This should never be reached due to the exception above, but needed for type safety
        raise OAuthError("Failed to obtain access token after all retry attempts")

    async def _password_flow(self, credentials: Dict[str, Any], ca_certificate: Optional[str] = None, client_cert: Optional[str] = None, client_key: Optional[str] = None) -> str:
        """Resource Owner Password Credentials flow (RFC 6749 Section 4.3).

        This flow is used when the application can directly handle the user's credentials,
        such as with trusted first-party applications or legacy integrations like Keycloak.

        Args:
            credentials: OAuth configuration with client_id, optional client_secret, token_url, username, password
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format)
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)

        Returns:
            Access token string

        Raises:
            OAuthError: If token acquisition fails after all retries
        """
        runtime_credentials = await self._prepare_runtime_credentials(credentials, "password")
        token_url = runtime_credentials["token_url"]
        username = runtime_credentials.get("username")
        password = runtime_credentials.get("password")
        scopes = runtime_credentials.get("scopes", [])

        if not username or not password:
            raise OAuthError("Username and password are required for password grant type")

        # Prepare token request data and apply the configured client
        # authentication method.
        token_data: Dict[str, Any] = {
            "grant_type": "password",
            "username": username,
            "password": password,
        }
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials, require_client_id=False)

        if scopes:
            token_data["scope"] = " ".join(scopes) if isinstance(scopes, list) else scopes

        # Fetch token with retries
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(token_url, token_data, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key, headers=headers)
                response.raise_for_status()

                token_response = self._parse_token_response(response)

                if "access_token" not in token_response:
                    raise OAuthError(f"No access_token in response: {self._redact_token_response(token_response)}")

                logger.info("Successfully obtained access token via password grant")
                return token_response["access_token"]

            except httpx.HTTPError as e:
                logger.warning("Token request attempt %s failed: %s", attempt + 1, str(e))
                if attempt == self.max_retries - 1:
                    raise OAuthError(f"Failed to obtain access token after {self.max_retries} attempts: {unexpected_error_detail(e)}")
                await asyncio.sleep(2**attempt)  # Exponential backoff

        # This should never be reached due to the exception above, but needed for type safety
        raise OAuthError("Failed to obtain access token after all retry attempts")

    async def get_authorization_url(self, credentials: Dict[str, Any]) -> Dict[str, str]:
        """Get authorization URL for user delegation flow.

        Args:
            credentials: OAuth configuration with client_id, authorization_url, etc.

        Returns:
            Dict containing authorization_url and state
        """
        client_id = credentials["client_id"]
        redirect_uri = credentials["redirect_uri"]
        authorization_url = credentials["authorization_url"]
        scopes = credentials.get("scopes", [])

        # Create OAuth2 session
        oauth = OAuth2Session(client_id, redirect_uri=redirect_uri, scope=scopes)

        # Generate authorization URL with state for CSRF protection
        auth_url, state = oauth.authorization_url(authorization_url)

        logger.info("Generated authorization URL for client %s", client_id)

        return {"authorization_url": auth_url, "state": state}

    async def exchange_code_for_token(self, credentials: Dict[str, Any], code: str, state: str) -> str:  # pylint: disable=unused-argument
        """Exchange authorization code for access token.

        Args:
            credentials: OAuth configuration
            code: Authorization code from callback
            state: State parameter for CSRF validation

        Returns:
            Access token string

        Raises:
            OAuthError: If token exchange fails
        """
        runtime_credentials = await self._prepare_runtime_credentials(credentials, "authorization_code_exchange")
        token_url = runtime_credentials["token_url"]
        redirect_uri = runtime_credentials["redirect_uri"]

        # Prepare token exchange data and apply the configured client
        # authentication method (RFC 6749 / RFC 7591 / RFC 7523).
        token_data: Dict[str, Any] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials)

        # Exchange code for token with retries
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(token_url, token_data, headers=headers)
                response.raise_for_status()

                token_response = self._parse_token_response(response)

                if "access_token" not in token_response:
                    raise OAuthError("No access_token in token response.", error_code=response_oauth_code(response) or "token_exchange_failed")

                logger.info("""Successfully exchanged authorization code for access token""")
                return token_response["access_token"]

            except httpx.HTTPError as e:
                error_response = getattr(e, "response", None)
                error_code = "token_url_unreachable" if isinstance(e, httpx.RequestError) else (response_oauth_code(error_response) if error_response is not None else None) or "token_exchange_failed"
                failure = oauth_failure(error_code)
                logger.warning("Token exchange attempt %s failed: %s", attempt + 1, failure.code)
                permanent_failure = isinstance(error_response, httpx.Response) and 400 <= error_response.status_code < 500
                if attempt == self.max_retries - 1 or permanent_failure:
                    raise OAuthError(failure.message, error_code=failure.code) from None
                await asyncio.sleep(2**attempt)

        # This should never be reached due to the exception above, but needed for type safety
        raise OAuthError("Failed to exchange code for token after all retry attempts")

    async def token_exchange(
        self,
        token_url: Optional[str] = None,
        subject_token: str = "",
        client_id: str = "",
        client_secret: str = "",
        audience: Optional[str] = None,
        scope: Optional[str] = None,
        requested_token_type: str = "urn:ietf:params:oauth:token-type:access_token",
        subject_token_type: str = "urn:ietf:params:oauth:token-type:jwt",
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        client_secret_is_plaintext: bool = False,
        oauth_config: Optional[Dict[str, Any]] = None,
        *,
        actor_token: Optional[str] = None,
        actor_token_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """RFC 8693 token exchange for on-behalf-of flows.

        Exchanges a subject token (e.g. the gateway's JWT) for a new token
        scoped to a downstream service, enabling the downstream to act on
        behalf of the original user.

        Args:
            token_url: Token endpoint of the authorization server. Required
                unless ``oauth_config`` is provided, which supplies the URL.
            subject_token: The original user's access token.
            client_id: Client ID for the gateway. Used only when ``oauth_config``
                is omitted (legacy direct callers).
            client_secret: Client secret for the gateway. Used only when
                ``oauth_config`` is omitted (legacy direct callers).
            audience: Intended audience for the exchanged token.
            scope: Requested scope for the exchanged token.
            requested_token_type: The type of token being requested.
            subject_token_type: RFC 8693 §3 identifier for the type of token in
                ``subject_token``. Defaults to ``urn:ietf:params:oauth:token-type:jwt``
                (a generic JWT), which is correct for CF's own inbound JWT — as
                opposed to ``...:access_token``, which per §3 implies a token the
                AS itself previously issued and can recognize as its own.
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format).
            client_cert: Optional client certificate for mTLS (PEM format or file path).
            client_key: Optional client private key for mTLS (PEM format or file path).
            client_secret_is_plaintext: Set True when the caller has already decrypted
                ``client_secret`` (e.g. the legacy direct-caller path). Only applies when
                ``oauth_config`` is omitted.
            oauth_config: Optional complete stored OAuth configuration. When provided,
                the credentials are decrypted once via ``_prepare_runtime_credentials``
                and the ``token_endpoint_auth_method`` (including RFC 7523
                ``private_key_jwt``) is honored through ``_apply_token_endpoint_auth``.
                The ``token_url``/``client_id``/``client_secret`` arguments are then
                ignored.
            actor_token: RFC 8693 §2.1 token that identifies ContextForge as the
                acting party. Required when ``oauth_config`` sets an
                ``actor_token_source`` other than ``none``.
            actor_token_type: RFC 8693 §3 type identifier for ``actor_token``.

        Returns:
            Dict with ``access_token``, ``token_type``, and optionally
            ``expires_in`` and ``scope``.

        Raises:
            OAuthError: If the config requests delegation and no ``actor_token``
                is given (fail closed, never impersonate), if token exchange fails after all retries, or the
                response ``token_type`` is not ``Bearer`` (RFC 8693 §2.2.1
                allows ``N_A`` for non-access-token ``issued_token_type``
                values, but CF only forwards exchanged tokens as
                ``Authorization: Bearer <token>``).
        """
        # Resolve runtime credentials once. With oauth_config the complete stored
        # configuration is decrypted and its token_endpoint_auth_method (including
        # RFC 7523 private_key_jwt) is honored. Without it, the legacy
        # token_url/client_id/client_secret arguments are used directly with the
        # default client_secret_post method.
        if oauth_config is not None:
            runtime_credentials = await self._prepare_runtime_credentials(oauth_config, "token-exchange")
            resolved_token_url = runtime_credentials.get("token_url")
            if not isinstance(resolved_token_url, str) or not resolved_token_url:
                raise OAuthError("OAuth configuration missing valid token_url for token exchange")
        else:
            if not isinstance(token_url, str) or not token_url:
                raise OAuthError("Token exchange requires a token_url")
            runtime_credentials: Dict[str, Any] = {"token_url": token_url, "client_id": client_id, "client_secret": client_secret}

            # Decrypt client secret if encrypted. Skipped when the caller already decrypted it
            # (client_secret_is_plaintext=True) to avoid re-running is_encrypted on plaintext.
            if client_secret and not client_secret_is_plaintext:
                try:
                    settings = get_settings()
                    encryption = get_encryption_service(settings.auth_encryption_secret)
                    if encryption.is_encrypted(client_secret):
                        decrypted = await encryption.decrypt_secret_async(client_secret)
                        if decrypted:
                            client_secret = decrypted
                except Exception as e:
                    logger.warning("Failed to decrypt client secret for token exchange: %s", e)
            runtime_credentials["client_secret"] = client_secret

        # Fail closed: a delegation config must never degrade to an impersonation request.
        if is_delegation_config(oauth_config) and not (actor_token and actor_token_type):
            raise OAuthError("Delegation is configured but no actor token is available")

        token_data: Dict[str, str] = {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": subject_token,
            "subject_token_type": subject_token_type,  # nosec B105 - RFC 8693 token type URI, not a credential
            "requested_token_type": requested_token_type,
        }
        if audience:
            token_data["audience"] = audience
        if scope:
            token_data["scope"] = scope
        if actor_token and actor_token_type:
            token_data["actor_token"] = actor_token
            token_data["actor_token_type"] = actor_token_type

        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials, require_client_id=False)

        return await self._post_exchange_request(token_data, headers, runtime_credentials, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)

    async def entra_obo_exchange(
        self,
        oauth_config: Dict[str, Any],
        subject_token: str,
        scope: str,
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Microsoft Entra On-Behalf-Of exchange (RFC 7523 ``jwt-bearer`` grant).

        Exchanges the inbound Entra access token of the user for a token that Entra issues
        for the upstream API, for the same user. The request carries ``grant_type``,
        ``assertion``, ``requested_token_use=on_behalf_of``, ``scope`` and the client
        authentication of ``oauth_config``. It never carries the RFC 8693 fields.

        The subject token must carry the Entra tenant ``iss`` and the gateway app ``aud``
        of ``oauth_config``. A ContextForge-issued token never leaves the gateway.

        Args:
            oauth_config: Complete stored OAuth configuration with ``token_exchange_profile`` ``entra_obo``.
            subject_token: The inbound Entra access token of the user.
            scope: Space-separated upstream scopes.
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format).
            client_cert: Optional client certificate for mTLS (PEM format or file path).
            client_key: Optional client private key for mTLS (PEM format or file path).

        Returns:
            Dict with ``access_token``, ``token_type``, and optionally ``expires_in`` and ``scope``.

        Raises:
            OAuthError: If the subject token is not Entra-issued, ``token_url`` or ``scope`` is missing,
                or the response is not a bearer access token.
            OAuthTokenExchangeError: If the token endpoint rejects the request or is unreachable.
        """
        if not is_entra_issued_subject(subject_token, oauth_config):
            raise OAuthError(ENTRA_SUBJECT_TOKEN_ERROR)
        if not scope:
            raise OAuthError("Entra OBO requires at least one upstream scope")

        runtime_credentials = await self._prepare_runtime_credentials(oauth_config, "entra-obo")
        resolved_token_url = runtime_credentials.get("token_url")
        if not isinstance(resolved_token_url, str) or not resolved_token_url:
            raise OAuthError("OAuth configuration missing valid token_url for Entra OBO")

        token_data: Dict[str, str] = {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": subject_token,
            "requested_token_use": "on_behalf_of",
            "scope": scope,
        }
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials)
        return await self._post_exchange_request(
            token_data,
            headers,
            runtime_credentials,
            ca_certificate=ca_certificate,
            client_cert=client_cert,
            client_key=client_key,
            label="Entra OBO",
            bearer_rule="RFC 6750",
            retry_client_errors=False,
        )

    async def _post_exchange_request(
        self,
        token_data: Dict[str, str],
        headers: Dict[str, str],
        runtime_credentials: Dict[str, Any],
        *,
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        label: str = "RFC 8693",
        bearer_rule: str = "RFC 8693 §2.2.1",
        retry_client_errors: bool = True,
    ) -> Dict[str, Any]:
        """Post a prepared token-exchange request with retries and validate the bearer response.

        Args:
            token_data: Form body with the client authentication already applied.
            headers: Request headers with the client authentication already applied.
            runtime_credentials: Runtime-ready OAuth configuration that supplies ``token_url``.
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format).
            client_cert: Optional client certificate for mTLS (PEM format or file path).
            client_key: Optional client private key for mTLS (PEM format or file path).
            label: Name of the exchange flow, used in the success log.
            bearer_rule: Specification that requires a ``Bearer`` token type, used in the error text.
            retry_client_errors: Retry on a 4xx response. False for flows where a 4xx is final
                (for example missing consent). A 429 response is always retried.

        Returns:
            The parsed token response.

        Raises:
            OAuthError: If the response has no ``access_token`` or its ``token_type`` is not ``Bearer``.
            OAuthTokenExchangeError: If the request fails after all attempts, or at once on a final 4xx.
        """
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(
                    runtime_credentials["token_url"],
                    token_data,
                    ca_certificate=ca_certificate,
                    client_cert=client_cert,
                    client_key=client_key,
                    headers=headers,
                )
                response.raise_for_status()

                token_response = response.json()
                if "access_token" not in token_response:
                    raise OAuthError(f"No access_token in token exchange response: {self._redact_token_response(token_response)}")

                # RFC 8693 §2.2.1: token_type is REQUIRED and MUST be "Bearer" for an
                # access_token, or "N_A" when issued_token_type is not an access token
                # (e.g. requested_token_type=jwt for a non-OAuth downstream). CF only
                # ever forwards the exchanged token as "Authorization: Bearer <token>",
                # so fail closed rather than mislabel a non-bearer token.
                token_type = token_response.get("token_type")
                if not isinstance(token_type, str) or token_type.lower() != "bearer":
                    raise OAuthError(f"Unsupported or missing token_type '{token_type}' in token exchange response; {bearer_rule} requires 'Bearer'")

                logger.info("Successfully performed %s token exchange", label)
                return token_response

            except httpx.HTTPError as e:
                logger.debug("Token exchange attempt %s failed: %s", attempt + 1, self._LEAKY_PARAM_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", str(e)))
                status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                final_client_error = not retry_client_errors and status is not None and 400 <= status < 500 and status != 429
                if attempt == self.max_retries - 1 or final_client_error:
                    status_code, error_code, error_description = self._token_error_fields(e)
                    raise OAuthTokenExchangeError(
                        f"Token exchange failed after {attempt + 1} attempts: {unexpected_error_detail(e)}",
                        status_code=status_code,
                        error_code=error_code,
                        error_description=error_description,
                    )
                await asyncio.sleep(2**attempt)

        raise OAuthTokenExchangeError("Token exchange failed after all retry attempts")

    @staticmethod
    def _token_error_fields(exc: httpx.HTTPError) -> Tuple[Optional[int], Optional[str], Optional[str]]:
        """Return the HTTP status and RFC 6749 §5.2 error fields of a failed token request.

        Args:
            exc: Error raised by the token request.

        Returns:
            ``(status_code, error, error_description)``. Each item is ``None`` when unknown.

        Examples:
            >>> request = httpx.Request("POST", "https://as/token")
            >>> response = httpx.Response(400, json={"error": "invalid_client"}, request=request)
            >>> OAuthManager._token_error_fields(httpx.HTTPStatusError("bad", request=request, response=response))
            (400, 'invalid_client', None)
            >>> OAuthManager._token_error_fields(httpx.ConnectError("down"))
            (None, None, None)
        """
        if not isinstance(exc, httpx.HTTPStatusError):
            return None, None, None
        response = exc.response
        try:
            body = response.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return response.status_code, None, None
        error_code = body.get("error") if isinstance(body.get("error"), str) else None
        error_description = body.get("error_description") if isinstance(body.get("error_description"), str) else None
        return response.status_code, error_code, error_description

    @staticmethod
    def _apply_default_redirect_uri(credentials: Dict[str, Any], default_redirect_uri: Optional[str] = None) -> Dict[str, Any]:
        """Fill in ``redirect_uri`` when *credentials* carries none.

        Single point of application -- rather than each caller (currently the two /oauth
        router endpoints) guarding inline -- so any future caller of the authorization-code
        flow methods is protected too, since ``_create_authorization_url_with_pkce`` and
        ``_exchange_code_for_tokens`` both index ``credentials["redirect_uri"]`` directly.

        Args:
            credentials: OAuth configuration for the flow.
            default_redirect_uri: Caller-computed default (e.g. request-scoped, root-path-aware)
                to prefer when present. Falls back to a settings-only default when omitted, so
                this is still self-protecting even for a caller that supplies none.

        Returns:
            *credentials* unchanged if it already carries a ``redirect_uri``; otherwise a
            shallow copy with one filled in.
        """
        if credentials.get("redirect_uri"):
            return credentials
        settings = get_settings()
        root_path = str(getattr(settings, "app_root_path", "") or "").rstrip("/")
        resolved = default_redirect_uri or f"{str(settings.app_domain).rstrip('/')}{root_path}/oauth/callback"
        logger.info("OAuth credentials carried no redirect_uri; defaulting to %s", resolved)
        return {**credentials, "redirect_uri": resolved}

    async def initiate_authorization_code_flow(
        self, gateway_id: str, credentials: Dict[str, Any], app_user_email: str = None, popup: bool = False, default_redirect_uri: Optional[str] = None, *, browser_binding: str
    ) -> Dict[str, str]:
        """Initiate Authorization Code flow with PKCE and return authorization URL.

        Args:
            gateway_id: ID of the gateway being configured
            credentials: OAuth configuration with client_id, authorization_url, etc.
            app_user_email: ContextForge user email to associate with tokens
            popup: When True, the state token is prefixed with ``popup.`` so the
                callback endpoint knows to respond with postMessage instead of HTML.
            browser_binding: Browser transaction secret whose digest binds the callback.
            default_redirect_uri: Fallback used by :meth:`_apply_default_redirect_uri` when
                *credentials* carries no ``redirect_uri`` (defence-in-depth; today's router
                caller already resolves one before DCR runs, so this is normally a no-op).

        Returns:
            Dict containing authorization_url and state
        """
        credentials = self._apply_default_redirect_uri(credentials, default_redirect_uri)

        # Generate PKCE parameters (RFC 7636)
        pkce_params = self._generate_pkce_params()

        # Generate state parameter with user context for CSRF protection
        state = self._generate_state(gateway_id, app_user_email, popup=popup)

        # Extract team_id from TokenStorageService user_context
        # AUTHORITY DECISION: For multi-team tokens, use teams[0] as the effective team
        # for OAuth token storage. This is deterministic because:
        # 1. Token scoping middleware always orders teams consistently (from DB query order)
        # 2. Vault backend requires a single team_id for path selection (no multi-team storage)
        # 3. The same teams[0] logic is used in TokenStorageService._get_team_id()
        # Note: If user needs OAuth access under different team contexts, they should use
        # separate narrowed tokens (e.g., JWT with teams: ["engineering"] vs teams: ["sales"])
        team_id = None
        if self.token_storage and hasattr(self.token_storage, "user_context"):
            user_context = self.token_storage.user_context or {}
            teams = user_context.get("teams", [])
            if isinstance(teams, list) and teams:
                team_id = teams[0]  # Use first team (see authority decision above)
                logger.debug(
                    "OAuth initiate: extracted team_id=%s for user %s",
                    team_id,
                    app_user_email,
                )

        # Store state with code_verifier and team_id in session/cache for validation
        if self.token_storage:
            await self._store_authorization_state(
                gateway_id,
                state,
                code_verifier=pkce_params["code_verifier"],
                app_user_email=app_user_email,
                redirect_uri=credentials.get("redirect_uri"),
                team_id=team_id,
                browser_binding_hash=hashlib.sha256(browser_binding.encode()).hexdigest(),
            )

        # Generate authorization URL with PKCE
        auth_url = self._create_authorization_url_with_pkce(credentials, state, pkce_params["code_challenge"], pkce_params["code_challenge_method"])

        logger.info("Generated authorization URL with PKCE for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))

        return {"authorization_url": auth_url, "state": state, "gateway_id": gateway_id}

    @staticmethod
    async def _expected_issuer(credentials: Dict[str, Any], gateway_id: Optional[str]) -> tuple[Optional[str], bool, bool]:
        """Return the issuer an authorization response must name, and whether the AS advertises ``iss``.

        The value comes from the authorization server's validated metadata when discovery
        succeeds, so it is exactly what the server calls itself. When discovery fails the
        configured issuer is used and both sides are compared without a trailing slash,
        since an admin may have typed one and some servers end their issuer with one.
        ``None`` means nothing can be compared:
        no issuer is configured, or the metadata issuer is a template such as a multi-tenant
        placeholder, which no real response can ever equal.

        Args:
            credentials: OAuth configuration, read for its ``issuer``.
            gateway_id: The gateway, for the log lines.

        Returns:
            tuple[Optional[str], bool, bool]: The expected issuer, or ``None``; the
            ``authorization_response_iss_parameter_supported`` flag from the metadata; and
            whether the comparison must ignore a trailing slash (the fallback path).
        """
        configured = credentials.get("issuer")
        if not isinstance(configured, str) or not configured:
            return None, False, False
        try:
            metadata = await DcrService().discover_as_metadata(configured)
        except DcrIssuerMismatchError as exc:
            if "{" in (exc.metadata_issuer or ""):
                logger.warning("Gateway %s: issuer metadata names the template %s; the iss parameter cannot be validated", sanitize_for_log(gateway_id), sanitize_for_log(exc.metadata_issuer))
                return None, False, False
            logger.warning(
                "Gateway %s: AS metadata unavailable, comparing iss against the configured issuer and without the advertised flag: %s", sanitize_for_log(gateway_id), sanitize_for_log(str(exc))
            )
            return configured.rstrip("/"), False, True
        except (DcrError, httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Gateway %s: AS metadata unavailable, comparing iss against the configured issuer and without the advertised flag: %s", sanitize_for_log(gateway_id), sanitize_for_log(str(exc))
            )
            return configured.rstrip("/"), False, True
        metadata_issuer = metadata.get("issuer")
        advertised = bool(metadata.get("authorization_response_iss_parameter_supported"))
        if isinstance(metadata_issuer, str) and metadata_issuer:
            return metadata_issuer, advertised, False
        return configured.rstrip("/"), advertised, True

    @staticmethod
    def _record_issuer_mismatch(gateway_id: Optional[str], expected: str, received: Optional[str]) -> None:
        """Raise a security event for an authorization response that names the wrong issuer.

        Args:
            gateway_id: The gateway the response belongs to.
            expected: The issuer the response had to name.
            received: The ``iss`` the response carried, or ``None`` when it was missing.
        """
        try:
            get_security_logger().log_suspicious_activity(
                activity_type="oauth_issuer_mismatch",
                description=f"Authorization response for gateway {gateway_id} did not name the expected issuer",
                user_id=None,
                user_email=None,
                client_ip="unknown",
                user_agent=None,
                threat_score=0.7,
                severity=SecuritySeverity.HIGH,
                threat_indicators={"gateway_id": gateway_id, "expected_issuer": expected, "received_issuer": received},
                action_taken="authorization_code_not_redeemed",
            )
        except Exception as exc:  # noqa: BLE001 - a logging failure must not change the outcome
            logger.debug("Security event for issuer mismatch not recorded: %s", exc)

    async def validate_authorization_response_issuer(self, credentials: Dict[str, Any], iss: Optional[str], gateway_id: Optional[str] = None) -> None:
        """Apply RFC 9207 issuer validation to an authorization response (MCP 2026-07-28).

        A present ``iss``, empty included, must equal the expected issuer by plain string
        comparison; only on the fallback path, with no validated metadata, is a trailing
        slash ignored on both sides. An absent ``iss`` is rejected only when the authorization server
        advertises that it sends one. Nothing is compared when no issuer is configured or
        the metadata issuer is a template.

        Args:
            credentials: OAuth configuration of the gateway the response belongs to.
            iss: The ``iss`` parameter of the authorization response, or ``None`` when absent.
            gateway_id: The gateway, for the log lines and the security event.

        Raises:
            OAuthError: If ``iss`` is missing although advertised, or names a different issuer.
        """
        expected, advertised, ignore_trailing_slash = await self._expected_issuer(credentials, gateway_id)
        if expected is None:
            return
        if iss is None:
            if advertised:
                logger.warning("Gateway %s: authorization response omits the iss parameter its authorization server advertises", sanitize_for_log(gateway_id))
                self._record_issuer_mismatch(gateway_id, expected, None)
                raise OAuthError("Authorization response is missing the iss parameter its authorization server advertises")
            return
        received = iss.rstrip("/") if ignore_trailing_slash else iss
        if received != expected:
            logger.warning("Gateway %s: authorization response issuer %s does not match the expected issuer %s", sanitize_for_log(gateway_id), sanitize_for_log(iss), sanitize_for_log(expected))
            self._record_issuer_mismatch(gateway_id, expected, iss)
            raise OAuthError("Authorization response issuer mismatch")

    async def complete_authorization_code_flow(
        self,
        gateway_id: str,
        code: str,
        state: str,
        credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
        default_redirect_uri: Optional[str] = None,
        iss: Optional[str] = None,
        *,
        validated_state: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Complete Authorization Code flow with PKCE and store tokens.

        Args:
            validated_state: Context returned by consume_and_validate_authorization_state.
            gateway_id: ID of the gateway
            code: Authorization code from callback
            state: State parameter for CSRF validation
            credentials: OAuth configuration
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format)
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)
            default_redirect_uri: Fallback used by :meth:`_apply_default_redirect_uri` when
                neither the state pinned at authorize time nor *credentials* itself carries a
                ``redirect_uri`` (e.g. a state stored before pinning existed).
            iss: The ``iss`` parameter of the authorization response, validated against the
                issuer before the code is redeemed (RFC 9207).

        Returns:
            Dict containing success status, user_id, expiration info, AND state_data
            (includes app_user_email, team_id from original OAuth initiation)

        Raises:
            OAuthError: If state validation fails or token exchange fails
        """
        # Only the shared consumption operation supplies this transaction context.
        state_data = validated_state
        if not state_data or state_data.get("gateway_id") != gateway_id or state_data.get("state") != state:
            raise OAuthError("Invalid authorization transaction")
        if not state_data:
            raise OAuthError("Invalid or expired state parameter - possible replay attack")

        # The state is consumed either way; the code never reaches a token endpoint on mismatch.
        await self.validate_authorization_response_issuer(credentials, iss, gateway_id=gateway_id)

        code_verifier = state_data.get("code_verifier")
        app_user_email = state_data.get("app_user_email")
        # team_id is surfaced to the caller via state_data in the return dict.
        # When token_storage is set, team_id is already embedded in its user_context
        # (set during initiate_authorization_code_flow) so it does not need to be
        # passed separately here.  When token_storage is None the caller uses
        # state_data["team_id"] directly to build its own TokenStorageService.
        # The variable is therefore intentionally not used at this call-site.
        _ = state_data.get("team_id")  # surfaced via state_data return value

        # Reuse the exact redirect_uri pinned at authorize time (RFC 6749 §4.1.3 requires
        # the token-exchange redirect_uri to match the one sent in the authorization
        # request) in preference to the caller-supplied credentials/default, which could
        # have drifted if the gateway's oauth_config or app_domain changed mid-flow.
        pinned_redirect_uri = state_data.get("redirect_uri")
        if pinned_redirect_uri:
            credentials = {**credentials, "redirect_uri": pinned_redirect_uri}
        else:
            # No pinned value (state stored before pinning existed, or token_storage
            # unavailable) -- fall back to the centralized default.
            credentials = self._apply_default_redirect_uri(credentials, default_redirect_uri)

        # Defence-in-depth: if app_user_email is absent from server-side
        # state (e.g. state stored by an older code path), attempt a
        # gateway-mismatch check via the legacy state parser but NEVER
        # extract identity fields from unsigned payloads (CWE-345).
        # Note: the /oauth/callback router rejects pure legacy states
        # before reaching here (allow_legacy_fallback=False), so this
        # block only fires for server-stored states that lack the email.
        if not app_user_email:
            legacy_state_payload = self._extract_legacy_state_payload(state)
            if legacy_state_payload:
                legacy_gateway_id = legacy_state_payload.get("gateway_id")
                if legacy_gateway_id and legacy_gateway_id != gateway_id:
                    raise OAuthError("State parameter gateway mismatch")
            if self.token_storage:
                logger.error("User context (app_user_email) missing from OAuth state; refusing to bind tokens (CWE-287). gateway_id=%s", gateway_id)
                raise OAuthError("User context required for OAuth token storage")
            logger.warning("User context (app_user_email) missing from OAuth state; no token_storage configured — proceeding without binding. gateway_id=%s", gateway_id)

        # Exchange code for tokens with PKCE code_verifier
        token_response = await self._exchange_code_for_tokens(credentials, code, code_verifier=code_verifier, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key)

        # Extract user information from token response
        user_id = self._extract_user_id(token_response, credentials)

        # Single decode extracts both aud and iss (best-effort, no signature verification)
        # so the callback path can learn the IdP's audience mapping and pin it to the
        # token's issuer.  See _decode_token_claims_unverified for the trust model.
        token_aud, token_iss = self._extract_aud_and_iss(token_response.get("access_token", ""))

        # Issuer pinning: when an issuer is configured, only persist the learned
        # audience if the token's iss claim matches it (trailing slashes
        # normalized, matching the convention in token_validation_service).
        # A stale or misrouted token from a different AS must not inject an
        # audience for the wrong IdP.  Passing None to store_tokens leaves any
        # previously-learned value for this user intact (it only overwrites on
        # non-None).  The check is skipped when no issuer is configured.
        expected_issuers = resolve_expected_token_issuers(credentials)
        if expected_issuers and token_aud is not None:
            if not isinstance(token_iss, str) or token_iss.rstrip("/") not in expected_issuers:
                logger.debug(
                    "Skipping learned audience persistence for gateway %s: token iss does not match configured issuer",
                    gateway_id,
                )
                token_aud = None
                token_iss = None

        # Store tokens if storage service is available
        if self.token_storage:
            # Handle scope as either string or list (OAuth providers vary)
            scope_value = token_response.get("scope", "")
            if isinstance(scope_value, list):
                scopes_list = [s for s in scope_value if isinstance(s, str)]
            elif isinstance(scope_value, str):
                scopes_list = scope_value.split() if scope_value else []
            else:
                scopes_list = []

            token_record = await self.token_storage.store_tokens(
                gateway_id=gateway_id,
                user_id=user_id,
                app_user_email=app_user_email,  # User from state
                access_token=token_response["access_token"],
                refresh_token=token_response.get("refresh_token"),
                expires_in=parse_expires_in(token_response),
                scopes=scopes_list,
                learned_aud=token_aud,
                learned_iss=token_iss,
            )

            return {
                "success": True,
                "user_id": user_id,
                "expires_at": token_record.expires_at.isoformat() if token_record.expires_at else None,
                "token_aud": token_aud,
                "token_iss": token_iss,
                "state_data": state_data,  # Include state for caller (app_user_email, team_id)
            }

        # No token storage: return raw token_response for caller to store manually
        return {
            "success": True,
            "user_id": user_id,
            "expires_at": None,
            "token_aud": token_aud,
            "token_iss": token_iss,
            "state_data": state_data,  # Include state for caller
            "token_response": token_response,  # Raw tokens for manual storage
        }

    async def get_access_token_for_user(self, gateway_id: str, app_user_email: str) -> Optional[str]:
        """Get valid access token for a specific user.

        Args:
            gateway_id: ID of the gateway
            app_user_email: ContextForge user email

        Returns:
            Valid access token or None if not available
        """
        if self.token_storage:
            return await self.token_storage.get_user_token(gateway_id, app_user_email)
        return None

    def _generate_state(self, _gateway_id: str, _app_user_email: str = None, popup: bool = False) -> str:
        """Generate an opaque state token for CSRF protection.

        Args:
            _gateway_id: Gateway identifier (reserved for compatibility with
                prior embedded-state call sites).
            _app_user_email: ContextForge user email (reserved for
                compatibility with prior embedded-state call sites).
            popup: When True, prefixes the token with ``popup.`` so the
                callback can detect that it was opened from the React UI
                popup and should respond with postMessage instead of HTML.

        Returns:
            Opaque random state token, optionally prefixed with ``popup.``
        """
        state = secrets.token_urlsafe(48)
        return f"popup.{state}" if popup else state

    @staticmethod
    def _extract_legacy_state_payload(state: str) -> Optional[Dict[str, Any]]:
        """Best-effort decode of legacy state payloads used before opaque states.

        Legacy formats supported:
        - base64url(payload || signature) where payload is JSON
        - gateway_id_random suffix format

        Security: Legacy payloads lack signature verification, so only
        ``gateway_id`` is returned — never identity-sensitive fields like
        ``app_user_email`` which could be forged (CWE-345).

        Args:
            state: Callback state token to decode.

        Returns:
            Dict containing only ``gateway_id`` when format is recognized;
            otherwise ``None``.
        """
        safe_legacy_fields = {"gateway_id"}

        try:
            state_raw = base64.urlsafe_b64decode(state.encode())
            if len(state_raw) <= 32:
                return None

            payload_bytes = state_raw[:-32]
            payload = orjson.loads(payload_bytes)
            if isinstance(payload, dict):
                # Only return gateway_id — unsigned payloads must not
                # carry identity claims.
                safe = {k: v for k, v in payload.items() if k in safe_legacy_fields}
                return safe if safe else None
        except Exception:
            # Fall back to legacy gateway_id_random format
            if "_" in state:
                gateway_id = state.split("_", 1)[0]
                if gateway_id:
                    return {"gateway_id": gateway_id}
        return None

    async def resolve_gateway_id_from_state(self, state: str, allow_legacy_fallback: bool = True) -> Optional[str]:
        """Resolve gateway ID for a callback state token without consuming it.

        Args:
            state: OAuth callback state parameter
            allow_legacy_fallback: Whether to decode legacy callback state formats.

        Returns:
            Gateway ID when resolvable, otherwise ``None``.
        """
        settings = get_settings()

        if settings.cache_type == "redis":
            redis = await _get_redis_client()
            if redis:
                try:
                    lookup_key = f"oauth:state_lookup:{state}"
                    gateway_id = await redis.get(lookup_key)
                    if gateway_id:
                        if isinstance(gateway_id, bytes):
                            gateway_id = gateway_id.decode("utf-8")
                        return gateway_id
                except Exception as e:
                    logger.warning("Failed to resolve state gateway in Redis: %s", e)

        if settings.cache_type == "database":
            try:
                # First-Party
                from mcpgateway.db import get_db, OAuthState  # pylint: disable=import-outside-toplevel

                db_gen = get_db()
                db = next(db_gen)
                try:
                    oauth_state = db.query(OAuthState).filter(OAuthState.state == state).first()
                    if oauth_state:
                        return oauth_state.gateway_id
                finally:
                    db_gen.close()
            except Exception as e:
                logger.warning("Failed to resolve state gateway in database: %s", e)

        async with _state_lock:
            now = datetime.now(timezone.utc)
            expired_keys = [key for key, data in _oauth_states.items() if datetime.fromisoformat(data["expires_at"]) < now]
            for key in expired_keys:
                expired_state = _oauth_states[key].get("state")
                del _oauth_states[key]
                if expired_state:
                    _oauth_state_lookup.pop(expired_state, None)
            gateway_id = _oauth_state_lookup.get(state)
            if gateway_id:
                return gateway_id

        if allow_legacy_fallback:
            legacy_payload = self._extract_legacy_state_payload(state)
            if legacy_payload:
                return legacy_payload.get("gateway_id")
        return None

    async def _store_authorization_state(
        self,
        gateway_id: str,
        state: str,
        code_verifier: Optional[str] = None,
        app_user_email: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        team_id: Optional[str] = None,
        browser_binding_hash: Optional[str] = None,
    ) -> None:
        """Store authorization state for validation with TTL.

        Args:
            gateway_id: ID of the gateway
            state: State parameter to store
            code_verifier: Optional PKCE code verifier (RFC 7636)
            app_user_email: Requesting user email for token association
            redirect_uri: The redirect_uri sent in the authorization request, pinned here so
                ``complete_authorization_code_flow`` can reuse the exact same value at token
                exchange time (RFC 6749 §4.1.3) instead of recomputing it from live gateway
                state, which could have changed between authorize and callback.
            browser_binding_hash: Digest of the initiating browser transaction secret.
            team_id: Team ID from JWT for Vault token storage path
        """
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=STATE_TTL_SECONDS)
        settings = get_settings()

        # Try Redis first for distributed storage
        if settings.cache_type == "redis":
            redis = await _get_redis_client()
            if redis:
                try:
                    state_key = f"oauth:state:{gateway_id}:{state}"
                    lookup_key = f"oauth:state_lookup:{state}"
                    state_data = {
                        "state": state,
                        "gateway_id": gateway_id,
                        "code_verifier": code_verifier,
                        "app_user_email": app_user_email,
                        "redirect_uri": redirect_uri,
                        "team_id": team_id,
                        "browser_binding_hash": browser_binding_hash,
                        "expires_at": expires_at.isoformat(),
                        "used": False,
                    }
                    # Store in Redis with TTL
                    await redis.setex(state_key, STATE_TTL_SECONDS, orjson.dumps(state_data))
                    await redis.setex(lookup_key, STATE_TTL_SECONDS, gateway_id)
                    logger.debug("Stored OAuth state in Redis for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                    return
                except Exception as e:
                    logger.warning("Failed to store state in Redis: %s, falling back", e)

        # Try database storage for multi-worker deployments
        if settings.cache_type == "database":
            try:
                # First-Party
                from mcpgateway.db import get_db, OAuthState  # pylint: disable=import-outside-toplevel

                db_gen = get_db()
                db = next(db_gen)
                try:
                    # Clean up expired states first
                    db.query(OAuthState).filter(OAuthState.expires_at < datetime.now(timezone.utc)).delete()

                    # Store new state with code_verifier and team_id
                    oauth_state_kwargs = {
                        "gateway_id": gateway_id,
                        "state": state,
                        "code_verifier": code_verifier,
                        "expires_at": expires_at,
                        "used": False,
                    }
                    if hasattr(OAuthState, "app_user_email"):
                        oauth_state_kwargs["app_user_email"] = app_user_email
                    if hasattr(OAuthState, "redirect_uri"):
                        oauth_state_kwargs["redirect_uri"] = redirect_uri
                    if hasattr(OAuthState, "team_id") and team_id:
                        oauth_state_kwargs["team_id"] = team_id

                    oauth_state_kwargs["browser_binding_hash"] = browser_binding_hash
                    oauth_state = OAuthState(**oauth_state_kwargs)
                    db.add(oauth_state)
                    db.commit()
                    logger.debug("Stored OAuth state in database for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                    return
                finally:
                    db_gen.close()
            except Exception as e:
                logger.warning("Failed to store state in database: %s, falling back to memory", e)

        # Fallback to in-memory storage for development
        async with _state_lock:
            # Clean up expired states first
            now = datetime.now(timezone.utc)
            state_key = f"oauth:state:{gateway_id}:{state}"
            state_data = {
                "state": state,
                "gateway_id": gateway_id,
                "code_verifier": code_verifier,
                "app_user_email": app_user_email,
                "redirect_uri": redirect_uri,
                "team_id": team_id,
                "browser_binding_hash": browser_binding_hash,
                "expires_at": expires_at.isoformat(),
                "used": False,
            }
            expired_states = [key for key, data in _oauth_states.items() if datetime.fromisoformat(data["expires_at"]) < now]
            for key in expired_states:
                expired_state_value = _oauth_states[key].get("state")
                del _oauth_states[key]
                if expired_state_value:
                    _oauth_state_lookup.pop(expired_state_value, None)
                logger.debug("Cleaned up expired state: %s...", key[:20])

            # Store the new state with expiration
            _oauth_states[state_key] = state_data
            _oauth_state_lookup[state] = gateway_id
            logger.debug("Stored OAuth state in memory for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))

    async def _validate_authorization_state(self, gateway_id: str, state: str) -> bool:
        """Validate authorization state parameter and mark as used.

        Args:
            gateway_id: ID of the gateway
            state: State parameter to validate

        Returns:
            True if state is valid and not yet used, False otherwise
        """
        settings = get_settings()

        # Try Redis first for distributed storage
        if settings.cache_type == "redis":
            redis = await _get_redis_client()
            if redis:
                try:
                    state_key = f"oauth:state:{gateway_id}:{state}"
                    lookup_key = f"oauth:state_lookup:{state}"
                    # Get and delete state atomically (single-use)
                    state_json = await redis.getdel(state_key)
                    await redis.delete(lookup_key)
                    if not state_json:
                        logger.warning("State not found in Redis for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                        return False

                    state_data = orjson.loads(state_json)

                    # Parse expires_at as timezone-aware datetime. If the stored value
                    # is naive, assume UTC for compatibility.
                    try:
                        expires_at = datetime.fromisoformat(state_data["expires_at"])
                    except Exception:
                        # Fallback: try parsing without microseconds/offsets
                        expires_at = datetime.strptime(state_data["expires_at"], "%Y-%m-%dT%H:%M:%S")

                    if expires_at.tzinfo is None:
                        # Assume UTC for naive timestamps
                        expires_at = expires_at.replace(tzinfo=timezone.utc)

                    # Check if state has expired
                    if expires_at < datetime.now(timezone.utc):
                        logger.warning("State has expired for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                        return False

                    # Check if state was already used (should not happen with getdel)
                    if state_data.get("used", False):
                        logger.warning("State was already used for gateway %s - possible replay attack", SecurityValidator.sanitize_log_message(gateway_id))
                        return False

                    logger.debug("Successfully validated OAuth state from Redis for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                    return True
                except Exception as e:
                    logger.warning("Failed to validate state in Redis: %s, falling back", e)

        # Try database storage for multi-worker deployments
        if settings.cache_type == "database":
            try:
                # First-Party
                from mcpgateway.db import get_db, OAuthState  # pylint: disable=import-outside-toplevel

                db_gen = get_db()
                db = next(db_gen)
                try:
                    # Find the state
                    oauth_state = db.query(OAuthState).filter(OAuthState.gateway_id == gateway_id, OAuthState.state == state).first()

                    if not oauth_state:
                        logger.warning("State not found in database for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                        return False

                    # Check if state has expired
                    # Ensure oauth_state.expires_at is timezone-aware. If naive, assume UTC.
                    expires_at = oauth_state.expires_at
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)

                    if expires_at < datetime.now(timezone.utc):
                        logger.warning("State has expired for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                        db.delete(oauth_state)
                        db.commit()
                        return False

                    # Check if state was already used
                    if oauth_state.used:
                        logger.warning("State has already been used for gateway %s - possible replay attack", SecurityValidator.sanitize_log_message(gateway_id))
                        return False

                    # Mark as used and delete (single-use)
                    db.delete(oauth_state)
                    db.commit()
                    logger.debug("Successfully validated OAuth state from database for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                    return True
                finally:
                    db_gen.close()
            except Exception as e:
                logger.warning("Failed to validate state in database: %s, falling back to memory", e)

        # Fallback to in-memory storage for development
        state_key = f"oauth:state:{gateway_id}:{state}"
        async with _state_lock:
            state_data = _oauth_states.get(state_key)

            # Check if state exists
            if not state_data:
                logger.warning("State not found in memory for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                return False

            # Parse and normalize expires_at to timezone-aware datetime
            expires_at = datetime.fromisoformat(state_data["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)

            if expires_at < datetime.now(timezone.utc):
                logger.warning("State has expired for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
                del _oauth_states[state_key]  # Clean up expired state
                _oauth_state_lookup.pop(state, None)
                return False

            # Check if state has already been used (prevent replay)
            if state_data.get("used", False):
                logger.warning("State has already been used for gateway %s - possible replay attack", SecurityValidator.sanitize_log_message(gateway_id))
                return False

            # Mark state as used and remove it (single-use)
            del _oauth_states[state_key]
            _oauth_state_lookup.pop(state, None)
            logger.debug("Successfully validated OAuth state from memory for gateway %s", SecurityValidator.sanitize_log_message(gateway_id))
            return True

    async def consume_and_validate_authorization_state(self, gateway_id: str, state: str, browser_binding: Optional[str]) -> Dict[str, Any]:
        """Consume a transaction and validate its initiating browser.

        Args:
            gateway_id: Gateway resolved from server-side state.
            state: Opaque authorization transaction identifier.
            browser_binding: Secret from the transaction cookie.

        Returns:
            Validated server-side transaction context.

        Raises:
            OAuthError: If the transaction or browser binding is invalid.
        """
        context = await self._validate_and_retrieve_state(gateway_id, state)
        expected = context.get("browser_binding_hash") if context else None
        if not browser_binding or len(browser_binding) > 128 or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise OAuthError("Invalid authorization transaction; restart authorization", error_code="invalid_state")
        actual = hashlib.sha256(browser_binding.encode()).hexdigest()
        if not secrets.compare_digest(expected, actual):
            raise OAuthError("Invalid authorization transaction; restart authorization", error_code="invalid_state")
        return context

    async def _validate_and_retrieve_state(self, gateway_id: str, state: str) -> Optional[Dict[str, Any]]:
        """Validate state and return full state data including code_verifier.

        Args:
            gateway_id: ID of the gateway
            state: State parameter to validate

        Returns:
            Dict with state data including code_verifier, or None if invalid/expired
        """
        settings = get_settings()

        # Try Redis first
        if settings.cache_type == "redis":
            redis = await _get_redis_client()
            if redis:
                try:
                    state_key = f"oauth:state:{gateway_id}:{state}"
                    lookup_key = f"oauth:state_lookup:{state}"
                    state_json = await redis.getdel(state_key)  # Atomic get+delete
                    await redis.delete(lookup_key)
                    if not state_json:
                        return None

                    state_data = orjson.loads(state_json)

                    # Check expiration
                    try:
                        expires_at = datetime.fromisoformat(state_data["expires_at"])
                    except Exception:
                        expires_at = datetime.strptime(state_data["expires_at"], "%Y-%m-%dT%H:%M:%S")

                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)

                    if expires_at < datetime.now(timezone.utc):
                        return None

                    return state_data
                except Exception as e:
                    logger.warning("Failed to validate state in Redis: %s, falling back", e)

        # Try database
        if settings.cache_type == "database":
            try:
                # First-Party
                from mcpgateway.db import get_db, OAuthState  # pylint: disable=import-outside-toplevel

                db_gen = get_db()
                db = next(db_gen)
                try:
                    oauth_state = db.query(OAuthState).filter(OAuthState.gateway_id == gateway_id, OAuthState.state == state).first()

                    if not oauth_state:
                        return None

                    # A conditional claim prevents two workers from redeeming the same state.
                    claimed = (
                        db.query(OAuthState)
                        .filter(OAuthState.id == oauth_state.id, OAuthState.used.is_(False), OAuthState.expires_at > datetime.now(timezone.utc))
                        .update({"used": True}, synchronize_session=False)
                    )
                    if claimed != 1:
                        db.rollback()
                        return None

                    # Check expiration
                    expires_at = oauth_state.expires_at
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)

                    if expires_at < datetime.now(timezone.utc):
                        db.delete(oauth_state)
                        db.commit()
                        return None

                    # Check if already used
                    if oauth_state.used:
                        return None

                    # Build state data
                    state_data = {
                        "state": oauth_state.state,
                        "gateway_id": oauth_state.gateway_id,
                        "code_verifier": oauth_state.code_verifier,
                        "browser_binding_hash": oauth_state.browser_binding_hash,
                        "expires_at": oauth_state.expires_at.isoformat(),
                    }
                    if hasattr(oauth_state, "app_user_email"):
                        state_data["app_user_email"] = getattr(oauth_state, "app_user_email", None)
                    if hasattr(oauth_state, "redirect_uri"):
                        state_data["redirect_uri"] = getattr(oauth_state, "redirect_uri", None)
                    if hasattr(oauth_state, "team_id"):
                        state_data["team_id"] = getattr(oauth_state, "team_id", None)

                    # Mark as used and delete
                    db.delete(oauth_state)
                    db.commit()

                    return state_data
                finally:
                    db_gen.close()
            except Exception as e:
                logger.warning("Failed to validate state in database: %s", e)

        # Fallback to in-memory
        state_key = f"oauth:state:{gateway_id}:{state}"
        async with _state_lock:
            state_data = _oauth_states.get(state_key)
            if not state_data:
                return None

            # Check expiration
            expires_at = datetime.fromisoformat(state_data["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)

            if expires_at < datetime.now(timezone.utc):
                del _oauth_states[state_key]
                _oauth_state_lookup.pop(state, None)
                return None

            # Remove from memory (single-use)
            del _oauth_states[state_key]
            _oauth_state_lookup.pop(state, None)
            return state_data

    def _create_authorization_url(self, credentials: Dict[str, Any], state: str) -> tuple[str, str]:
        """Create authorization URL with state parameter.

        Args:
            credentials: OAuth configuration
            state: State parameter for CSRF protection

        Returns:
            Tuple of (authorization_url, state)
        """
        client_id = credentials["client_id"]
        redirect_uri = credentials["redirect_uri"]
        authorization_url = credentials["authorization_url"]
        scopes = credentials.get("scopes", [])

        # Create OAuth2 session
        oauth = OAuth2Session(client_id, redirect_uri=redirect_uri, scope=scopes)

        # Generate authorization URL with state for CSRF protection
        auth_url, state = oauth.authorization_url(authorization_url, state=state)

        return auth_url, state

    @staticmethod
    def _is_microsoft_entra_v2_endpoint(endpoint_url: Any) -> bool:
        """Return True when endpoint matches Microsoft Entra v2 login endpoints.

        Args:
            endpoint_url: OAuth endpoint URL to check

        Returns:
            True if the endpoint is a Microsoft Entra v2 OAuth endpoint
        """
        if not isinstance(endpoint_url, str) or not endpoint_url:
            return False

        parsed = urlparse(endpoint_url)
        host = (parsed.hostname or "").lower()
        path = parsed.path.lower()

        return host in OAuthManager._ENTRA_HOSTS and "/oauth2/v2.0/" in path

    @staticmethod
    def _is_enabled_flag(value: Any) -> bool:
        """Parse boolean-like config values from oauth_config.

        Args:
            value: Config value to interpret as boolean

        Returns:
            True if value represents an enabled/truthy setting
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return False

    def _should_include_resource_parameter(self, credentials: Dict[str, Any], scopes: Any) -> bool:
        """Determine whether RFC 8707 resource should be sent for this request.

        Args:
            credentials: OAuth configuration containing resource and endpoint URLs
            scopes: OAuth scopes for the request

        Returns:
            True if the resource parameter should be included in the request
        """
        if not credentials.get("resource"):
            return False

        if self._is_enabled_flag(credentials.get("omit_resource")):
            return False

        # Microsoft Entra v2 does not accept legacy resource with v2 scope-based requests.
        if scopes and (self._is_microsoft_entra_v2_endpoint(credentials.get("authorization_url")) or self._is_microsoft_entra_v2_endpoint(credentials.get("token_url"))):
            logger.info("Omitting OAuth resource parameter for Microsoft Entra v2 scope-based flow")
            return False

        return True

    def _create_authorization_url_with_pkce(self, credentials: Dict[str, Any], state: str, code_challenge: str, code_challenge_method: str) -> str:
        """Create authorization URL with PKCE parameters (RFC 7636).

        Args:
            credentials: OAuth configuration
            state: State parameter for CSRF protection
            code_challenge: PKCE code challenge
            code_challenge_method: PKCE method (S256)

        Returns:
            Authorization URL string with PKCE parameters
        """
        client_id = credentials["client_id"]
        redirect_uri = credentials["redirect_uri"]
        authorization_url = credentials["authorization_url"]
        scopes = credentials.get("scopes", [])

        # Build authorization parameters
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state, "code_challenge": code_challenge, "code_challenge_method": code_challenge_method}

        # Add scopes if present
        if scopes:
            params["scope"] = " ".join(scopes) if isinstance(scopes, list) else scopes

        # Add audience parameter if configured (for Atlassian, Auth0, and other non-RFC-8707 providers)
        audience = self._validate_and_extract_audience(credentials)
        if audience:
            params["audience"] = audience
            logger.debug("Including audience parameter in authorization URL: %s", sanitize_for_log(audience))

        # Add resource parameter for JWT access token (RFC 8707)
        # The resource is the MCP server URL, set by oauth_router.py
        resource = credentials.get("resource")
        if self._should_include_resource_parameter(credentials, scopes):
            params["resource"] = resource  # urlencode with doseq=True handles lists

        # Build full URL (doseq=True handles list values like multiple resource params)
        query_string = urlencode(params, doseq=True)
        return f"{authorization_url}?{query_string}"

    async def _exchange_code_for_tokens(
        self, credentials: Dict[str, Any], code: str, code_verifier: str = None, ca_certificate: Optional[str] = None, client_cert: Optional[str] = None, client_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """Exchange authorization code for tokens with PKCE support.

        Args:
            credentials: OAuth configuration
            code: Authorization code from callback
            code_verifier: Optional PKCE code verifier (RFC 7636)
            ca_certificate: Optional custom CA certificate for SSL verification (PEM format).
                When provided along with ``client_cert``/``client_key``, creates an
                isolated HTTP client with custom SSL context instead of using the
                shared client. This enables OAuth token exchange with self-signed or
                custom CA upstream OAuth servers and/or mTLS authentication.
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)

        Returns:
            Token response dictionary

        Raises:
            OAuthError: If token exchange fails
        """
        runtime_credentials = await self._prepare_runtime_credentials(credentials, "authorization_code_exchange_with_pkce")
        token_url = runtime_credentials["token_url"]
        redirect_uri = runtime_credentials["redirect_uri"]

        # Prepare token exchange data and apply the configured client
        # authentication method (RFC 6749 / RFC 7591 / RFC 7523).
        token_data: Dict[str, Any] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials)

        # Add PKCE code_verifier if present (RFC 7636)
        if code_verifier:
            token_data["code_verifier"] = code_verifier

        # Add audience parameter if configured (for Atlassian, Auth0, and other non-RFC-8707 providers)
        audience = self._validate_and_extract_audience(runtime_credentials)
        if audience:
            token_data["audience"] = audience
            logger.debug("Including audience parameter in token exchange: %s", sanitize_for_log(audience))

        # Add resource parameter to request JWT access token (RFC 8707)
        # The resource identifies the MCP server (resource server), not the OAuth server
        resource = runtime_credentials.get("resource")
        scopes = runtime_credentials.get("scopes", [])
        if self._should_include_resource_parameter(credentials, scopes):
            if isinstance(resource, list):
                # RFC 8707 allows multiple resource parameters - use list of tuples
                form_data: list[tuple[str, str]] = list(token_data.items())
                for r in resource:
                    if r:
                        form_data.append(("resource", r))
                token_data = form_data  # type: ignore[assignment]
            else:
                token_data["resource"] = resource

        # Exchange code for token with retries
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(token_url, token_data, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key, headers=headers)
                response.raise_for_status()

                token_response = self._parse_token_response(response)

                if "access_token" not in token_response:
                    raise OAuthError("No access_token in token response.", error_code=response_oauth_code(response) or "token_exchange_failed")

                logger.info("""Successfully exchanged authorization code for tokens""")
                return token_response

            except httpx.HTTPError as e:
                error_response = getattr(e, "response", None)
                error_code = "token_url_unreachable" if isinstance(e, httpx.RequestError) else (response_oauth_code(error_response) if error_response is not None else None) or "token_exchange_failed"
                failure = oauth_failure(error_code)
                logger.warning("Token exchange attempt %s failed: %s", attempt + 1, failure.code)
                permanent_failure = isinstance(error_response, httpx.Response) and 400 <= error_response.status_code < 500
                if attempt == self.max_retries - 1 or permanent_failure:
                    raise OAuthError(failure.message, error_code=failure.code) from None
                await asyncio.sleep(2**attempt)

        # This should never be reached due to the exception above, but needed for type safety
        raise OAuthError("Failed to exchange code for token after all retry attempts")

    async def refresh_token(
        self,
        refresh_token: str,
        credentials: Dict[str, Any],
        ca_certificate: Optional[str] = None,
        client_cert: Optional[str] = None,
        client_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Refresh an expired access token using a refresh token.

        Args:
            refresh_token: The refresh token to use
            credentials: OAuth configuration including client_id, client_secret, token_url
            ca_certificate: Optional custom CA certificate (PEM format or file path) to use
                instead of system trust store. When provided, creates an isolated HTTP client
                instead of using the shared client. This enables OAuth token refresh
                with self-signed or custom CA upstream OAuth servers.
            client_cert: Optional client certificate for mTLS (PEM format or file path)
            client_key: Optional client private key for mTLS (PEM format or file path)

        Returns:
            Dict containing new access_token, optional refresh_token, and expires_in

        Raises:
            OAuthError: If token refresh fails
        """
        if not refresh_token:
            raise OAuthError("No refresh token available")

        runtime_credentials = await self._prepare_runtime_credentials(credentials, "refresh_token")
        token_url = runtime_credentials.get("token_url")
        if not token_url:
            raise OAuthError("No token URL configured for OAuth provider")

        client_id = runtime_credentials.get("client_id")

        if not client_id:
            raise OAuthError("No client_id configured for OAuth provider")

        # Prepare token refresh request and apply the configured client
        # authentication method (RFC 6749 / RFC 7523).
        token_data: Dict[str, Any] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        headers: Dict[str, str] = {}
        await self._apply_token_endpoint_auth(token_data, headers, runtime_credentials)

        # Add audience parameter if configured (for Atlassian, Auth0, and other non-RFC-8707 providers)
        audience = self._validate_and_extract_audience(runtime_credentials)
        if audience:
            token_data["audience"] = audience
            logger.debug("Including audience parameter in token refresh: %s", sanitize_for_log(audience))

        # Add resource parameter for JWT access token (RFC 8707)
        # Must be included in refresh requests to maintain JWT token type
        resource = runtime_credentials.get("resource")
        scopes = runtime_credentials.get("scopes", [])
        if self._should_include_resource_parameter(credentials, scopes):
            if isinstance(resource, list):
                # RFC 8707 allows multiple resource parameters - use list of tuples
                form_data: list[tuple[str, str]] = list(token_data.items())
                for r in resource:
                    if r:
                        form_data.append(("resource", r))
                token_data = form_data  # type: ignore[assignment]
            else:
                token_data["resource"] = resource

        # Attempt token refresh with retries
        for attempt in range(self.max_retries):
            await self._refresh_client_assertion(token_data, runtime_credentials)
            try:
                response = await self._post_token_request(token_url, token_data, ca_certificate=ca_certificate, client_cert=client_cert, client_key=client_key, headers=headers)
                if response.status_code == 200:
                    token_response = self._parse_token_response(response)

                    # Validate required fields
                    if "access_token" not in token_response:
                        raise OAuthError(f"No access_token in refresh response: {self._redact_token_response(token_response)}")

                    logger.info("Successfully refreshed OAuth token")
                    return token_response

                # Bound and redact the body before surfacing it. Some providers echo
                # request parameters (including refresh_token / client_secret) in error
                # responses, and HTML error pages can be unbounded — both leak via logs
                # and OAuthError messages without this scrub.
                parsed_error_response = self._parse_token_response(response)

                if response.status_code in [400, 401]:
                    error_code = parsed_error_response.get("error", "")
                    error_payload = self._redact_token_response(parsed_error_response)
                    if error_code == "invalid_grant":
                        raise OAuthInvalidGrantError(f"Refresh token permanently invalid (invalid_grant): {error_payload}")
                    raise OAuthError(f"Refresh token invalid or expired: {error_payload}")
                error_payload = self._redact_token_response(parsed_error_response)
                logger.warning("Token refresh failed with status %s: %s", response.status_code, error_payload)

            except httpx.HTTPError as e:
                logger.warning("Token refresh attempt %s failed: %s", attempt + 1, str(e))
                if attempt == self.max_retries - 1:
                    raise OAuthError(f"Failed to refresh token after {self.max_retries} attempts: {unexpected_error_detail(e)}")
                await asyncio.sleep(2**attempt)  # Exponential backoff

        raise OAuthError("Failed to refresh token after all retry attempts")

    def _extract_user_id(self, token_response: Dict[str, Any], credentials: Dict[str, Any]) -> str:
        """Extract user ID from token response.

        Args:
            token_response: Response from token exchange
            credentials: OAuth configuration

        Returns:
            User ID string
        """
        # Try to extract user ID from various common fields in token response
        # Different OAuth providers use different field names

        # Check for 'sub' (subject) - JWT standard
        if "sub" in token_response:
            return token_response["sub"]

        # Check for 'user_id' - common in some OAuth responses
        if "user_id" in token_response:
            return token_response["user_id"]

        # Check for 'id' - also common
        if "id" in token_response:
            return token_response["id"]

        # Fallback to client_id if no user info is available
        if credentials.get("client_id"):
            return credentials["client_id"]

        # Final fallback
        return "unknown_user"

    @staticmethod
    def _decode_token_claims_unverified(access_token: str) -> Dict[str, Any]:
        """Best-effort decode of JWT claims **without** signature verification.

        Trust model (do not relax without re-evaluating):

        * Signatures, expiration, issuer, and audience are NOT validated here.
          The decoded claims are used only for *non-authoritative* metadata
          extraction (audience learning, issuer pinning) at the moment the
          token is received from the AS during the authorization-code
          callback.
        * The immediate trust boundary is the TLS connection to the
          admin-configured token endpoint as a response to a callback we
          initiated.  That makes the token's contents reliable enough for
          metadata, but not for authorization decisions.
        * Authorization-relevant validation happens upstream when the token
          is presented to the protected resource server.  This codebase's
          local ``_validate_audience`` / ``validate_oauth_token_claims``
          path also runs without signature verification (see
          ``mcpgateway/services/token_validation_service.py``); it is
          informational only, not a security boundary.

        Args:
            access_token: The raw access token string.

        Returns:
            Decoded claims as a dict, or an empty dict for opaque tokens or
            decode failures.
        """
        if not access_token:
            return {}
        try:
            claims = jwt.decode(
                access_token,
                options={"verify_signature": False, "verify_aud": False, "verify_iss": False, "verify_exp": False},
                algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "HS256", "HS384", "HS512", "EdDSA"],
            )
        except Exception as exc:  # noqa: BLE001
            # DEBUG-only: opaque/non-JWT access tokens are normal for some IdPs,
            # so this is not a warning.  But operators chasing "audience never
            # learned" need a breadcrumb to distinguish "token was opaque" from
            # "JWT library raised something unexpected".  Log only the exception
            # class name — the exception's string form can echo attacker-controlled
            # parsing details from malformed tokens.
            logger.debug("Unverified JWT decode failed: %s", type(exc).__name__)
            return {}
        return claims if isinstance(claims, dict) else {}

    @staticmethod
    def _coerce_aud_claim(aud: Any) -> Optional[Union[str, List[str]]]:
        """Coerce a raw ``aud`` claim to a well-shaped, non-empty audience value or ``None``.

        Empty strings, empty lists, and lists containing empty/whitespace-only strings
        are rejected as ``None`` so a malformed IdP response cannot overwrite a
        previously-learned per-user audience via ``TokenStorageService.store_tokens``
        (whose ``if learned_aud is not None`` guard would otherwise pass through an
        empty value and silently clobber good state).

        Args:
            aud: Raw claim value.

        Returns:
            The ``aud`` claim as a non-empty ``str`` or non-empty ``list[str]`` of
            non-empty strings, otherwise ``None``.
        """
        if isinstance(aud, str):
            return aud if aud.strip() else None
        if isinstance(aud, list) and aud and all(isinstance(item, str) and item.strip() for item in aud):
            return aud
        return None

    @staticmethod
    def _coerce_iss_claim(iss: Any) -> Optional[str]:
        """Coerce a raw ``iss`` claim to a non-empty string or ``None``.

        Args:
            iss: Raw claim value.

        Returns:
            The ``iss`` claim as a non-empty string, otherwise ``None``.
        """
        if isinstance(iss, str) and iss:
            return iss
        return None

    @staticmethod
    def _extract_aud_and_iss(access_token: str) -> tuple[Optional[Union[str, List[str]]], Optional[str]]:
        """Extract ``aud`` and ``iss`` from a JWT access token in a single decode.

        The callback path needs both claims (audience learning + issuer pinning),
        and each decode is measurable overhead on every OAuth callback. Sharing
        one decode halves that cost. No signature verification is performed;
        see ``_decode_token_claims_unverified`` for the trust model.

        Args:
            access_token: The raw access token string.

        Returns:
            ``(aud, iss)`` where each element follows the same shape rules as
            :meth:`_coerce_aud_claim` / :meth:`_coerce_iss_claim`.
        """
        claims = OAuthManager._decode_token_claims_unverified(access_token)
        return OAuthManager._coerce_aud_claim(claims.get("aud")), OAuthManager._coerce_iss_claim(claims.get("iss"))


class OAuthError(Exception):
    """OAuth-related errors.

    Examples:
        >>> try:
        ...     raise OAuthError("Token acquisition failed")
        ... except OAuthError as e:
        ...     str(e)
        'Token acquisition failed'
        >>> try:
        ...     raise OAuthError("Invalid grant type")
        ... except Exception as e:
        ...     isinstance(e, OAuthError)
        True
    """

    def __init__(self, message: str, *, error_code: str = "oauth_error"):
        """Preserve safe structured failure evidence for callback consumers.

        Args:
            message: Internal error description.
            error_code: Allowlisted provider or internal error code.
        """
        super().__init__(message)
        failure = oauth_failure(error_code)
        self.error_code = failure.code
        self.reauthorization_required = failure.reauthorization_required


class OAuthTokenExchangeError(OAuthError):
    """Raised when an RFC 8693 token exchange or its actor token request fails.

    ``stage`` is ``actor`` when the actor token could not be obtained, and
    ``exchange`` when the exchange request itself failed. The token endpoint
    fields are ``None`` when no response arrived, for example on a network error.

    Examples:
        >>> err = OAuthTokenExchangeError("denied", status_code=401, error_code="invalid_client")
        >>> err.stage, err.status_code, err.error_code, err.error_description
        ('exchange', 401, 'invalid_client', None)
        >>> isinstance(OAuthTokenExchangeError("x", stage="actor"), OAuthError)
        True
    """

    def __init__(self, message: str, *, stage: str = "exchange", status_code: Optional[int] = None, error_code: Optional[str] = None, error_description: Optional[str] = None) -> None:
        """Initialize with message, failure stage, and token endpoint response fields.

        Args:
            message: Human-readable error description. Never carries a token value.
            stage: ``actor`` or ``exchange``.
            status_code: HTTP status of the token endpoint response, if any.
            error_code: RFC 6749 §5.2 ``error`` value of the response, if any.
            error_description: ``error_description`` value of the response, if any.
        """
        super().__init__(message)
        self.stage = stage
        self.status_code = status_code
        self.error_code = error_code
        self.error_description = error_description


class OAuthInvalidGrantError(OAuthError):
    """Raised when the OAuth token endpoint returns ``error: invalid_grant``.

    Signals a permanent, irrecoverable refresh-token failure per RFC 6749 §5.2.
    The refresh token has been revoked, expired, or does not match the
    authorization grant.  Callers should delete the stored token and prompt the
    user to re-authorize.

    Examples:
        >>> err = OAuthInvalidGrantError("invalid_grant: token revoked")
        >>> isinstance(err, OAuthError)
        True
        >>> isinstance(err, OAuthInvalidGrantError)
        True
    """


class OAuthRequiredError(OAuthError):
    """Raised when a server requires OAuth but the caller is unauthenticated.

    Carries ``server_id`` so the middleware can identify which server
    triggered the rejection when constructing the ``WWW-Authenticate``
    header.

    Examples:
        >>> err = OAuthRequiredError("auth required", server_id="s1")
        >>> err.server_id
        's1'
        >>> isinstance(err, OAuthError)
        True
    """

    def __init__(self, message: str, *, server_id: str = "") -> None:
        """Initialize with message and optional server_id.

        Args:
            message: Human-readable error description.
            server_id: Virtual-server identifier that triggered the rejection.
        """
        super().__init__(message)
        self.server_id = server_id


class OAuthEnforcementUnavailableError(OAuthError):
    """Raised when OAuth enforcement cannot be performed due to infrastructure failure.

    Used when the database or other backing services needed to check a
    server's ``oauth_enabled`` flag are unavailable.  The middleware
    translates this into an HTTP 503 to avoid silently allowing
    unauthenticated access (fail-closed).

    Examples:
        >>> err = OAuthEnforcementUnavailableError("DB down", server_id="s1")
        >>> err.server_id
        's1'
        >>> isinstance(err, OAuthError)
        True
    """

    def __init__(self, message: str, *, server_id: str = "") -> None:
        """Initialize with message and optional server_id.

        Args:
            message: Human-readable error description.
            server_id: Virtual-server identifier that triggered the rejection.
        """
        super().__init__(message)
        self.server_id = server_id


def parse_expires_in(token_response: Dict[str, Any]) -> Optional[int]:
    """Parse and validate the ``expires_in`` field from an OAuth token response.

    RFC 6749 §5.1 marks ``expires_in`` as RECOMMENDED (not REQUIRED). When the
    field is absent or null, the gateway records ``expires_at`` as ``None`` and
    the token is treated as having no known local expiry, subject to the
    stale-token cleanup policy in
    :meth:`mcpgateway.services.token_storage_service.TokenStorageService.cleanup_expired_tokens`.

    Args:
        token_response: Raw OAuth token response dict from the provider.

    Returns:
        ``int`` lifetime in seconds when the provider supplied a non-negative
        integer (or numeric string convertible to one), or ``None`` when the
        field is absent or explicitly null.

    Raises:
        OAuthError: If ``expires_in`` is present but malformed (negative,
            non-numeric, or a non-scalar type).

    Examples:
        >>> parse_expires_in({"expires_in": 3600})
        3600
        >>> parse_expires_in({"expires_in": "3600"})
        3600
        >>> parse_expires_in({"expires_in": 0})
        0
        >>> parse_expires_in({}) is None
        True
        >>> parse_expires_in({"expires_in": None}) is None
        True
        >>> try:
        ...     parse_expires_in({"expires_in": -1})
        ... except OAuthError as exc:
        ...     "negative" in str(exc)
        True
        >>> try:
        ...     parse_expires_in({"expires_in": "garbage"})
        ... except OAuthError as exc:
        ...     "Invalid expires_in" in str(exc)
        True
    """
    raw = token_response.get("expires_in")
    if raw is None:
        return None
    # Reject bools (True/False are int subclasses in Python) and any non-scalar types.
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise OAuthError(f"Invalid expires_in from OAuth provider: {raw!r}")
    # Sign-check the original numeric BEFORE int() truncation, otherwise int(-0.5) == 0
    # would bypass the negative check.
    if isinstance(raw, (int, float)) and raw < 0:
        raise OAuthError(f"Invalid expires_in from OAuth provider (negative): {raw}")
    # RFC 6749 §5.1 specifies integer seconds; reject non-integral floats explicitly.
    if isinstance(raw, float) and not raw.is_integer():
        raise OAuthError(f"Invalid expires_in from OAuth provider (non-integer): {raw}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise OAuthError(f"Invalid expires_in from OAuth provider: {raw!r}") from exc
    if value < 0:
        raise OAuthError(f"Invalid expires_in from OAuth provider (negative): {value}")
    return value
