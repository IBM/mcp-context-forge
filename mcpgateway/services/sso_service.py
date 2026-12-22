# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/sso_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Single Sign-On (SSO) authentication service for OAuth2 and OIDC providers.
Handles provider management, OAuth flows, and user authentication.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import base64
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
import hashlib
import hmac
import logging
import secrets
import string
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple, Union
import urllib.parse

# Third-Party
import jwt
import meteorjson as orjson
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

# First-Party
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.db import PendingUserApproval, SSOAuthSession, SSOProvider, utc_now
from mcpgateway.services.email_auth_service import EmailAuthService
from mcpgateway.services.encryption_service import get_encryption_service
from mcpgateway.services.oidc_tls import _NoRedirectPyJWKClient, ca_fingerprint, evict_ca_entries, provider_http_client, provider_ssl_context, tls_cache_key, validate_ca_certificate
from mcpgateway.utils.create_jwt_token import create_jwt_token
from mcpgateway.utils.log_sanitizer import sanitize_for_log

# Logger
logger = logging.getLogger(__name__)

# Constants
ADFS_PROVIDER_ID = "adfs"


class SSOError(Exception):
    """Base class for SSO-related errors."""


class SSOAuthenticationError(SSOError):
    """Raised when SSO authentication fails."""


class SSOProviderConfigError(SSOError):
    """Raised when SSO provider configuration is invalid or incomplete."""


class _Unset(Enum):
    """Sentinel: distinguishes 'caller omitted the argument' from 'caller passed None'."""

    UNSET = "UNSET"


_UNSET = _Unset.UNSET


@dataclass
class SSOProviderContext:
    """Lightweight context for SSO provider info passed to helper methods."""

    id: Optional[str]
    provider_metadata: Dict[str, Any]


class SSOService:
    """Service for managing SSO authentication flows and providers.

    Handles OAuth2/OIDC authentication flows, provider configuration,
    and integration with the local user system.

    Examples:
        Basic construction and helper checks:
        >>> from unittest.mock import Mock
        >>> service = SSOService(Mock())
        >>> isinstance(service, SSOService)
        True
        >>> callable(service.list_enabled_providers)
        True
    """

    _OIDC_METADATA_CACHE_TTL_SECONDS = 300
    _oidc_config_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
    _jwks_client_cache: Dict[str, _NoRedirectPyJWKClient] = {}
    _STATE_BINDING_SEPARATOR = "."
    _STATE_BINDING_HEX_LEN = 64
    _EMAIL_VERIFIED_CLAIMS: Tuple[str, ...] = (
        "email_verified",
        "verified_primary_email",
        "verified_secondary_email",
    )

    def __init__(self, db: Session):
        """Initialize SSO service with database session.

        Args:
            db: SQLAlchemy database session
        """
        self.db = db
        self.auth_service = EmailAuthService(db)
        self._encryption = get_encryption_service(settings.auth_encryption_secret)

    async def _encrypt_secret(self, secret: str) -> str:
        """Encrypt a client secret for secure storage.

        Args:
            secret: Plain text client secret

        Returns:
            Encrypted secret string
        """
        return await self._encryption.encrypt_secret_async(secret)

    async def _decrypt_secret(self, encrypted_secret: str) -> Optional[str]:
        """Decrypt a client secret for use.

        Args:
            encrypted_secret: Encrypted secret string

        Returns:
            Plain text client secret
        """
        decrypted: str | None = await self._encryption.decrypt_secret_async(encrypted_secret)
        if decrypted:
            return decrypted

        return None

    def _decode_jwt_claims(self, token: str) -> Optional[Dict[str, Any]]:
        """Decode JWT token payload without verification.

        This is used to extract claims from ID tokens where we've already
        validated the OAuth flow. The token signature is not verified here
        because the token was received directly from the trusted token endpoint.

        Args:
            token: JWT token string

        Returns:
            Decoded payload dict or None if decoding fails

        Examples:
            >>> from unittest.mock import Mock
            >>> service = SSOService(Mock())
            >>> # Valid JWT structure (header.payload.signature)
            >>> import base64
            >>> payload = base64.urlsafe_b64encode(b'{"sub":"123","groups":["admin"]}').decode().rstrip('=')
            >>> token = f"eyJhbGciOiJSUzI1NiJ9.{payload}.signature"
            >>> claims = service._decode_jwt_claims(token)
            >>> claims is not None
            True
        """
        try:
            # JWT format: header.payload.signature
            parts = token.split(".")
            if len(parts) != 3:
                logger.warning("Invalid JWT format: expected 3 parts")
                return None

            # Decode payload (middle part) - add padding if needed
            payload_b64 = parts[1]
            # Add padding for base64 decoding
            padding = 4 - len(payload_b64) % 4
            if padding != 4:
                payload_b64 += "=" * padding

            payload_bytes = base64.urlsafe_b64decode(payload_b64)
            return orjson.loads(payload_bytes)

        except (ValueError, orjson.JSONDecodeError, UnicodeDecodeError) as e:
            logger.warning("Failed to decode JWT claims: %s", e)
            return None

    async def _get_oidc_provider_metadata(self, issuer: str, ca_certificate: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Discover and cache OIDC provider metadata.

        Args:
            issuer: OIDC issuer URL.
            ca_certificate: Optional provider CA bundle (PEM) trusted for discovery.

        Returns:
            Provider metadata dict from discovery endpoint, or None on failure.
        """
        normalized_issuer = issuer.rstrip("/")
        cache_key = tls_cache_key(normalized_issuer, ca_certificate)
        cached = self._oidc_config_cache.get(cache_key)
        if cached is not None:
            cached_at, cached_metadata = cached
            if monotonic() - cached_at < self._OIDC_METADATA_CACHE_TTL_SECONDS:
                return cached_metadata
            self._oidc_config_cache.pop(cache_key, None)

        discovery_url = f"{normalized_issuer}/.well-known/openid-configuration"
        try:
            async with provider_http_client(ca_certificate) as client:
                response = await client.get(discovery_url, timeout=settings.oauth_request_timeout)
            if response.status_code != 200:
                logger.warning("OIDC discovery failed for issuer %s with HTTP %s", normalized_issuer, response.status_code)
                return None

            metadata = response.json()
            if not isinstance(metadata, dict):
                logger.warning("OIDC discovery response for issuer %s is not a JSON object", normalized_issuer)
                return None
            self._oidc_config_cache[cache_key] = (monotonic(), metadata)
            return metadata
        except Exception as exc:
            logger.warning("OIDC discovery request failed for issuer %s: %s", normalized_issuer, exc)
            return None

    async def _resolve_oidc_issuer_and_jwks(self, provider: SSOProvider) -> Tuple[Optional[str], Optional[str]]:
        """Resolve issuer and JWKS URI for an OIDC provider.

        Args:
            provider: SSO provider configuration.

        Returns:
            Tuple of (issuer, jwks_uri), each optional when unavailable.
        """
        issuer = provider.issuer.strip() if isinstance(provider.issuer, str) and provider.issuer.strip() else None
        jwks_uri = provider.jwks_uri.strip() if isinstance(provider.jwks_uri, str) and provider.jwks_uri.strip() else None

        if issuer and not jwks_uri:
            metadata = await self._get_oidc_provider_metadata(issuer, provider.ca_certificate)
            if metadata:
                discovered_jwks = metadata.get("jwks_uri")
                discovered_issuer = metadata.get("issuer")
                if isinstance(discovered_jwks, str) and discovered_jwks.strip():
                    jwks_uri = discovered_jwks.strip()
                if isinstance(discovered_issuer, str) and discovered_issuer.strip():
                    issuer = discovered_issuer.strip()

        return issuer, jwks_uri

    def _get_jwks_client(self, jwks_uri: str, ca_certificate: Optional[str] = None) -> _NoRedirectPyJWKClient:
        """Get or create a cached PyJWKClient instance.

        Args:
            jwks_uri: JWKS endpoint URL.
            ca_certificate: Optional provider CA bundle (PEM) trusted for the JWKS fetch.

        Returns:
            Cached or newly created `PyJWKClient`.
        """
        key = tls_cache_key(jwks_uri, ca_certificate)
        if key not in self._jwks_client_cache:
            self._jwks_client_cache[key] = _NoRedirectPyJWKClient(jwks_uri, ssl_context=provider_ssl_context(ca_certificate))
        return self._jwks_client_cache[key]

    async def _verify_oidc_id_token(self, provider: SSOProvider, id_token: str, expected_nonce: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Verify OIDC ID token signature and claims.

        Args:
            provider: SSO provider configuration.
            id_token: Raw OIDC ID token string.
            expected_nonce: Expected nonce from auth session, when available.

        Returns:
            Verified token claims when validation succeeds, otherwise None.
        """
        if provider.provider_type != "oidc":
            return None

        issuer, jwks_uri = await self._resolve_oidc_issuer_and_jwks(provider)
        if not jwks_uri:
            logger.warning("Skipping id_token claim usage for provider %s: missing jwks_uri", provider.id)
            return None

        try:
            jwks_client = self._get_jwks_client(jwks_uri, provider.ca_certificate)
            signing_key = await asyncio.to_thread(jwks_client.get_signing_key_from_jwt, id_token)

            decode_kwargs: Dict[str, Any] = {
                "key": signing_key.key,
                "algorithms": ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"],
                "audience": provider.client_id,
                "options": {
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_aud": True,
                    "verify_iss": bool(issuer),
                },
            }
            if issuer:
                decode_kwargs["issuer"] = issuer

            claims = await asyncio.to_thread(jwt.decode, id_token, **decode_kwargs)
            if expected_nonce is not None and claims.get("nonce") != expected_nonce:
                logger.warning("OIDC id_token nonce validation failed for provider %s", provider.id)
                return None
            return claims
        except jwt.PyJWTError as exc:
            logger.warning("OIDC id_token verification failed for provider %s: %s", provider.id, exc)
            return None
        except Exception as exc:
            logger.warning("Unexpected OIDC id_token verification error for provider %s: %s", provider.id, exc)
            return None

    def _resolve_entra_graph_fallback_settings(self, provider_metadata: Optional[Dict[str, Any]]) -> Tuple[bool, int, int]:
        """Resolve Entra Graph fallback settings with provider metadata override.

        Args:
            provider_metadata: Optional provider metadata from DB/config.

        Returns:
            Tuple of (enabled, timeout_seconds, max_groups).
        """
        metadata = provider_metadata or {}
        enabled = settings.sso_entra_graph_api_enabled
        timeout = settings.sso_entra_graph_api_timeout
        max_groups = settings.sso_entra_graph_api_max_groups

        if "graph_api_enabled" in metadata:
            metadata_enabled = metadata.get("graph_api_enabled")
            if isinstance(metadata_enabled, bool):
                enabled = metadata_enabled
            elif isinstance(metadata_enabled, str):
                normalized_enabled = metadata_enabled.strip().lower()
                if normalized_enabled in {"1", "true", "yes", "on"}:
                    enabled = True
                elif normalized_enabled in {"0", "false", "no", "off"}:
                    enabled = False
                else:
                    logger.warning("Invalid provider_metadata.graph_api_enabled=%s; using configured default %s", metadata_enabled, enabled)
            elif isinstance(metadata_enabled, int):
                enabled = metadata_enabled != 0
            else:
                logger.warning("Invalid provider_metadata.graph_api_enabled=%s (type %s); using configured default %s", metadata_enabled, type(metadata_enabled).__name__, enabled)

        metadata_timeout = metadata.get("graph_api_timeout")
        if metadata_timeout is not None:
            try:
                timeout_candidate = int(metadata_timeout)
                if 1 <= timeout_candidate <= 120:
                    timeout = timeout_candidate
                else:
                    logger.warning("Invalid provider_metadata.graph_api_timeout=%s; using configured default %s", metadata_timeout, timeout)
            except (TypeError, ValueError):
                logger.warning("Invalid provider_metadata.graph_api_timeout=%s; using configured default %s", metadata_timeout, timeout)

        metadata_max_groups = metadata.get("graph_api_max_groups")
        if metadata_max_groups is not None:
            try:
                max_groups_candidate = int(metadata_max_groups)
                if max_groups_candidate >= 0:
                    max_groups = max_groups_candidate
                else:
                    logger.warning("Invalid provider_metadata.graph_api_max_groups=%s; using configured default %s", metadata_max_groups, max_groups)
            except (TypeError, ValueError):
                logger.warning("Invalid provider_metadata.graph_api_max_groups=%s; using configured default %s", metadata_max_groups, max_groups)

        return enabled, timeout, max_groups

    async def _fetch_entra_groups_from_graph_api(self, access_token: str, user_email: str, provider_metadata: Optional[Dict[str, Any]] = None) -> Optional[List[str]]:
        """Fetch Entra group object IDs from Microsoft Graph for overage tokens.

        Args:
            access_token: Delegated OAuth access token from Entra.
            user_email: User identifier for structured logs.
            provider_metadata: Optional provider metadata for runtime overrides.

        Returns:
            List of group IDs on success, empty list when Graph returns no IDs,
            or None if retrieval failed/disabled.
        """
        graph_api_enabled, graph_api_timeout, graph_api_max_groups = self._resolve_entra_graph_fallback_settings(provider_metadata)
        if not graph_api_enabled:
            logger.info("Microsoft Graph fallback for Entra group overage is disabled")
            return None

        # First-Party
        from mcpgateway.services.http_client_service import get_http_client  # pylint: disable=import-outside-toplevel

        client = await get_http_client()
        try:
            response = await client.post(
                "https://graph.microsoft.com/v1.0/me/getMemberObjects",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"securityEnabledOnly": True},
                timeout=graph_api_timeout,
            )
        except Exception as e:
            logger.error("Failed to retrieve groups from Graph API for %s: %s", user_email, e)
            return None

        if response.status_code != 200:
            if response.status_code in {401, 403}:
                logger.error(
                    "Failed to retrieve groups from Graph API for %s: HTTP %s. Check Entra delegated permissions and consent (minimum User.Read).",
                    user_email,
                    response.status_code,
                )
            else:
                logger.error("Failed to retrieve groups from Graph API for %s: HTTP %s", user_email, response.status_code)
            return None

        try:
            groups_payload = response.json()
        except ValueError as e:
            logger.error("Failed to parse Graph API response for %s: %s", user_email, e)
            return None

        group_values = groups_payload.get("value", [])
        if not isinstance(group_values, list):
            logger.warning("Unexpected Graph API groups payload for %s: expected list in 'value'", user_email)
            return []

        deduped_groups: List[str] = []
        seen_groups: set[str] = set()
        for group_id in group_values:
            if not isinstance(group_id, str):
                continue
            normalized_group_id = group_id.strip()
            if not normalized_group_id or normalized_group_id in seen_groups:
                continue
            seen_groups.add(normalized_group_id)
            deduped_groups.append(normalized_group_id)

        if graph_api_max_groups > 0:
            if len(deduped_groups) > graph_api_max_groups:
                logger.warning(
                    "Graph API returned %d groups for %s; applying configured cap (%d)",
                    len(deduped_groups),
                    user_email,
                    graph_api_max_groups,
                )
                deduped_groups = deduped_groups[:graph_api_max_groups]

        logger.info("Retrieved %d groups from Graph API for %s", len(deduped_groups), user_email)
        return deduped_groups

    def list_enabled_providers(self) -> List[SSOProvider]:
        """Get list of enabled SSO providers.

        Returns:
            List of enabled SSO providers

        Examples:
            Returns empty list when DB has no providers:
            >>> from unittest.mock import MagicMock
            >>> service = SSOService(MagicMock())
            >>> service.db.execute.return_value.scalars.return_value.all.return_value = []
            >>> service.list_enabled_providers()
            []
        """
        stmt = select(SSOProvider).where(SSOProvider.is_enabled.is_(True))
        result = self.db.execute(stmt)
        return list(result.scalars().all())

    def list_all_providers(self) -> List[SSOProvider]:
        """Get list of all SSO providers (enabled and disabled).

        Returns:
            List of all SSO providers

        Examples:
            Returns empty list when DB has no providers:
            >>> from unittest.mock import MagicMock
            >>> service = SSOService(MagicMock())
            >>> service.db.execute.return_value.scalars.return_value.all.return_value = []
            >>> service.list_all_providers()
            []
        """
        stmt = select(SSOProvider)
        result = self.db.execute(stmt)
        return list(result.scalars().all())

    def get_provider(self, provider_id: str) -> Optional[SSOProvider]:
        """Get SSO provider by ID.

        Args:
            provider_id: Provider identifier (e.g., 'github', 'google')

        Returns:
            SSO provider or None if not found

        Examples:
            >>> from unittest.mock import MagicMock
            >>> service = SSOService(MagicMock())
            >>> service.db.execute.return_value.scalar_one_or_none.return_value = None
            >>> service.get_provider('x') is None
            True
        """
        stmt = select(SSOProvider).where(SSOProvider.id == provider_id)
        result = self.db.execute(stmt)
        return result.scalar_one_or_none()

    def get_provider_by_name(self, provider_name: str) -> Optional[SSOProvider]:
        """Get SSO provider by name.

        Args:
            provider_name: Provider name (e.g., 'github', 'google')

        Returns:
            SSO provider or None if not found

        Examples:
            >>> from unittest.mock import MagicMock
            >>> service = SSOService(MagicMock())
            >>> service.db.execute.return_value.scalar_one_or_none.return_value = None
            >>> service.get_provider_by_name('github') is None
            True
        """
        stmt = select(SSOProvider).where(SSOProvider.name == provider_name)
        result = self.db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    def _normalize_issuer_url(issuer: str) -> str:
        """Normalize issuer URL for allowlist comparisons.

        Args:
            issuer: Raw issuer URL from provider config or metadata.

        Returns:
            Lowercased issuer URL without trailing slash.
        """
        return issuer.strip().rstrip("/").lower()

    def _enforce_allowed_issuer(self, issuer: Optional[str]) -> None:
        """Enforce configured issuer allowlist when present.

        Args:
            issuer: Candidate issuer URL from provider configuration.

        Raises:
            ValueError: If issuer is set but not in configured allowlist.
        """
        allowed_issuers = getattr(settings, "sso_issuers", None)
        if not allowed_issuers:
            return

        if not isinstance(issuer, str) or not issuer.strip():
            logger.warning("SSO provider has blank/empty issuer while SSO_ISSUERS allowlist is configured; issuer enforcement skipped.")
            return

        normalized_candidate = self._normalize_issuer_url(issuer)
        normalized_allowlist = {self._normalize_issuer_url(str(allowed_issuer)) for allowed_issuer in allowed_issuers if isinstance(allowed_issuer, str) and allowed_issuer.strip()}
        if normalized_allowlist and normalized_candidate not in normalized_allowlist:
            raise ValueError("Issuer is not allowed by SSO_ISSUERS configuration")

    @staticmethod
    def _resolve_team_mapping_target(mapping_value: Any) -> Tuple[Optional[str], str]:
        """Resolve team mapping value into team id and role.

        Args:
            mapping_value: Team mapping target value from provider config.

        Returns:
            Tuple of ``(team_id, role)`` where ``team_id`` may be ``None`` and
            role defaults to ``member`` when not explicitly valid.
        """
        if isinstance(mapping_value, str) and mapping_value.strip():
            return mapping_value.strip(), "member"

        if isinstance(mapping_value, dict):
            team_id_value = mapping_value.get("team_id") or mapping_value.get("id")
            team_id = str(team_id_value).strip() if team_id_value is not None else ""
            role_value = str(mapping_value.get("role", "member")).strip().lower()
            role = role_value if role_value in {"owner", "member"} else "member"
            return (team_id if team_id else None), role

        return None, "member"

    async def _apply_team_mapping(self, user_email: str, user_info: Dict[str, Any], provider: Optional[SSOProvider]) -> None:
        """Apply provider team mappings based on SSO group claims.

        Reconciles team memberships: grants new SSO-based memberships and revokes
        stale ones when groups are removed from the identity provider.

        Args:
            user_email: Authenticated user email to map into teams.
            user_info: Identity claims payload containing optional group claims.
            provider: SSO provider configuration with ``team_mapping`` entries.

        Returns:
            None.
        """
        if not provider:
            return

        mapping = getattr(provider, "team_mapping", None)
        if not isinstance(mapping, dict) or not mapping:
            return

        groups_raw = user_info.get("groups", [])
        if isinstance(groups_raw, str):
            groups = [groups_raw]
        elif isinstance(groups_raw, list):
            groups = [str(group).strip() for group in groups_raw if str(group).strip()]
        else:
            groups = []

        normalized_groups = {group.lower() for group in groups}

        # First-Party
        from mcpgateway.services.team_management_service import (  # pylint: disable=import-outside-toplevel
            MemberAlreadyExistsError,
            TeamManagementError,
            TeamManagementService,
        )

        team_service = TeamManagementService(self.db)

        # Get current SSO-granted team memberships for this user
        # First-Party
        from mcpgateway.db import EmailTeamMember  # pylint: disable=import-outside-toplevel

        stmt = select(EmailTeamMember).where(
            EmailTeamMember.user_email == user_email,
            EmailTeamMember.grant_source == "sso",
            EmailTeamMember.is_active.is_(True),
        )
        result = self.db.execute(stmt)
        current_sso_memberships = result.scalars().all()

        # Build set of desired team IDs from current groups + team_mapping
        desired_team_ids = set()
        for source_group, target in mapping.items():
            if not isinstance(source_group, str):
                continue
            source_group_normalized = source_group.strip().lower()
            if not source_group_normalized:
                continue

            if source_group_normalized in normalized_groups:
                team_id, _ = self._resolve_team_mapping_target(target)
                if team_id:
                    desired_team_ids.add(team_id)

        # Revoke SSO memberships that are no longer in desired set
        for membership in current_sso_memberships:
            if membership.team_id not in desired_team_ids:
                try:
                    await team_service.remove_member_from_team(
                        team_id=membership.team_id,
                        user_email=user_email,
                    )
                    logger.info(
                        "Revoked SSO team membership for %s from team %s (group no longer in claims)",
                        SecurityValidator.sanitize_log_message(user_email),
                        membership.team_id,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to revoke SSO team membership for %s from team %s: %s",
                        SecurityValidator.sanitize_log_message(user_email),
                        membership.team_id,
                        exc,
                    )

        # Grant new SSO memberships
        for source_group, target in mapping.items():
            if not isinstance(source_group, str):
                continue
            source_group_normalized = source_group.strip().lower()
            if not source_group_normalized or source_group_normalized not in normalized_groups:
                continue

            team_id, role = self._resolve_team_mapping_target(target)
            if not team_id:
                logger.warning(
                    "Skipping invalid SSO team_mapping entry for provider %s and group '%s'",
                    provider.id,
                    source_group,
                )
                continue

            try:
                await team_service.add_member_to_team(
                    team_id=team_id,
                    user_email=user_email,
                    role=role,
                    invited_by=user_email,
                    grant_source="sso",
                )
                logger.info(
                    "Granted SSO team membership for %s to team %s via group '%s'",
                    SecurityValidator.sanitize_log_message(user_email),
                    team_id,
                    source_group,
                )
            except MemberAlreadyExistsError:
                logger.debug(
                    "SSO team_mapping: user %s already member of team %s",
                    SecurityValidator.sanitize_log_message(user_email),
                    team_id,
                )
            except TeamManagementError as exc:
                logger.warning(
                    "SSO team_mapping failed for user %s, group '%s', team '%s': %s",
                    SecurityValidator.sanitize_log_message(user_email),
                    source_group,
                    team_id,
                    exc,
                )
            except Exception as exc:
                logger.error(
                    "Unexpected error in SSO team_mapping for user %s, group '%s': %s",
                    SecurityValidator.sanitize_log_message(user_email),
                    source_group,
                    exc,
                    exc_info=True,
                )

    async def create_provider(self, provider_data: Dict[str, Any]) -> SSOProvider:
        """Create new SSO provider configuration.

        Args:
            provider_data: Provider configuration data

        Returns:
            Created SSO provider

        Examples:
            >>> import asyncio
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> service = SSOService(MagicMock())
            >>> service._encrypt_secret = AsyncMock(side_effect=lambda s: 'ENC(' + s + ')')
            >>> data = {
            ...     'id': 'github', 'name': 'github', 'display_name': 'GitHub', 'provider_type': 'oauth2',
            ...     'client_id': 'cid', 'client_secret': 'sec',  # pragma: allowlist secret
            ...     'authorization_url': 'https://example/auth', 'token_url': 'https://example/token',
            ...     'userinfo_url': 'https://example/user', 'scope': 'user:email'
            ... }
            >>> provider = asyncio.run(service.create_provider(data))
            >>> hasattr(provider, 'id') and provider.id == 'github'
            True
            >>> provider.client_secret_encrypted.startswith('ENC(')
            True
        """
        self._enforce_allowed_issuer(provider_data.get("issuer"))
        provider_data["ca_certificate"] = validate_ca_certificate(provider_data.get("ca_certificate"))
        if provider_data["ca_certificate"]:
            logger.info("SSO provider %s CA set (sha256=%s)", sanitize_for_log(provider_data.get("id")), ca_fingerprint(provider_data["ca_certificate"]))

        # Encrypt client secret
        client_secret = provider_data.pop("client_secret")
        provider_data["client_secret_encrypted"] = await self._encrypt_secret(client_secret)

        # Filter to valid SSOProvider columns to prevent TypeError on unknown keys
        valid_columns = {c.key for c in SSOProvider.__table__.columns}
        filtered_data = {k: v for k, v in provider_data.items() if k in valid_columns}
        skipped = set(provider_data) - set(filtered_data)
        if skipped:
            logger.warning("Ignored unknown SSOProvider fields during creation: %s", skipped)

        if filtered_data.get("trusted_for_api_auth") and not (filtered_data.get("api_audience") or "").strip():
            raise ValueError("api_audience is required when trusted_for_api_auth is enabled (prevents confused-deputy token acceptance)")
        if "access_token_marker_claim" in filtered_data:
            filtered_data["access_token_marker_claim"] = (filtered_data["access_token_marker_claim"] or "").strip() or None

        provider = SSOProvider(**filtered_data)
        self.db.add(provider)
        self.db.commit()
        self.db.refresh(provider)
        return provider

    async def update_provider(self, provider_id: str, provider_data: Dict[str, Any]) -> Optional[SSOProvider]:
        """Update existing SSO provider configuration.

        Args:
            provider_id: Provider identifier
            provider_data: Updated provider data

        Returns:
            Updated SSO provider or None if not found

        Examples:
            >>> import asyncio
            >>> from types import SimpleNamespace
            >>> from unittest.mock import MagicMock, AsyncMock
            >>> svc = SSOService(MagicMock())
            >>> # Existing provider object
            >>> existing = SimpleNamespace(id='github', name='github', client_id='old', client_secret_encrypted='X', is_enabled=True, ca_certificate=None)
            >>> svc.get_provider = lambda _id: existing
            >>> svc._encrypt_secret = AsyncMock(side_effect=lambda s: 'ENC-' + s)
            >>> svc.db.commit = lambda: None
            >>> svc.db.refresh = lambda obj: None
            >>> updated = asyncio.run(svc.update_provider('github', {'client_id': 'new', 'client_secret': 'sec'}))  # pragma: allowlist secret
            >>> updated.client_id
            'new'
            >>> updated.client_secret_encrypted
            'ENC-sec'
        """
        provider = self.get_provider(provider_id)
        if not provider:
            return None

        if "issuer" in provider_data:
            self._enforce_allowed_issuer(provider_data.get("issuer"))
        old_ca = provider.ca_certificate
        if "ca_certificate" in provider_data:
            provider_data["ca_certificate"] = validate_ca_certificate(provider_data["ca_certificate"])
            new_ca = provider_data["ca_certificate"]
            if new_ca != old_ca:
                # First-Party
                from mcpgateway.utils import verify_credentials  # pylint: disable=import-outside-toplevel

                evict_ca_entries(old_ca, self._oidc_config_cache, self._jwks_client_cache, verify_credentials._oauth_oidc_metadata_cache, verify_credentials._oauth_jwks_client_cache)  # pylint: disable=protected-access
                action = "changed" if old_ca and new_ca else "set" if new_ca else "cleared"
                logger.info("SSO provider %s CA %s (sha256=%s)", sanitize_for_log(provider_id), action, ca_fingerprint(new_ca) if new_ca else "none")

        # Handle client secret encryption if provided
        if "client_secret" in provider_data:
            client_secret = provider_data.pop("client_secret")
            provider_data["client_secret_encrypted"] = await self._encrypt_secret(client_secret)
        if "access_token_marker_claim" in provider_data:
            provider_data["access_token_marker_claim"] = (provider_data["access_token_marker_claim"] or "").strip() or None

        for key, value in provider_data.items():
            if hasattr(provider, key):
                setattr(provider, key, value)

        # Re-check the RESULTING state, not just the incoming payload: a partial
        # update that only touches api_audience (e.g. clearing it to "") would
        # otherwise leave a pre-existing trusted_for_api_auth=True provider
        # accepting tokens for any audience (confused-deputy).
        if getattr(provider, "trusted_for_api_auth", False) and not (getattr(provider, "api_audience", None) or "").strip():
            self.db.rollback()
            raise ValueError("api_audience is required when trusted_for_api_auth is enabled (prevents confused-deputy token acceptance)")

        provider.updated_at = utc_now()
        self.db.commit()
        self.db.refresh(provider)
        return provider

    def delete_provider(self, provider_id: str) -> bool:
        """Delete SSO provider configuration.

        Args:
            provider_id: Provider identifier

        Returns:
            True if deleted, False if not found

        Examples:
            >>> from types import SimpleNamespace
            >>> from unittest.mock import MagicMock
            >>> svc = SSOService(MagicMock())
            >>> svc.db.delete = lambda obj: None
            >>> svc.db.commit = lambda: None
            >>> svc.get_provider = lambda _id: SimpleNamespace(id='github')
            >>> svc.delete_provider('github')
            True
            >>> svc.get_provider = lambda _id: None
            >>> svc.delete_provider('missing')
            False
        """
        provider = self.get_provider(provider_id)
        if not provider:
            return False

        self.db.delete(provider)
        self.db.commit()
        return True

    def generate_pkce_challenge(self) -> Tuple[str, str]:
        """Generate PKCE code verifier and challenge for OAuth 2.1.

        Returns:
            Tuple of (code_verifier, code_challenge)

        Examples:
            Generate verifier and challenge:
            >>> from unittest.mock import Mock
            >>> service = SSOService(Mock())
            >>> verifier, challenge = service.generate_pkce_challenge()
            >>> isinstance(verifier, str) and isinstance(challenge, str)
            True
            >>> len(verifier) >= 43
            True
            >>> len(challenge) >= 43
            True
        """
        # Generate cryptographically random code verifier
        code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("utf-8").rstrip("=")

        # Generate code challenge using SHA256
        code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("utf-8")).digest()).decode("utf-8").rstrip("=")

        return code_verifier, code_challenge

    @staticmethod
    def _normalize_scope_values(values: Optional[List[str] | str]) -> List[str]:
        """Normalize scope values to a deduplicated, ordered list.

        Args:
            values: Scope input as list or space-delimited string.

        Returns:
            Ordered, unique scope values.
        """
        if values is None:
            return []

        raw_values: List[str]
        if isinstance(values, str):
            raw_values = values.split()
        else:
            raw_values = [str(v) for v in values if isinstance(v, str) and v.strip()]

        normalized: List[str] = []
        seen: set[str] = set()
        for value in raw_values:
            scope = value.strip()
            if not scope or scope in seen:
                continue
            normalized.append(scope)
            seen.add(scope)
        return normalized

    def _resolve_login_scopes(self, provider: SSOProvider, requested_scopes: Optional[List[str]]) -> List[str]:
        """Resolve requested SSO scopes against provider allowlists.

        Args:
            provider: SSO provider configuration.
            requested_scopes: Optional scopes requested by the client.

        Returns:
            Final scope list to send to the provider.

        Raises:
            ValueError: If provider scope configuration is invalid or request includes disallowed scopes.
        """
        configured_scopes = self._normalize_scope_values(getattr(provider, "scope", None))
        if not configured_scopes:
            raise ValueError("Provider has no configured scopes")

        allowed_scopes = configured_scopes
        provider_metadata = getattr(provider, "provider_metadata", {}) or {}
        metadata_allowed_raw = provider_metadata.get("allowed_scopes")
        metadata_allowed = self._normalize_scope_values(metadata_allowed_raw) if metadata_allowed_raw else []
        if metadata_allowed:
            metadata_allowed_set = set(metadata_allowed)
            allowed_scopes = [scope for scope in configured_scopes if scope in metadata_allowed_set]

        if not allowed_scopes:
            raise ValueError("No allowed scopes configured for provider")

        if not requested_scopes:
            return allowed_scopes

        normalized_requested = self._normalize_scope_values(requested_scopes)
        if not normalized_requested:
            return allowed_scopes

        allowed_set = set(allowed_scopes)
        invalid_scopes = [scope for scope in normalized_requested if scope not in allowed_set]
        if invalid_scopes:
            invalid_csv = ", ".join(invalid_scopes)
            raise ValueError(f"Invalid scopes requested: {invalid_csv}")

        return normalized_requested

    def _get_state_binding_secret(self) -> bytes:
        """Resolve secret bytes used for state/session binding HMAC.

        Returns:
            Secret bytes used for HMAC signatures.
        """
        secret_source = settings.auth_encryption_secret
        if hasattr(secret_source, "get_secret_value"):
            return secret_source.get_secret_value().encode("utf-8")
        return str(secret_source).encode("utf-8")

    def _generate_session_bound_state(self, provider_id: str, session_binding: str) -> str:
        """Generate state value bound to browser session context.

        Args:
            provider_id: SSO provider identifier.
            session_binding: Browser-session marker.

        Returns:
            Signed state token including nonce and HMAC signature.
        """
        state_nonce = secrets.token_urlsafe(24)
        message = f"{provider_id}:{session_binding}:{state_nonce}".encode("utf-8")
        signature = hmac.new(self._get_state_binding_secret(), message, hashlib.sha256).hexdigest()
        return f"{state_nonce}{self._STATE_BINDING_SEPARATOR}{signature}"

    def _is_session_bound_state(self, state: str) -> bool:
        """Return whether state appears to carry a session-binding signature.

        Args:
            state: State value from OAuth flow.

        Returns:
            ``True`` when state has expected nonce/signature format.
        """
        if self._STATE_BINDING_SEPARATOR not in state:
            return False
        nonce, signature = state.rsplit(self._STATE_BINDING_SEPARATOR, 1)
        return bool(nonce) and len(signature) == self._STATE_BINDING_HEX_LEN

    def _verify_session_bound_state(self, provider_id: str, state: str, session_binding: str) -> bool:
        """Verify state HMAC binding against the current browser session marker.

        Args:
            provider_id: SSO provider identifier.
            state: State value to validate.
            session_binding: Current browser-session marker.

        Returns:
            ``True`` when state signature matches the expected session binding.
        """
        if not session_binding or not self._is_session_bound_state(state):
            return False
        nonce, signature = state.rsplit(self._STATE_BINDING_SEPARATOR, 1)
        message = f"{provider_id}:{session_binding}:{nonce}".encode("utf-8")
        expected_signature = hmac.new(self._get_state_binding_secret(), message, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected_signature)

    @staticmethod
    def _coerce_email_verified_claim(value: Any) -> Optional[bool]:
        """Coerce an IdP email-verification claim value to a bool.

        Returns ``None`` for unrecognized types so the caller can fail
        securely rather than silently treating the value as truthy/falsy.

        Args:
            value: Raw claim value from the provider payload.

        Returns:
            ``True``/``False`` for recognized bool/int/str values; ``None``
            when the value is of an unrecognized type.
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value == 1
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return None

    @staticmethod
    def _resolve_email_verified_claim(user_info: Dict[str, Any]) -> Optional[bool]:
        """Resolve the IdP email-verification claim to a three-state result.

        Single policy point for the claim.  Claims are checked in the order of
        ``_EMAIL_VERIFIED_CLAIMS``; the first claim present decides the outcome.

        Args:
            user_info: Normalized user-info payload from provider.

        Returns:
            ``None`` when no supported claim is present; ``True`` when the
            first present claim is explicitly truthy; ``False`` when the first
            present claim is explicitly falsy or of an unrecognized type.
        """
        provider = user_info.get("provider", "unknown")
        for claim in SSOService._EMAIL_VERIFIED_CLAIMS:
            if claim not in user_info:
                continue
            coerced = SSOService._coerce_email_verified_claim(user_info[claim])
            if coerced is None:
                logger.warning(
                    "SSO claim '%s' has unrecognized type %s from provider '%s'; rejecting as unverified.",
                    claim,
                    type(user_info[claim]).__name__,
                    provider,
                )
                return False
            if claim != "email_verified":
                logger.info(
                    "SSO email verified via non-standard claim '%s' for provider '%s'.",
                    claim,
                    provider,
                )
            return coerced
        return None

    @staticmethod
    def _is_email_verified_claim(user_info: Dict[str, Any]) -> bool:
        """Evaluate email verification claim when provided by the IdP.

        When none of the supported claims are present in ``user_info`` (e.g.
        Microsoft Entra ID and GitHub omit them for work / school accounts) the
        function returns ``True`` so those providers are not incorrectly
        blocked.  The check is only enforced when the IdP *explicitly* supplies
        a claim — a ``False``/``0``/``"false"`` value means the provider has
        flagged the address as unverified and the user should be rejected.

        Claims are checked in precedence order: the standard OIDC
        ``email_verified`` first, then Microsoft Entra ID's
        ``verified_primary_email`` (used in External ID / B2B flows), then
        ``verified_secondary_email``.  The first claim present decides the
        outcome; later claims are not consulted.  Unrecognized value types
        (e.g. ``None``, dict) fail secure — the user is rejected.

        Args:
            user_info: Normalized user-info payload from provider.

        Returns:
            ``True`` when no supported claim is present, or when the first
            present claim is explicitly truthy; ``False`` when the first
            present claim is explicitly falsy or of an unrecognized type.
        """
        return SSOService._resolve_email_verified_claim(user_info) is not False

    def get_authorization_url(
        self,
        provider_id: str,
        redirect_uri: str,
        scopes: Optional[List[str]] = None,
        session_binding: Optional[str] = None,
    ) -> Optional[str]:
        """Generate OAuth authorization URL for provider.

        Args:
            provider_id: Provider identifier
            redirect_uri: Callback URI after authorization
            scopes: Optional custom scopes (uses provider default if None)
            session_binding: Optional browser-session marker for state binding.

        Returns:
            Authorization URL or None if provider not found

        Examples:
            >>> from types import SimpleNamespace
            >>> from unittest.mock import MagicMock
            >>> service = SSOService(MagicMock())
            >>> provider = SimpleNamespace(id='github', is_enabled=True, provider_type='oauth2', client_id='cid', authorization_url='https://example/auth', scope='user:email')
            >>> service.get_provider = lambda _pid: provider
            >>> service.db.add = lambda x: None
            >>> service.db.commit = lambda: None
            >>> url = service.get_authorization_url('github', 'https://app/callback', ['user:email'])
            >>> isinstance(url, str) and 'client_id=cid' in url and 'state=' in url
            True

            Missing provider returns None:
            >>> service.get_provider = lambda _pid: None
            >>> service.get_authorization_url('missing', 'https://app/callback') is None
            True
        """
        provider = self.get_provider(provider_id)
        if not provider or not provider.is_enabled:
            return None

        # Generate PKCE parameters
        code_verifier, code_challenge = self.generate_pkce_challenge()

        resolved_scopes = self._resolve_login_scopes(provider, scopes)

        # Generate CSRF state (session-bound when browser context is available).
        state = self._generate_session_bound_state(provider_id, session_binding) if session_binding else secrets.token_urlsafe(32)

        # Generate OIDC nonce if applicable
        nonce = secrets.token_urlsafe(16) if provider.provider_type == "oidc" else None

        # Create auth session
        auth_session = SSOAuthSession(provider_id=provider_id, state=state, code_verifier=code_verifier, nonce=nonce, redirect_uri=redirect_uri)
        self.db.add(auth_session)
        self.db.commit()

        # Build authorization URL
        params = {
            "client_id": provider.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(resolved_scopes),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }

        if nonce:
            params["nonce"] = nonce

        return f"{provider.authorization_url}?{urllib.parse.urlencode(params)}"

    async def handle_oauth_callback(self, provider_id: str, code: str, state: str, session_binding: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Handle OAuth callback and exchange code for tokens.

        Args:
            provider_id: Provider identifier
            code: Authorization code from callback
            state: CSRF state parameter
            session_binding: Optional browser-session marker used to verify bound state.

        Returns:
            User info dict or None if authentication failed

        Examples:
            Happy-path with patched exchanges and user info:
            >>> import asyncio
            >>> from types import SimpleNamespace
            >>> from unittest.mock import MagicMock
            >>> svc = SSOService(MagicMock())
            >>> # Mock DB auth session lookup
            >>> provider = SimpleNamespace(id='github', is_enabled=True, provider_type='oauth2')
            >>> auth_session = SimpleNamespace(provider_id='github', state='st', provider=provider, is_expired=False, nonce=None)
            >>> svc.db.execute.return_value.scalar_one_or_none.return_value = auth_session
            >>> # Patch token exchange and user info retrieval
            >>> async def _ex(p, sess, c):
            ...     return {'access_token': 'tok', 'id_token': 'id_tok'}
            >>> async def _ui(p, access, token_data=None, expected_nonce=None):
            ...     return {'email': 'user@example.com'}
            >>> svc._exchange_code_for_tokens = _ex
            >>> svc._get_user_info = _ui
            >>> svc.db.delete = lambda obj: None
            >>> svc.db.commit = lambda: None
            >>> out = asyncio.run(svc.handle_oauth_callback('github', 'code', 'st'))
            >>> out['email']
            'user@example.com'

            Early return cases:
            >>> # No session
            >>> svc2 = SSOService(MagicMock())
            >>> svc2.db.execute.return_value.scalar_one_or_none.return_value = None
            >>> asyncio.run(svc2.handle_oauth_callback('github', 'c', 's')) is None
            True
            >>> # Expired session
            >>> expired = SimpleNamespace(provider_id='github', state='st', provider=SimpleNamespace(is_enabled=True), is_expired=True)
            >>> svc3 = SSOService(MagicMock())
            >>> svc3.db.execute.return_value.scalar_one_or_none.return_value = expired
            >>> asyncio.run(svc3.handle_oauth_callback('github', 'c', 'st')) is None
            True
            >>> # Disabled provider
            >>> disabled = SimpleNamespace(provider_id='github', state='st', provider=SimpleNamespace(is_enabled=False), is_expired=False)
            >>> svc4 = SSOService(MagicMock())
            >>> svc4.db.execute.return_value.scalar_one_or_none.return_value = disabled
            >>> asyncio.run(svc4.handle_oauth_callback('github', 'c', 'st')) is None
            True
        """
        callback_result = await self.handle_oauth_callback_with_tokens(provider_id, code, state, session_binding=session_binding)
        if not callback_result:
            return None
        user_info, _token_data = callback_result
        return user_info

    async def handle_oauth_callback_with_tokens(
        self,
        provider_id: str,
        code: str,
        state: str,
        session_binding: Optional[str] = None,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Handle OAuth callback and return both user info and raw token response.

        Args:
            provider_id: Provider identifier
            code: Authorization code from callback
            state: CSRF state parameter
            session_binding: Optional browser-session marker used to verify bound state.

        Returns:
            Tuple of (user_info, token_data) or None if authentication fails
        """
        # Validate auth session
        stmt = select(SSOAuthSession).where(SSOAuthSession.state == state, SSOAuthSession.provider_id == provider_id)
        auth_session = self.db.execute(stmt).scalar_one_or_none()

        if not auth_session:
            logger.warning("OAuth callback: no auth session found for state/provider %s. Possible CSRF or replay.", provider_id)
            return None

        if auth_session.is_expired:
            logger.warning("OAuth callback: auth session expired for provider %s.", provider_id)
            self.db.delete(auth_session)
            self.db.commit()
            return None

        if self._is_session_bound_state(state):
            if not session_binding or not self._verify_session_bound_state(provider_id, state, session_binding):
                logger.warning(
                    "OAuth callback: state/session mismatch for provider %s. Possible CSRF or cross-session replay.",
                    provider_id,
                )
                return None

        provider = auth_session.provider
        if not provider:
            logger.error("OAuth callback: provider '%s' not found for auth session.", provider_id)
            return None

        if not provider.is_enabled:
            logger.warning("OAuth callback: provider '%s' is disabled.", provider_id)
            return None

        try:
            # Exchange authorization code for tokens
            logger.info("Starting token exchange for provider %s", SecurityValidator.sanitize_log_message(provider_id))
            token_data = await self._exchange_code_for_tokens(provider, auth_session, code)
            if not token_data:
                logger.error("Failed to exchange code for tokens for provider %s", provider_id)
                return None
            logger.info("Token exchange successful for provider %s", SecurityValidator.sanitize_log_message(provider_id))
            callback_nonce = getattr(auth_session, "nonce", None)

            # For OIDC providers, verify id_token before any claim extraction.
            if provider.provider_type == "oidc":
                if callback_nonce is None:
                    logger.error("OAuth callback: missing nonce for OIDC provider %s.", provider_id)
                    return None
                id_token = token_data.get("id_token")
                if not isinstance(id_token, str):
                    logger.error("OAuth callback: missing id_token for OIDC provider %s.", provider_id)
                    return None
                verified_claims = await self._verify_oidc_id_token(provider, id_token, expected_nonce=callback_nonce)
                if verified_claims is None:
                    # ADFS: on-prem deployments often lack a discoverable JWKS endpoint,
                    # so verification may fail. Fall through to _get_user_info which
                    # decodes the id_token received over the direct TLS channel.
                    if provider.id == ADFS_PROVIDER_ID:
                        logger.warning("OIDC id_token verification failed for ADFS provider %s; falling back to TLS-trust decode.", provider_id)
                        # Mark that verification was attempted so _get_user_info
                        # does not redundantly re-attempt it.
                        token_data = dict(token_data)
                        token_data["_adfs_verification_attempted"] = True
                    else:
                        logger.error("id_token verification failed for provider %s", provider_id)
                        return None
                else:
                    token_data = dict(token_data)
                    token_data["_verified_id_token_claims"] = verified_claims

            # Get user info from provider (pass full token_data for id_token parsing)
            user_info = await self._get_user_info(provider, token_data["access_token"], token_data, expected_nonce=callback_nonce)
            if not user_info:
                logger.error("Failed to get user info for provider %s", provider_id)
                return None

            # Clean up auth session
            self.db.delete(auth_session)
            self.db.commit()

            return user_info, token_data

        except Exception as e:
            # Clean up auth session on error
            logger.error("OAuth callback failed for provider %s: %s: %s", provider_id, type(e).__name__, str(e))
            logger.exception("Full traceback for OAuth callback failure:")
            self.db.delete(auth_session)
            self.db.commit()
            return None

    @staticmethod
    def _build_basic_auth_header(client_id: str, client_secret: str) -> str:
        """Build an RFC 6749 Section 2.3.1 Basic Auth header value.

        Client credentials are first URL-encoded per RFC 6749 Appendix B,
        then combined as ``client_id:client_secret`` and base64-encoded.

        Args:
            client_id: OAuth client ID
            client_secret: OAuth client secret

        Returns:
            ``Basic <base64>`` header value
        """
        credentials_str = f"{urllib.parse.quote(client_id, safe='')}:{urllib.parse.quote(client_secret, safe='')}"
        encoded_credentials = base64.b64encode(credentials_str.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded_credentials}"

    async def _exchange_code_for_tokens(self, provider: SSOProvider, auth_session: SSOAuthSession, code: str) -> Optional[Dict[str, Any]]:
        """Exchange authorization code for access tokens.

        Args:
            provider: SSO provider configuration
            auth_session: Auth session with PKCE parameters
            code: Authorization code

        Returns:
            Token response dict or None if failed
        """
        metadata = provider.provider_metadata or {}
        auth_method = metadata.get("token_endpoint_auth_method", "client_secret_post")

        client_secret = await self._decrypt_secret(provider.client_secret_encrypted)

        token_params: Dict[str, Any] = {
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": auth_session.redirect_uri,
            "code_verifier": auth_session.code_verifier,
        }
        headers = {"Accept": "application/json"}

        if auth_method == "client_secret_basic" and client_secret:
            headers["Authorization"] = self._build_basic_auth_header(provider.client_id, client_secret)
            logger.debug("Using HTTP Basic Auth for SSO token endpoint authentication")
        elif auth_method == "client_secret_basic" and not client_secret:
            logger.warning("Basic Auth requested but client_secret is missing - falling back to POST body mode")
            token_params["client_id"] = provider.client_id
            logger.debug("Using POST body for SSO token endpoint authentication")
        else:
            token_params["client_id"] = provider.client_id
            if client_secret:
                token_params["client_secret"] = client_secret
            logger.debug("Using POST body for SSO token endpoint authentication")

        async with provider_http_client(provider.ca_certificate) as client:
            response = await client.post(provider.token_url, data=token_params, headers=headers)

        if response.status_code == 200:
            return response.json()
        logger.error("Token exchange failed for %s: HTTP %s - %s", provider.name, response.status_code, response.text)

        return None

    async def _enrich_user_data_from_claims(
        self,
        provider: SSOProvider,
        user_data: Dict[str, Any],
        access_token: str,
        verified_id_token_claims: Optional[Dict[str, Any]],
    ) -> None:
        """Enrich userinfo response with provider-specific claims.

        Mutates ``user_data`` in place by merging groups, roles, and other
        claims from the id_token or external APIs (GitHub orgs, Entra Graph)
        that the userinfo endpoint does not include on its own.

        Args:
            provider: SSO provider configuration.
            user_data: Mutable userinfo dict from the provider endpoint.
            access_token: OAuth access token for follow-up API calls.
            verified_id_token_claims: Verified id_token claims, if available.
        """
        # GitHub: fetch organizations for admin assignment
        if provider.id == "github" and settings.sso_github_admin_orgs:
            # First-Party
            from mcpgateway.services.http_client_service import get_http_client  # pylint: disable=import-outside-toplevel

            client = await get_http_client()
            try:
                orgs_response = await client.get("https://api.github.com/user/orgs", headers={"Authorization": f"Bearer {access_token}"})
                if orgs_response.status_code == 200:
                    user_data["organizations"] = [org["login"] for org in orgs_response.json()]
                else:
                    logger.warning("Failed to fetch GitHub organizations: HTTP %s", orgs_response.status_code)
                    user_data["organizations"] = []
            except Exception as e:
                logger.warning("Error fetching GitHub organizations: %s", e)
                user_data["organizations"] = []
            return

        # Entra ID: extract groups/roles from id_token since userinfo doesn't include them.
        # Microsoft's /oidc/userinfo endpoint only returns basic claims (sub, name, email, picture).
        # Groups and roles are included in the id_token when configured in Azure Portal.
        if provider.id == "entra" and verified_id_token_claims:
            entra_groups_from_graph: Optional[List[str]] = None
            # Detect group overage — when user has too many groups (>200), EntraID can return
            # overage markers (e.g. _claim_names/_claim_sources, hasgroups, groups:srcN)
            # instead of an inline groups array.
            # See: https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference
            claim_names = verified_id_token_claims.get("_claim_names", {})
            has_groups_src_key = any(isinstance(key, str) and key.startswith("groups:src") for key in verified_id_token_claims)
            groups_claim_value = verified_id_token_claims.get("groups")
            has_group_overage = (
                (isinstance(claim_names, dict) and "groups" in claim_names) or bool(verified_id_token_claims.get("hasgroups")) or has_groups_src_key or isinstance(groups_claim_value, str)
            )
            if has_group_overage:
                user_email = user_data.get("email") or user_data.get("preferred_username") or "unknown"
                logger.warning(
                    "Group overage detected for user %s - token contains too many groups (>200). Attempting Microsoft Graph fallback to resolve complete group membership.",
                    user_email,
                )
                entra_groups_from_graph = await self._fetch_entra_groups_from_graph_api(access_token, user_email, provider.provider_metadata)
                if entra_groups_from_graph is None:
                    logger.warning("Proceeding without Graph-resolved Entra groups for user %s", user_email)

            # Extract groups from id_token (Security Groups as Object IDs)
            if entra_groups_from_graph is not None:
                user_data["groups"] = entra_groups_from_graph
            elif "groups" in verified_id_token_claims:
                user_data["groups"] = verified_id_token_claims["groups"]
                logger.debug("Extracted %s groups from Entra ID token", len(verified_id_token_claims["groups"]))

            # Extract roles from id_token (App Roles)
            if "roles" in verified_id_token_claims:
                user_data["roles"] = verified_id_token_claims["roles"]
                logger.debug("Extracted %s roles from Entra ID token", len(verified_id_token_claims["roles"]))

            # Also extract any missing basic claims from id_token
            for claim in ["email", "name", "preferred_username", "oid", "sub"]:
                if claim not in user_data and claim in verified_id_token_claims:
                    user_data[claim] = verified_id_token_claims[claim]
            return

        # Keycloak: merge realm_access, resource_access, and groups from id_token
        # and, failing that, the access_token. Keycloak's built-in "realm roles"
        # and "client roles" client-scope mappers default access.token.claim=true
        # but id.token.claim=userinfo.token.claim=false, so on a stock Keycloak
        # setup these claims are normally present ONLY on the access_token —
        # never on the userinfo response or id_token. The access_token was
        # already received directly from the trusted token endpoint, so decoding
        # it here (without re-verifying the signature) carries the same trust
        # level as the verified_id_token_claims fallback above.
        if provider.id == "keycloak":
            access_token_claims = self._decode_jwt_claims(access_token) or {}
            for claim in ["realm_access", "resource_access", "groups"]:
                if claim in user_data:
                    continue
                if verified_id_token_claims and claim in verified_id_token_claims:
                    user_data[claim] = verified_id_token_claims[claim]
                elif claim in access_token_claims:
                    user_data[claim] = access_token_claims[claim]
            return

        # Generic OIDC (including Okta, IBM Verify, and any custom provider):
        # merge groups and roles claims from the verified id_token when the
        # userinfo response does not already contain them.
        if provider.id not in ("github", "google") and verified_id_token_claims:
            metadata = provider.provider_metadata or {}
            groups_claim = metadata.get("groups_claim", "groups")
            for claim in {groups_claim, "roles"}:
                if claim in verified_id_token_claims and claim not in user_data:
                    user_data[claim] = verified_id_token_claims[claim]

    async def _get_user_info(self, provider: SSOProvider, access_token: str, token_data: Optional[Dict[str, Any]] = None, expected_nonce: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Get user information from provider using access token.

        Args:
            provider: SSO provider configuration
            access_token: OAuth access token
            token_data: Optional full token response containing id_token for OIDC providers
            expected_nonce: Nonce bound to the current auth session for OIDC id_token verification

        Returns:
            User info dict or None if failed

        Raises:
            SSOProviderConfigError: If the ADFS provider is missing the required id_token.
        """
        verified_id_token_claims: Optional[Dict[str, Any]] = None
        if token_data and isinstance(token_data.get("_verified_id_token_claims"), dict):
            verified_id_token_claims = token_data.get("_verified_id_token_claims")
        elif token_data and token_data.get("_adfs_verification_attempted"):
            # ADFS verification was already attempted upstream in handle_oauth_callback_with_tokens
            # and failed (on-prem ADFS without JWKS). Skip redundant re-attempt.
            pass
        elif provider.provider_type == "oidc" and token_data and isinstance(token_data.get("id_token"), str):
            if expected_nonce is None:
                logger.warning("Skipping OIDC id_token fallback verification for provider %s because expected nonce is unavailable.", provider.id)
            else:
                verified_id_token_claims = await self._verify_oidc_id_token(provider, token_data["id_token"], expected_nonce=expected_nonce)

        # ADFS does not support GET on the userinfo endpoint.
        # Extract user info directly from the ID token instead.
        # Prefer verified claims when available (ADFS with discoverable JWKS);
        # fall back to unverified decode for on-prem ADFS without JWKS.
        if provider.id == ADFS_PROVIDER_ID:
            # Use verified claims if OIDC verification succeeded upstream
            if verified_id_token_claims:
                logger.debug("ADFS: using verified id_token claims (keys: %s)", list(verified_id_token_claims.keys()))
                return self._normalize_user_info(provider, verified_id_token_claims)

            # Fall back to unverified decode (on-prem ADFS without JWKS).
            # The id_token was received server-to-server over TLS from the token
            # endpoint, so we trust the transport.  We still validate aud, iss,
            # exp, and nonce as defense-in-depth against token confusion.
            if token_data and isinstance(token_data.get("id_token"), str):
                id_token_claims = self._decode_jwt_claims(token_data["id_token"])
                if not id_token_claims:
                    logger.error("Failed to decode ADFS ID token claims")
                    return None

                # Validate audience — must match our client_id
                token_aud = id_token_claims.get("aud")
                if isinstance(token_aud, list):
                    aud_match = provider.client_id in token_aud
                else:
                    aud_match = token_aud == provider.client_id
                if not aud_match:
                    logger.error("ADFS id_token audience mismatch: expected %s, got %s", provider.client_id, token_aud)
                    return None

                # Validate issuer — must match configured issuer
                if provider.issuer and id_token_claims.get("iss") != provider.issuer:
                    logger.error("ADFS id_token issuer mismatch: expected %s, got %s", provider.issuer, id_token_claims.get("iss"))
                    return None

                # Validate expiration — reject missing or non-numeric exp
                # Standard
                import time  # pylint: disable=import-outside-toplevel

                exp = id_token_claims.get("exp")
                if not isinstance(exp, (int, float)):
                    logger.error("ADFS id_token missing or malformed exp claim: %r", exp)
                    return None
                if exp < time.time():
                    logger.error("ADFS id_token has expired (exp=%s)", exp)
                    return None

                # Validate nonce — prevents replay attacks
                if expected_nonce and id_token_claims.get("nonce") != expected_nonce:
                    logger.error("ADFS id_token nonce mismatch")
                    return None

                logger.debug("ADFS: using decoded id_token claims with validated aud/iss/exp/nonce (keys: %s)", list(id_token_claims.keys()))
                return self._normalize_user_info(provider, id_token_claims)

            logger.error("ADFS provider requires id_token but none was provided in token_data")
            raise SSOProviderConfigError("ADFS provider requires id_token in token response")

        async with provider_http_client(provider.ca_certificate) as client:
            response = await client.get(provider.userinfo_url, headers={"Authorization": f"Bearer {access_token}"})

        if response.status_code == 200:
            user_data = response.json()
            await self._enrich_user_data_from_claims(provider, user_data, access_token, verified_id_token_claims)
            return self._normalize_user_info(provider, user_data)

        # Keycloak can issue tokens using the browser-facing issuer URL; if userinfo
        # is called on a different host/port, Keycloak may reject the token with 401.
        # Only fall back to id_token claims for 401 with split-host configuration.
        # Other errors (403=revoked, 500=server error) must NOT fall back — the user
        # should be denied access, not silently authenticated via stale id_token claims.
        if provider.id == "keycloak" and verified_id_token_claims and response.status_code == 401:
            metadata = provider.provider_metadata or {}
            public_base_url = metadata.get("public_base_url")
            if public_base_url and public_base_url != metadata.get("base_url"):
                logger.warning(
                    "User info request returned 401 for keycloak with split-host config (public=%s, internal=%s). Falling back to id_token claims.",
                    public_base_url,
                    metadata.get("base_url"),
                )
                fallback_claims = dict(verified_id_token_claims)
                # id_token also lacks realm_access/resource_access/groups by default
                # on a stock Keycloak setup (see _enrich_user_data_from_claims) -
                # pull them from the access_token, which carries them by default.
                access_token_claims = self._decode_jwt_claims(access_token) or {}
                for claim in ["realm_access", "resource_access", "groups"]:
                    if claim not in fallback_claims and claim in access_token_claims:
                        fallback_claims[claim] = access_token_claims[claim]
                return self._normalize_user_info(provider, fallback_claims)

        logger.error("User info request failed for %s: HTTP %s - %s", provider.name, response.status_code, response.text)

        return None

    def _get_default_email_domain(self, provider: SSOProvider) -> Optional[str]:
        """Get default email domain from provider metadata or global settings.

        Args:
            provider: SSO provider instance

        Returns:
            Default email domain string, or None if not configured
        """
        metadata = provider.provider_metadata or {}
        default_domain = metadata.get("default_email_domain")
        if not default_domain:
            default_domain = settings.sso_adfs_default_email_domain
        return default_domain

    def _normalize_adfs_email(self, raw_email: str, default_domain: Optional[str]) -> Optional[str]:
        """Normalize ADFS email/UPN to standard email format.

        ADFS may return UPN in various formats:
        - user@domain.com (already valid email)
        - DOMAIN\\username (Windows domain format)
        - username (plain username without domain)

        Args:
            raw_email: Raw email/UPN string from ADFS claims
            default_domain: Default email domain to append if needed

        Returns:
            Normalized email address, or None if normalization fails
        """
        if not raw_email:
            return None

        raw_email_str = str(raw_email).strip()

        # Already a valid email format
        if "@" in raw_email_str and "." in raw_email_str.split("@")[-1]:
            return raw_email_str

        # Handle DOMAIN\username format
        if "\\" in raw_email_str:
            username_part = raw_email_str.split("\\")[-1]
            if default_domain:
                return f"{username_part}@{default_domain}"
            logger.warning("ADFS UPN in DOMAIN\\username format but no default_email_domain configured")
            return None

        # Handle plain username without domain
        if "@" not in raw_email_str:
            if default_domain:
                return f"{raw_email_str}@{default_domain}"
            logger.warning("ADFS UPN is plain username but no default_email_domain configured")
            return None

        return raw_email_str

    @staticmethod
    def _coerce_claim_to_group_names(claim_value: Any) -> list[str]:
        """Coerce a single groups/roles claim value into a flat list of names.

        Handles the three claim shapes seen across identity providers:

        * ``list`` -- ``["engineering", "finance"]`` (Entra, Okta, generic OIDC).
        * ``str`` -- ``"engineering"``, a single-valued claim.
        * ``dict`` -- role names bucketed by scope, e.g. IBM account-iam's
          ``{"SERVICE": ["ServiceOwner"]}``. Bucket keys are scope identifiers
          rather than group names, so only the values are collected.

        Non-string entries are dropped, which also excludes ``bool`` (``True`` is
        an ``int``, never a ``str``).

        Args:
            claim_value: Raw claim value as it appears in the token or userinfo body.

        Returns:
            Flat list of group/role names, in claim order.
        """
        if isinstance(claim_value, str):
            return [claim_value]

        if isinstance(claim_value, list):
            return [entry for entry in claim_value if isinstance(entry, str)]

        if isinstance(claim_value, dict):
            names: list[str] = []
            for bucket in claim_value.values():
                if isinstance(bucket, str):
                    names.append(bucket)
                elif isinstance(bucket, list):
                    names.extend(entry for entry in bucket if isinstance(entry, str))
            return names

        return []

    @staticmethod
    def _resolve_email_claim(user_data: Dict[str, Any], metadata: Optional[Dict[str, Any]], provider_id: str) -> Optional[str]:
        """Resolve the email address for a generic OIDC provider.

        ``authenticate_or_create_user`` keys the local user record on email and
        refuses any identity without one, but not every OIDC deployment releases
        an ``email`` claim from ``/userinfo`` even when it advertises the scope.
        The dedicated Keycloak, Entra and ADFS branches already fall back to other
        claims; the generic branch did not, so such a provider failed the login
        with ``user_creation_failed`` after an otherwise successful token
        exchange.

        Resolution order:

        1. ``provider_metadata["email_claim"]`` when configured -- explicit
           operator intent, used as-is with no ``@`` check.
        2. Otherwise the conventional claims, in order: ``email``,
           ``preferred_username``, ``upn``, ``unique_name``, ``mail``. A fallback
           value must look like an address (contain ``@``), so a bare username is
           never silently promoted to an identity key.

        Args:
            user_data: Raw claims from the provider's userinfo/id_token.
            metadata: The provider's ``provider_metadata`` mapping, if any.
            provider_id: Provider id, for logging.

        Returns:
            The resolved email, or None when no candidate qualifies.
        """
        configured = (metadata or {}).get("email_claim")
        if configured:
            value = user_data.get(configured)
            return value if isinstance(value, str) and value else None

        for claim in ("email", "preferred_username", "upn", "unique_name", "mail"):
            value = user_data.get(claim)
            if isinstance(value, str) and "@" in value:
                if claim != "email":
                    # Say which claim stood in for email: it becomes the identity
                    # key, so this must be visible rather than inferred later.
                    logger.info("SSO provider %s: no 'email' claim; using '%s' as the email identity", provider_id, claim)
                return value

        # Name the claims that WERE present. "no email" alone gives the operator
        # nothing to act on, and userinfo bodies are not otherwise logged.
        logger.warning(
            "SSO provider %s returned no usable email claim. Claims present: %s. Set provider_metadata.email_claim to name the right one.",
            provider_id,
            sorted(user_data.keys()),
        )
        return None

    @staticmethod
    def _extract_groups_and_roles(user_data: Dict[str, Any], groups_claim: str = "groups") -> list[str]:
        """Extract groups and roles from user data into a unified, de-duplicated list.

        Args:
            user_data: Raw user data from provider.
            groups_claim: Claim key for groups (default: ``"groups"``).

        Returns:
            Combined list of group and role names, de-duplicated in first-seen order.
        """
        names: list[str] = []
        for claim in (groups_claim, "roles"):
            if claim in user_data:
                names.extend(SSOService._coerce_claim_to_group_names(user_data.get(claim)))

        # De-duplicate: a provider configured with ``groups_claim: "roles"`` reads the
        # same claim twice, and a dict-shaped claim can repeat a name across buckets.
        seen: set[str] = set()
        deduped: list[str] = []
        for name in names:
            if name not in seen:
                seen.add(name)
                deduped.append(name)
        return deduped

    @staticmethod
    def _build_normalized_user_info(
        user_data: Dict[str, Any],
        provider_name: str,
        groups: list[str],
        *,
        email: Union[Optional[str], _Unset] = _UNSET,
        full_name: Union[Optional[str], _Unset] = _UNSET,
        avatar_url: Union[Optional[str], _Unset] = _UNSET,
        provider_id: Union[Optional[Any], _Unset] = _UNSET,
        username: Union[Optional[str], _Unset] = _UNSET,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a normalized user-info dict with common fields.

        Provider-specific branches call this with overrides only for fields
        that deviate from the standard OIDC claim mapping.  The
        ``email_verified`` key is populated (as a coerced ``bool``) only when
        the IdP supplies one of the supported verification claims listed in
        ``_EMAIL_VERIFIED_CLAIMS``, so ``_is_email_verified_claim``'s
        absent-means-pass-through logic still applies when none are present.

        Pass ``None`` explicitly to force a field to ``None``; omit the
        argument (default ``_UNSET``) to fall back to the standard claim.

        Args:
            user_data: Raw user data from the provider.
            provider_name: Provider identifier for the ``"provider"`` field.
            groups: Pre-extracted groups list (will be deduplicated).
            email: Override for ``user_data["email"]``.
            full_name: Override for ``user_data["name"]``.
            avatar_url: Override for ``user_data["picture"]``.
            provider_id: Override for ``user_data["sub"]``.
            username: Override for the computed username.
            extra: Additional keys merged into the result.

        Returns:
            Normalized user-info dict.
        """
        normalized: Dict[str, Any] = {
            "email": email if email is not _UNSET else user_data.get("email"),
            "full_name": full_name if full_name is not _UNSET else user_data.get("name"),
            "avatar_url": avatar_url if avatar_url is not _UNSET else user_data.get("picture"),
            "provider_id": provider_id if provider_id is not _UNSET else user_data.get("sub"),
            "username": username if username is not _UNSET else (user_data.get("preferred_username") or user_data.get("email", "").split("@")[0]),
            "provider": provider_name,
            "groups": list(set(groups)),
        }
        if any(claim in user_data for claim in SSOService._EMAIL_VERIFIED_CLAIMS):
            normalized["email_verified"] = SSOService._is_email_verified_claim({**user_data, "provider": provider_name})

        if extra:
            normalized.update(extra)
        return normalized

    def _normalize_user_info(self, provider: SSOProvider, user_data: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize user info from different providers to common format.

        Args:
            provider: SSO provider configuration
            user_data: Raw user data from provider

        Returns:
            Normalized user info dict
        """
        # Handle GitHub provider
        if provider.id == "github":
            normalized: Dict[str, Any] = {
                "email": user_data.get("email"),
                "full_name": user_data.get("name") or user_data.get("login"),
                "avatar_url": user_data.get("avatar_url"),
                "provider_id": user_data.get("id"),
                "username": user_data.get("login"),
                "provider": "github",
                "organizations": user_data.get("organizations", []),
            }
            # GitHub /user responses do not include an email_verified claim. Preserve
            # backward-compatible login behavior by only enforcing verification when
            # a concrete claim value is present.
            github_email_verified = user_data.get("email_verified")
            if github_email_verified is None:
                github_email_verified = user_data.get("verified")
            if github_email_verified is not None:
                normalized["email_verified"] = github_email_verified
            return normalized

        # Handle Google provider
        if provider.id == "google":
            return self._build_normalized_user_info(
                user_data,
                "google",
                [],
                username=user_data.get("email", "").split("@")[0],
            )

        metadata = provider.provider_metadata or {}
        groups_claim = metadata.get("groups_claim", "groups")

        # Handle IBM Verify provider
        if provider.id == "ibm_verify":
            groups = self._extract_groups_and_roles(user_data, groups_claim)
            return self._build_normalized_user_info(user_data, "ibm_verify", groups)

        # Handle Okta provider
        if provider.id == "okta":
            groups = self._extract_groups_and_roles(user_data, groups_claim)
            return self._build_normalized_user_info(user_data, "okta", groups)

        # Handle Keycloak provider with role mapping
        if provider.id == "keycloak":
            username_claim = metadata.get("username_claim", "preferred_username")
            email_claim = metadata.get("email_claim", "email")

            groups: list[str] = []

            # Extract realm roles
            if metadata.get("map_realm_roles"):
                realm_access = user_data.get("realm_access", {})
                groups.extend(realm_access.get("roles", []))

            # Extract client roles
            if metadata.get("map_client_roles"):
                resource_access = user_data.get("resource_access", {})
                for client, access in resource_access.items():
                    groups.extend(f"{client}:{role}" for role in access.get("roles", []))

            # Extract groups from custom claim
            if groups_claim in user_data:
                custom_groups = user_data.get(groups_claim, [])
                if isinstance(custom_groups, list):
                    groups.extend(custom_groups)

            return self._build_normalized_user_info(
                user_data,
                "keycloak",
                groups,
                email=user_data.get(email_claim),
                username=user_data.get(username_claim) or user_data.get(email_claim, "").split("@")[0],
            )

        # Handle Microsoft Entra ID provider with role mapping
        if provider.id == "entra":
            # Microsoft's userinfo endpoint often omits the email claim
            # Fallback: preferred_username (UPN) or upn claim
            email = user_data.get("email") or user_data.get("preferred_username") or user_data.get("upn")
            username = user_data.get("preferred_username") or (email.split("@")[0] if email else None)

            groups = self._extract_groups_and_roles(user_data, groups_claim)
            return self._build_normalized_user_info(
                user_data,
                "entra",
                groups,
                email=email,
                full_name=user_data.get("name") or email,
                provider_id=user_data.get("sub") or user_data.get("oid"),
                username=username,
            )

        # Handle ADFS provider
        if provider.id == ADFS_PROVIDER_ID:
            # ADFS uses UPN (User Principal Name) as the primary identifier.
            # Claim priority: email > preferred_username > upn > unique_name
            raw_email = user_data.get("email") or user_data.get("preferred_username") or user_data.get("upn") or user_data.get("unique_name")

            email = None
            if raw_email:
                default_domain = self._get_default_email_domain(provider)
                email = self._normalize_adfs_email(str(raw_email), default_domain)

            username = None
            if email:
                username = email.split("@")[0]
            elif raw_email:
                raw_str = str(raw_email).strip()
                if "\\" in raw_str:
                    username = raw_str.split("\\")[-1]
                elif "@" in raw_str:
                    username = raw_str.split("@")[0]
                else:
                    username = raw_str

            full_name = user_data.get("name")
            if not full_name and user_data.get("given_name") and user_data.get("family_name"):
                full_name = f"{user_data.get('given_name')} {user_data.get('family_name')}"

            adfs_groups = self._extract_groups_and_roles(user_data, groups_claim)

            return self._build_normalized_user_info(
                user_data,
                ADFS_PROVIDER_ID,
                adfs_groups,
                email=email,
                full_name=full_name or email or username,
                provider_id=user_data.get("sub") or user_data.get("oid") or email or username,
                username=username or email,
                extra={"email_verified": True},  # ADFS tokens are trusted after successful authentication
            )

        # Generic OIDC format for all other providers.
        groups = self._extract_groups_and_roles(user_data, groups_claim)
        return self._build_normalized_user_info(user_data, provider.id, groups, email=self._resolve_email_claim(user_data, metadata, provider.id))

    def _reset_pending_approval(self, pending: PendingUserApproval, incoming_provider: str, user_info: Dict[str, Any]) -> None:
        """Reset a pending approval request to pending state with fresh metadata.

        Args:
            pending: Existing pending approval record.
            incoming_provider: SSO provider identifier.
            user_info: Normalized user info from SSO provider.
        """
        pending.status = "pending"
        pending.requested_at = utc_now()
        pending.expires_at = utc_now() + timedelta(days=30)
        pending.auth_provider = incoming_provider
        pending.sso_metadata = user_info
        pending.approved_by = None
        pending.approved_at = None
        pending.rejection_reason = None
        pending.admin_notes = None
        self.db.commit()

    @staticmethod
    def _should_sync_roles(provider_id: Optional[str], provider_metadata: Dict[str, Any]) -> bool:
        """Determine whether RBAC role sync should run for a login.

        Checks the provider-level ``sync_roles`` flag in ``provider_metadata``
        first, then falls back to the legacy Entra-specific setting.

        Args:
            provider_id: SSO provider identifier (e.g. ``"entra"``).
            provider_metadata: Provider metadata dict from DB/config.

        Returns:
            True if role sync should proceed, False otherwise.
        """
        if "sync_roles" in provider_metadata:
            return bool(provider_metadata.get("sync_roles", True))
        if provider_id == "entra" and hasattr(settings, "sso_entra_sync_roles_on_login"):
            return bool(settings.sso_entra_sync_roles_on_login)
        return True

    def _check_pending_approval(self, email: str, incoming_provider: str, user_info: Dict[str, Any]) -> bool:
        """Check admin approval state for a new SSO user.

        Returns ``True`` only when the user has an active, non-expired
        ``"approved"`` record and may proceed to account creation.  All
        other states return ``False`` (caller should deny access).

        Args:
            email: Normalized user email.
            incoming_provider: SSO provider identifier.
            user_info: Normalized user info from SSO provider.

        Returns:
            True when user is approved for creation, False otherwise.
        """
        pending = self.db.execute(select(PendingUserApproval).where(PendingUserApproval.email == email)).scalar_one_or_none()

        if not pending:
            pending = PendingUserApproval(
                email=email,
                full_name=user_info.get("full_name", email),
                auth_provider=incoming_provider,
                sso_metadata=user_info,
                expires_at=utc_now() + timedelta(days=30),
            )
            self.db.add(pending)
            self.db.commit()
            logger.info("Created pending approval request for SSO user: %s", SecurityValidator.sanitize_log_message(email))
            return False

        if pending.status == "pending":
            if pending.is_expired():
                pending.status = "expired"
                self.db.commit()
                self._reset_pending_approval(pending, incoming_provider, user_info)
                logger.info("Refreshed expired pending approval request for SSO user: %s", SecurityValidator.sanitize_log_message(email))
            return False

        if pending.status == "rejected":
            return False

        if pending.status == "approved":
            if pending.is_expired():
                pending.status = "expired"
                self.db.commit()
                return False
            return True

        if pending.status == "expired":
            self._reset_pending_approval(pending, incoming_provider, user_info)
            logger.info("Renewed expired pending approval request for SSO user: %s", SecurityValidator.sanitize_log_message(email))
            return False

        if pending.status == "completed":
            return False

        logger.warning("Unknown SSO pending approval status '%s' for user %s. Denying by default.", pending.status, SecurityValidator.sanitize_log_message(email))
        return False

    async def authenticate_or_create_user(self, user_info: Dict[str, Any]) -> Optional[str]:
        """Authenticate existing user or create new user from SSO info.

        Args:
            user_info: Normalized user info from SSO provider

        Returns:
            JWT token for authenticated user or None if failed
        """
        raw_email = user_info.get("email")
        if not raw_email:
            logger.warning("SSO authenticate_or_create_user: no email in user_info from provider '%s'. User cannot be authenticated without an email address.", user_info.get("provider", "unknown"))
            return None

        email = str(raw_email).strip().lower()
        if not email:
            logger.warning("SSO authenticate_or_create_user: email is empty after normalization from provider '%s'.", user_info.get("provider", "unknown"))
            return None

        email_verified_claim = self._resolve_email_verified_claim(user_info)
        if email_verified_claim is False:
            logger.warning(
                "SSO authenticate_or_create_user: unverified email claim for provider '%s' and email '%s'.",
                user_info.get("provider", "unknown"),
                email,
            )
            return None

        incoming_provider = str(user_info.get("provider", "sso")).strip().lower() or "sso"
        provider = self.get_provider(incoming_provider)

        # Enforce trusted-domain policy consistently for both existing and new users.
        trusted_domains = getattr(provider, "trusted_domains", None) if provider else None
        if trusted_domains:
            domain = email.split("@")[1].lower() if "@" in email else ""
            normalized_trusted_domains = [d.lower() for d in trusted_domains if isinstance(d, str)]
            if domain not in normalized_trusted_domains:
                logger.warning(
                    "SSO authenticate_or_create_user: email domain '%s' is not allowed for provider '%s'.",
                    domain,
                    incoming_provider,
                )
                return None

        # Use stable local values for JWT payload generation to avoid lazy-loading
        # expired ORM attributes after commit/flush boundaries.
        resolved_email = email
        resolved_full_name = user_info.get("full_name", email)
        resolved_auth_provider = incoming_provider
        resolved_is_admin = False

        # Mutation path: use a session-attached row (not the cached, detached copy
        # get_user_by_email returns) so relink/last_login/is_admin writes below are
        # tracked and durable across self.db.commit().
        user = self.auth_service._fetch_user_from_db(email)  # pylint: disable=protected-access

        if user:
            current_full_name = user.full_name or resolved_full_name
            current_auth_provider = str(user.auth_provider or resolved_auth_provider).strip().lower()
            current_is_admin = bool(user.is_admin)
            current_admin_origin = user.admin_origin

            provider_relinked = False
            if user.auth_provider and current_auth_provider != incoming_provider:
                # Email is within trusted-domain policy. Rebinding also requires the provider to
                # have asserted the email as verified; an absent claim is not enough.
                log_email = SecurityValidator.sanitize_log_message(email)
                log_current_provider = SecurityValidator.sanitize_log_message(current_auth_provider)
                log_incoming_provider = SecurityValidator.sanitize_log_message(incoming_provider)
                if provider is None:
                    # Can't re-vet admin status against a provider we can't resolve (deleted
                    # between callback and this call, or an id-casing mismatch) — refusing here
                    # keeps the relink admin-carryover guard (below) from being silently skipped.
                    logger.warning(
                        "SSO authenticate_or_create_user: refusing login for email '%s' — incoming provider '%s' could not be resolved, so admin status cannot be re-vetted for a relink from '%s'.",
                        log_email,
                        log_incoming_provider,
                        log_current_provider,
                    )
                    return None
                if not settings.sso_allow_provider_linking:
                    logger.warning(
                        "SSO authenticate_or_create_user: login refused for email '%s' — it is bound to provider '%s' and sign-in came from '%s'. "
                        "One email maps to one provider unless SSO_ALLOW_PROVIDER_LINKING is enabled.",
                        log_email,
                        log_current_provider,
                        log_incoming_provider,
                    )
                    return None
                if email_verified_claim is not True:
                    logger.warning(
                        "SSO authenticate_or_create_user: login refused for email '%s' — it is bound to provider '%s' and provider '%s' did not supply a verified-email claim. "
                        "Relinking requires the provider to assert the email as verified.",
                        log_email,
                        log_current_provider,
                        log_incoming_provider,
                    )
                    return None
                logger.info(
                    "SSO authenticate_or_create_user: relinking email '%s' from provider '%s' to '%s' (SSO_ALLOW_PROVIDER_LINKING enabled).",
                    email,
                    current_auth_provider,
                    incoming_provider,
                )
                user.auth_provider = incoming_provider
                current_auth_provider = incoming_provider
                provider_relinked = True

            provider_id: Optional[str] = None
            provider_metadata: Dict[str, Any] = {}
            provider_ctx: Optional[Any] = None
            if provider:
                provider_id = provider.id
                provider_metadata = provider.provider_metadata or {}
                provider_ctx = SSOProviderContext(id=provider_id, provider_metadata=provider_metadata)

            # Update user info from SSO
            if user_info.get("full_name") and user_info["full_name"] != current_full_name:
                user.full_name = user_info["full_name"]
                current_full_name = user_info["full_name"]

            # Initialize auth_provider for legacy accounts without provider metadata.
            if not user.auth_provider:
                user.auth_provider = incoming_provider
                current_auth_provider = incoming_provider

            # Persist verification status from provider claims.
            user.email_verified = email_verified_claim is not False
            user.last_login = utc_now()

            # Synchronize is_admin status based on current group membership.
            # Manual/API grants are sticky - only admin_origin="sso" is auto-demoted on a
            # same-provider login. A relink is the exception: it always re-vets against the
            # new provider so an admin can't inherit "*" by relinking to a provider that
            # never vets for admin (issue #6431).
            if provider_ctx:
                should_be_admin = self._should_user_be_admin(email, user_info, provider_ctx)
                if should_be_admin:
                    # Grant admin access
                    if not current_is_admin:
                        logger.info("Upgrading is_admin to True for %s based on SSO admin groups", SecurityValidator.sanitize_log_message(email))
                        user.is_admin = True
                        # Track that admin was granted via SSO (only set on initial grant)
                        user.admin_origin = "sso"
                        current_is_admin = True
                    # Do NOT change admin_origin if already admin - preserve manual/API grants
                elif current_is_admin and (current_admin_origin == "sso" or provider_relinked):
                    # No longer in admin groups, or relinked to a provider that doesn't grant admin.
                    logger.warning("Revoking is_admin for %s (admin_origin=%s, relinked=%s)", SecurityValidator.sanitize_log_message(email), current_admin_origin, provider_relinked)
                    user.is_admin = False
                    user.admin_origin = None
                    current_is_admin = False

            self.db.commit()

            try:
                if provider_ctx and self._should_sync_roles(provider_id, provider_metadata):
                    role_assignments = await self._map_groups_to_roles(email, user_info.get("groups", []), provider_ctx)
                    await self._sync_user_roles(email, role_assignments, provider_ctx)
                    # Belt-and-suspenders: if role sync assigned platform_admin but is_admin is still False
                    # (e.g. user existed before the generic OIDC fix was deployed), promote now.
                    if not current_is_admin and any(ra.get("role_name") == "platform_admin" for ra in role_assignments):
                        logger.info("Promoting is_admin for %s — platform_admin role assigned via role_mappings", SecurityValidator.sanitize_log_message(email))
                        user.is_admin = True
                        user.admin_origin = "sso"
                        current_is_admin = True
                        self.db.commit()
                await self._apply_team_mapping(email, user_info, provider)
            finally:
                # Row was mutated above (auth_provider relink, last_login, is_admin sync);
                # drop the stale cached copy so the next read reflects the committed state,
                # even if role sync or team mapping above raised.
                await self.auth_service._invalidate_user_auth_cache(email)  # pylint: disable=protected-access

            user_email = getattr(user, "email", None)
            if isinstance(user_email, str) and user_email.strip():
                resolved_email = user_email.strip().lower()
            resolved_full_name = current_full_name
            resolved_auth_provider = current_auth_provider
            resolved_is_admin = current_is_admin
        else:
            # Auto-create user if enabled
            if not provider or not provider.auto_create_users:
                return None

            provider_id = provider.id
            provider_metadata = provider.provider_metadata or {}
            provider_ctx = SSOProviderContext(id=provider_id, provider_metadata=provider_metadata)

            # Check if admin approval is required
            if settings.sso_require_admin_approval:
                approval_result = self._check_pending_approval(email, incoming_provider, user_info)
                if approval_result is not True:
                    return None  # Blocked by approval workflow

            # Create new user (either no approval required, or approval already granted)
            # Generate a secure random password for SSO users (they won't use it)

            random_password = "".join(secrets.choice(string.ascii_letters + string.digits + string.punctuation) for _ in range(32))

            # Determine if user should be admin based on domain/organization
            is_admin = self._should_user_be_admin(email, user_info, provider_ctx)

            user = await self.auth_service.create_user(
                email=email,
                password=random_password,  # Random password for SSO users (not used)
                full_name=user_info.get("full_name", email),
                is_admin=is_admin,
                auth_provider=incoming_provider,
            )
            if not user:
                return None

            user_email = getattr(user, "email", None)
            if isinstance(user_email, str) and user_email.strip():
                resolved_email = user_email.strip().lower()
            resolved_full_name = user_info.get("full_name", email)
            resolved_auth_provider = incoming_provider
            resolved_is_admin = is_admin

            if self._should_sync_roles(provider_id, provider_metadata):
                role_assignments = await self._map_groups_to_roles(email, user_info.get("groups", []), provider_ctx)
                if role_assignments:
                    await self._sync_user_roles(email, role_assignments, provider_ctx)
            await self._apply_team_mapping(email, user_info, provider)

            # If user was created from approved request, mark request as used
            if settings.sso_require_admin_approval:
                pending = self.db.execute(select(PendingUserApproval).where(and_(PendingUserApproval.email == email, PendingUserApproval.status == "approved"))).scalar_one_or_none()
                if pending:
                    # Mark as used (we could delete or keep for audit trail)
                    pending.status = "completed"
                    self.db.commit()

        # Generate JWT token for user — session token (teams resolved server-side)
        token_data = {
            "sub": str(getattr(user, "id", None) or resolved_email),
            "auth_provider": resolved_auth_provider,
            "iat": int(utc_now().timestamp()),
            "token_use": "session",  # nosec B105 - token type marker, not a password
            # Scopes
            "scopes": {"server_id": None, "permissions": ["*"] if resolved_is_admin else [], "ip_restrictions": [], "time_restrictions": {}},
        }

        # Create JWT token
        token = await create_jwt_token(token_data)
        return token

    def _should_user_be_admin(self, email: str, user_info: Dict[str, Any], provider: SSOProviderContext) -> bool:
        """Determine if SSO user should be granted admin privileges.

        Args:
            email: User's email address
            user_info: Normalized user info from SSO provider
            provider: SSO provider configuration

        Returns:
            True if user should be admin, False otherwise
        """
        # Validate email format — reject admin checks for invalid emails
        if not email or "@" not in email:
            logger.warning("Invalid email format for admin check: %r. Rejecting admin privilege.", email)
            return False

        # Check domain-based admin assignment
        domain = email.split("@")[1].lower()
        if domain in {d.lower() for d in settings.sso_auto_admin_domains}:
            return True

        # Check provider-specific admin assignment
        if provider.id == "github" and settings.sso_github_admin_orgs:
            github_admin_orgs = {o.lower() for o in settings.sso_github_admin_orgs}
            github_orgs = user_info.get("organizations", [])
            if any(org.lower() in github_admin_orgs for org in github_orgs):
                return True

        if provider.id == "google" and settings.sso_google_admin_domains:
            if domain in {d.lower() for d in settings.sso_google_admin_domains}:
                return True

        # Check EntraID admin groups
        if provider.id == "entra" and settings.sso_entra_admin_groups:
            entra_admin_groups = {g.lower() for g in settings.sso_entra_admin_groups}
            user_groups = user_info.get("groups", [])
            if any(group.lower() in entra_admin_groups for group in user_groups):
                return True

        # Check Generic OIDC admin groups (sso_generic_admin_groups setting)
        # This applies when the provider ID matches sso_generic_provider_id
        if provider.id == settings.sso_generic_provider_id and settings.sso_generic_admin_groups:
            generic_admin_groups_lower = {str(group).lower() for group in settings.sso_generic_admin_groups}
            user_groups = user_info.get("groups", [])
            if any(group.lower() in generic_admin_groups_lower for group in user_groups):
                return True

        # Check Generic OIDC admin groups from provider_metadata (for other generic providers)
        provider_metadata = provider.provider_metadata or {}
        metadata_admin_groups = provider_metadata.get("admin_groups", [])
        if metadata_admin_groups:
            metadata_admin_groups_lower = {str(group).lower() for group in metadata_admin_groups}
            user_groups = user_info.get("groups", [])
            if any(group.lower() in metadata_admin_groups_lower for group in user_groups):
                return True

        # Check role_mappings in provider_metadata: any group that maps to platform_admin grants is_admin.
        # Intentionally provider-agnostic — applies to generic OIDC, Keycloak, ADFS, and any provider
        # whose bootstrap populates role_mappings in provider_metadata. Keys are matched case-insensitively
        # so that IdP casing differences (e.g. "CF-Platform-Admin" vs "cf-platform-admin") do not
        # silently block admin promotion.
        metadata = provider.provider_metadata or {}
        role_mappings = metadata.get("role_mappings", {})
        if role_mappings:
            lower_role_mappings = {k.lower(): v for k, v in role_mappings.items()}
            user_groups = user_info.get("groups", [])
            if any(lower_role_mappings.get(group.lower()) == "platform_admin" for group in user_groups):
                return True

        return False

    async def _map_groups_to_roles(self, user_email: str, user_groups: List[str], provider: SSOProviderContext) -> List[Dict[str, Any]]:
        """Map SSO groups to ContextForge RBAC roles.

        Args:
            user_email: User's email address
            user_groups: List of groups from SSO provider
            provider: SSO provider configuration

        Returns:
            List of role assignments: [{"role_name": str, "scope": str, "scope_id": Optional[str]}]
        """
        # pylint: disable=import-outside-toplevel
        # First-Party
        from mcpgateway.services.role_service import RoleService

        role_assignments = []

        # Generic Role Mapping Logic
        metadata = provider.provider_metadata or {}
        role_mappings = metadata.get("role_mappings", {})
        provider_default_role: Optional[str] = metadata.get("default_role")
        provider_admin_groups = metadata.get("admin_groups", [])
        resolve_team_scope_to_personal_team = bool(metadata.get("resolve_team_scope_to_personal_team", False))
        has_provider_default_role = isinstance(provider_default_role, str) and bool(provider_default_role.strip())

        # Merge with legacy Entra specific settings if applicable
        has_entra_admin_groups = provider.id == "entra" and settings.sso_entra_admin_groups
        has_generic_admin_groups = bool(provider_admin_groups)

        if provider.id == "entra":
            # Use generic role_mappings fallback to legacy setting
            if not role_mappings and settings.sso_entra_role_mappings:
                role_mappings = settings.sso_entra_role_mappings
            # Legacy fallback for default role configuration
            if not has_provider_default_role and settings.sso_entra_default_role:
                provider_default_role = settings.sso_entra_default_role
                has_provider_default_role = True

        # Early exit: Skip role mapping if no configuration exists
        if not role_mappings and not has_entra_admin_groups and not has_generic_admin_groups and not has_provider_default_role:
            logger.debug("No role mappings configured for provider %s, skipping role sync", provider.id)
            return role_assignments

        # Match role_mappings keys case-insensitively, consistent with _should_user_be_admin().
        # Without this, an IdP group/role casing that differs from the configured mapping key
        # (e.g. Keycloak role "gateway-admin" vs a mapping key "Gateway-Admin") would silently
        # skip RBAC role assignment even though is_admin could already be granted.
        lower_role_mappings = {str(k).lower(): v for k, v in role_mappings.items()}

        personal_team_id: Optional[str] = None
        personal_team_checked = False

        async def _resolve_team_scope_id_if_needed(role_scope: str) -> Optional[str]:
            """Resolve team scope to personal-team id when provider mapping requires it.

            Args:
                role_scope: Role scope value from mapping metadata.

            Returns:
                Optional[str]: Personal team id when resolution succeeds, else None.
            """
            nonlocal personal_team_id, personal_team_checked

            if role_scope != "team" or not resolve_team_scope_to_personal_team:
                return None

            if personal_team_checked:
                return personal_team_id

            personal_team_checked = True
            try:
                # First-Party
                from mcpgateway.services.personal_team_service import PersonalTeamService

                personal_team = await PersonalTeamService(self.db).get_personal_team(user_email)
                personal_team_id = personal_team.id if personal_team else None
                if not personal_team_id:
                    logger.warning("Could not resolve personal team for %s; skipping team-scoped SSO role mapping", SecurityValidator.sanitize_log_message(user_email))
            except Exception as e:
                logger.error("Failed to resolve personal team for %s: %s. All team-scoped SSO role assignments will be skipped for this login.", SecurityValidator.sanitize_log_message(user_email), e)
                personal_team_id = None

            return personal_team_id

        # Handle EntraID admin groups -> admin role
        if has_entra_admin_groups:
            admin_groups_lower = [g.lower() for g in settings.sso_entra_admin_groups]
            for group in user_groups:
                if group.lower() in admin_groups_lower:
                    role_assignments.append({"role_name": settings.default_admin_role, "scope": "global", "scope_id": None})
                    logger.debug("Mapped EntraID admin group to %s role for %s", settings.default_admin_role, SecurityValidator.sanitize_log_message(user_email))
                    break  # Only need one admin assignment

        # Handle Generic OIDC admin groups -> admin role
        if has_generic_admin_groups:
            admin_groups_lower = {str(group).lower() for group in provider_admin_groups}
            for group in user_groups:
                if group.lower() in admin_groups_lower:
                    role_assignments.append({"role_name": settings.default_admin_role, "scope": "global", "scope_id": None})
                    logger.debug("Mapped Generic OIDC admin group to %s role for %s", settings.default_admin_role, SecurityValidator.sanitize_log_message(user_email))
                    break  # Only need one admin assignment

        # Batch role lookups: collect all role names that need to be looked up
        role_names_to_lookup = set()
        for group in user_groups:
            role_name = lower_role_mappings.get(group.lower())
            if role_name and role_name not in ["admin", settings.default_admin_role]:
                role_names_to_lookup.add(role_name)

        # Add default role to lookup if needed
        if has_provider_default_role and provider_default_role:
            role_names_to_lookup.add(provider_default_role)

        # Pre-fetch all roles by name in batches (reduces DB round-trips)
        role_service = RoleService(self.db)
        role_cache: Dict[str, Any] = {}
        for role_name in role_names_to_lookup:
            # Try team scope first, then global
            role = await role_service.get_role_by_name(role_name, scope="team")
            if not role:
                role = await role_service.get_role_by_name(role_name, scope="global")
            if role:
                role_cache[role_name] = role

        # Process role mappings for ALL providers
        for group in user_groups:
            role_name = lower_role_mappings.get(group.lower())
            if role_name:
                # Special case for "admin" shorthand or configured admin role name
                if role_name in ["admin", settings.default_admin_role]:
                    role_assignments.append({"role_name": settings.default_admin_role, "scope": "global", "scope_id": None})
                    logger.debug("Mapped group to %s role for %s", settings.default_admin_role, SecurityValidator.sanitize_log_message(user_email))
                    continue

                # Use pre-fetched role from cache
                role = role_cache.get(role_name)
                if role:
                    scope_id = await _resolve_team_scope_id_if_needed(role.scope)
                    if role.scope == "team" and resolve_team_scope_to_personal_team and not scope_id:
                        continue
                    # Avoid duplicate assignments
                    if not any(r["role_name"] == role.name and r["scope"] == role.scope and r.get("scope_id") == scope_id for r in role_assignments):
                        role_assignments.append({"role_name": role.name, "scope": role.scope, "scope_id": scope_id})
                        logger.debug("Mapped group to role '%s' for %s", role.name, SecurityValidator.sanitize_log_message(user_email))
                else:
                    logger.warning("Role '%s' not found for group mapping", role_name)

        # Apply default role if no mappings found
        if not role_assignments and has_provider_default_role and provider_default_role:
            default_role = role_cache.get(provider_default_role)
            if default_role:
                scope_id = await _resolve_team_scope_id_if_needed(default_role.scope)
                if default_role.scope == "team" and resolve_team_scope_to_personal_team and not scope_id:
                    return role_assignments
                role_assignments.append({"role_name": default_role.name, "scope": default_role.scope, "scope_id": scope_id})
                logger.info("Assigned default role '%s' to %s", default_role.name, SecurityValidator.sanitize_log_message(user_email))

        return role_assignments

    async def _sync_user_roles(self, user_email: str, role_assignments: List[Dict[str, Any]], _provider: SSOProviderContext) -> None:
        """Synchronize user's SSO-based role assignments.

        Args:
            user_email: User's email address
            role_assignments: List of role assignments to apply
            _provider: SSO provider configuration (reserved for future use)
        """
        # pylint: disable=import-outside-toplevel
        # First-Party
        from mcpgateway.services.role_service import RoleService

        role_service = RoleService(self.db)

        # Get current SSO-granted roles
        current_roles = await role_service.list_user_roles(user_email, include_expired=False)
        sso_roles = [r for r in current_roles if getattr(r, "grant_source", None) == "sso"]

        # Build set of desired role assignments
        desired_roles = {(r["role_name"], r["scope"], r.get("scope_id")) for r in role_assignments}

        # Revoke roles that are no longer in the desired set
        for user_role in sso_roles:
            role_tuple = (user_role.role.name, user_role.scope, user_role.scope_id)
            if role_tuple not in desired_roles:
                await role_service.revoke_role_from_user(user_email=user_email, role_id=user_role.role_id, scope=user_role.scope, scope_id=user_role.scope_id)
                logger.info("Revoked SSO role '%s' from %s (no longer in groups)", user_role.role.name, SecurityValidator.sanitize_log_message(user_email))

        # Assign new roles
        for assignment in role_assignments:
            try:
                # Get role by name
                role = await role_service.get_role_by_name(assignment["role_name"], scope=assignment["scope"])
                if not role:
                    logger.warning("Role '%s' not found, skipping assignment for %s", assignment["role_name"], SecurityValidator.sanitize_log_message(user_email))
                    continue

                # Check if assignment already exists
                existing = await role_service.get_user_role_assignment(user_email=user_email, role_id=role.id, scope=assignment["scope"], scope_id=assignment.get("scope_id"))

                if not existing or not existing.is_active:
                    # Assign role to user
                    await role_service.assign_role_to_user(
                        user_email=user_email, role_id=role.id, scope=assignment["scope"], scope_id=assignment.get("scope_id"), granted_by=user_email, grant_source="sso"
                    )
                    logger.info("Assigned SSO role '%s' to %s", role.name, SecurityValidator.sanitize_log_message(user_email))

            except Exception as e:
                logger.warning("Failed to assign role '%s' to %s: %s", assignment["role_name"], SecurityValidator.sanitize_log_message(user_email), e, exc_info=True)
                try:
                    self.db.rollback()
                except Exception as rollback_error:
                    logger.error(
                        "Database rollback failed after role assignment error for %s: %s. Aborting remaining role assignments.",
                        SecurityValidator.sanitize_log_message(user_email),
                        rollback_error,
                    )
                    break


# Module-level cache: normalized-issuer -> SSOProvider id, with a short TTL.
# Avoids a sso_providers SELECT on every external-token request (and on every
# invalid-issuer / bad-signature spray). Invalidated on provider CRUD.
_TRUSTED_PROVIDER_CACHE_TTL = 60  # seconds
_trusted_provider_cache: "dict[str, str]" = {}  # issuer(normalized) -> provider.id
_trusted_provider_cache_loaded_at: float = 0.0


def warn_if_audience_cannot_separate_id_tokens(provider: Any) -> bool:
    """Log a warning when the audience check cannot tell ID tokens from access tokens.

    An API-trusted provider whose ``api_audience`` equals its ``client_id`` accepts
    any token with ``aud`` set to the client id. ID tokens always have that ``aud``.
    Without ``access_token_marker_claim``, only the ``nonce``/``at_hash`` heuristic
    separates the two token kinds for such a provider.

    Args:
        provider: An SSOProvider row, or any object with the same attributes.

    Returns:
        True if the warning was logged, False otherwise.

    Examples:
        >>> from types import SimpleNamespace
        >>> p = SimpleNamespace(id="ak", trusted_for_api_auth=True, api_audience="cid", client_id="cid", access_token_marker_claim=None)
        >>> warn_if_audience_cannot_separate_id_tokens(p)
        True
        >>> p.access_token_marker_claim = "azp"
        >>> warn_if_audience_cannot_separate_id_tokens(p)
        False
    """
    audience = (getattr(provider, "api_audience", None) or "").strip()
    if not getattr(provider, "trusted_for_api_auth", False) or not audience or audience != getattr(provider, "client_id", None):
        return False
    if (getattr(provider, "access_token_marker_claim", None) or "").strip():
        return False
    logger.warning(
        "SSO provider '%s' is trusted_for_api_auth with api_audience equal to its client_id and no access_token_marker_claim. "
        "The audience check cannot separate ID tokens from access tokens for this provider. "
        "Set access_token_marker_claim (for example 'azp' for Authentik) or use a distinct api_audience.",
        sanitize_for_log(str(getattr(provider, "id", ""))),
    )
    return True


def invalidate_trusted_provider_cache() -> None:
    """Clear the issuer->provider cache. Call after any provider create/update/delete."""
    global _trusted_provider_cache_loaded_at
    _trusted_provider_cache.clear()
    _trusted_provider_cache_loaded_at = 0.0


def _load_trusted_provider_map(db: "Session") -> "dict[str, str]":
    """(Re)load the normalized-issuer -> provider-id map from the DB.

    Args:
        db: Request-scoped SQLAlchemy session.

    Returns:
        Mapping of normalized issuer URL to provider id for enabled,
        API-trusted providers.
    """
    rows = db.query(SSOProvider).filter(SSOProvider.is_enabled.is_(True), SSOProvider.trusted_for_api_auth.is_(True)).all()
    internal_issuer = settings.jwt_issuer.rstrip("/") if settings.jwt_issuer else None
    result = {}
    for p in rows:
        if not p.issuer:
            continue
        normalized = p.issuer.rstrip("/")
        if internal_issuer and normalized == internal_issuer:
            logger.warning(
                "SSOProvider id=%s has issuer matching internal jwt_issuer (%s) — its tokens will never reach the external-IdP path (dead config)",
                p.id,
                normalized,
            )
        result[normalized] = p.id
    return result


def resolve_trusted_provider_by_issuer(issuer: str, db: "Session") -> "Optional[SSOProvider]":
    """Return the enabled, API-trusted SSOProvider whose issuer matches ``issuer``.

    The issuer->provider-id map is cached in-memory for ``_TRUSTED_PROVIDER_CACHE_TTL``
    seconds (finding P1) and invalidated via :func:`invalidate_trusted_provider_cache`.
    Matching normalizes trailing slashes to mirror ``verify_oauth_access_token``.

    Note: this cache is per-process; in multi-worker deployments, invalidation only
    affects the worker that handled the CRUD request -- other workers converge within
    the TTL.

    Args:
        issuer: The ``iss`` claim from an inbound (unverified) token.
        db: Request-scoped SQLAlchemy session.

    Returns:
        The matching SSOProvider, or None.
    """
    global _trusted_provider_cache, _trusted_provider_cache_loaded_at
    if not issuer:
        return None
    normalized = issuer.rstrip("/")

    now = monotonic()
    # Use _trusted_provider_cache_loaded_at (not the map itself) to detect "never loaded",
    # so an empty map (zero trusted providers - the common case) is still cached and
    # doesn't trigger a re-scan on every request.
    if _trusted_provider_cache_loaded_at == 0.0 or (now - _trusted_provider_cache_loaded_at) > _TRUSTED_PROVIDER_CACHE_TTL:
        _trusted_provider_cache = _load_trusted_provider_map(db)
        _trusted_provider_cache_loaded_at = now

    provider_id = _trusted_provider_cache.get(normalized)
    if provider_id is None:
        return None
    # Resolve the live ORM object by id (cheap PK lookup; ensures fresh row for validation).
    return db.query(SSOProvider).filter(SSOProvider.id == provider_id).first()
