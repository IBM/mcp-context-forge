# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/services_auth.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

mcpgateway.utils.services_auth - Authentication utilities for ContextForge
Doctest examples
----------------
>>> import os
>>> from mcpgateway.utils import services_auth
>>> os.environ['AUTH_ENCRYPTION_SECRET'] = 'doctest-secret'  # pragma: allowlist secret
>>> services_auth.settings.auth_encryption_secret = 'doctest-secret'  # pragma: allowlist secret
>>> key = services_auth.get_key()
>>> isinstance(key, bytes)
True
>>> d = {'user': 'alice'}
>>> token = services_auth.encode_auth(d)
>>> isinstance(token, str)
True
>>> services_auth.decode_auth(token) == d
True
>>> services_auth.encode_auth(None) is None
True
>>> services_auth.decode_auth(None) == {}
True
>>> services_auth.settings.auth_encryption_secret = ''
>>> try:
...     services_auth.get_key()
... except ValueError as e:
...     print('error')
error
"""

# Standard
import base64
import hashlib
import os
from typing import Optional, Tuple

# Third-Party
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import meteorjson as orjson
from pydantic import SecretStr

# First-Party
from mcpgateway.config import settings

# Cache for derived key and AESGCM instance
# Key: passphrase value, Value: (key_bytes, AESGCM instance)
_crypto_cache: dict[str, Tuple[bytes, AESGCM]] = {}


def _get_passphrase() -> str:
    """Extract passphrase from settings, handling SecretStr type.

    Returns:
        str: The passphrase value

    Raises:
        ValueError: If the passphrase is not set or empty
    """
    passphrase = settings.auth_encryption_secret
    if not passphrase:
        raise ValueError("AUTH_ENCRYPTION_SECRET not set in environment.")

    # If it's SecretStr, extract the real value
    if isinstance(passphrase, SecretStr):
        return passphrase.get_secret_value()
    return passphrase


def get_key() -> bytes:
    """
    Generate a 32-byte AES encryption key derived from a passphrase.

    The key is cached based on the passphrase value. If the passphrase
    changes, the cache is automatically invalidated.

    Returns:
        bytes: A 32-byte encryption key.

    Raises:
        ValueError: If the passphrase is not set or empty.

    Doctest:
    >>> import os
    >>> from mcpgateway.utils import services_auth
    >>> os.environ['AUTH_ENCRYPTION_SECRET'] = 'doctest-secret'  # pragma: allowlist secret
    >>> services_auth.settings.auth_encryption_secret = 'doctest-secret'  # pragma: allowlist secret
    >>> key = services_auth.get_key()
    >>> isinstance(key, bytes)
    True
    >>> services_auth.settings.auth_encryption_secret = ''
    >>> try:
    ...     services_auth.get_key()
    ... except ValueError as e:
    ...     print('error')
    error
    """
    passphrase = _get_passphrase()

    # Check cache
    if passphrase in _crypto_cache:
        return _crypto_cache[passphrase][0]

    # Derive key
    key = hashlib.sha256(passphrase.encode()).digest()  # 32-byte key

    # Cache key and AESGCM together
    aesgcm = AESGCM(key)
    _crypto_cache.clear()  # Clear old entries
    _crypto_cache[passphrase] = (key, aesgcm)

    return key


def _get_aesgcm() -> AESGCM:
    """Get cached AESGCM instance, creating if needed.

    Returns:
        AESGCM: Cached AESGCM cipher instance

    Raises:
        ValueError: If the passphrase is not set or empty
    """
    passphrase = _get_passphrase()

    # Check cache
    if passphrase in _crypto_cache:
        return _crypto_cache[passphrase][1]

    # Derive key and create AESGCM
    key = hashlib.sha256(passphrase.encode()).digest()
    aesgcm = AESGCM(key)

    # Cache both
    _crypto_cache.clear()  # Clear old entries
    _crypto_cache[passphrase] = (key, aesgcm)

    return aesgcm


def clear_crypto_cache() -> None:
    """Clear the crypto cache.

    Call this function:
    - In test fixtures to ensure test isolation
    - After passphrase rotation (if supported at runtime)
    """
    _crypto_cache.clear()


def _aesgcm_for_secret(secret: str) -> AESGCM:
    """Create an AESGCM instance for an explicit secret (not cached globally).

    Args:
        secret: The encryption passphrase.

    Returns:
        AESGCM: A cipher instance keyed to *secret*.
    """
    key = hashlib.sha256(secret.encode()).digest()
    return AESGCM(key)


def encode_auth(auth_value: dict, *, secret: Optional[str] = None) -> Optional[str]:
    """
    Encrypt and encode an authentication dictionary into a compact base64-url string.

    Args:
        auth_value (dict): The authentication dictionary to encrypt and encode.
        secret (str, optional): Explicit encryption secret. When provided the
            global ``settings.auth_encryption_secret`` is **not** read, which
            avoids mutating shared state during concurrent re-keying.

    Returns:
        str: A base64-url-safe encrypted string representing the dictionary, or None if input is None.

    Doctest:
    >>> import os
    >>> from mcpgateway.utils import services_auth
    >>> os.environ['AUTH_ENCRYPTION_SECRET'] = 'doctest-secret'  # pragma: allowlist secret
    >>> services_auth.settings.auth_encryption_secret = 'doctest-secret'  # pragma: allowlist secret
    >>> token = services_auth.encode_auth({'user': 'alice'})
    >>> isinstance(token, str)
    True
    >>> services_auth.encode_auth(None) is None
    True
    """
    if not auth_value:
        return None
    plaintext = orjson.dumps(auth_value)
    aesgcm = _aesgcm_for_secret(secret) if secret else _get_aesgcm()
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plaintext, None)
    combined = nonce + ciphertext
    encoded = base64.urlsafe_b64encode(combined).rstrip(b"=")
    return encoded.decode()


def decode_auth(encoded_value: str, *, secret: Optional[str] = None) -> dict:
    """
    Decode and decrypt a base64-url-safe encrypted string back into the authentication dictionary.

    Args:
        encoded_value (str): The encrypted base64-url string to decode and decrypt.
        secret (str, optional): Explicit encryption secret. When provided the
            global ``settings.auth_encryption_secret`` is **not** read.

    Returns:
        dict: The decrypted authentication dictionary, or empty dict if input is None.

    Doctest:
    >>> import os
    >>> from mcpgateway.utils import services_auth
    >>> os.environ['AUTH_ENCRYPTION_SECRET'] = 'doctest-secret'  # pragma: allowlist secret
    >>> services_auth.settings.auth_encryption_secret = 'doctest-secret'  # pragma: allowlist secret
    >>> d = {'user': 'alice'}
    >>> token = services_auth.encode_auth(d)
    >>> services_auth.decode_auth(token) == d
    True
    >>> services_auth.decode_auth(None) == {}
    True
    """
    if not encoded_value:
        return {}
    aesgcm = _aesgcm_for_secret(secret) if secret else _get_aesgcm()
    # Fix base64 padding
    padded = encoded_value + "=" * (-len(encoded_value) % 4)
    combined = base64.urlsafe_b64decode(padded)
    nonce = combined[:12]
    ciphertext = combined[12:]
    plaintext = aesgcm.decrypt(nonce, ciphertext, None)
    return orjson.loads(plaintext)


def rebuild_basic_auth_with_stored_password(stored_auth: Optional[dict], username: str) -> Optional[dict]:
    """Return a basic-auth header dict that pairs a new username with the stored password.

    Args:
        stored_auth: Decoded stored credential, expected to hold an ``Authorization: Basic`` header.
        username: Replacement username.

    Returns:
        Optional[dict]: The rebuilt header dict, or None when the stored credential is not basic auth.

    Examples:
        >>> stored = {"Authorization": "Basic " + base64.b64encode(b"old:pw").decode()}
        >>> rebuilt = rebuild_basic_auth_with_stored_password(stored, "new")
        >>> base64.b64decode(rebuilt["Authorization"].split(" ", 1)[1]).decode()
        'new:pw'
        >>> rebuild_basic_auth_with_stored_password({"Authorization": "Bearer x"}, "new") is None
        True
        >>> rebuild_basic_auth_with_stored_password(None, "new") is None
        True
    """
    header = (stored_auth or {}).get("Authorization", "")
    if not isinstance(header, str) or not header.startswith("Basic "):
        return None
    try:
        _, password = base64.b64decode(header[len("Basic ") :]).decode("utf-8").split(":", 1)
    except (ValueError, UnicodeDecodeError):
        return None
    creds = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode()
    return {"Authorization": f"Basic {creds}"}
