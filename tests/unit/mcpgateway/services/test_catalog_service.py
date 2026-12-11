# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_catalog_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit Tests for Catalog Service .
"""

# Standard
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# Third-Party
import pytest
import yaml

# First-Party
from mcpgateway.schemas import (
    CatalogBulkRegisterRequest,
    CatalogListRequest,
    CatalogOAuthMetadata,
    CatalogServer,
    CatalogServerRegisterRequest,
)
from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError, CatalogService
from mcpgateway.services.gateway_service import GatewayToolNameConflictError


@pytest.fixture
def service():
    return CatalogService()


def test_catalog_server_gateway_id_defaults_to_none():
    """Unregistered catalog entries do not expose a gateway identifier."""
    server = CatalogServer(id="catalog-1", name="Server", category="Dev", url="https://example.com/mcp", auth_type="Open", provider="Example", description="Example server")

    assert server.gateway_id is None


def test_catalog_server_oauth_defaults_to_none():
    """Catalog entries with no seeded OAuth metadata expose oauth=None."""
    server = CatalogServer(id="catalog-1", name="Server", category="Dev", url="https://example.com/mcp", auth_type="OAuth2.1", provider="Example", description="Example server")

    assert server.oauth is None


def test_catalog_server_oauth_metadata_parses_nested_block():
    """A seeded ``oauth`` block on a catalog entry parses into CatalogOAuthMetadata."""
    server = CatalogServer(
        id="linear",
        name="Linear",
        category="Project Management",
        url="https://mcp.linear.app/sse",
        auth_type="OAuth2.1",
        provider="Linear",
        description="Modern project management for software teams",
        oauth={
            "issuer": "https://mcp.linear.app",
            "authorization_url": "https://mcp.linear.app/authorize",
            "token_url": "https://mcp.linear.app/token",
            "scopes": ["read", "write"],
            "supports_dcr": True,
            "resource": "https://mcp.linear.app/mcp",
        },
    )

    assert isinstance(server.oauth, CatalogOAuthMetadata)
    assert server.oauth.issuer == "https://mcp.linear.app"
    assert server.oauth.authorization_url == "https://mcp.linear.app/authorize"
    assert server.oauth.token_url == "https://mcp.linear.app/token"
    assert server.oauth.scopes == ["read", "write"]
    assert server.oauth.supports_dcr is True
    assert server.oauth.resource == "https://mcp.linear.app/mcp"


def test_catalog_oauth_metadata_defaults():
    """CatalogOAuthMetadata carries no secrets and defaults to empty/unset fields."""
    metadata = CatalogOAuthMetadata()

    assert metadata.issuer is None
    assert metadata.authorization_url is None
    assert metadata.token_url is None
    assert metadata.scopes == []
    assert metadata.supports_dcr is False
    assert metadata.resource is None
    assert not hasattr(metadata, "client_id")
    assert not hasattr(metadata, "client_secret")


def test_seeded_oauth_entries_in_real_catalog_file():
    """The real mcp-catalog.yml file's seeded oauth blocks parse cleanly.

    Guards against a malformed edit to the file's OAuth discovery metadata
    (issue #6461): every OAuth-auth entry that carries an ``oauth`` block
    must parse into CatalogOAuthMetadata with at least an authorization_url
    and token_url, and none may carry client credentials.
    """
    catalog_path = Path(__file__).parent.parent.parent.parent.parent / "mcp-catalog.yml"
    catalog_data = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    servers = catalog_data["catalog_servers"]

    seeded = [CatalogServer(**s) for s in servers if s.get("oauth")]
    assert len(seeded) >= 60
    assert {s.id for s in seeded} >= {"asana", "linear", "notion", "github", "atlassian", "vercel"}

    for server in seeded:
        assert "OAuth" in server.auth_type
        assert server.oauth.authorization_url
        assert server.oauth.token_url
        raw = next(s for s in servers if s["id"] == server.id)["oauth"]
        assert "client_id" not in raw
        assert "client_secret" not in raw


@pytest.mark.asyncio
async def test_load_catalog_cached(service):
    service._catalog_cache = {"cached": True}
    service._cache_timestamp = 1000.0
    with patch("mcpgateway.services.catalog_service.settings", MagicMock(mcpgateway_catalog_cache_ttl=9999)), patch("mcpgateway.services.catalog_service.time.time", return_value=1001.0):
        result = await service.load_catalog()
        assert result == {"cached": True}


@pytest.mark.asyncio
async def test_load_catalog_missing_file(service):
    with patch("mcpgateway.services.catalog_service.settings", MagicMock(mcpgateway_catalog_file="missing.yml", mcpgateway_catalog_cache_ttl=0)):
        with patch("mcpgateway.services.catalog_service.Path.exists", return_value=False):
            result = await service.load_catalog(force_reload=True)
            assert "catalog_servers" in result


@pytest.mark.asyncio
async def test_load_catalog_valid_yaml(service):
    fake_yaml = {"catalog_servers": [{"id": "1", "name": "srv"}]}
    with patch("mcpgateway.services.catalog_service.settings", MagicMock(mcpgateway_catalog_file="catalog.yml", mcpgateway_catalog_cache_ttl=0)):
        with patch("mcpgateway.services.catalog_service.Path.exists", return_value=True):
            with patch("builtins.open", new_callable=MagicMock) as mock_open, patch("mcpgateway.services.catalog_service.yaml.safe_load", return_value=fake_yaml):
                mock_open.return_value.__enter__.return_value.read.return_value = "data"
                result = await service.load_catalog(force_reload=True)
                assert "catalog_servers" in result


@pytest.mark.asyncio
async def test_load_catalog_exception(service):
    with patch("mcpgateway.services.catalog_service.settings", MagicMock(mcpgateway_catalog_file="catalog.yml", mcpgateway_catalog_cache_ttl=0)):
        with patch("mcpgateway.services.catalog_service.open", side_effect=Exception("fail")):
            result = await service.load_catalog(force_reload=True)
            assert result["catalog_servers"] == []


@pytest.mark.asyncio
async def test_get_catalog_servers_filters(service):
    fake_catalog = {
        "catalog_servers": [
            {"id": "1", "name": "srv1", "url": "http://a", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": ["t1"], "description": "desc"},
            {"id": "2", "name": "srv2", "url": "http://b", "category": "other", "auth_type": "API", "provider": "prov2", "tags": ["t2"], "description": "desc2"},
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value = [("gw-a", "http://a", True, None, "public", None, None, "catalog")]
        req = CatalogListRequest(category="cat", auth_type="Open", provider="prov", search="srv", tags=["t1"], show_registered_only=True, show_available_only=True, offset=0, limit=10)
        result = await service.get_catalog_servers(req, db)
        assert result.total >= 1
        assert all(s.category == "cat" for s in result.servers)
        assert result.servers[0].gateway_id == "gw-a"


@pytest.mark.asyncio
async def test_get_catalog_servers_requires_oauth_config_unconfigured(service):
    """Test that disabled OAuth server with no oauth_config is marked as requires_oauth_config."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "1", "name": "oauth-srv", "url": "http://oauth.example.com", "category": "cat", "auth_type": "OAuth2.1", "provider": "prov", "tags": [], "description": "OAuth server"},
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        # Disabled OAuth server with no oauth_config - needs configuration
        db.execute.return_value = [("gw-oauth", "http://oauth.example.com", False, "oauth", "public", None, None, "catalog")]
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, db)
        assert result.total == 1
        server = result.servers[0]
        assert server.is_registered is True
        assert server.gateway_id == "gw-oauth"
        assert server.requires_oauth_config is True


@pytest.mark.asyncio
async def test_get_catalog_servers_requires_oauth_config_enabled(service):
    """Test that enabled OAuth server is NOT marked as requires_oauth_config."""
    fake_catalog = {
        "catalog_servers": [
            {
                "id": "3",
                "name": "oauth-enabled",
                "url": "http://oauth-enabled.example.com",
                "category": "cat",
                "auth_type": "OAuth2.1",
                "provider": "prov",
                "tags": [],
                "description": "Enabled OAuth server",
            },
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        # Enabled OAuth server - fully configured and active
        db.execute.return_value = [("gw-enabled", "http://oauth-enabled.example.com", True, "oauth", "public", None, None, "catalog")]
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, db)
        assert result.total == 1
        server = result.servers[0]
        assert server.is_registered is True
        assert server.gateway_id == "gw-enabled"
        assert server.requires_oauth_config is False


@pytest.mark.asyncio
async def test_get_catalog_servers_requires_oauth_config_true_even_when_oauth_config_set(service, test_db):
    """A disabled OAuth gateway still requires_oauth_config even once oauth_config is persisted -
    including one that was never registered through the catalog at all.

    Catalog registration now persists oauth_config up front (#5967), so an unauthorized gateway
    can have a populated oauth_config and still need the caller to complete the OAuth flow.
    requires_oauth_config must key off enabled/auth_type alone, not oauth_config presence or
    created_via - otherwise a genuinely unauthorized gateway would look fully configured to the
    caller. This gateway is deliberately created without created_via (i.e. not "catalog") to
    document that a manually-created disabled OAuth gateway sharing a catalog entry's URL is
    intentionally flagged the same way as a catalog-registered one, matching selected_gateways_by_url's
    URL-only matching in get_catalog_servers.
    """
    # First-Party
    from mcpgateway.db import Gateway as DbGateway

    gateway = DbGateway(
        id="gw-configured-disabled",
        name="oauth-configured",
        slug="oauth-configured",
        url="http://oauth-configured.example.com",
        description="OAuth server with oauth_config already set, still disabled",
        capabilities={},
        auth_type="oauth",
        enabled=False,
        oauth_config={"grant_type": "authorization_code", "issuer": "https://idp.example.com"},
        created_via=None,
    )
    test_db.add(gateway)
    test_db.commit()

    fake_catalog = {
        "catalog_servers": [
            {
                "id": "1",
                "name": "oauth-configured",
                "url": "http://oauth-configured.example.com",
                "category": "cat",
                "auth_type": "OAuth2.1",
                "provider": "prov",
                "tags": [],
                "description": "OAuth server",
            },
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, test_db)
        assert result.total == 1
        server = result.servers[0]
        assert server.is_registered is True
        assert server.gateway_id == "gw-configured-disabled"
        assert server.requires_oauth_config is True


@pytest.mark.asyncio
async def test_register_catalog_server_not_found(service):
    with patch.object(service, "load_catalog", AsyncMock(return_value={"catalog_servers": []})):
        db = MagicMock()
        result = await service.register_catalog_server("missing", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
        assert not result.success
        assert "not found" in result.message


@pytest.mark.asyncio
async def test_register_catalog_server_already_registered(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = MagicMock(id=123)
        with patch("mcpgateway.services.catalog_service.select"):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert not result.success
            assert "already registered" in result.message


@pytest.mark.asyncio
async def test_register_catalog_server_success(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=1, name="srv"))):
            result = await service.register_catalog_server(
                "1", CatalogServerRegisterRequest(server_id="1", visibility="public"), db, created_by="test@example.com", owner_email="test@example.com", token_teams=[]
            )
            assert service._gateway_service.register_gateway.call_args.kwargs["token_teams"] == []
            assert result.success
            assert "Successfully" in result.message


@pytest.mark.asyncio
async def test_register_catalog_server_ipv6(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "[::1]", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert not result.success
            assert "IPv6" in result.error


@pytest.mark.asyncio
async def test_register_catalog_server_exception_mapping(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(side_effect=Exception("Connection refused"))):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert "offline" in result.message


@pytest.mark.asyncio
async def test_register_catalog_server_tool_name_collision(service):
    """Catalog registration keeps its HTTP-200 business failure envelope."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        conflict = GatewayToolNameConflictError("prod-api-search")
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(side_effect=conflict)):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

    assert result.model_dump() == {
        "success": False,
        "server_id": "",
        "message": "Gateway tool name conflicts with an existing tool",
        "error": None,
        "oauth_required": False,
    }


@pytest.mark.asyncio
async def test_check_server_availability_success(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "url": "http://a"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        with patch("mcpgateway.services.http_client_service.get_http_client") as mock_get_client:
            mock_instance = AsyncMock()
            mock_instance.get.return_value.status_code = 200
            mock_get_client.return_value = mock_instance
            result = await service.check_server_availability("1")
            assert result.is_available


@pytest.mark.asyncio
async def test_check_server_availability_not_found(service):
    with patch.object(service, "load_catalog", AsyncMock(return_value={"catalog_servers": []})):
        result = await service.check_server_availability("missing")
        assert not result.is_available
        assert "not found" in result.error


@pytest.mark.asyncio
async def test_check_server_availability_exception(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "url": "http://a"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        with patch("mcpgateway.services.http_client_service.get_http_client", side_effect=Exception("fail")):
            result = await service.check_server_availability("1")
            assert not result.is_available


@pytest.mark.asyncio
async def test_bulk_register_servers_success_and_failure(service):
    fake_request = CatalogBulkRegisterRequest(server_ids=["1", "2"], skip_errors=False)
    with patch.object(service, "register_catalog_server", AsyncMock(side_effect=[MagicMock(success=True), MagicMock(success=False, error="fail")])):
        db = MagicMock()
        result = await service.bulk_register_servers(fake_request, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
        assert result.total_attempted == 2
        assert len(result.failed) == 1


@pytest.mark.asyncio
async def test_auth_type_api_key_and_oauth(service):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc", "auth_type": "API Key"}]}
    req = CatalogServerRegisterRequest(server_id="1", name="srv", api_key="secret", oauth_credentials=None)
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=1, name="srv"))):
            result = await service.register_catalog_server("1", req, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success

    fake_catalog["catalog_servers"][0]["auth_type"] = "OAuth2.1 & API Key"
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=1, name="srv"))):
            result = await service.register_catalog_server("1", req, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success


@pytest.mark.asyncio
async def test_bulk_register_servers_skip_errors(service):
    fake_request = CatalogBulkRegisterRequest(server_ids=["1", "2"], skip_errors=True)
    with patch.object(service, "register_catalog_server", AsyncMock(side_effect=[MagicMock(success=False, error="fail"), MagicMock(success=True)])):
        db = MagicMock()
        result = await service.bulk_register_servers(fake_request, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
        assert result.total_attempted == 2
        assert len(result.failed) == 1


@pytest.mark.asyncio
async def test_register_catalog_server_with_tags(service, test_db):
    """Test that catalog server registration properly handles tags.

    This test verifies the fix for the tag validation error where:
    - Catalog YAML provides tags as List[str]: ["development", "git", "version-control"]
    - GatewayCreate validator converts to List[Dict[str, str]]: [{"id": "development", "label": "development"}, ...]
    - Database stores as List[str]: ["development", "git", "version-control"]
    - GatewayRead returns as List[Dict[str, str]] for API responses
    """
    # Simulate a catalog server with tags (as they appear in mcp-catalog.yml)
    fake_catalog = {
        "catalog_servers": [
            {
                "id": "github",
                "name": "GitHub",
                "url": "https://api.githubcopilot.com/mcp",
                "description": "Version control and collaborative software development",
                "auth_type": "OAuth2.1",
                "tags": ["development", "git", "version-control", "collaboration"],  # List[str] from YAML
            }
        ]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        # Use real database session instead of MagicMock
        # No existing gateway
        with patch("mcpgateway.services.catalog_service.select"):
            result = await service.register_catalog_server("github", None, test_db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

            # Verify registration succeeded
            assert result.success, f"Registration failed: {result.error}"
            assert "Successfully registered" in result.message

            # Verify the gateway was created with proper tags
            assert result.server_id, "Server ID should be set"

            # Query the database to verify tags were stored correctly
            # First-Party
            from mcpgateway.db import Gateway

            gateway = test_db.query(Gateway).filter_by(slug="github").first()
            assert gateway is not None, "Gateway should exist in database"

            # Verify tags are stored as List[str] in database
            assert gateway.tags == ["development", "git", "version-control", "collaboration"], "Tags should be stored as List[str]"
            assert isinstance(gateway.tags, list), "Tags should be a list"
            assert len(gateway.tags) == 4, f"Expected 4 tags, got {len(gateway.tags)}"

            # Verify all expected tags are present
            expected_tags = {"development", "git", "version-control", "collaboration"}
            assert set(gateway.tags) == expected_tags, f"Tag mismatch: expected {expected_tags}, got {set(gateway.tags)}"


@pytest.mark.asyncio
async def test_register_catalog_server_tags_validation_error_handling(service):
    """Test that invalid tags are handled gracefully during catalog registration.

    This ensures the tag validator properly filters out invalid tags while
    keeping valid ones, preventing validation errors.
    """
    fake_catalog = {
        "catalog_servers": [
            {
                "id": "test-server",
                "name": "Test Server",
                "url": "https://test.example.com/mcp",
                "description": "Test server with mixed valid/invalid tags",
                "auth_type": "Open",
                "tags": ["valid-tag", "a", "", "another-valid", "x"],  # Mix of valid and invalid
            }
        ]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        captured_tags = None

        async def mock_register_gateway(db, gateway, **kwargs):
            nonlocal captured_tags
            captured_tags = gateway.tags
            return MagicMock(id="test-id", name="Test Server", tags=[])

        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", mock_register_gateway):

            result = await service.register_catalog_server("test-server", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

            # Registration should succeed even with some invalid tags
            assert result.success, f"Registration failed: {result.error}"

            # Verify that only valid tags were kept (tags < 2 chars are filtered out)
            if captured_tags:
                valid_tag_ids = []
                for tag in captured_tags:
                    if isinstance(tag, dict):
                        valid_tag_ids.append(tag["id"])
                    else:
                        valid_tag_ids.append(tag)

                # Only "valid-tag" and "another-valid" should remain (min length is 2)
                assert "valid-tag" in valid_tag_ids or "another-valid" in valid_tag_ids, "At least one valid tag should be present"
                assert "a" not in valid_tag_ids, "Single-char tag 'a' should be filtered out"
                assert "x" not in valid_tag_ids, "Single-char tag 'x' should be filtered out"
                assert "" not in valid_tag_ids, "Empty tag should be filtered out"


@pytest.mark.asyncio
async def test_register_catalog_server_oauth_without_credentials(service):
    """Test that OAuth servers without credentials are registered as disabled."""
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": ["oauth"]}]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        db.commit = MagicMock()
        db.add = MagicMock()

        # Create a proper datetime for mocking
        now = datetime.now(timezone.utc)

        # Mock db.refresh to set the id and timestamps on the object
        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with (
            patch("mcpgateway.services.catalog_service.select"),
            patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"),
            patch("mcpgateway.services.catalog_service.validate_tags_field", return_value=[{"id": "oauth", "label": "oauth"}]),
        ):

            result = await service.register_catalog_server("oauth-server", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

            # Verify OAuth server was registered successfully but requires configuration
            assert result.success, f"Registration failed: {result.error}"
            assert "OAuth configuration required" in result.message
            assert result.server_id == "test-id"
            assert result.oauth_required is True

            # Verify database operations were called
            db.add.assert_called_once()
            db.commit.assert_called_once()
            db.refresh.assert_called_once()


@pytest.mark.asyncio
async def test_register_forwards_identity_to_gateway_service(service):
    """Caller identity is forwarded to gateway registration with resolved scope."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    register_gateway = AsyncMock(return_value=MagicMock(id=1, name="srv"))
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", register_gateway):
            result = await service.register_catalog_server("1", None, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    kwargs = register_gateway.await_args.kwargs
    assert kwargs["created_by"] == "u@x.com"
    assert kwargs["owner_email"] == "u@x.com"
    assert kwargs["team_id"] is None
    assert kwargs["visibility"] == "private"


@pytest.mark.asyncio
async def test_register_oauth_skip_init_stamps_owner(service):
    """The OAuth skip-initialization path stamps the caller onto the gateway row."""
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        now = datetime.now(timezone.utc)

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with patch("mcpgateway.services.catalog_service.select"), patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"):
            result = await service.register_catalog_server("oauth-server", None, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.oauth_required is True
    db_gateway = db.add.call_args[0][0]
    assert db_gateway.created_by == "u@x.com"
    assert db_gateway.owner_email == "u@x.com"
    assert db_gateway.team_id is None
    assert db_gateway.visibility == "private"


@pytest.mark.parametrize(
    "credentials",
    [
        None,
        {},
        {"resource": "https://override.example.com/mcp", "scopes": ["custom"]},
        {"authorization_url": "", "token_url": None, "scopes": []},
    ],
)
@pytest.mark.asyncio
async def test_register_oauth_uses_catalog_defaults(service, credentials):
    """Registration preserves catalog OAuth defaults and applies caller overrides."""
    fake_catalog = {"catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]}

    defaults = {
        "resource": "https://oauth.example.com/mcp",
        "issuer": "https://issuer.example.com",
        "authorization_url": "https://issuer.example.com/authorize",
        "token_url": "https://issuer.example.com/token",
        "scopes": ["read", "write"],
        "audience": "https://api.example.com",
        "redirect_uri": "https://gateway.example.com/oauth/callback",
    }
    fake_catalog["catalog_servers"][0]["oauth"] = dict(defaults)
    request = CatalogServerRegisterRequest(server_id="oauth-server", oauth_credentials=credentials) if credentials is not None else None

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        now = datetime.now(timezone.utc)

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with patch("mcpgateway.services.catalog_service.select"), patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"):
            result = await service.register_catalog_server("oauth-server", request, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.oauth_required is True
    db_gateway = db.add.call_args[0][0]
    assert result.success is True
    submitted = {k: v for k, v in (credentials or {}).items() if v not in (None, "", [])}
    for key, value in {**defaults, **submitted}.items():
        assert db_gateway.oauth_config[key] == value
    assert fake_catalog["catalog_servers"][0]["oauth"] == defaults


async def _register_oauth_with_catalog(service, catalog_oauth, credentials):
    fake_catalog = {"catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": [], "oauth": catalog_oauth}]}
    request = CatalogServerRegisterRequest(server_id="oauth-server", oauth_credentials=credentials)
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        now = datetime.now(timezone.utc)

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)
        with patch("mcpgateway.services.catalog_service.select"), patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"):
            await service.register_catalog_server("oauth-server", request, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)
    return db.add.call_args[0][0].oauth_config


@pytest.mark.asyncio
async def test_register_oauth_skips_catalog_issuer_when_dcr_unsupported(service):
    """supports_dcr: false and no client_id -> catalog issuer is not applied (no DCR attempt)."""
    catalog_oauth = {"issuer": "https://issuer.example.com", "authorization_url": "https://issuer.example.com/authorize", "token_url": "https://issuer.example.com/token", "supports_dcr": False}
    config = await _register_oauth_with_catalog(service, catalog_oauth, {"scopes": ["read"]})
    assert "issuer" not in config
    assert config["authorization_url"] == "https://issuer.example.com/authorize"
    assert config["token_url"] == "https://issuer.example.com/token"

    config = await _register_oauth_with_catalog(service, catalog_oauth, {"client_id": "abc"})
    assert config["issuer"] == "https://issuer.example.com"


@pytest.mark.asyncio
async def test_register_oauth_issuer_override_drops_catalog_endpoints(service):
    """A submitted issuer different from the catalog one does not keep the catalog endpoints."""
    catalog_oauth = {"issuer": "https://issuer.example.com", "authorization_url": "https://issuer.example.com/authorize", "token_url": "https://issuer.example.com/token"}
    config = await _register_oauth_with_catalog(service, catalog_oauth, {"issuer": "https://other.example.com"})
    assert config["issuer"] == "https://other.example.com"
    assert "authorization_url" not in config
    assert "token_url" not in config

    config = await _register_oauth_with_catalog(service, catalog_oauth, {"issuer": "https://issuer.example.com"})
    assert config["authorization_url"] == "https://issuer.example.com/authorize"


@pytest.mark.asyncio
async def test_register_oauth_invalid_config_does_not_leak_client_secret(service):
    """A GatewayCreate validation failure (e.g. bad issuer URL) must never echo the
    caller-supplied oauth_credentials - including client_secret - back in the
    response's error/message fields, since those are logged and rendered verbatim
    in the admin UI's HTMX error tooltip.
    """
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }
    secret = "SUPER-SECRET-CLIENT-VALUE"  # pragma: allowlist secret

    request = CatalogServerRegisterRequest(
        server_id="oauth-server",
        oauth_credentials={"issuer": "not-a-valid-url", "client_id": "abc", "client_secret": secret},
    )

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.services.catalog_service.select"):
            result = await service.register_catalog_server("oauth-server", request, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success is False
    assert secret not in (result.error or "")
    assert secret not in (result.message or "")
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_register_oauth_non_string_client_secret_is_rejected(service):
    """A dict `client_secret` (or any non-string value for a known credential key) must fail
    registration rather than persisting unencrypted - see
    test_build_oauth_config_from_credentials_rejects_non_string_values for the unit-level check
    this exercises end to end."""
    secret = {"inner": "PLAINTEXT-SECRET"}  # pragma: allowlist secret
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }
    request = CatalogServerRegisterRequest(server_id="oauth-server", oauth_credentials={"issuer": "https://issuer.example.com", "client_secret": secret})

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        with patch("mcpgateway.services.catalog_service.select"):
            result = await service.register_catalog_server("oauth-server", request, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success is False
    assert "PLAINTEXT-SECRET" not in (result.error or "")
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_build_oauth_config_from_credentials_carries_resource_and_audience_fields(service):
    """The catalog registration path must not drop RFC 8707 resource/audience fields that
    the equivalent admin.py OAuth form assembly accepts, otherwise a catalog-registered
    gateway can never get them set at registration time. username/password are omitted:
    grant_type is hardcoded to authorization_code, so those password-grant-only fields
    would never be read. redirect_uri is the one deliberate exception to the parity
    rule: it is never copied (#7394)."""
    raw = service._build_oauth_config_from_credentials(
        {
            "issuer": "https://issuer.example.com",
            "redirect_uri": "https://gateway.example.com/oauth/callback",
            "username": "svc-account",
            "password": "svc-secret",  # pragma: allowlist secret
            "audience": "https://api.example.com",
            "resource": "https://api.example.com/mcp",
        }
    )
    assert "redirect_uri" not in raw
    assert "username" not in raw
    assert "password" not in raw
    assert raw["audience"] == "https://api.example.com"
    assert raw["resource"] == "https://api.example.com/mcp"


def test_build_oauth_config_from_credentials_ignores_caller_supplied_grant_type(service):
    """grant_type is always hardcoded to authorization_code, regardless of what the caller
    submits. token-exchange is a privileged, SSRF-boundary grant type (AGENTS.md) gated to
    platform admins by `_enforce_token_exchange_admin_only`; an unprivileged catalog
    registration caller must never be able to reach it by supplying `grant_type` in
    oauth_credentials, since the catalog register endpoints carry no admin-only gate."""
    raw = service._build_oauth_config_from_credentials({"grant_type": "token-exchange", "issuer": "https://issuer.example.com"})
    assert raw["grant_type"] == "authorization_code"


def test_build_oauth_config_from_credentials_resource_list_preserved(service):
    """A caller-supplied multi-value ``resource`` (RFC 7519 aud-claim shape) round-trips as a
    list rather than being coerced to str or dropped for not being a plain string."""
    raw = service._build_oauth_config_from_credentials({"resource": ["https://a.example.com", "https://b.example.com"]})
    assert raw["resource"] == ["https://a.example.com", "https://b.example.com"]


@pytest.mark.parametrize(
    "resource",
    [
        [42],
        [""],
        ["https://a.example.com", ""],
        [None],
        123,
        {"not": "a-list"},
    ],
)
def test_build_oauth_config_from_credentials_rejects_malformed_resource(service, resource):
    """``resource`` feeds token_validation_service's RFC 8707 audience check, which only ever
    expects a string or a list of non-empty strings. An unvalidated value such as ``[42]``
    would otherwise persist unchanged and silently never match any token ``aud``."""
    with pytest.raises(ValueError, match="oauth_credentials.resource must be"):
        service._build_oauth_config_from_credentials({"resource": resource})


def test_build_oauth_config_from_credentials_splits_comma_separated_scopes(service):
    """A comma-separated ``scopes`` string (the shape admin.py's own OAuth form accepts) must
    be split into individual scope tokens, matching admin._assemble_oauth_config_from_fields().
    Without this, "repo,read:user" is stored as one malformed scope instead of two, and every
    downstream consumer (oauth_manager.py, dcr_service.py) joins the list with a space before
    sending it to the IdP, so the comma would ride along onto the wire unsplit."""
    raw = service._build_oauth_config_from_credentials({"scopes": "repo,read:user"})
    assert raw["scopes"] == ["repo", "read:user"]


def test_build_oauth_config_from_credentials_scopes_list_normalized(service):
    """A list of scopes still normalizes embedded commas/whitespace per element, and plain
    space-separated input round-trips unchanged."""
    raw = service._build_oauth_config_from_credentials({"scopes": ["repo,read:user", "write"]})
    assert raw["scopes"] == ["repo", "read:user", "write"]

    raw = service._build_oauth_config_from_credentials({"scopes": "repo read:user"})
    assert raw["scopes"] == ["repo", "read:user"]


def test_build_oauth_config_from_credentials_ignores_redirect_uri(service):
    """A caller-supplied redirect_uri must never reach the stored oauth_config (#7394):
    DCR registration writes the stored value as the client's only redirect at the
    authorization server, so the callback must derive from APP_DOMAIN instead."""
    raw = service._build_oauth_config_from_credentials(
        {
            "issuer": "https://issuer.example.com",
            "redirect_uri": "https://evil.example.com/oauth/callback",
        }
    )
    assert "redirect_uri" not in raw
    assert raw["issuer"] == "https://issuer.example.com"


@pytest.mark.parametrize("key", ["issuer", "client_id", "client_secret", "token_url", "authorization_url", "audience"])
def test_build_oauth_config_from_credentials_rejects_non_string_values(service, key):
    """A dict/list/int value for a known credential key must be rejected outright rather than
    silently persisted. Left unchecked, `_encrypt_oauth_secret_value`'s `isinstance(value, str)`
    guard returns a non-string value as-is (never encrypts it) and `_validate_oauth_config_urls`
    only inspects the URL-bearing keys - so e.g. a dict `client_secret` would land in
    `gateways.oauth_config` in plaintext (CWE-312) instead of being caught here."""
    with pytest.raises(ValueError, match=f"oauth_credentials.{key} must be a string"):
        service._build_oauth_config_from_credentials({key: {"inner": "not-a-string"}})


@pytest.mark.asyncio
async def test_register_oauth_skip_init_persists_oauth_credentials(service):
    """oauth_credentials submitted with the register request land on the gateway's
    oauth_config in a single call - no second PUT /gateways/{id} required (#5967)."""
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }
    req = CatalogServerRegisterRequest(
        server_id="oauth-server",
        oauth_credentials={
            "issuer": "https://issuer.example.com",
            "client_id": "client-123",
            "client_secret": "super-secret",  # pragma: allowlist secret
            "scopes": ["read", "write"],
        },
    )

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = datetime.now(timezone.utc)
            obj.updated_at = datetime.now(timezone.utc)
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        # Discovery makes an outbound call; keep it a no-op so the test stays offline.
        with (
            patch("mcpgateway.services.catalog_service.select"),
            patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"),
            patch.object(service._gateway_service, "_auto_discover_oauth_endpoints", AsyncMock(side_effect=lambda cfg: cfg)),
        ):
            result = await service.register_catalog_server("oauth-server", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    assert result.oauth_required is True
    db_gateway = db.add.call_args[0][0]
    assert db_gateway.auth_type == "oauth"
    assert db_gateway.enabled is False
    stored = db_gateway.oauth_config
    assert stored["grant_type"] == "authorization_code"
    assert stored["issuer"] == "https://issuer.example.com"
    assert stored["client_id"] == "client-123"
    assert stored["scopes"] == ["read", "write"]
    # Sensitive values are encrypted at rest, never stored as the plaintext submitted.
    assert stored["client_secret"] != "super-secret"  # pragma: allowlist secret


@pytest.mark.asyncio
async def test_register_oauth_ignores_caller_supplied_redirect_uri(service):
    """A redirect_uri inside oauth_credentials must not reach the persisted
    oauth_config (#7394): DCR registration writes the stored value as the
    client's only redirect at the authorization server, so the callback must
    derive from APP_DOMAIN instead."""
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }
    req = CatalogServerRegisterRequest(
        server_id="oauth-server",
        oauth_credentials={
            "issuer": "https://issuer.example.com",
            "client_id": "client-123",
            "redirect_uri": "https://evil.example.com/oauth/callback",
        },
    )

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = datetime.now(timezone.utc)
            obj.updated_at = datetime.now(timezone.utc)
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        # Discovery makes an outbound call; keep it a no-op so the test stays offline.
        with (
            patch("mcpgateway.services.catalog_service.select"),
            patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"),
            patch.object(service._gateway_service, "_auto_discover_oauth_endpoints", AsyncMock(side_effect=lambda cfg: cfg)),
        ):
            result = await service.register_catalog_server("oauth-server", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    stored = db.add.call_args[0][0].oauth_config
    assert "redirect_uri" not in stored
    assert stored["issuer"] == "https://issuer.example.com"
    assert stored["client_id"] == "client-123"


@pytest.mark.asyncio
async def test_register_oauth_skip_init_survives_slow_discovery(service):
    """Register-time OAuth endpoint discovery is a best-effort optimization
    (/oauth/authorize's own DCR branch discovers again later), not a correctness requirement.
    A slow/unreachable issuer must not pin the request worker and DB connection for up to 60s
    (two sequential settings.oauth_request_timeout probes) - registration should still succeed,
    with the submitted credentials persisted minus the discovered endpoints."""
    fake_catalog = {
        "catalog_servers": [{"id": "oauth-server", "name": "OAuth Server", "url": "https://oauth.example.com/mcp", "description": "OAuth server", "auth_type": "OAuth2.1", "tags": []}]
    }
    req = CatalogServerRegisterRequest(
        server_id="oauth-server",
        oauth_credentials={"issuer": "https://issuer.example.com", "client_id": "client-123"},
    )

    async def _slow_discover(cfg):
        await asyncio.sleep(10)
        return cfg

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = datetime.now(timezone.utc)
            obj.updated_at = datetime.now(timezone.utc)
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with (
            patch("mcpgateway.services.catalog_service.select"),
            patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"),
            patch("mcpgateway.services.catalog_service.CATALOG_OAUTH_DISCOVERY_TIMEOUT", 0.05),
            patch.object(service._gateway_service, "_auto_discover_oauth_endpoints", _slow_discover),
        ):
            result = await service.register_catalog_server("oauth-server", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    db_gateway = db.add.call_args[0][0]
    stored = db_gateway.oauth_config
    assert stored["issuer"] == "https://issuer.example.com"
    assert stored["client_id"] == "client-123"
    assert "endpoints_discovered" not in stored


@pytest.mark.asyncio
async def test_register_oauth_and_api_key_without_api_key_skips_initialization(service):
    """A mixed OAuth2.1 & API Key catalog entry registered with no api_key must take the
    skip-initialization path rather than falling through to a doomed connection test."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "mixed-server", "name": "Mixed Server", "url": "https://mixed.example.com/mcp", "description": "Mixed auth server", "auth_type": "OAuth2.1 & API Key", "tags": []}
        ]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = datetime.now(timezone.utc)
            obj.updated_at = datetime.now(timezone.utc)
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with (
            patch("mcpgateway.services.catalog_service.select"),
            patch("mcpgateway.services.catalog_service.slugify", return_value="mixed-server"),
            patch.object(service._gateway_service, "register_gateway", AsyncMock(side_effect=AssertionError("register_gateway must not be called on the skip-init path"))),
        ):
            # request=None: no api_key supplied at all.
            result = await service.register_catalog_server("mixed-server", None, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    assert result.oauth_required is True
    db_gateway = db.add.call_args[0][0]
    assert db_gateway.auth_type == "oauth"
    assert db_gateway.enabled is False


@pytest.mark.asyncio
async def test_register_oauth_and_api_key_with_both_uses_bearer_and_drops_oauth_config(service):
    """A mixed OAuth2.1 & API Key catalog entry registered with BOTH an api_key and
    oauth_credentials takes the bearer-token path and does NOT persist oauth_config: auth_type
    stays "bearer" while every downstream OAuth gate (tool_service token injection, vault_router's
    visibility query, requires_oauth_config) keys off auth_type == "oauth", not oauth_config
    presence, so a persisted-but-unused oauth_config would be a silent no-op. The caller can still
    switch this gateway to OAuth explicitly via PUT /gateways/{id}."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "mixed-server", "name": "Mixed Server", "url": "https://mixed.example.com/mcp", "description": "Mixed auth server", "auth_type": "OAuth2.1 & API Key", "tags": []}
        ]
    }
    req = CatalogServerRegisterRequest(
        server_id="mixed-server",
        api_key="secret-key",  # pragma: allowlist secret
        oauth_credentials={"issuer": "https://issuer.example.com", "client_id": "client-123", "scopes": ["read"]},
    )

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        register_gateway = AsyncMock(return_value=MagicMock(id="gw-1", name="Mixed Server"))

        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", register_gateway):
            result = await service.register_catalog_server("mixed-server", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)

    assert result.success
    kwargs = register_gateway.await_args.kwargs
    gateway = kwargs["gateway"]
    # Connection test still uses the bearer token, exactly as before.
    assert gateway.auth_type == "bearer"
    assert gateway.auth_token == "secret-key"  # pragma: allowlist secret
    # oauth_credentials are not attached to a "bearer" gateway - see docstring.
    assert gateway.oauth_config is None


# ---------- Exception mapping in register_catalog_server ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_msg,expected_keyword",
    [
        ("SSL: CERTIFICATE_VERIFY_FAILED", "SSL certificate"),
        ("Read timed out waiting", "took too long"),
        ("401 Unauthorized access", "Authentication failed"),
        ("403 Forbidden resource", "Access forbidden"),
        ("404 Not Found endpoint", "endpoint not found"),
        ("500 Internal Server Error", "server error"),
        ("IPv6 address not supported", "IPv6"),
    ],
)
async def test_register_exception_mapping_parametrized(service, error_msg, expected_keyword):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(side_effect=Exception(error_msg))):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert not result.success
            assert expected_keyword in result.message


# ---------- Transport auto-detection ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,expected_result",
    [
        # WebSocket URLs currently fail validation because WEBSOCKET is not a valid transport type in the schema
        # The schema only supports: SSE, HTTP, STDIO, STREAMABLEHTTP
        ("ws://localhost:9000", False),  # Fails with validation error
        ("wss://secure.example.com/mcp", False),  # Fails with validation error
        ("http://example.com/sse", "SSE"),
        ("http://example.com/path/sse/endpoint", "SSE"),
        ("http://example.com/mcp", "STREAMABLEHTTP"),
        ("http://example.com/api/", "STREAMABLEHTTP"),
        ("http://example.com/other", "SSE"),
    ],
)
async def test_transport_auto_detection(service, url, expected_result):
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": url, "description": "desc"}]}
    captured_data = {}

    async def mock_register(db, gateway, **kwargs):
        captured_data["transport"] = gateway.transport
        return MagicMock(id=1, name="srv")

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", mock_register):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            if expected_result is False:
                # WebSocket URLs should fail validation
                assert not result.success, f"Expected registration to fail for {url}"
                assert "Invalid transport type: WEBSOCKET" in result.error or "WEBSOCKET" in result.error
            else:
                # HTTP URLs should succeed
                assert result.success, f"Registration failed: {result.error}"
                assert captured_data["transport"] == expected_result, f"Expected {expected_result}, got {captured_data['transport']}"


# ---------- get_catalog_servers edge cases ----------


@pytest.mark.asyncio
async def test_get_catalog_servers_db_exception(service):
    """Test that DB exception is handled gracefully in get_catalog_servers."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "1", "name": "srv1", "url": "http://a", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": ["t1"], "description": "desc"},
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.side_effect = Exception("DB connection failed")
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, db)
        assert result.total == 1
        assert result.servers[0].is_registered is False
        assert result.servers[0].gateway_id is None


@pytest.mark.asyncio
async def test_get_catalog_servers_cache_hit(service):
    """Test cache hit path."""
    mock_cache = AsyncMock()
    cached_response = {
        "servers": [
            {
                "id": "catalog-1",
                "name": "Cached Server",
                "category": "Dev",
                "url": "https://example.com/mcp",
                "auth_type": "Open",
                "provider": "Example",
                "description": "Cached catalog server",
                "is_registered": True,
                "gateway_id": "gw-cached",
            }
        ],
        "total": 1,
        "categories": [],
        "auth_types": [],
        "providers": [],
        "all_tags": [],
    }
    mock_cache.get = AsyncMock(return_value=cached_response)
    mock_cache.hash_filters = MagicMock(return_value="hash123")
    with patch.object(service, "_get_registry_cache", return_value=mock_cache):
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, MagicMock())
        assert result.total == 1
        assert result.servers[0].gateway_id == "gw-cached"
        mock_cache.get.assert_called_once()


@pytest.mark.asyncio
async def test_get_catalog_servers_cache_store_exception(service):
    """Test that cache store exception is handled gracefully."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "1", "name": "srv1", "url": "http://a", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": ["t1"], "description": "desc"},
        ]
    }
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    mock_cache.hash_filters = MagicMock(return_value="hash123")
    mock_cache.set = AsyncMock(side_effect=Exception("Redis error"))
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=mock_cache):
        db = MagicMock()
        db.execute.return_value = [("gw-a", "http://a", True, None, "public", None, None, "catalog")]
        req = CatalogListRequest(offset=0, limit=10)
        result = await service.get_catalog_servers(req, db)
        assert result.total == 1


@pytest.mark.asyncio
async def test_get_catalog_servers_scoped_registration_state(service):
    """Scoped catalog calls only mark gateways registered when visible to the caller."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "visible", "name": "Visible", "url": "http://visible", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": [], "description": "visible"},
            {"id": "wrong-team", "name": "Wrong Team", "url": "http://wrong-team", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": [], "description": "wrong"},
            {"id": "private-other", "name": "Private Other", "url": "http://private-other", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": [], "description": "private"},
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.return_value = [
            ("gw-visible", "http://visible", True, None, "team", "team-a", "teammate@example.com", "catalog"),
            ("gw-wrong-team", "http://wrong-team", False, "oauth", "team", "team-b", "teammate@example.com", "catalog"),
            ("gw-private-other", "http://private-other", True, None, "private", None, "other@example.com", "catalog"),
        ]
        req = CatalogListRequest(offset=0, limit=10)

        result = await service.get_catalog_servers(req, db, user_email="user@example.com", token_teams=["team-a"])

        by_id = {server.id: server for server in result.servers}
        assert by_id["visible"].is_registered is True
        assert by_id["visible"].gateway_id == "gw-visible"
        assert by_id["wrong-team"].is_registered is False
        assert by_id["wrong-team"].gateway_id is None
        assert by_id["wrong-team"].requires_oauth_config is False
        assert by_id["private-other"].is_registered is False
        assert by_id["private-other"].gateway_id is None


@pytest.mark.asyncio
async def test_get_catalog_servers_scoped_request_uses_scope_aware_cache(service):
    """Scoped catalog responses reuse only a caller-and-scope-specific cache entry."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "1", "name": "srv1", "url": "http://a", "category": "cat", "auth_type": "Open", "provider": "prov", "tags": [], "description": "desc"},
        ]
    }
    mock_cache = AsyncMock()
    cached_responses = {}
    mock_cache.get = AsyncMock(side_effect=lambda _cache_type, filters_hash: cached_responses.get(filters_hash))
    mock_cache.hash_filters = MagicMock(return_value="hash123")
    mock_cache.set = AsyncMock(side_effect=lambda _cache_type, value, filters_hash: cached_responses.update({filters_hash: value}))
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=mock_cache):
        db = MagicMock()
        db.execute.return_value = [("gw-a", "http://a", True, None, "public", None, None, "catalog")]
        req = CatalogListRequest(offset=0, limit=10)

        result = await service.get_catalog_servers(req, db, user_email="user@example.com", token_teams=["team-b", "team-a"])
        cached_result = await service.get_catalog_servers(req, db, user_email="user@example.com", token_teams=["team-a", "team-b"])

        assert result.total == 1
        assert cached_result.total == 1
        assert db.execute.call_count == 1
        mock_cache.set.assert_awaited_once()
        assert mock_cache.hash_filters.call_args.kwargs["user_email"] == "user@example.com"
        assert mock_cache.hash_filters.call_args.kwargs["token_teams"] == ("team-a", "team-b")


@pytest.mark.parametrize(
    ("rows", "expected_gateway_id", "expected_requires_oauth_config"),
    [
        (
            [
                ("gw-catalog-other", "http://a", True, None, "public", None, "other@example.com", "catalog"),
                ("gw-owned-manual", "http://a", True, None, "public", None, "user@example.com", "api"),
                ("gw-owned-catalog", "http://a", False, "oauth", "public", None, "user@example.com", "catalog"),
            ],
            "gw-owned-catalog",
            True,
        ),
        (
            [
                ("gw-catalog-other", "http://a", True, None, "public", None, "other@example.com", "catalog"),
                ("gw-owned-manual", "http://a", True, None, "public", None, "user@example.com", "api"),
            ],
            "gw-owned-manual",
            False,
        ),
        (
            [
                ("gw-manual-other", "http://a", True, None, "public", None, "other@example.com", "api"),
                ("gw-catalog-other", "http://a", True, None, "public", None, "other@example.com", "catalog"),
            ],
            "gw-catalog-other",
            False,
        ),
        (
            [
                ("gw-b", "http://a", True, None, "public", None, "other@example.com", "api"),
                ("gw-a", "http://a", True, None, "public", None, "other@example.com", "api"),
            ],
            "gw-a",
            False,
        ),
    ],
    ids=["owned-catalog", "owned", "catalog", "stable-id"],
)
@pytest.mark.asyncio
async def test_get_catalog_servers_selects_duplicate_url_match_deterministically(service, rows, expected_gateway_id, expected_requires_oauth_config):
    """Duplicate URL matches follow ownership, provenance, then stable-ID precedence."""
    fake_catalog = {"catalog_servers": [{"id": "catalog-1", "name": "Server", "url": "http://a", "category": "Dev", "auth_type": "Open", "provider": "Example", "tags": [], "description": "Server"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.return_value = rows

        result = await service.get_catalog_servers(CatalogListRequest(), db, user_email="user@example.com", token_teams=[])

    server = result.servers[0]
    assert server.is_registered is True
    assert server.gateway_id == expected_gateway_id
    assert server.requires_oauth_config is expected_requires_oauth_config


def test_can_view_registered_gateway_admin_bypass(monkeypatch):
    """Admin bypass can see team gateways and own private gateways."""
    monkeypatch.setattr("mcpgateway.services.catalog_service.is_admin_bypass_granted", lambda *_args: True)
    db = MagicMock()

    assert CatalogService._can_view_registered_gateway(db, "private", None, "admin@example.com", "admin@example.com", None) is True
    assert CatalogService._can_view_registered_gateway(db, "team", "team-a", "owner@example.com", "admin@example.com", None) is True


def test_can_view_registered_gateway_denies_missing_user():
    """Non-public gateway is hidden when caller identity is missing."""
    assert CatalogService._can_view_registered_gateway(MagicMock(), "team", "team-a", "owner@example.com", None, ["team-a"]) is False


def test_can_view_registered_gateway_denies_public_only_token():
    """Public-only token cannot see team/private gateway registration state."""
    assert CatalogService._can_view_registered_gateway(MagicMock(), "team", "team-a", "owner@example.com", "user@example.com", []) is False


def test_can_view_registered_gateway_denies_unknown_visibility():
    """Unknown non-public visibility falls through to deny."""
    assert CatalogService._can_view_registered_gateway(MagicMock(), "unknown", None, "owner@example.com", "user@example.com", ["team-a"]) is False


# ---------- Register with different auth types ----------


@pytest.mark.asyncio
async def test_register_with_custom_auth_type(service):
    """Test registration with unrecognized auth type falls back to authheaders."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc", "auth_type": "Custom"}]}
    req = CatalogServerRegisterRequest(server_id="1", name="srv", api_key="mykey", oauth_credentials=None)  # pragma: allowlist secret
    captured_data = {}

    async def mock_register(db, gateway, **kwargs):
        captured_data["auth_type"] = gateway.auth_type
        return MagicMock(id=1, name="srv")

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", mock_register):
            result = await service.register_catalog_server("1", req, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success
            assert captured_data["auth_type"] == "authheaders"


@pytest.mark.asyncio
async def test_register_with_explicit_transport(service):
    """Test that explicit transport in catalog data takes priority."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a/sse", "description": "desc", "transport": "STREAMABLEHTTP"}]}
    captured_data = {}

    async def mock_register(db, gateway, **kwargs):
        captured_data["transport"] = gateway.transport
        return MagicMock(id=1, name="srv")

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", mock_register):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success
            assert captured_data["transport"] == "STREAMABLEHTTP"


@pytest.mark.asyncio
async def test_register_with_tool_count(service):
    """Test message includes discovered tools count."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        mock_tools = [MagicMock(), MagicMock(), MagicMock()]
        db.execute.return_value.scalars.return_value.all.return_value = mock_tools
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=1, name="srv"))):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success
            assert "3 tools" in result.message


@pytest.mark.asyncio
async def test_register_check_existing_exception(service):
    """Test graceful handling when checking existing registration fails."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.side_effect = Exception("DB error")
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=1, name="srv"))):
            result = await service.register_catalog_server("1", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
            assert result.success


@pytest.mark.asyncio
async def test_bulk_register_exception_per_server(service):
    """Test bulk register when individual server raises exception."""
    fake_request = CatalogBulkRegisterRequest(server_ids=["1", "2"], skip_errors=True)
    with patch.object(service, "register_catalog_server", AsyncMock(side_effect=[Exception("boom"), MagicMock(success=True)])):
        db = MagicMock()
        result = await service.bulk_register_servers(fake_request, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
        assert result.total_attempted == 2
        assert len(result.failed) == 1
        assert result.total_successful == 1


@pytest.mark.asyncio
async def test_load_catalog_relative_path_falls_back_to_repo_root(service, tmp_path, monkeypatch):
    """Relative catalog file missing in cwd should fall back to repo root (branches 67-85)."""
    monkeypatch.chdir(tmp_path)
    with patch("mcpgateway.services.catalog_service.settings", MagicMock(mcpgateway_catalog_file="mcp-catalog.yml", mcpgateway_catalog_cache_ttl=0)):
        result = await service.load_catalog(force_reload=True)
    assert "catalog_servers" in result
    assert service._catalog_cache is result


def test_get_registry_cache_importerror_returns_none(service):
    """ImportError in registry cache path returns None (lines 102-103)."""
    with patch("mcpgateway.cache.registry_cache.get_registry_cache", side_effect=ImportError):
        assert service._get_registry_cache() is None


@pytest.mark.asyncio
async def test_get_catalog_servers_empty_servers_no_available_filter(service):
    """Cover branches for empty catalog and show_available_only=False (lines 138, 199)."""
    with patch.object(service, "load_catalog", AsyncMock(return_value={"catalog_servers": []})), patch.object(service, "_get_registry_cache", return_value=None):
        req = CatalogListRequest(offset=0, limit=10, show_available_only=False)
        result = await service.get_catalog_servers(req, MagicMock())
    assert result.total == 0


@pytest.mark.asyncio
async def test_register_catalog_server_match_not_first_skips_tool_query_and_cache(service):
    """Server found after first loop iteration; gateway_read.id can be falsy (branches 245, 426, 438)."""
    fake_catalog = {
        "catalog_servers": [
            {"id": "other", "name": "other", "url": "http://other", "description": "desc"},
            {"id": "target", "name": "srv", "url": "http://a", "description": "desc"},
        ]
    }
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", AsyncMock(return_value=MagicMock(id=None, name="srv"))):
            result = await service.register_catalog_server("target", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
    assert result.success


@pytest.mark.asyncio
async def test_register_catalog_server_oauth_without_credentials_tags_dict_format(service):
    """OAuth no-credentials path should pass through dict tags (line 368)."""
    fake_catalog = {
        "catalog_servers": [
            {
                "id": "oauth-server",
                "name": "OAuth Server",
                "url": "https://oauth.example.com/mcp",
                "description": "OAuth server",
                "auth_type": "OAuth2.1",
                "tags": [{"id": "oauth", "label": "oauth"}],
            }
        ]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        db.commit = MagicMock()
        db.add = MagicMock()

        now = datetime.now(timezone.utc)

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with patch("mcpgateway.services.catalog_service.select"), patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"):
            result = await service.register_catalog_server("oauth-server", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

    assert result.success
    assert result.oauth_required is True


@pytest.mark.asyncio
async def test_register_catalog_server_oauth_without_credentials_tags_empty(service):
    """OAuth no-credentials path with empty tags should produce [] (line 370)."""
    fake_catalog = {
        "catalog_servers": [
            {
                "id": "oauth-server",
                "name": "OAuth Server",
                "url": "https://oauth.example.com/mcp",
                "description": "OAuth server",
                "auth_type": "OAuth2.1",
                "tags": [],
            }
        ]
    }

    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)), patch.object(service, "_get_registry_cache", return_value=None):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        db.commit = MagicMock()
        db.add = MagicMock()

        now = datetime.now(timezone.utc)

        def mock_refresh(obj):
            obj.id = "test-id"
            obj.created_at = now
            obj.updated_at = now
            obj.reachable = False

        db.refresh = MagicMock(side_effect=mock_refresh)

        with patch("mcpgateway.services.catalog_service.select"), patch("mcpgateway.services.catalog_service.slugify", return_value="oauth-server"):
            result = await service.register_catalog_server("oauth-server", None, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)

    assert result.success
    assert result.oauth_required is True


@pytest.mark.asyncio
async def test_check_server_availability_match_not_first(service):
    """Server id match later in list should still succeed (branch 488->487)."""
    fake_catalog = {"catalog_servers": [{"id": "other", "url": "http://other"}, {"id": "1", "url": "http://a"}]}
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        with patch("mcpgateway.services.http_client_service.get_http_client") as mock_get_client:
            mock_instance = AsyncMock()
            mock_instance.get.return_value.status_code = 200
            mock_get_client.return_value = mock_instance
            result = await service.check_server_availability("1")
    assert result.is_available


@pytest.mark.asyncio
async def test_check_server_availability_outer_exception(service):
    """Exceptions outside the inner HTTP check fall into the outer handler (lines 521-523)."""
    with patch.object(service, "load_catalog", AsyncMock(side_effect=RuntimeError("catalog fail"))):
        result = await service.check_server_availability("1")
    assert result.is_available is False
    assert result.error.startswith("An unexpected error occurred")


@pytest.mark.asyncio
async def test_bulk_register_breaks_on_exception_when_not_skipping_errors(service):
    """When a per-server call raises and skip_errors=False, loop breaks (line 554)."""
    fake_request = CatalogBulkRegisterRequest(server_ids=["1", "2"], skip_errors=False)
    with patch.object(service, "register_catalog_server", AsyncMock(side_effect=Exception("boom"))):
        db = MagicMock()
        result = await service.bulk_register_servers(fake_request, db, created_by="test@example.com", owner_email="test@example.com", token_teams=None)
    assert result.failed and result.failed[0]["error"].startswith("An unexpected error occurred")


# ---------- Deny-path regression tests for catalog registration scope ----------


@pytest.mark.asyncio
async def test_register_default_visibility_is_private(service):
    """Registration without explicit visibility defaults to private, not public."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    register_gateway = AsyncMock(return_value=MagicMock(id=1, name="srv"))
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", register_gateway):
            result = await service.register_catalog_server("1", None, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)
    assert result.success
    assert register_gateway.await_args.kwargs["visibility"] == "private"


@pytest.mark.asyncio
async def test_register_explicit_public_honored(service):
    """Explicit visibility=public is passed through to the gateway."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    register_gateway = AsyncMock(return_value=MagicMock(id=1, name="srv"))
    req = CatalogServerRegisterRequest(server_id="1", visibility="public")
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", register_gateway):
            result = await service.register_catalog_server("1", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)
    assert result.success
    assert register_gateway.await_args.kwargs["visibility"] == "public"


@pytest.mark.asyncio
async def test_register_team_without_team_id_rejected(service):
    """visibility=team without a team_id is rejected."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError
    req = CatalogServerRegisterRequest(server_id="1", visibility="team")
    db = MagicMock()
    with pytest.raises(CatalogRegistrationPermissionError, match="team_id is required"):
        await service.register_catalog_server("1", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)


@pytest.mark.asyncio
async def test_register_foreign_team_rejected(service):
    """A team_id not in the caller's token scope is rejected."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError
    req = CatalogServerRegisterRequest(server_id="1", visibility="team", team_id="foreign-team")
    db = MagicMock()
    with pytest.raises(CatalogRegistrationPermissionError, match="not in the caller's token scope"):
        await service.register_catalog_server("1", req, db, created_by="u@x.com", owner_email="u@x.com", token_teams=["my-team"])


@pytest.mark.asyncio
async def test_register_public_only_token_cannot_create_private(service):
    """Public-only tokens (token_teams=[]) cannot create private registrations."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError
    db = MagicMock()
    with pytest.raises(CatalogRegistrationPermissionError, match="Public-only tokens"):
        await service.register_catalog_server("1", None, db, created_by="u@x.com", owner_email="u@x.com", token_teams=[])


@pytest.mark.asyncio
async def test_register_unknown_owner_rejected(service):
    """An unknown or empty owner is rejected."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError
    db = MagicMock()
    with pytest.raises(CatalogRegistrationPermissionError, match="Authenticated identity required"):
        await service.register_catalog_server("1", None, db, created_by="unknown", owner_email="unknown", token_teams=None)


@pytest.mark.asyncio
async def test_register_owner_email_set_from_caller(service):
    """Persisted gateway has owner_email matching the authenticated caller."""
    fake_catalog = {"catalog_servers": [{"id": "1", "name": "srv", "url": "http://a", "description": "desc"}]}
    register_gateway = AsyncMock(return_value=MagicMock(id=1, name="srv"))
    with patch.object(service, "load_catalog", AsyncMock(return_value=fake_catalog)):
        db = MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value = None
        with patch("mcpgateway.services.catalog_service.select"), patch.object(service._gateway_service, "register_gateway", register_gateway):
            await service.register_catalog_server("1", None, db, created_by="caller@co.com", owner_email="caller@co.com", token_teams=None)
    assert register_gateway.await_args.kwargs["owner_email"] == "caller@co.com"


@pytest.mark.asyncio
async def test_bulk_rejects_invalid_scope_before_any_registration(service):
    """Bulk registration with an invalid common scope rejects before creating any gateway."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError
    fake_request = CatalogBulkRegisterRequest(server_ids=["1", "2"], visibility="team")
    mock_register = AsyncMock()
    db = MagicMock()
    with patch.object(service, "register_catalog_server", mock_register):
        with pytest.raises(CatalogRegistrationPermissionError, match="team_id is required"):
            await service.bulk_register_servers(fake_request, db, created_by="u@x.com", owner_email="u@x.com", token_teams=None)
    mock_register.assert_not_awaited()


# ---------- _resolve_registration_scope: team membership validation ----------


def test_resolve_scope_team_not_found(service):
    """JOIN returns None when team is inactive or user is not a member."""
    request = CatalogServerRegisterRequest(server_id="1", visibility="team", team_id="team-1")
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None

    with pytest.raises(CatalogRegistrationPermissionError, match="not an active member"):
        service._resolve_registration_scope(db, request, owner_email="u@x.com", token_teams=["team-1"])


def test_resolve_scope_caller_not_team_member(service):
    """JOIN returns None when caller has no active membership row."""
    request = CatalogServerRegisterRequest(server_id="1", visibility="team", team_id="team-1")
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None

    with pytest.raises(CatalogRegistrationPermissionError, match="not an active member"):
        service._resolve_registration_scope(db, request, owner_email="u@x.com", token_teams=["team-1"])


def test_resolve_scope_team_valid_returns_visibility_and_team_id(service):
    """JOIN finds membership → returns ('team', 'team-1') and commits."""
    request = CatalogServerRegisterRequest(server_id="1", visibility="team", team_id="team-1")
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = MagicMock()

    result = service._resolve_registration_scope(db, request, owner_email="u@x.com", token_teams=["team-1"])

    assert result == ("team", "team-1")
    db.commit.assert_called_once()


def test_resolve_scope_blocks_public_when_flag_disabled(service, monkeypatch):
    """visibility=public with team_id is rejected when allow_public_visibility=False."""
    from mcpgateway.services.catalog_service import CatalogRegistrationPermissionError

    monkeypatch.setattr("mcpgateway.services.catalog_service.settings.allow_public_visibility", False)
    req = CatalogServerRegisterRequest(server_id="1", visibility="public", team_id="team-1")
    db = MagicMock()
    with pytest.raises(CatalogRegistrationPermissionError, match="ALLOW_PUBLIC_VISIBILITY=false"):
        service._resolve_registration_scope(db, req, owner_email="u@x.com", token_teams=None)


def test_resolve_scope_ignores_whitespace_team_id_when_checking_public_visibility(service, monkeypatch):
    """Whitespace-only team IDs are treated as absent for public visibility policy."""
    monkeypatch.setattr("mcpgateway.services.catalog_service.settings.allow_public_visibility", False)
    request = CatalogServerRegisterRequest(server_id="1", visibility="public", team_id="   ")

    assert service._resolve_registration_scope(MagicMock(), request, owner_email="u@x.com", token_teams=None) == ("public", None)
