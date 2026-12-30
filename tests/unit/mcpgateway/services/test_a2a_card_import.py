# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_card_import.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for A2A Agent Card fetch, normalization and agent-field mapping (#4734).
"""

# Standard
import asyncio
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
from fastapi import HTTPException, Request
import httpx
import meteorjson as orjson
from pydantic import ValidationError
import pytest

# First-Party
from mcpgateway.schemas import A2AAgentCreate, A2AFetchCardRequest
from mcpgateway.services import a2a_card_import
from mcpgateway.services.a2a_card_import import (
    build_candidate_urls,
    CardPathError,
    CardResponse,
    fetch_agent_card,
    is_agent_card,
    normalize_card,
    suggest_agent_fields,
)
from mcpgateway.services.a2a_service import A2AAgentService
from mcpgateway.utils.ssrf_pinning import PinnedTarget

V1_CARD = {
    "name": "weather",
    "description": "Forecasts",
    "version": "2.1.0",
    "supportedInterfaces": [
        {"url": "https://agent.example.com/grpc", "protocolBinding": "GRPC", "protocolVersion": "1.0"},
        {"url": "https://agent.example.com/rpc", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
    ],
    "capabilities": {"streaming": True, "pushNotifications": False, "extendedAgentCard": True, "extensions": [{"uri": "urn:x"}]},
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text", "image/png"],
    "skills": [{"id": "forecast", "name": "Forecast", "description": "d", "tags": ["w"]}],
    "securitySchemes": {"bearerAuth": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
    "securityRequirements": [{"schemes": {"bearerAuth": {}}}],
}

LEGACY_CARD = {
    "name": "legacy",
    "description": "Old agent",
    "url": "https://old.example.com/a2a",
    "version": "1.2.0",
    "protocolVersion": "0.3.0",
    "capabilities": {"streaming": True},
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text"],
    "skills": [],
    "supportsAuthenticatedExtendedCard": True,
    "securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
    "security": [{"key": []}],
}


V1_BASE = {"name": "a", "supportedInterfaces": [{"url": "https://bad.example.com/rpc", "protocolBinding": "JSONRPC"}]}
LEGACY_BASE = {"name": "a", "url": "https://bad.example.com/rpc"}
MALFORMED_CARDS = [
    {**V1_BASE, "securityRequirements": ["x"]},
    {**V1_BASE, "securityRequirements": [{"schemes": ["x"]}]},
    {**V1_BASE, "securityRequirements": [{"schemes": {"s": "x"}}]},
    {**V1_BASE, "securitySchemes": ["x"]},
    {**V1_BASE, "securitySchemes": {"s": "x"}},
    {**V1_BASE, "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"clientCredentials": "x"}}}}},
    {**V1_BASE, "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"clientCredentials": {"scopes": ["x"]}}}}}},
    {**V1_BASE, "capabilities": ["x"]},
    {**V1_BASE, "capabilities": "invalid"},
    {**V1_BASE, "skills": "x"},
    {**V1_BASE, "skills": ["x"]},
    {**V1_BASE, "skills": [{"id": "s", "securityRequirements": ["x"]}]},
    {**LEGACY_BASE, "capabilities": ["x"]},
    {**LEGACY_BASE, "capabilities": "invalid"},
    {**LEGACY_BASE, "securitySchemes": ["x"]},
    {**LEGACY_BASE, "securitySchemes": {"s": "x"}},
    {**LEGACY_BASE, "security": ["x"]},
    {**LEGACY_BASE, "security": [{"s": "x"}]},
    {**LEGACY_BASE, "additionalInterfaces": 5},
    {**LEGACY_BASE, "skills": [{"id": "s", "security": ["x"]}]},
    {**V1_BASE, "capabilities": {"streaming": "false"}},
    {**V1_BASE, "capabilities": {"pushNotifications": 1}},
    {**LEGACY_BASE, "capabilities": {"streaming": "true"}},
    {**V1_BASE, "securitySchemes": {"s": {"oauth2SecurityScheme": {}}}, "securityRequirements": [{"schemes": {"s": {"list": "read"}}}]},
    {**V1_BASE, "securityRequirements": [{"schemes": {"s": {"list": [1]}}}]},
    {**LEGACY_BASE, "security": [{"s": [1]}]},
]


@pytest.fixture
def fetch(monkeypatch):
    """Replace the network read; returns the mock keyed by URL."""
    responses = {}
    seen = []

    async def _get_json(url, headers, payload=None):
        seen.append((url, headers))
        outcome = responses.get(url, (404, None, None))
        return outcome if isinstance(outcome, CardResponse) else CardResponse(*outcome)

    monkeypatch.setattr(a2a_card_import, "_get_json", _get_json)
    return SimpleNamespace(responses=responses, seen=seen)


class TestCandidateUrls:
    """Which card URLs are tried."""

    def test_base_url_tries_both_well_known_paths_in_order(self):
        """The 1.0 path comes first and the pre-1.0 path second."""
        assert build_candidate_urls("https://a.example.com/", None) == ["https://a.example.com/.well-known/agent-card.json", "https://a.example.com/.well-known/agent.json"]

    def test_direct_json_url_is_used_as_given(self):
        """A URL naming a JSON document is not extended."""
        assert build_candidate_urls("https://a.example.com/cards/me.json", None) == ["https://a.example.com/cards/me.json"]

    def test_explicit_path_is_the_only_candidate(self):
        """An explicit path disables the well-known search."""
        assert build_candidate_urls("https://a.example.com", "custom/card.json") == ["https://a.example.com/custom/card.json"]

    @pytest.mark.parametrize("path", ["/../admin", "/a/./b", "/x?y=1", "/x#f", "/a b"])
    def test_unsafe_path_is_rejected(self, path):
        """Traversal, query, fragment and whitespace in the path are refused."""
        with pytest.raises(CardPathError):
            build_candidate_urls("https://a.example.com", path)

    def test_path_cannot_change_the_host(self):
        """A path that starts with slashes stays under the base host."""
        assert build_candidate_urls("https://a.example.com", "//evil.example.com/x") == ["https://a.example.com/evil.example.com/x"]


class TestNormalize:
    """Card detection and 0.3 to 1.0 conversion."""

    def test_v1_card_is_returned_unchanged(self):
        """A 1.0 card passes through as fetched."""
        card, version = normalize_card(V1_CARD)
        assert card is V1_CARD and version == "1.0"

    def test_legacy_card_becomes_1_0_shape(self):
        """A 0.3 card is rewritten with interfaces, extended-card capability and a oneof scheme."""
        card, version = normalize_card(LEGACY_CARD)
        assert version == "0.3"
        assert card["supportedInterfaces"] == [{"url": "https://old.example.com/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "0.3.0"}]
        assert card["capabilities"]["extendedAgentCard"] is True
        assert card["securitySchemes"] == {"key": {"apiKeySecurityScheme": {"location": "header", "name": "X-API-Key"}}}
        assert card["securityRequirements"] == [{"schemes": {"key": {}}}]
        assert "url" not in card

    def test_legacy_schemes_convert_to_oneof_shapes(self):
        """Each 0.3 scheme type maps to its 1.0 variant; unknown types and non-dicts are dropped."""
        raw = {
            "name": "legacy",
            "url": "https://old.example.com/a2a",
            "securitySchemes": {
                "web": {"type": "http", "scheme": "bearer"},
                "oauth": {"type": "oauth2", "flows": {"clientCredentials": {"tokenUrl": "https://idp/t"}}},
                "oidc": {"type": "openIdConnect", "openIdConnectUrl": "https://idp/.well-known"},
                "mtls": {"type": "mutualTLS"},
                "other": {"type": "unknown"},
                "bad": "not-a-dict",
            },
            "security": [{"web": ["read"], "oauth": []}],
        }
        card, _ = normalize_card(raw)
        assert card["securitySchemes"] == {
            "web": {"httpAuthSecurityScheme": {"scheme": "bearer"}},
            "oauth": {"oauth2SecurityScheme": {"flows": {"clientCredentials": {"tokenUrl": "https://idp/t"}}}},
            "oidc": {"openIdConnectSecurityScheme": {"openIdConnectUrl": "https://idp/.well-known"}},
            "mtls": {"mtlsSecurityScheme": {}},
        }
        assert card["securityRequirements"] == [{"schemes": {"web": {"list": ["read"]}, "oauth": {}}}]

    def test_legacy_card_keeps_additional_interfaces_and_extensions(self):
        """Extra transports and capability extensions survive the conversion."""
        raw = {
            "name": "legacy",
            "url": "https://old.example.com/a2a",
            "preferredTransport": "HTTP+JSON",
            "additionalInterfaces": [{"url": "https://old.example.com/grpc", "transport": "GRPC"}, {"url": ""}, "junk"],
            "capabilities": {"extensions": [{"uri": "urn:x"}]},
        }
        card, version = normalize_card(raw)
        assert version == "0.3"
        assert [i["protocolBinding"] for i in card["supportedInterfaces"]] == ["HTTP+JSON", "GRPC"]
        assert card["capabilities"]["extensions"] == [{"uri": "urn:x"}]
        assert "securitySchemes" not in card

    @pytest.mark.parametrize("doc", [[], "x", {"name": "a"}, {"url": "https://x"}, {"name": " ", "url": "https://x"}, {"name": "a", "supportedInterfaces": []}])
    def test_non_cards_are_rejected(self, doc):
        """Anything without a name and an endpoint is not a card."""
        assert is_agent_card(doc) is False

    def test_legacy_skill_security_becomes_security_requirements(self):
        """Each legacy skill's security is converted and the raw card is untouched."""
        raw = {**LEGACY_CARD, "skills": [{"id": "s", "name": "S", "description": "d", "tags": [], "security": [{"key": ["read"]}]}, {"id": "t", "name": "T", "description": "d", "tags": []}]}
        card, _ = normalize_card(raw)
        assert card["skills"][0]["securityRequirements"] == [{"schemes": {"key": {"list": ["read"]}}}]
        assert "security" not in card["skills"][0]
        assert "securityRequirements" not in card["skills"][1]
        assert raw["skills"][0]["security"] == [{"key": ["read"]}]


class TestSuggestedMapping:
    """Card to A2AAgentCreate field mapping."""

    def test_prefers_jsonrpc_interface_and_maps_fields(self):
        """The JSONRPC interface is chosen over an earlier GRPC one."""
        fields, warnings = suggest_agent_fields(V1_CARD)
        assert fields["endpoint_url"] == "https://agent.example.com/rpc"
        assert fields["protocol_version"] == "1.0"
        assert fields["version"] == "2.1.0"
        assert fields["capabilities"]["streaming"] is True
        assert fields["capabilities"]["skills"] == V1_CARD["skills"]
        assert fields["capabilities"]["defaultOutputModes"] == ["text", "image/png"]
        assert fields["auth_type"] == "bearer"
        assert warnings == []

    def test_grpc_only_card_warns(self):
        """A card with no JSONRPC interface still maps but warns."""
        card = {**V1_CARD, "supportedInterfaces": [V1_CARD["supportedInterfaces"][0]]}
        _, warnings = suggest_agent_fields(card)
        assert any("JSONRPC" in warning for warning in warnings)

    def test_multiple_requirements_pick_first_supported_and_report_rest(self):
        """One auth type is chosen; alternatives and unsupported schemes are reported."""
        card = {
            **V1_CARD,
            "securitySchemes": {
                "mtls": {"mtlsSecurityScheme": {}},
                "basicAuth": {"httpAuthSecurityScheme": {"scheme": "basic"}},
                "bearerAuth": {"httpAuthSecurityScheme": {"scheme": "bearer"}},
            },
            "securityRequirements": [{"schemes": {"mtls": {}}}, {"schemes": {"basicAuth": {}}}, {"schemes": {"bearerAuth": {}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert fields["auth_type"] == "basic"
        assert any("mtls" in warning for warning in warnings)
        assert any("bearerAuth" in warning for warning in warnings)

    def test_oauth_client_credentials_maps_flow_without_secrets(self):
        """An OAuth2 client-credentials flow maps URLs and scopes, never credentials."""
        card = {
            **V1_CARD,
            "securitySchemes": {"oauth": {"oauth2SecurityScheme": {"flows": {"clientCredentials": {"tokenUrl": "https://idp/token", "scopes": {"read": "r"}}}}}},
            "securityRequirements": [{"schemes": {"oauth": {"list": ["read"]}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert fields["auth_type"] == "oauth"
        assert fields["oauth_config"] == {"grant_type": "client_credentials", "token_url": "https://idp/token", "scopes": ["read"]}
        assert "client_secret" not in fields["oauth_config"]

    def test_query_param_api_key_maps_param_name(self):
        """A query apiKey scheme maps to query_param auth with the declared name."""
        card = {**V1_CARD, "securitySchemes": {"k": {"apiKeySecurityScheme": {"location": "query", "name": "api_key"}}}, "securityRequirements": [{"schemes": {"k": {}}}]}
        fields, _ = suggest_agent_fields(card)
        assert fields["auth_type"] == "query_param" and fields["auth_query_param_key"] == "api_key"

    def test_suggestion_never_carries_deployment_settings(self):
        """Team, visibility, tags and credential values are not produced from a card."""
        fields, _ = suggest_agent_fields(V1_CARD)
        assert not {"team_id", "visibility", "tags", "owner_email", "auth_token", "auth_password", "auth_value"} & set(fields)

    def test_suggestion_validates_as_agent_create(self):
        """The suggested fields plus the credential the user supplies build a valid A2AAgentCreate."""
        fields, _ = suggest_agent_fields(V1_CARD)
        assert A2AAgentCreate(**fields, auth_token="user-supplied").endpoint_url == "https://agent.example.com/rpc"


class TestAuthFields:
    """Mapping of 1.0 security schemes to agent auth fields."""

    @pytest.mark.parametrize(
        ("scheme", "expected"),
        [
            ({"httpAuthSecurityScheme": {"scheme": "bearer"}}, {"auth_type": "bearer"}),
            ({"httpAuthSecurityScheme": {"scheme": "digest"}}, {}),
            ({"apiKeySecurityScheme": {"location": "header", "name": "X-Key"}}, {"auth_type": "authheaders", "auth_header_key": "X-Key"}),
            ({"apiKeySecurityScheme": {"location": "cookie", "name": "sid"}}, {}),
            ({"oauth2SecurityScheme": {"flows": {"implicit": {}}}}, {}),
            ({"mtlsSecurityScheme": {}}, {}),
        ],
    )
    def test_scheme_mapping(self, scheme, expected):
        """Supported schemes map to auth fields; the rest suggest nothing."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": scheme},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert {k: v for k, v in fields.items() if k.startswith("auth_")} == expected

    def test_scheme_without_a_known_variant_suggests_nothing(self):
        """A scheme object with no ``*SecurityScheme`` key maps to no auth."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"unknown": {}}},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert "auth_type" not in fields and warnings

    def test_oauth_authorization_code_is_not_suggested(self):
        """An authorization-code-only card produces no oauth suggestion and names the flow."""
        flow = {"authorizationUrl": "https://idp.example.com/a", "tokenUrl": "https://idp.example.com/t", "scopes": {"read": "r"}}
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"authorizationCode": flow}}}},
            "securityRequirements": [{"schemes": {"s": {"list": ["write"]}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert "auth_type" not in fields and "oauth_config" not in fields
        assert any("authorization_code" in warning and "do not support" in warning for warning in warnings)

    @pytest.mark.parametrize(
        "scheme",
        [
            {"openIdConnectSecurityScheme": {}},
            {"openIdConnectSecurityScheme": {"openIdConnectUrl": ""}},
            {"oauth2SecurityScheme": {"flows": {"implicit": {}}}},
            {"oauth2SecurityScheme": {"flows": {"deviceCode": {}}}},
            {"oauth2SecurityScheme": {"flows": None}},
        ],
    )
    def test_unsupported_or_incomplete_schemes_use_generic_warning(self, scheme):
        """Missing OIDC URLs and non-authorization_code OAuth2 flows stay generic."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": scheme},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert "oauth_config" not in fields
        assert any("is not supported and was ignored" in warning for warning in warnings)
        assert all("authorization_code" not in warning for warning in warnings)

    def test_oidc_requirement_with_non_dict_scopes_still_maps(self):
        """A non-dict scopes value does not block mapping; required scopes stay empty."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"openIdConnectSecurityScheme": {"openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"}}},
            "securityRequirements": [{"schemes": {"s": ["read"]}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert fields["oauth_config"]["discovery"]["openIdConnectUrl"] == "https://idp.example.com/.well-known/openid-configuration"
        assert fields["oauth_config"]["scopes"] == []
        assert not any("authorization_code" in warning for warning in warnings)

    @pytest.mark.parametrize("code_first", [True, False])
    def test_authorization_code_beside_supported_alternatives(self, code_first):
        """Unsupported flow warnings must not describe a supported unselected alternative."""
        requirements = [{"schemes": {"code": {}}}, {"schemes": {"bearer": {}}}, {"schemes": {"basic": {}}}]
        if not code_first:
            requirements = requirements[1:] + requirements[:1]
        card = {
            **V1_CARD,
            "securitySchemes": {
                "code": {"oauth2SecurityScheme": {"flows": {"authorizationCode": {"tokenUrl": "https://idp.example.com/token"}}}},
                "bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}},
                "basic": {"httpAuthSecurityScheme": {"scheme": "basic"}},
            },
            "securityRequirements": requirements,
        }
        fields, warnings = suggest_agent_fields(card)
        assert fields["auth_type"] == "bearer"
        assert "oauth_config" not in fields
        assert sorted(warnings) == sorted(
            [
                "Security scheme 'code' only offers the authorization_code flow, which A2A agents do not support, and was ignored.",
                "Security scheme 'basic' is an alternative that was not selected.",
            ]
        )

    def test_openid_connect_maps_discovery_url_without_token_url(self):
        """An OIDC card suggests client_credentials with the discovery URL, not a typed token URL."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"openIdConnectSecurityScheme": {"openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"}}},
            "securityRequirements": [{"schemes": {"s": {"list": ["read"]}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert fields["auth_type"] == "oauth"
        assert fields["oauth_config"] == {
            "grant_type": "client_credentials",
            "discovery": {"grant_type": "client_credentials", "openIdConnectUrl": "https://idp.example.com/.well-known/openid-configuration"},
            "scopes": ["read"],
        }
        assert "token_url" not in fields["oauth_config"]
        with pytest.raises(ValidationError, match="oauth_config.client_id is required"):
            A2AAgentCreate(**fields)
        # The suggestion carries no credentials; the operator supplies them before create.
        config = {**fields["oauth_config"], "client_id": "c", "client_secret": "s"}  # pragma: allowlist secret
        assert A2AAgentCreate(**{**fields, "oauth_config": config}).oauth_config["discovery"]["openIdConnectUrl"] == "https://idp.example.com/.well-known/openid-configuration"

    def test_client_credentials_is_preferred_over_authorization_code_in_same_scheme(self):
        """A scheme that also advertises authorization_code still maps the supported flow."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {
                "s": {
                    "oauth2SecurityScheme": {
                        "flows": {
                            "authorizationCode": {"authorizationUrl": "https://idp.example.com/a", "tokenUrl": "https://idp.example.com/t"},
                            "clientCredentials": {"tokenUrl": "https://idp.example.com/t"},
                        }
                    }
                }
            },
            "securityRequirements": [{"schemes": {"s": {"list": ["read"]}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert fields["oauth_config"] == {"grant_type": "client_credentials", "token_url": "https://idp.example.com/t", "scopes": ["read"]}

    def test_schemes_in_one_requirement_are_not_mapped_separately(self):
        """Schemes in one requirement apply together, so no single auth type is suggested."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}, "key": {"apiKeySecurityScheme": {"location": "header", "name": "X-Key"}}},
            "securityRequirements": [{"schemes": {"bearer": {}, "key": {}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert "auth_type" not in fields
        assert any("'bearer', 'key'" in warning and "together" in warning for warning in warnings)

    def test_single_scheme_alternative_still_wins_beside_a_combined_requirement(self):
        """A representable alternative is chosen when another requirement needs several schemes."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"bearer": {"httpAuthSecurityScheme": {"scheme": "bearer"}}, "key": {"apiKeySecurityScheme": {"location": "header", "name": "X-Key"}}},
            "securityRequirements": [{"schemes": {"bearer": {}, "key": {}}}, {"schemes": {"bearer": {}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert fields["auth_type"] == "bearer"

    def test_empty_required_scopes_are_not_widened_to_advertised_scopes(self):
        """A requirement with no scopes requests none, even when the flow advertises some."""
        flow = {"tokenUrl": "https://a.example.com/t", "scopes": {"read": "r", "admin": "a"}}
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"clientCredentials": flow}}}},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        fields, _ = suggest_agent_fields(card)
        assert fields["oauth_config"]["scopes"] == []

    def test_oauth_url_on_foreign_host_warns(self):
        """A token URL that leaves the agent host is flagged before a client secret is entered."""
        card = {
            "name": "a",
            "supportedInterfaces": [{"url": "https://a.example.com/rpc", "protocolBinding": "JSONRPC"}],
            "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"clientCredentials": {"tokenUrl": "https://evil.example.net/t"}}}}},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        _, warnings = suggest_agent_fields(card)
        assert any("evil.example.net" in warning for warning in warnings)


class TestSkillAuthAndTransportWarnings:
    """Warnings for authentication the single-auth suggestion cannot represent."""

    _BASE = {"name": "a", "supportedInterfaces": [{"url": "https://a.example.com/rpc", "protocolBinding": "JSONRPC"}]}
    _SKILL_AUTH = [{"schemes": {"key": {}}}]

    def test_skill_level_requirement_warns_and_suggests_no_auth(self):
        """A requirement that only a skill declares is reported, because the agent would call it unauthenticated."""
        card = {**self._BASE, "skills": [{"id": "private-skill", "securityRequirements": self._SKILL_AUTH}, {"id": "open-skill"}]}
        fields, warnings = suggest_agent_fields(card)
        assert "auth_type" not in fields
        assert any("'private-skill'" in warning and "declares its own security requirements" in warning and "open-skill" not in warning for warning in warnings)

    def test_several_skills_are_named_in_one_warning_and_capped(self):
        """The warning stays one line, names up to three skills, and counts the rest."""
        card = {**self._BASE, "skills": [{"id": f"s{i}", "securityRequirements": self._SKILL_AUTH} for i in range(5)]}
        _, warnings = suggest_agent_fields(card)
        skill_warnings = [warning for warning in warnings if "own security requirements" in warning]
        assert len(skill_warnings) == 1
        assert "'s0', 's1', 's2' and 2 more declare their own" in skill_warnings[0]

    def test_skill_without_requirements_adds_no_warning(self):
        """Skills without requirements, or with an empty list, are not reported."""
        card = {**self._BASE, "skills": [{"id": "a"}, {"id": "b", "securityRequirements": []}]}
        _, warnings = suggest_agent_fields(card)
        assert not any("own security requirements" in warning for warning in warnings)

    def test_legacy_skill_level_security_warns_after_normalization(self):
        """A 0.3 skill's ``security`` is converted first, so the same warning applies."""
        legacy = {**LEGACY_BASE, "skills": [{"id": "s", "name": "s", "description": "d", "tags": [], "security": [{"key": []}]}]}
        _, warnings = suggest_agent_fields(normalize_card(legacy)[0])
        assert any("'s' declares its own security requirements" in warning for warning in warnings)

    @pytest.mark.parametrize(
        "extra",
        [
            {"securitySchemes": {"weird": {"type": "sigv4"}}, "security": [{"weird": ["scope"]}]},
            {"security": [{"undeclared": []}]},
        ],
    )
    def test_legacy_security_with_no_supported_scheme_still_warns(self, extra):
        """A 0.3 requirement is kept when no scheme converts, so the unsupported scheme is reported."""
        card, _ = normalize_card({**LEGACY_BASE, **extra})
        assert card["securityRequirements"]
        fields, warnings = suggest_agent_fields(card)
        assert "auth_type" not in fields
        assert any("is not supported and was ignored" in warning for warning in warnings)

    def test_openid_connect_url_on_foreign_host_warns(self):
        """A discovery URL that leaves the agent host is flagged before a client secret is entered."""
        card = {
            **self._BASE,
            "securitySchemes": {"s": {"openIdConnectSecurityScheme": {"openIdConnectUrl": "http://idp.example.net/.well-known/openid-configuration"}}},
            "securityRequirements": [{"schemes": {"s": {}}}],
        }
        fields, warnings = suggest_agent_fields(card)
        assert fields["oauth_config"]["discovery"]["openIdConnectUrl"] == "http://idp.example.net/.well-known/openid-configuration"
        assert any("idp.example.net" in warning for warning in warnings)
        assert any("not https" in warning and "openIdConnectUrl" in warning for warning in warnings)

    @pytest.mark.parametrize("url, warns", [("http://a.example.com/t", True), ("https://a.example.com/t", False)])
    def test_oauth_url_without_tls_warns_even_on_the_agent_host(self, url, warns):
        """A plain-http token address is flagged although its host matches the agent host."""
        card = {**self._BASE, "securitySchemes": {"s": {"oauth2SecurityScheme": {"flows": {"clientCredentials": {"tokenUrl": url}}}}}, "securityRequirements": [{"schemes": {"s": {}}}]}
        _, warnings = suggest_agent_fields(card)
        assert any("not https" in warning for warning in warnings) is warns

    def test_legacy_card_with_combined_schemes_maps_into_a_valid_agent_create(self):
        """A 0.3 requirement that needs two schemes yields a warning and a registrable suggestion."""
        legacy = {
            **LEGACY_BASE,
            "securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}, "bearer": {"type": "http", "scheme": "bearer"}},
            "security": [{"key": [], "bearer": []}],
        }
        fields, warnings = suggest_agent_fields(normalize_card(legacy)[0])
        assert "auth_type" not in fields
        assert any("'key', 'bearer'" in warning and "together" in warning for warning in warnings)
        assert A2AAgentCreate(**fields).endpoint_url == "https://bad.example.com/rpc"


class TestRoundTrip:
    """A card ContextForge publishes imports back into the same agent (#4734 acceptance)."""

    @pytest.mark.parametrize(
        "auth",
        [
            {"auth_type": None},
            {"auth_type": "bearer"},
            {"auth_type": "basic"},
            {"auth_type": "query_param", "auth_query_params": {"api_key": "enc"}},  # pragma: allowlist secret
            {"auth_type": "oauth", "oauth_config": {"grant_type": "client_credentials", "token_url": "https://idp/token", "scopes": ["read"]}},
        ],
    )
    def test_generated_card_imports_back_to_matching_agent(self, auth):
        """Publish an agent's card, import it, and the mapped fields match the agent."""
        agent = SimpleNamespace(
            id="a1",
            name="roundtrip",
            description="desc",
            endpoint_url="https://agent.example.com/rpc",
            version=3,
            protocol_version="1.0",
            capabilities={
                "streaming": True,
                "pushNotifications": True,
                "skills": [{"id": "s", "name": "S", "description": "d", "tags": []}],
                "defaultInputModes": ["text"],
                "defaultOutputModes": ["text"],
            },
            tenant=None,
            icon_url=None,
            auth_type=None,
            oauth_config=None,
            auth_query_params=None,
        )
        for key, value in auth.items():
            setattr(agent, key, value)

        published = A2AAgentService()._build_v1_agent_card(agent)  # pylint: disable=protected-access
        assert is_agent_card(published)
        fields, warnings = suggest_agent_fields(normalize_card(published)[0])

        assert [w for w in warnings if "OAuth" not in w] == []
        assert fields["name"] == agent.name
        assert fields["description"] == agent.description
        assert fields["endpoint_url"] == agent.endpoint_url
        assert fields["protocol_version"] == agent.protocol_version
        assert fields["version"] == str(agent.version)
        assert fields["capabilities"]["streaming"] is True
        assert fields["capabilities"]["pushNotifications"] is True
        assert fields["capabilities"]["skills"] == agent.capabilities["skills"]
        assert fields.get("auth_type") == (agent.auth_type or None)
        if agent.auth_type == "query_param":
            assert fields["auth_query_param_key"] == "api_key"
        if agent.auth_type == "oauth":
            assert fields["oauth_config"]["token_url"] == "https://idp/token"
            assert fields["oauth_config"]["scopes"] == []


@pytest.mark.asyncio
class TestFetch:
    """End-to-end fetch behaviour with the network read replaced."""

    async def test_fetches_v1_card(self, fetch):
        """A 1.0 card at the first well-known path is normalized and mapped."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (200, V1_CARD, None)
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.found and result.detected_version == "1.0"
        assert result.source_url == "https://agent.example.com/.well-known/agent-card.json"
        assert result.card == V1_CARD and result.raw_card is None
        assert result.suggested_agent["endpoint_url"] == "https://agent.example.com/rpc"

    async def test_falls_back_to_legacy_path_on_404(self, fetch):
        """A 404 on the 1.0 path retries the pre-1.0 path."""
        fetch.responses["https://old.example.com/.well-known/agent.json"] = (200, LEGACY_CARD, None)
        result = await fetch_agent_card("https://old.example.com", None, None)
        assert result.found and result.detected_version == "0.3"
        assert [url for url, _ in fetch.seen] == ["https://old.example.com/.well-known/agent-card.json", "https://old.example.com/.well-known/agent.json"]

    @pytest.mark.parametrize("first", [(200, {"hello": "world"}, None), (200, None, None), (301, None, None), (405, None, None), (500, None, None)])
    async def test_legacy_path_tried_after_any_non_card_answer(self, fetch, first):
        """Any answer other than a card, auth challenge or failure moves on to the pre-1.0 path."""
        fetch.responses["https://old.example.com/.well-known/agent-card.json"] = first
        fetch.responses["https://old.example.com/.well-known/agent.json"] = (200, LEGACY_CARD, None)
        result = await fetch_agent_card("https://old.example.com", None, None)
        assert result.found and result.detected_version == "0.3" and len(fetch.seen) == 2

    async def test_v1_card_omits_duplicate_raw_card(self, fetch):
        """A 1.0 card is already in the normalized shape, so rawCard is not repeated."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (200, V1_CARD, None)
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.card == V1_CARD and result.raw_card is None

    async def test_legacy_card_keeps_raw_card(self, fetch):
        """A converted card returns the document as fetched."""
        fetch.responses["https://old.example.com/.well-known/agent.json"] = (200, LEGACY_CARD, None)
        result = await fetch_agent_card("https://old.example.com", None, None)
        assert result.raw_card == LEGACY_CARD

    @pytest.mark.parametrize("bad", MALFORMED_CARDS)
    async def test_malformed_nested_fields_return_no_card(self, fetch, bad):
        """A card with wrongly typed nested fields yields no_card, never an exception."""
        fetch.responses["https://bad.example.com/.well-known/agent-card.json"] = (200, bad, None)
        fetch.responses["https://bad.example.com/.well-known/agent.json"] = (404, None, None)
        result = await fetch_agent_card("https://bad.example.com", None, None)
        assert result.found is False and result.outcome == "no_card"

    async def test_forwards_headers(self, fetch):
        """Caller headers reach the fetch for authenticated cards."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (200, V1_CARD, None)
        await fetch_agent_card("https://agent.example.com", None, {"Authorization": "Bearer t"})
        assert fetch.seen[0][1] == {"Authorization": "Bearer t"}

    @pytest.mark.parametrize(
        "result_tuple, outcome",
        [
            ((None, None, None), "unreachable"),
            ((500, None, None), "no_card"),
            ((404, None, None), "no_card"),
            ((200, None, None), "no_card"),
            ((200, {"x": 1}, None), "no_card"),
            ((401, None, "Bearer realm=x"), "auth_required"),
            ((403, None, None), "auth_required"),
        ],
    )
    async def test_failure_names_its_outcome(self, fetch, result_tuple, outcome):
        """Each failure maps to one outcome code the client can branch on."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = result_tuple
        fetch.responses["https://agent.example.com/.well-known/agent.json"] = result_tuple
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.found is False and result.outcome == outcome
        assert result.card is None and result.suggested_agent is None

    async def test_auth_required_carries_scheme_name(self, fetch):
        """The WWW-Authenticate scheme is returned without its parameters."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (401, None, 'Bearer realm="a2a", scope="x"')
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.outcome == "auth_required" and result.auth_scheme == "Bearer"
        assert "realm" not in result.model_dump_json()

    @pytest.mark.parametrize("challenge", [None, "", "b@d scheme", "x" * 40])
    async def test_auth_required_drops_malformed_scheme(self, fetch, challenge):
        """A missing or malformed challenge yields no scheme name."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (403, None, challenge)
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.outcome == "auth_required" and result.auth_scheme is None

    async def test_auth_required_stops_search(self, fetch):
        """A 401 on the 1.0 path does not try the legacy path."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (401, None, "Basic")
        await fetch_agent_card("https://agent.example.com", None, None)
        assert len(fetch.seen) == 1

    async def test_blocked_and_failed_hosts_are_indistinguishable(self, fetch):
        """A blocked address and a network failure return the same body, hiding reachability."""
        fetch.responses["https://agent.example.com/.well-known/agent-card.json"] = (None, None, None)
        first = await fetch_agent_card("https://agent.example.com", None, None)
        second = await fetch_agent_card("https://agent.example.com", None, None)
        assert first.model_dump() == second.model_dump() == a2a_card_import._unreachable().model_dump()

    async def test_unreachable_on_legacy_path_after_404(self, fetch):
        """A 404 on the 1.0 path followed by a failure on the legacy path reports unreachable."""
        fetch.responses["https://agent.example.com/.well-known/agent.json"] = (None, None, None)
        result = await fetch_agent_card("https://agent.example.com", None, None)
        assert result.outcome == "unreachable"

    async def test_unsafe_path_never_reaches_the_network(self, fetch):
        """A path rejected by the candidate builder is not fetched."""
        with pytest.raises(CardPathError):
            await fetch_agent_card("https://agent.example.com", "/../x", None)
        assert fetch.seen == []


@pytest.mark.asyncio
class TestTotalDeadline:
    """One ``FEDERATION_TIMEOUT`` bounds DNS resolution and every candidate request together."""

    async def test_candidates_share_one_deadline(self, monkeypatch):
        """Two slow non-card answers that are each within the limit still exceed it together."""
        monkeypatch.setattr(a2a_card_import.settings, "federation_timeout", 0.05)
        calls = []

        async def slow_not_found(url, headers):
            calls.append(url)
            await asyncio.sleep(0.04)
            return CardResponse(404)

        monkeypatch.setattr(a2a_card_import, "_get_json", slow_not_found)
        result = await fetch_agent_card("https://old.example.com", None, None)
        assert result.outcome == "unreachable"
        assert len(calls) == 2

    async def test_dns_resolution_is_inside_the_deadline(self, monkeypatch):
        """A resolver that never answers is abandoned as unreachable."""
        monkeypatch.setattr(a2a_card_import.settings, "federation_timeout", 0.05)

        async def hung_resolver(url, field_name):
            await asyncio.sleep(5)

        monkeypatch.setattr(a2a_card_import, "resolve_pinned_target", hung_resolver)
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access

    async def test_fast_search_is_unaffected(self, monkeypatch):
        """A search that finishes inside the limit still returns the card."""
        monkeypatch.setattr(a2a_card_import.settings, "federation_timeout", 5)

        async def quick(url, headers):
            return CardResponse(200, V1_CARD) if url.endswith("agent-card.json") else CardResponse(404)

        monkeypatch.setattr(a2a_card_import, "_get_json", quick)
        assert (await fetch_agent_card("https://agent.example.com", None, None)).found is True


@pytest.mark.asyncio
class TestGetJson:
    """The guarded network read."""

    async def test_policy_rejection_returns_no_status(self, monkeypatch):
        """A URL refused by the outbound policy never opens a connection."""
        monkeypatch.setattr(a2a_card_import, "resolve_pinned_target", AsyncMock(side_effect=ValueError("blocked")))
        client = MagicMock()
        monkeypatch.setattr(a2a_card_import, "get_isolated_http_client", client)
        assert await a2a_card_import._get_json("http://169.254.169.254/x.json", None) == CardResponse(None)  # pylint: disable=protected-access
        client.assert_not_called()

    async def test_oversized_body_is_discarded(self, monkeypatch):
        """A body larger than the cap yields no document."""
        _stub_stream(monkeypatch, _Resp(200, b"x" * (a2a_card_import.MAX_CARD_BYTES + 1)))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(200)  # pylint: disable=protected-access


def _stub_stream(monkeypatch, response=None, error=None, resolved_ips=("1.2.3.4",)):
    """Stub the HTTP stream while retaining the real address fallback helper.

    Args:
        monkeypatch: Fixture that replaces the resolver and client factory.
        response: Response returned when the stream opens.
        error: Exception raised when the stream opens.
        resolved_ips: Validated addresses that the helper can dial.

    Returns:
        Stream mock that records each connection attempt.
    """
    target = PinnedTarget("https://a.example.com/card.json", "a.example.com", "a.example.com", resolved_ips)
    monkeypatch.setattr(a2a_card_import, "resolve_pinned_target", AsyncMock(return_value=target))

    class _Stream:
        async def __aenter__(self):
            if error:
                raise error
            return response

        async def __aexit__(self, *exc):
            return False

    stream = MagicMock(return_value=_Stream())
    client = SimpleNamespace(stream=stream)

    class _Ctx:
        async def __aenter__(self):
            return client

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(a2a_card_import, "get_isolated_http_client", MagicMock(return_value=_Ctx()))

    return stream


class _Resp:
    def __init__(self, status_code, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    async def aiter_raw(self):
        yield self._body


@pytest.mark.asyncio
@pytest.mark.filterwarnings("error:PinnedTarget.pin:DeprecationWarning")
class TestGetJsonOutcomes:
    """Remaining outcomes of the guarded network read."""

    async def test_valid_json_is_returned(self, monkeypatch):
        """A 200 response with a JSON body yields the parsed document."""
        _stub_stream(monkeypatch, _Resp(200, b'{"name": "a"}'))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", {"X-K": "v"}) == CardResponse(200, {"name": "a"})  # pylint: disable=protected-access

    @pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
    async def test_not_modified_after_address_fallback_preserves_cache_headers(self, monkeypatch, error_type):
        """Keep conditional request and cache headers when a connection failure precedes HTTP 304."""
        stream = _stub_stream(monkeypatch, _Resp(304, headers={"etag": '"v1"', "cache-control": "public, max-age=60"}), resolved_ips=("2001:db8::1", "192.0.2.1"))
        stream.side_effect = [error_type("Connection failed"), stream.return_value]

        result = await a2a_card_import._get_json("https://a.example.com/card.json", None, if_none_match='"v1"')  # pylint: disable=protected-access

        assert result == CardResponse(304, etag='"v1"', max_age=60)
        assert [call.args for call in stream.call_args_list] == [("GET", "https://[2001:db8::1]/card.json"), ("GET", "https://192.0.2.1/card.json")]
        for call in stream.call_args_list:
            assert call.kwargs["headers"]["If-None-Match"] == '"v1"'
            assert call.kwargs["headers"]["Host"] == "a.example.com"
            assert call.kwargs["extensions"] == {"sni_hostname": "a.example.com"}

    @pytest.mark.parametrize("resolved_ips", [("2001:db8::1", "192.0.2.1"), ("192.0.2.1", "2001:db8::1")])
    @pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ConnectTimeout])
    @pytest.mark.parametrize("payload", [None, {"jsonrpc": "2.0", "id": "1", "method": "GetExtendedAgentCard", "params": {}}])
    async def test_connection_failure_tries_next_validated_address(self, monkeypatch, resolved_ips, error_type, payload):
        """Retry connection failures with the validated Host header and TLS hostname on every attempt."""
        stream = _stub_stream(monkeypatch, _Resp(200, b'{"name": "a"}'), resolved_ips=resolved_ips)
        stream.side_effect = [error_type("Connection failed"), stream.return_value]

        result = await a2a_card_import._get_json("https://a.example.com/card.json", {"Host": "untrusted.example", "X-K": "v"}, payload)  # pylint: disable=protected-access

        assert result == CardResponse(200, {"name": "a"})
        assert stream.call_count == 2
        for call, address in zip(stream.call_args_list, resolved_ips):
            authority = f"[{address}]" if ":" in address else address
            assert call.args == ("GET" if payload is None else "POST", f"https://{authority}/card.json")
            expected_headers = {"Accept": "application/json", "Accept-Encoding": "identity", "Host": "a.example.com", "X-K": "v"}
            if payload is not None:
                expected_headers["Content-Type"] = "application/json"
            assert call.kwargs["headers"] == expected_headers
            assert call.kwargs["extensions"] == {"sni_hostname": "a.example.com"}
            assert call.kwargs["content"] == (None if payload is None else orjson.dumps(payload))

    async def test_all_addresses_refused_reports_unreachable(self, monkeypatch):
        """Return no status after every validated address refuses the connection."""
        stream = _stub_stream(monkeypatch, error=httpx.ConnectError("Connection refused"), resolved_ips=("192.0.2.1", "192.0.2.2"))

        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access
        assert stream.call_count == 2

    async def test_certificate_failure_stops_without_fallback(self, monkeypatch):
        """Stop after certificate verification fails on the first address."""
        error = httpx.ConnectError("TLS verification failed")
        error.__cause__ = ssl.SSLCertVerificationError("Certificate verification failed")
        stream = _stub_stream(monkeypatch, error=error, resolved_ips=("192.0.2.1", "192.0.2.2"))

        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access
        stream.assert_called_once()

    @pytest.mark.parametrize("status", [302, 401, 403, 404, 503])
    async def test_http_response_does_not_retry_another_address(self, monkeypatch, status):
        """Return the HTTP status without another address attempt or redirect."""
        stream = _stub_stream(monkeypatch, _Resp(status), resolved_ips=("192.0.2.1", "192.0.2.2"))

        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(status)  # pylint: disable=protected-access
        stream.assert_called_once()
        a2a_card_import.get_isolated_http_client.assert_called_once_with(follow_redirects=False, timeout=float(a2a_card_import.settings.federation_timeout))

    async def test_response_read_failure_does_not_replay_request(self, monkeypatch):
        """Return no status without replaying a partially read response."""

        class _BrokenResponse(_Resp):
            """Fail after yielding the first response chunk."""

            async def aiter_raw(self):
                """Yield a partial document, then report a read failure."""
                yield b"{"
                raise httpx.ReadError("Read failed")

        stream = _stub_stream(monkeypatch, _BrokenResponse(200), resolved_ips=("192.0.2.1", "192.0.2.2"))

        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access
        stream.assert_called_once()

    @pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd"])
    async def test_content_encoded_response_is_discarded(self, monkeypatch, encoding):
        """A compressed body is never decoded, so it cannot expand past the size cap."""
        _stub_stream(monkeypatch, _Resp(200, b'{"name": "a"}', headers={"content-encoding": encoding}))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(200)  # pylint: disable=protected-access

    async def test_requests_identity_encoding(self, monkeypatch):
        """The request asks for an uncompressed body."""
        stream = _stub_stream(monkeypatch, _Resp(200, b'{"name": "a"}'))
        await a2a_card_import._get_json("https://a.example.com/card.json", None)  # pylint: disable=protected-access
        assert stream.call_args.kwargs["headers"]["Accept-Encoding"] == "identity"

    async def test_slow_response_hits_total_deadline(self, monkeypatch):
        """A server that drips bytes past the total deadline is abandoned as unreachable."""
        monkeypatch.setattr(a2a_card_import.settings, "federation_timeout", 0.05)

        class _Slow(_Resp):
            async def aiter_raw(self):
                for _ in range(100):
                    await asyncio.sleep(0.02)
                    yield b" "

        _stub_stream(monkeypatch, _Slow(200))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access

    async def test_non_200_returns_status_only(self, monkeypatch):
        """A non-200 status is reported without reading the body."""
        _stub_stream(monkeypatch, _Resp(404))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(404)  # pylint: disable=protected-access

    async def test_challenge_header_is_returned_on_401(self, monkeypatch):
        """A 401 reports its WWW-Authenticate value."""
        _stub_stream(monkeypatch, _Resp(401, headers={"www-authenticate": "Bearer realm=x"}))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(401, None, challenge="Bearer realm=x")  # pylint: disable=protected-access

    async def test_invalid_json_yields_no_document(self, monkeypatch):
        """A 200 response that is not JSON yields no document."""
        _stub_stream(monkeypatch, _Resp(200, b"<html>"))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(200)  # pylint: disable=protected-access

    async def test_transport_error_returns_no_status(self, monkeypatch):
        """A transport failure is logged and reported as no status."""
        _stub_stream(monkeypatch, error=RuntimeError("boom"))
        assert await a2a_card_import._get_json("https://a.example.com/card.json", None) == CardResponse(None)  # pylint: disable=protected-access

    async def test_captures_etag_and_max_age(self, monkeypatch):
        """ETag and Cache-Control max-age travel with a successful card read."""
        _stub_stream(monkeypatch, _Resp(200, b'{"name": "a"}', headers={"etag": '"v1"', "cache-control": "public, max-age=60"}))
        result = await a2a_card_import._get_json("https://a.example.com/card.json", None)  # pylint: disable=protected-access
        assert result == CardResponse(200, {"name": "a"}, etag='"v1"', max_age=60)


class TestRequestSchema:
    """Request validation."""

    @pytest.mark.parametrize("headers", [{"Bad Name": "v"}, {"Host": "evil"}, {"X-A": "a\r\nX-B: b"}])
    def test_unsafe_headers_rejected(self, headers):
        """Malformed names, Host overrides and CRLF values fail validation."""
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl="https://a.example.com", headers=headers)

    @pytest.mark.parametrize("path", ["../etc/passwd", "/../x", "/%2e%2e/x", "/%2E%2E/x", "/a?b=c", "/a#f", "/a b"])
    def test_unsafe_path_rejected(self, path):
        """Traversal, percent-encoding, query and fragment fail validation."""
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl="https://a.example.com", path=path)

    @pytest.mark.parametrize("base", ["https://a.example.com/?a=b", "https://a.example.com/#f", "https://user:pw@a.example.com/"])  # pragma: allowlist secret
    def test_base_url_with_query_fragment_or_userinfo_rejected(self, base):
        """A base URL that would build a wrong candidate or carry credentials fails validation."""
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl=base)

    @pytest.mark.parametrize(
        "headers", [{"Content-Length": "1"}, {"Transfer-Encoding": "chunked"}, {"Connection": "close"}, {"Upgrade": "h2c"}, {"Proxy-Authorization": "x"}, {"Accept-Encoding": "gzip"}]
    )
    def test_framing_headers_rejected(self, headers):
        """Hop-by-hop and framing headers fail validation."""
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl="https://a.example.com", headers=headers)

    def test_header_count_and_size_are_capped(self):
        """Too many headers, or too many bytes of headers, fail validation."""
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl="https://a.example.com", headers={f"X-{i}": "v" for i in range(21)})
        with pytest.raises(ValueError):
            A2AFetchCardRequest(baseUrl="https://a.example.com", headers={"X-Big": "v" * 9000})

    def test_accepts_camel_case_body(self):
        """The documented camelCase body parses."""
        req = A2AFetchCardRequest(**{"baseUrl": "https://a.example.com", "path": "/c.json", "headers": {"Authorization": "Bearer t"}})
        assert str(req.base_url).startswith("https://a.example.com") and req.path == "/c.json"


class TestRouteAuthorization:
    """Deny paths for POST /a2a/fetch-card."""

    @pytest.mark.asyncio
    async def test_handler_denies_without_a2a_create(self, monkeypatch):
        """A caller lacking a2a.create gets 403 and no outbound fetch happens."""
        # First-Party
        from mcpgateway import main

        permission_service = MagicMock()
        permission_service.check_permission = AsyncMock(return_value=False)
        monkeypatch.setattr("mcpgateway.middleware.rbac.PermissionService", lambda db: permission_service)
        monkeypatch.setattr("mcpgateway.plugins.get_plugin_manager", AsyncMock(return_value=None))
        fetch_mock = AsyncMock()
        monkeypatch.setattr(main, "fetch_agent_card", fetch_mock)
        db = MagicMock()

        with pytest.raises(HTTPException) as exc_info:
            await main.fetch_a2a_agent_card(A2AFetchCardRequest(baseUrl="https://a.example.com"), request=MagicMock(spec=Request), user={"email": "u@example.com", "db": db})

        assert exc_info.value.status_code == 403
        fetch_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handler_requires_authentication(self):
        """A call with no authenticated user is rejected before any fetch."""
        # First-Party
        from mcpgateway import main

        request = MagicMock(spec=Request)
        with pytest.raises(HTTPException) as exc_info:
            await main.fetch_a2a_agent_card(A2AFetchCardRequest(baseUrl="https://a.example.com"), request=request, user=None)
        assert exc_info.value.status_code in (401, 403)
        del request

    @pytest.mark.asyncio
    async def test_handler_returns_fetched_card_for_authorized_caller(self, monkeypatch):
        """An authorized caller gets the fetched card, and the request fields reach the fetch."""
        # First-Party
        from mcpgateway import main

        permission_service = MagicMock()
        permission_service.check_permission = AsyncMock(return_value=True)
        monkeypatch.setattr("mcpgateway.middleware.rbac.PermissionService", lambda db: permission_service)
        monkeypatch.setattr("mcpgateway.plugins.get_plugin_manager", AsyncMock(return_value=None))
        expected = a2a_card_import._not_found()
        fetch_mock = AsyncMock(return_value=expected)
        monkeypatch.setattr(main, "fetch_agent_card", fetch_mock)

        result = await main.fetch_a2a_agent_card(
            A2AFetchCardRequest(baseUrl="https://a.example.com", path="/card.json", headers={"X-K": "v"}),
            request=MagicMock(spec=Request),
            user={"email": "u@example.com", "db": MagicMock()},
        )

        assert result is expected
        fetch_mock.assert_awaited_once_with("https://a.example.com/", "/card.json", {"X-K": "v"})

    @pytest.mark.asyncio
    async def test_permission_plugin_receives_request_when_body_has_no_headers(self, monkeypatch):
        """With a permission-check plugin, RBAC gets the FastAPI request, not the body's optional headers."""
        # First-Party
        from mcpgateway import main

        seen = {}

        async def _check(user_context, permission, **kwargs):  # pylint: disable=unused-argument
            seen["request"] = kwargs.get("request")
            return True

        monkeypatch.setattr("mcpgateway.middleware.rbac.check_permission_inline", _check)
        monkeypatch.setattr(main, "fetch_agent_card", AsyncMock(return_value=a2a_card_import._not_found()))  # pylint: disable=protected-access
        request = MagicMock(spec=Request)

        await main.fetch_a2a_agent_card(A2AFetchCardRequest(baseUrl="https://a.example.com"), request=request, user={"email": "u@example.com", "db": MagicMock()})

        assert seen["request"] is request


@pytest.mark.asyncio
class TestGetJsonTransport:
    """The real request that ``_get_json`` sends, with the HTTP client replaced (M5)."""

    @pytest.fixture
    def sent(self, monkeypatch):
        """Record the call that reaches the isolated client."""
        record = {}
        target = PinnedTarget("https://a.example.com/rpc", "a.example.com", "a.example.com", ("1.2.3.4",))
        monkeypatch.setattr(a2a_card_import, "resolve_pinned_target", AsyncMock(return_value=target))

        class _Resp:
            status_code = 200
            headers = {"etag": '"e"'}

            async def aiter_raw(self):
                yield b'{"ok": true}'

        class _Stream:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *exc):
                return False

        class _Client:
            def stream(self, method, url, **kwargs):
                record.update(method=method, url=url, **kwargs)
                return _Stream()

        class _Ctx:
            async def __aenter__(self):
                return _Client()

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(a2a_card_import, "get_isolated_http_client", lambda **kwargs: _Ctx())
        return record

    async def test_payload_is_posted_as_json_to_the_pinned_host(self, sent):
        """A payload makes a POST with a JSON body, the JSON content type, the credential, and the pinned address."""
        payload = {"jsonrpc": "2.0", "id": "1", "method": "GetExtendedAgentCard", "params": {}}
        result = await a2a_card_import._get_json("https://a.example.com/rpc", {"Authorization": "Bearer t"}, payload)  # pylint: disable=protected-access
        assert result == CardResponse(200, {"ok": True}, etag='"e"')
        assert (sent["method"], sent["url"]) == ("POST", "https://1.2.3.4/rpc")
        assert orjson.loads(sent["content"]) == payload
        assert sent["headers"]["Content-Type"] == "application/json"
        assert sent["headers"]["Authorization"] == "Bearer t"
        assert sent["extensions"] == {"sni_hostname": "a.example.com"}

    async def test_without_payload_stays_a_get_with_no_body(self, sent):
        """No payload means a GET, no body, and no content type."""
        await a2a_card_import._get_json("https://a.example.com/rpc", None)  # pylint: disable=protected-access
        assert (sent["method"], sent["content"]) == ("GET", None)
        assert "Content-Type" not in sent["headers"]

    async def test_caller_content_type_overrides_the_default(self, sent):
        """A caller Content-Type wins over the default, and the request is still a POST with a JSON body."""
        await a2a_card_import._get_json("https://a.example.com/rpc", {"Content-Type": "application/a2a+json"}, {"id": "1"})  # pylint: disable=protected-access
        assert sent["method"] == "POST"
        assert sent["headers"]["Content-Type"] == "application/a2a+json"
        assert orjson.loads(sent["content"]) == {"id": "1"}
