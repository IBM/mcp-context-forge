# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/ssl_context_cache.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

SSL context caching utilities for ContextForge services.

This module provides caching for SSL contexts to avoid repeatedly creating
them for the same CA certificates, improving performance for services that
make many SSL connections.
"""

# Standard
from datetime import datetime, timedelta
import hashlib
import logging
import os
import ssl
import tempfile

# First-Party
from mcpgateway.config_sections import SSLCacheSettings

logger = logging.getLogger(__name__)

# Cache for SSL contexts keyed by SSL parameter hash
_ssl_context_cache: dict[str, ssl.SSLContext] = {}
_ssl_context_cache_timestamps: dict[str, datetime] = {}

cache_settings = SSLCacheSettings()
_SSL_CONTEXT_CACHE_MAX_SIZE = cache_settings.ssl_context_cache_max_size
_SSL_CONTEXT_CACHE_TTL = cache_settings.ssl_context_cache_ttl


def _is_expired(cache_key: str) -> bool:
    """Check if a cached SSL context entry has expired based on TTL.

    Args:
        cache_key: The cache key to check for expiration.

    Returns:
        True if the entry has expired and should be refreshed, False otherwise.
    """
    if _SSL_CONTEXT_CACHE_TTL is None:
        return False
    created_at = _ssl_context_cache_timestamps.get(cache_key)
    if created_at is None:
        return False

    return datetime.now() - created_at > timedelta(seconds=_SSL_CONTEXT_CACHE_TTL)


def _is_pem(value: str) -> bool:
    """Check if a string looks like inline PEM content rather than a file path.

    Args:
        value: String to check (file path or PEM content).

    Returns:
        True if the string starts with a PEM header.
    """
    return value.lstrip().startswith("-----BEGIN ")


def client_credentials_use_paths(client_cert: str | None, client_key: str | None) -> bool:
    """Return whether either client credential refers to a filesystem path.

    Args:
        client_cert: Client certificate as inline PEM or a filesystem path.
        client_key: Plaintext client key as inline PEM or a filesystem path.

    Returns:
        True when either nonempty credential lacks a PEM header.
    """
    return any(value and not _is_pem(value) for value in (client_cert, client_key))


def _load_client_cert_chain(ctx: ssl.SSLContext, client_cert: str, client_key: str) -> None:
    """Load client cert/key into an SSL context, handling both file paths and PEM strings.

    ``ssl.SSLContext.load_cert_chain`` only accepts file paths.  When the
    values are inline PEM content (stored in the database), we write them
    to secure temporary files and load from there.

    Args:
        ctx: SSL context to load the client certificate chain into.
        client_cert: Client certificate as a file path or inline PEM string.
        client_key: Client private key as a file path or inline PEM string.
    """
    cert_is_pem = _is_pem(client_cert)
    key_is_pem = _is_pem(client_key)

    if not cert_is_pem and not key_is_pem:
        # Both are file paths — use directly
        ctx.load_cert_chain(certfile=client_cert, keyfile=client_key)
        return

    # At least one value is inline PEM — write temp files
    cert_tmp = key_tmp = None
    try:
        if cert_is_pem:
            cert_tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False, encoding="utf-8")
            cert_tmp.write(client_cert)
            cert_tmp.close()
            cert_path = cert_tmp.name
        else:
            cert_path = client_cert

        if key_is_pem:
            key_tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False, encoding="utf-8")
            key_tmp.write(client_key)
            key_tmp.close()
            key_path = key_tmp.name
        else:
            key_path = client_key

        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    finally:
        # Remove temp files immediately after loading
        if cert_tmp is not None:
            try:
                os.unlink(cert_tmp.name)
            except OSError:
                logger.debug("Failed to remove temp cert file %s", cert_tmp.name)
        if key_tmp is not None:
            try:
                os.unlink(key_tmp.name)
            except OSError:
                logger.debug("Failed to remove temp key file %s", key_tmp.name)


def get_cached_ssl_context(
    ca_certificate: str | bytes | None,
    client_cert: str | None = None,
    client_key: str | None = None,
) -> ssl.SSLContext:
    """Get or create cached SSL context for a CA certificate.

    Args:
        ca_certificate: Optional CA certificate in PEM format (str or bytes)
        client_cert: Optional client cert path or PEM for mTLS
        client_key: Optional client key path or PEM for mTLS

    Returns:
        ssl.SSLContext: Configured SSL context

    Raises:
        ValueError: If only one of client_cert/client_key is provided.

    Examples:
        The actual `ssl.SSLContext.load_verify_locations()` call requires valid PEM
        data; in doctests we mock it to focus on caching behavior.

        >>> from unittest.mock import Mock, patch
        >>> from mcpgateway.utils.ssl_context_cache import clear_ssl_context_cache, get_cached_ssl_context
        >>> clear_ssl_context_cache()
        >>> with patch("mcpgateway.utils.ssl_context_cache.ssl.create_default_context") as mock_create:
        ...     ctx = Mock()
        ...     mock_create.return_value = ctx
        ...     a = get_cached_ssl_context("CERTDATA")
        ...     b = get_cached_ssl_context(b"CERTDATA")  # same bytes => same cache entry
        ...     (a is ctx, b is ctx, mock_create.call_count)
        (True, True, 1)

    Note:
        The function handles bytes, str, and other types (for test mocks).
        SSL contexts are cached by the SHA256 hash of the certificate to
        avoid repeated expensive SSL setup operations.
    """
    # Ensure CA certificate is normalized to bytes for hash calculation
    if ca_certificate is None:
        ca_cert_bytes = b""
    elif isinstance(ca_certificate, bytes):
        ca_cert_bytes = ca_certificate
    elif isinstance(ca_certificate, str):
        ca_cert_bytes = ca_certificate.encode()
    else:
        ca_cert_bytes = str(ca_certificate).encode()

    # Client cert/key may be either path-like content or inlined PEM string.
    client_cert_value = client_cert or ""
    client_key_value = client_key or ""

    # Build stable cache key incrementally (avoids delimiter collisions).
    key_hash = hashlib.sha256()
    key_hash.update(b"ca_cert:")
    key_hash.update(ca_cert_bytes)
    key_hash.update(b"|client_cert:")
    key_hash.update(client_cert_value.encode())
    key_hash.update(b"|client_key:")
    key_hash.update(client_key_value.encode())

    cache_key = key_hash.hexdigest()

    if cache_key in _ssl_context_cache and not _is_expired(cache_key):
        return _ssl_context_cache[cache_key]

    # If expired, clear this entry so it is refreshed below
    if cache_key in _ssl_context_cache:
        _ssl_context_cache.pop(cache_key, None)
        _ssl_context_cache_timestamps.pop(cache_key, None)

    # Validate mTLS: require both or neither
    if bool(client_cert) != bool(client_key):
        raise ValueError("mTLS requires both client_cert and client_key; got only one")

    # Create new SSL context and configure CA cert
    ctx = ssl.create_default_context()
    if ca_certificate:
        ctx.load_verify_locations(cadata=ca_certificate)

    # Load client certificates for mTLS when provided
    if client_cert and client_key:
        _load_client_cert_chain(ctx, client_cert, client_key)

    # Cache entry creation timestamp if TTL is enabled
    _ssl_context_cache[cache_key] = ctx
    if _SSL_CONTEXT_CACHE_TTL is not None:
        _ssl_context_cache_timestamps[cache_key] = datetime.now()

    # Evict all cache if size limit exceeded; keep this newly inserted item.
    # This avoids growing indefinitely without requiring LRU tracking.
    if len(_ssl_context_cache) > _SSL_CONTEXT_CACHE_MAX_SIZE:
        current_ctx = _ssl_context_cache.pop(cache_key)
        current_ts = _ssl_context_cache_timestamps.pop(cache_key, None)

        _ssl_context_cache.clear()
        _ssl_context_cache_timestamps.clear()

        _ssl_context_cache[cache_key] = current_ctx
        if current_ts is not None:
            _ssl_context_cache_timestamps[cache_key] = current_ts

    return ctx


def clear_ssl_context_cache() -> None:
    """Clear the SSL context cache.

    Call this function:
    - In test fixtures to ensure test isolation
    - After CA certificate rotation
    - When memory pressure requires cache cleanup

    Examples:
        >>> from unittest.mock import Mock, patch
        >>> from mcpgateway.utils.ssl_context_cache import clear_ssl_context_cache, get_cached_ssl_context
        >>> with patch("mcpgateway.utils.ssl_context_cache.ssl.create_default_context") as mock_create:
        ...     mock_create.return_value = Mock()
        ...     _ = get_cached_ssl_context("CERTDATA")
        ...     clear_ssl_context_cache()
        ...     _ = get_cached_ssl_context("CERTDATA")
        ...     mock_create.call_count
        2
    """
    _ssl_context_cache.clear()
    _ssl_context_cache_timestamps.clear()


def build_client_ssl_context(
    url: str | None,
    ca_certificate: str | bytes | None,
    client_cert: str | None = None,
    client_key: str | None = None,
    *,
    ca_signature_valid: bool = True,
) -> ssl.SSLContext | None:
    """Build the SSL context for an outbound connection, or None to use the caller's default.

    Keep system CA verification when only client credentials are configured.
    Return None for plaintext URLs or connections without TLS material.
    Reject incomplete client certificate and key pairs.

    Args:
        url: Target URL; ``http://`` targets short-circuit to None.
        ca_certificate: Optional custom CA certificate in PEM format.
        client_cert: Optional client certificate path or PEM for mTLS.
        client_key: Optional client private key path or PEM for mTLS.
        ca_signature_valid: Whether the configured CA passed the caller's signature check.

    Returns:
        A configured SSL context, or None when the caller's default verification
        behaviour should apply.

    Raises:
        ValueError: If the credential pair is incomplete or its configured CA failed signature verification.

    Examples:
        Plaintext targets and targets with no TLS material configured need no context:

        >>> from mcpgateway.utils.ssl_context_cache import build_client_ssl_context
        >>> url = "https://api.example.com"
        >>> build_client_ssl_context("http://plain.example.com", "CA", "/c.pem", "/k.pem") is None
        True
        >>> build_client_ssl_context(url, None, None, None) is None
        True

        Client credentials without a custom CA still require a context:

        >>> from unittest.mock import Mock, patch
        >>> from mcpgateway.utils.ssl_context_cache import clear_ssl_context_cache
        >>> mod = "mcpgateway.utils.ssl_context_cache"
        >>> clear_ssl_context_cache()
        >>> with patch(f"{mod}.ssl.create_default_context") as mock_create:
        ...     mock_create.return_value = Mock()
        ...     with patch(f"{mod}._load_client_cert_chain") as mock_load:
        ...         ctx = build_client_ssl_context(url, None, "/c.pem", "/k.pem")
        ...     (ctx is mock_create.return_value, mock_load.call_count)
        (True, 1)
    """
    if url and url.lower().startswith("http://"):
        return None

    if ca_certificate and not ca_signature_valid:
        if client_cert or client_key:
            raise ValueError("Cannot use client credentials with an unverified CA certificate")
        return None
    if not (ca_certificate or client_cert or client_key):
        return None

    return get_cached_ssl_context(ca_certificate, client_cert=client_cert, client_key=client_key)
