# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/a2a_card_import.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Fetch an A2A Agent Card from an unregistered endpoint and map it onto agent fields.

The fetch applies the outbound URL policy and DNS pinning before any I/O. The result
names one outcome: ``found``, ``no_card``, ``auth_required`` or ``unreachable``. A
blocked address and a network failure both report ``unreachable``, so the response
cannot reveal which hosts the gateway can or cannot reach.
"""

# Standard
import asyncio
import json
import logging
import re
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import urlparse

# Third-Party
import meteorjson as orjson
from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

# First-Party
from mcpgateway.common.validators import SecurityValidator
from mcpgateway.config import settings
from mcpgateway.schemas import A2AFetchCardResponse, validate_a2a_card_path
from mcpgateway.services.http_client_service import get_isolated_http_client
from mcpgateway.utils.ssrf_pinning import resolve_pinned_target
from mcpgateway.utils.url_auth import sanitize_url_for_logging

logger = logging.getLogger(__name__)

CARD_PATH_V1 = "/.well-known/agent-card.json"
CARD_PATH_LEGACY = "/.well-known/agent.json"
MAX_CARD_BYTES = 1024 * 1024
_NOT_FOUND_REASON = "No A2A Agent Card was found at the given location."
_AUTH_REQUIRED_REASON = "The agent requires credentials to return its Agent Card."
_UNREACHABLE_REASON = "The agent could not be reached."

_AUTH_SCHEME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,32}$")
_DEFAULT_PROTOCOL_BINDING = "JSONRPC"

_AUTH_TYPE_BY_HTTP_SCHEME = {"basic": "basic", "bearer": "bearer"}


_MAX_AGE_RE = re.compile(r"(?:^|[,\s])max-age=(\d+)", re.IGNORECASE)


class CardResponse(NamedTuple):
    """Outcome of one guarded card GET."""

    status: Optional[int]
    document: Any = None
    challenge: Optional[str] = None
    etag: Optional[str] = None
    max_age: Optional[int] = None


def parse_max_age(cache_control: Optional[str]) -> Optional[int]:
    """Extract ``max-age`` seconds from a ``Cache-Control`` header value.

    Args:
        cache_control: Raw header value, or ``None``.

    Returns:
        The max-age in seconds, or ``None`` when absent.

    Examples:
        >>> parse_max_age("public, max-age=300")
        300
        >>> parse_max_age("no-store") is None
        True
        >>> parse_max_age(None) is None
        True
    """
    match = _MAX_AGE_RE.search(cache_control or "")
    return int(match.group(1)) if match else None


class CardPathError(ValueError):
    """Raised when a caller-supplied card path is not a plain URL path."""


def build_candidate_urls(base_url: str, path: Optional[str]) -> List[str]:
    """Return the card URLs to try, in order.

    An explicit ``path`` is the only candidate. A base URL that already names a
    ``.json`` document is used as given. Otherwise the 1.0 well-known path is tried
    first and the pre-1.0 path second.

    Args:
        base_url: Endpoint or direct card URL supplied by the caller.
        path: Optional path appended to ``base_url``.

    Returns:
        Ordered candidate URLs.

    Raises:
        CardPathError: If ``path`` contains a query, fragment, traversal or unsafe character.

    Examples:
        >>> build_candidate_urls("https://agent.example.com", None)
        ['https://agent.example.com/.well-known/agent-card.json', 'https://agent.example.com/.well-known/agent.json']
        >>> build_candidate_urls("https://agent.example.com/card.json", None)
        ['https://agent.example.com/card.json']
        >>> build_candidate_urls("https://agent.example.com/", "/x/card.json")
        ['https://agent.example.com/x/card.json']
        >>> build_candidate_urls("https://agent.example.com", "/../etc")
        Traceback (most recent call last):
            ...
        mcpgateway.services.a2a_card_import.CardPathError: Card path is not allowed
    """
    base = base_url.strip()
    if path:
        try:
            validate_a2a_card_path(path)
        except ValueError as exc:
            raise CardPathError("Card path is not allowed") from exc
        return [f"{base.rstrip('/')}/{path.lstrip('/')}"]
    if urlparse(base).path.lower().endswith(".json"):
        return [base]
    root = base.rstrip("/")
    return [f"{root}{CARD_PATH_V1}", f"{root}{CARD_PATH_LEGACY}"]


def _scheme_key(scheme: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Return the 1.0 oneof key and body of a security scheme.

    Args:
        scheme: A 1.0 ``SecurityScheme`` object.

    Returns:
        ``(key, body)`` for the single populated variant, or ``("", {})``.
    """
    for key, body in scheme.items():
        if key.endswith("SecurityScheme") and isinstance(body, dict):
            return key, body
    return "", {}


def _convert_legacy_scheme(scheme: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert a pre-1.0 flat security scheme to the 1.0 oneof shape.

    Args:
        scheme: A 0.3 ``SecurityScheme`` object keyed by ``type``.

    Returns:
        The 1.0 equivalent, or ``None`` for an unrecognised type.
    """
    scheme_type = str(scheme.get("type", "")).lower()
    if scheme_type == "http":
        return {"httpAuthSecurityScheme": {"scheme": scheme.get("scheme", "")}}
    if scheme_type == "apikey":
        return {"apiKeySecurityScheme": {"location": scheme.get("in", "header"), "name": scheme.get("name", "")}}
    if scheme_type == "oauth2":
        return {"oauth2SecurityScheme": {"flows": scheme.get("flows", {})}}
    if scheme_type == "openidconnect":
        return {"openIdConnectSecurityScheme": {"openIdConnectUrl": scheme.get("openIdConnectUrl", "")}}
    if scheme_type == "mutualtls":
        return {"mtlsSecurityScheme": {}}
    return None


def _convert_legacy_requirements(security: List[Dict[str, List[str]]]) -> List[Dict[str, Any]]:
    """Convert pre-1.0 ``security`` requirements to 1.0 ``securityRequirements``.

    Args:
        security: List of ``{scheme_name: [scopes]}`` objects.

    Returns:
        List of ``{"schemes": {scheme_name: StringList}}`` objects.
    """
    requirements = []
    for entry in security:
        schemes = {name: ({"list": scopes} if scopes else {}) for name, scopes in entry.items()}
        requirements.append({"schemes": schemes})
    return requirements


def _convert_legacy_skill(skill: Dict[str, Any]) -> Dict[str, Any]:
    """Convert the pre-1.0 ``security`` of one skill to 1.0 ``securityRequirements``.

    Args:
        skill: A 0.3 ``AgentSkill`` object.

    Returns:
        A copy of the skill in the 1.0 shape.
    """
    converted = {key: value for key, value in skill.items() if key != "security"}
    if skill.get("security"):
        converted["securityRequirements"] = _convert_legacy_requirements(skill["security"])
    return converted


def _normalize_legacy_card(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a pre-1.0 card to the 1.0 shape.

    Args:
        raw: Card as published by a 0.3 agent.

    Returns:
        The card in the 1.0 shape. Fields 1.0 does not define are dropped.
    """
    protocol_version = raw.get("protocolVersion") or "0.3"
    interfaces: List[Dict[str, Any]] = []
    if raw.get("url"):
        interfaces.append({"url": raw["url"], "protocolBinding": raw.get("preferredTransport") or _DEFAULT_PROTOCOL_BINDING, "protocolVersion": protocol_version})
    for extra in raw.get("additionalInterfaces") or []:
        if isinstance(extra, dict) and extra.get("url"):
            interfaces.append({"url": extra["url"], "protocolBinding": extra.get("transport") or _DEFAULT_PROTOCOL_BINDING, "protocolVersion": protocol_version})

    legacy_caps = raw.get("capabilities") or {}
    capabilities: Dict[str, Any] = {
        "streaming": bool(legacy_caps.get("streaming", False)),
        "pushNotifications": bool(legacy_caps.get("pushNotifications", False)),
        "extendedAgentCard": bool(raw.get("supportsAuthenticatedExtendedCard", False)),
    }
    if legacy_caps.get("extensions"):
        capabilities["extensions"] = legacy_caps["extensions"]

    card: Dict[str, Any] = {
        key: raw[key] for key in ("name", "description", "version", "provider", "documentationUrl", "iconUrl", "defaultInputModes", "defaultOutputModes", "signatures") if key in raw
    }
    if "skills" in raw:
        card["skills"] = [_convert_legacy_skill(skill) for skill in raw["skills"]]
    card["supportedInterfaces"] = interfaces
    card["capabilities"] = capabilities

    schemes = {}
    for name, scheme in (raw.get("securitySchemes") or {}).items():
        converted = _convert_legacy_scheme(scheme) if isinstance(scheme, dict) else None
        if converted:
            schemes[name] = converted
    if schemes:
        card["securitySchemes"] = schemes
    if schemes or raw.get("security"):
        card["securityRequirements"] = _convert_legacy_requirements(raw.get("security") or [])
    return card


def _is_dict_of_dicts(value: Any) -> bool:
    """Report whether ``value`` is absent or a mapping whose values are all mappings.

    Args:
        value: Candidate document fragment.

    Returns:
        True for ``None``, or a dict containing only dict values.
    """
    return value is None or (isinstance(value, dict) and all(isinstance(item, dict) for item in value.values()))


def _is_string_list(value: Any) -> bool:
    """Report whether ``value`` is absent or a list of strings.

    Args:
        value: Candidate document fragment.

    Returns:
        True for ``None``, or a list whose items are all strings.

    Examples:
        >>> _is_string_list(["read"]), _is_string_list(None), _is_string_list("read"), _is_string_list([1])
        (True, True, False, False)
    """
    return value is None or (isinstance(value, list) and all(isinstance(item, str) for item in value))


def _has_valid_capabilities(capabilities: Any) -> bool:
    """Report whether ``capabilities`` is absent, or a mapping whose feature flags are booleans.

    Args:
        capabilities: ``capabilities`` value of the card.

    Returns:
        True when the value maps onto the suggestion without a silent type coercion.

    Examples:
        >>> _has_valid_capabilities({"streaming": True}), _has_valid_capabilities({"streaming": "false"}), _has_valid_capabilities([])
        (True, False, True)
    """
    if not capabilities:
        return True
    if not isinstance(capabilities, dict):
        return False
    return all(capabilities.get(flag) is None or isinstance(capabilities[flag], bool) for flag in ("streaming", "pushNotifications"))


def _has_valid_requirements(requirements: Any, legacy: bool) -> bool:
    """Report whether security requirements have the shape the spec defines.

    Args:
        requirements: ``securityRequirements`` (1.0) or ``security`` (0.3) value.
        legacy: True for the 0.3 shape ``[{scheme: [scopes]}]``.

    Returns:
        True when absent or well formed.
    """
    if requirements is None:
        return True
    if not isinstance(requirements, list):
        return False
    for entry in requirements:
        if not isinstance(entry, dict):
            return False
        if legacy:
            if not all(isinstance(scopes, list) and _is_string_list(scopes) for scopes in entry.values()):
                return False
            continue
        schemes = entry.get("schemes")
        if not _is_dict_of_dicts(schemes) or not all(_is_string_list(scopes.get("list")) for scopes in (schemes or {}).values()):
            return False
    return True


def _has_valid_flows(scheme: Dict[str, Any]) -> bool:
    """Report whether the OAuth flows of a scheme, if any, are mappings with mapping scopes.

    Args:
        scheme: A 1.0 or 0.3 security scheme object.

    Returns:
        True when no OAuth flows are declared or they are well formed.
    """
    body = scheme
    for key, value in scheme.items():
        if key.endswith("SecurityScheme") and isinstance(value, dict):
            body = value
    flows = body.get("flows")
    if flows is None:
        return True
    return _is_dict_of_dicts(flows) and all(isinstance(flow.get("scopes"), dict) or flow.get("scopes") is None for flow in flows.values())


def _is_well_formed(raw: Dict[str, Any]) -> bool:
    """Report whether the nested card fields have the types normalization relies on.

    Args:
        raw: Card as fetched, already known to satisfy ``is_agent_card``.

    Returns:
        True when normalization and mapping can run without a type error.
    """
    if not _has_valid_capabilities(raw.get("capabilities")) or not isinstance(raw.get("additionalInterfaces") or [], list):
        return False
    if not _is_dict_of_dicts(raw.get("securitySchemes")) or not all(_has_valid_flows(scheme) for scheme in (raw.get("securitySchemes") or {}).values()):
        return False
    skills = raw.get("skills")
    if skills is not None and (not isinstance(skills, list) or not all(isinstance(skill, dict) for skill in skills)):
        return False
    skill_dicts = skills or []
    legacy = not isinstance(raw.get("supportedInterfaces"), list)
    skill_key = "security" if legacy else "securityRequirements"
    if not _has_valid_requirements(raw.get("security" if legacy else "securityRequirements"), legacy):
        return False
    return all(_has_valid_requirements(skill.get(skill_key), legacy) for skill in skill_dicts)


def is_agent_card(raw: Any) -> bool:
    """Report whether a parsed document looks like an A2A Agent Card.

    Args:
        raw: Parsed JSON document.

    Returns:
        True when the document is an object with a name and at least one endpoint.

    Examples:
        >>> is_agent_card({"name": "a", "supportedInterfaces": [{"url": "https://x"}]})
        True
        >>> is_agent_card({"name": "a", "url": "https://x"})
        True
        >>> is_agent_card({"name": "a"})
        False
        >>> is_agent_card([])
        False
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"].strip():
        return False
    interfaces = raw.get("supportedInterfaces")
    if isinstance(interfaces, list):
        return any(isinstance(item, dict) and item.get("url") for item in interfaces)
    return isinstance(raw.get("url"), str) and bool(raw["url"])


def normalize_card(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Return the card in the 1.0 shape and the detected card version.

    Args:
        raw: Card as fetched.

    Returns:
        ``(card, version)`` where version is ``"1.0"`` or ``"0.3"``.

    Examples:
        >>> card, version = normalize_card({"name": "a", "url": "https://x", "protocolVersion": "0.3.0", "supportsAuthenticatedExtendedCard": True})
        >>> version, card["supportedInterfaces"][0]["protocolVersion"], card["capabilities"]["extendedAgentCard"]
        ('0.3', '0.3.0', True)
        >>> normalize_card({"name": "a", "supportedInterfaces": [{"url": "https://x"}]})[1]
        '1.0'
    """
    if isinstance(raw.get("supportedInterfaces"), list):
        return raw, "1.0"
    return _normalize_legacy_card(raw), "0.3"


def _select_interface(card: Dict[str, Any]) -> Dict[str, Any]:
    """Pick the interface ContextForge will call, preferring JSONRPC.

    Args:
        card: Card in the 1.0 shape with at least one interface.

    Returns:
        The selected interface object.
    """
    interfaces = [item for item in card.get("supportedInterfaces", []) if isinstance(item, dict) and item.get("url")]
    for item in interfaces:
        if str(item.get("protocolBinding", _DEFAULT_PROTOCOL_BINDING)).upper() == _DEFAULT_PROTOCOL_BINDING:
            return item
    return interfaces[0]


def _suggest_auth(card: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Choose one ``A2AAgentCreate`` auth configuration from the declared security.

    Requirement objects are alternatives. The schemes inside one requirement apply together.
    ContextForge stores one ``auth_type``, so only a requirement with a single supported
    scheme is representable. The first such requirement wins and the others are reported.

    Args:
        card: Card in the 1.0 shape.

    Returns:
        ``(fields, warnings)``: auth fields for the suggestion, and notes on what was skipped.
    """
    schemes = card.get("securitySchemes") or {}
    warnings: List[str] = []
    chosen: Dict[str, Any] = {}
    for requirement in card.get("securityRequirements") or []:
        required = requirement.get("schemes") or {}
        names = ", ".join(f"'{name}'" for name in required)
        if len(required) > 1:
            warnings.append(f"Security schemes {names} are required together. ContextForge stores one auth type, so this requirement was not mapped.")
            continue
        for name, scopes in required.items():
            key, body = _scheme_key(schemes.get(name) or {})
            fields = _auth_fields(key, body, scopes)
            if fields and not chosen:
                chosen = fields
            elif fields:
                warnings.append(f"Security scheme '{name}' is an alternative that was not selected.")
            else:
                warnings.append(_unsupported_scheme_warning(name, key, body))
    return chosen, warnings


def _skill_auth_warnings(card: Dict[str, Any]) -> List[str]:
    """Warn when skills declare their own security requirements.

    ContextForge stores one auth configuration per agent, so a requirement that only a
    skill declares is not mapped and the agent would call that skill unauthenticated.

    Args:
        card: Card in the 1.0 shape.

    Returns:
        One warning naming up to three such skills, or an empty list.

    Examples:
        >>> _skill_auth_warnings({"skills": [{"id": "s1", "securityRequirements": [{"schemes": {"k": {}}}]}, {"id": "s2"}]})
        ["Skill 's1' declares its own security requirements. ContextForge stores one authentication configuration per agent, so configure authentication for it manually."]
        >>> _skill_auth_warnings({"skills": [{"id": "s2"}]})
        []
    """
    names = [str(skill.get("id") or skill.get("name") or "unnamed")[:60] for skill in card.get("skills") or [] if skill.get("securityRequirements")]
    if not names:
        return []
    listed = ", ".join(f"'{name}'" for name in names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    subject, own, pronoun = (f"Skill {listed} declares its", "own", "it") if len(names) == 1 else (f"Skills {listed} declare their", "own", "them")
    return [f"{subject} {own} security requirements. ContextForge stores one authentication configuration per agent, so configure authentication for {pronoun} manually."]


def _unsupported_scheme_warning(name: str, key: str, body: Dict[str, Any]) -> str:
    """Explain why a required scheme produced no auth suggestion.

    Authorization-code is named when it is the card's only OAuth flow, because A2A
    agents accept only ``client_credentials`` (#7592).

    Args:
        name: Security scheme name from the card.
        key: Oneof key such as ``oauth2SecurityScheme``.
        body: The scheme body.

    Returns:
        A warning that names an unsupported authorization_code flow, or a generic skip.

    Examples:
        >>> _unsupported_scheme_warning("s", "oauth2SecurityScheme", {"flows": {"authorizationCode": {}}})
        "Security scheme 's' only offers the authorization_code flow, which A2A agents do not support, and was ignored."
        >>> _unsupported_scheme_warning("s", "mtlsSecurityScheme", {})
        "Security scheme 's' is not supported and was ignored."
    """
    if key == "oauth2SecurityScheme":
        flows = body.get("flows") or {}
        if "clientCredentials" not in flows and "authorizationCode" in flows:
            return f"Security scheme '{name}' only offers the authorization_code flow, which A2A agents do not support, and was ignored."
    return f"Security scheme '{name}' is not supported and was ignored."


def _auth_fields(key: str, body: Dict[str, Any], scopes: Any) -> Dict[str, Any]:
    """Map one 1.0 security scheme to ``A2AAgentCreate`` auth fields.

    Args:
        key: Oneof key such as ``httpAuthSecurityScheme``.
        body: The scheme body.
        scopes: The ``StringList`` required by the requirement.

    Returns:
        Auth fields without credential values, or an empty dict when unsupported.
    """
    if key == "httpAuthSecurityScheme":
        auth_type = _AUTH_TYPE_BY_HTTP_SCHEME.get(str(body.get("scheme", "")).lower())
        return {"auth_type": auth_type} if auth_type else {}
    if key == "apiKeySecurityScheme" and body.get("name"):
        location = str(body.get("location", "header")).lower()
        if location == "query":
            return {"auth_type": "query_param", "auth_query_param_key": body["name"]}
        if location == "header":
            return {"auth_type": "authheaders", "auth_header_key": body["name"]}
        return {}
    if key == "oauth2SecurityScheme":
        flows = body.get("flows") or {}
        required_scopes = list(scopes.get("list") or []) if isinstance(scopes, dict) else []
        if "clientCredentials" in flows:
            flow = flows["clientCredentials"]
            return {"auth_type": "oauth", "oauth_config": {"grant_type": "client_credentials", "token_url": flow.get("tokenUrl"), "scopes": required_scopes}}
        return {}
    if key == "openIdConnectSecurityScheme" and body.get("openIdConnectUrl"):
        required_scopes = list(scopes.get("list") or []) if isinstance(scopes, dict) else []
        return {
            "auth_type": "oauth",
            "oauth_config": {
                "grant_type": "client_credentials",
                "discovery": {
                    "grant_type": "client_credentials",
                    "openIdConnectUrl": body["openIdConnectUrl"],
                },
                "scopes": required_scopes,
            },
        }
    return {}


def _oauth_host_warnings(fields: Dict[str, Any], endpoint_url: str) -> List[str]:
    """Warn when an OAuth URL from the card leaves the agent host or does not use TLS.

    A card is untrusted input. The client secret a user later enters goes to these URLs.

    Args:
        fields: Suggested auth fields.
        endpoint_url: The selected agent endpoint.

    Returns:
        One warning per OAuth URL on a foreign host, and one per OAuth URL that is not ``https``.

    Examples:
        >>> cfg = {"oauth_config": {"token_url": "http://a.example.com/t"}}
        >>> _oauth_host_warnings(cfg, "https://a.example.com/rpc")
        ["The card's OAuth token_url uses 'http', not https. Verify it before entering a client secret."]
    """
    agent_host = urlparse(endpoint_url).hostname
    warnings = []
    cfg = fields.get("oauth_config") or {}
    urls: Dict[str, Any] = {key: cfg.get(key) for key in ("authorization_url", "token_url")}
    discovery = cfg.get("discovery")
    if isinstance(discovery, dict):
        urls["openIdConnectUrl"] = discovery.get("openIdConnectUrl")
    for key, url in urls.items():
        parsed = urlparse(url) if isinstance(url, str) else None
        if not parsed or not parsed.hostname:
            continue
        if parsed.hostname != agent_host:
            warnings.append(f"The card's OAuth {key} points to '{parsed.hostname}', which differs from the agent host. Verify it before entering a client secret.")
        if parsed.scheme != "https":
            warnings.append(f"The card's OAuth {key} uses '{parsed.scheme}', not https. Verify it before entering a client secret.")
    return warnings


def suggest_agent_fields(card: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Map a 1.0 card onto ``A2AAgentCreate`` fields.

    This is the import counterpart of ``A2AAgentService._build_v1_agent_card``. The
    round-trip test in ``tests/unit/mcpgateway/services/test_a2a_card_import.py`` pins
    the two together. Credential values, team, visibility and tags are never produced.

    Args:
        card: Card in the 1.0 shape with at least one interface.

    Returns:
        ``(fields, warnings)``.

    Examples:
        >>> fields, _ = suggest_agent_fields({"name": "a", "version": "2", "supportedInterfaces": [{"url": "https://x/rpc", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]})
        >>> fields["endpoint_url"], fields["protocol_version"], fields["version"]
        ('https://x/rpc', '1.0', '2')
    """
    interface = _select_interface(card)
    warnings: List[str] = []
    if str(interface.get("protocolBinding", _DEFAULT_PROTOCOL_BINDING)).upper() != _DEFAULT_PROTOCOL_BINDING:
        warnings.append(f"No JSONRPC interface is declared. ContextForge calls agents over JSONRPC, but the selected interface uses {interface.get('protocolBinding')}.")

    card_caps = card.get("capabilities") or {}
    capabilities: Dict[str, Any] = {
        "streaming": bool(card_caps.get("streaming", False)),
        "pushNotifications": bool(card_caps.get("pushNotifications", False)),
        "skills": card.get("skills") or [],
    }
    if card_caps.get("extensions"):
        capabilities["extensions"] = card_caps["extensions"]
    for key in ("defaultInputModes", "defaultOutputModes"):
        if card.get(key):
            capabilities[key] = card[key]

    fields: Dict[str, Any] = {
        "name": card["name"],
        "description": card.get("description") or None,
        "endpoint_url": interface["url"],
        "protocol_version": str(interface.get("protocolVersion") or "1.0"),
        "version": str(card["version"]) if card.get("version") else None,
        "capabilities": capabilities,
    }
    auth_fields, auth_warnings = _suggest_auth(card)
    fields.update(auth_fields)
    warnings.extend(auth_warnings)
    warnings.extend(_skill_auth_warnings(card))
    warnings.extend(_oauth_host_warnings(auth_fields, interface["url"]))
    return {key: value for key, value in fields.items() if value is not None}, warnings


def _not_found() -> A2AFetchCardResponse:
    """Build the response for a reachable host that serves no Agent Card.

    Returns:
        A response with outcome ``no_card`` and a fixed reason.
    """
    return A2AFetchCardResponse(found=False, outcome="no_card", reason=_NOT_FOUND_REASON)


def _unreachable() -> A2AFetchCardResponse:
    """Build the response for a blocked address or a failed connection.

    Both causes share this response, so the route cannot probe which hosts the gateway reaches.

    Returns:
        A response with outcome ``unreachable`` and a fixed reason.
    """
    return A2AFetchCardResponse(found=False, outcome="unreachable", reason=_UNREACHABLE_REASON)


def _auth_required(challenge: Optional[str]) -> A2AFetchCardResponse:
    """Build the response for a card endpoint that answered 401 or 403.

    Args:
        challenge: Value of the ``WWW-Authenticate`` header, if any.

    Returns:
        A response with outcome ``auth_required`` and the challenge scheme name.
    """
    return A2AFetchCardResponse(found=False, outcome="auth_required", reason=_AUTH_REQUIRED_REASON, auth_scheme=_challenge_scheme(challenge))


def _challenge_scheme(challenge: Optional[str]) -> Optional[str]:
    """Extract the scheme name from a ``WWW-Authenticate`` value.

    Args:
        challenge: Raw header value.

    Returns:
        The scheme token, or ``None`` when the header is absent or malformed.
    """
    parts = (challenge or "").split(None, 1)
    return parts[0] if parts and _AUTH_SCHEME_RE.match(parts[0]) else None


async def _read_body(client: Any, url: str, target: Any, request_headers: Dict[str, str], method: str = "GET", body: Optional[bytes] = None) -> CardResponse:
    """Stream one response and parse it, bounding the raw (undecoded) bytes read.

    Args:
        client: Isolated HTTP client.
        url: Candidate card URL, for logging.
        target: Pinned target from the outbound policy.
        request_headers: Headers to send.
        method: HTTP method.
        body: Optional request body.

    Returns:
        A ``CardResponse`` as described by ``_get_json``.
    """
    async with target.stream_async(client, method, target.validated_url, headers=request_headers, content=body) as response:
        if response.status_code == 304:
            return CardResponse(304, etag=response.headers.get("etag"), max_age=parse_max_age(response.headers.get("cache-control")))
        if response.status_code != 200:
            return CardResponse(response.status_code, challenge=response.headers.get("www-authenticate"))
        if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            logger.warning("A2A card from %s is content-encoded and was discarded", sanitize_url_for_logging(url))
            return CardResponse(200)
        received = bytearray()
        async for chunk in response.aiter_raw():
            received.extend(chunk)
            if len(received) > MAX_CARD_BYTES:
                logger.warning("A2A card from %s exceeds %d bytes", sanitize_url_for_logging(url), MAX_CARD_BYTES)
                return CardResponse(200)
    return CardResponse(200, orjson.loads(bytes(received)), etag=response.headers.get("etag"), max_age=parse_max_age(response.headers.get("cache-control")))


async def _get_json(url: str, headers: Optional[Dict[str, str]], payload: Optional[Dict[str, Any]] = None, if_none_match: Optional[str] = None) -> CardResponse:
    """GET one URL, or POST a JSON payload to it, under the outbound policy and parse a size-capped JSON body.

    The request asks for an identity encoding and discards a content-encoded response, so
    a small compressed body cannot expand past the size cap. DNS resolution and the read share one deadline.

    Args:
        url: Candidate card URL.
        headers: Optional caller headers, sent only to this URL's pinned host.
        payload: Optional JSON body. The request is a POST when given.
        if_none_match: Optional stored ETag, sent as ``If-None-Match`` so an unchanged card answers 304.

    Returns:
        A ``CardResponse``. ``status`` is ``None`` when the request was blocked or failed;
        ``document`` is ``None`` unless the response was a 200 JSON body; ``challenge`` is the
        ``WWW-Authenticate`` value of a non-200 response; ``etag`` and ``max_age`` come from the
        ``ETag`` and ``Cache-Control`` headers of a card response.
    """
    try:
        async with asyncio.timeout(float(settings.federation_timeout)):
            try:
                target = await resolve_pinned_target(url, "A2A card URL")
            except ValueError as exc:
                logger.warning("A2A card URL rejected by outbound policy: %s (%s)", sanitize_url_for_logging(url), SecurityValidator.sanitize_log_message(str(exc)))
                return CardResponse(None)
            conditional = {"If-None-Match": if_none_match} if if_none_match else {}
            base_headers = {"Accept": "application/json", "Accept-Encoding": "identity", **({"Content-Type": "application/json"} if payload is not None else {}), **(headers or {}), **conditional}
            request_headers = target.apply_headers(base_headers)
            async with get_isolated_http_client(follow_redirects=False, timeout=float(settings.federation_timeout)) as client:
                if payload is None:
                    return await _read_body(client, url, target, request_headers)
                return await _read_body(client, url, target, request_headers, "POST", orjson.dumps(payload))
    except orjson.JSONDecodeError:
        return CardResponse(200)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("A2A card fetch failed for %s: %s", sanitize_url_for_logging(url), SecurityValidator.sanitize_log_message(type(exc).__name__))
        return CardResponse(None)


def _build_found_response(url: str, document: Dict[str, Any], etag: Optional[str] = None, max_age: Optional[int] = None) -> Optional[A2AFetchCardResponse]:
    """Normalize and map a fetched document.

    Args:
        url: URL the document came from.
        document: Parsed document that satisfies ``is_agent_card``.
        etag: ``ETag`` the agent returned with the card.
        max_age: ``Cache-Control`` max-age in seconds the agent returned with the card.

    Returns:
        The ``found`` response, or ``None`` when the document is malformed.
    """
    if not _is_well_formed(document):
        return None
    try:
        card, version = normalize_card(document)
        fields, warnings = suggest_agent_fields(card)
    except (AttributeError, TypeError, KeyError, ValueError):
        logger.warning("A2A card from %s is malformed", sanitize_url_for_logging(url))
        return None
    return A2AFetchCardResponse(
        found=True,
        outcome="found",
        source_url=url,
        detected_version=version,
        card=card,
        raw_card=None if card is document else document,
        suggested_agent=fields,
        warnings=warnings,
        etag=etag,
        max_age=max_age,
    )


def apply_extended_result(found: A2AFetchCardResponse, result: "ExtendedCardResult") -> None:
    """Set the extended card fields of ``found`` from an extended card attempt.

    Args:
        found: Response for the public card. A ``not_modified`` response has no public card, so it gets no added field paths.
        result: Outcome of the extended card request.
    """
    found.extended_outcome = result.outcome
    if result.card is not None:
        found.extended_card = result.card
        found.extended_raw_card = None if result.card is result.document else result.document
        found.extended_etag = result.etag
        found.extended_max_age = result.max_age
        if found.card:
            found.extended_additions = extended_card_additions(found.card, result.card)


async def fetch_stored_extended_card(document: Dict[str, Any], source_url: str, headers: Optional[Dict[str, str]]) -> Optional["ExtendedCardResult"]:
    """Fetch the extended card for a stored public card, for example after a 304 answer.

    Args:
        document: Stored public card, as fetched.
        source_url: URL the public card came from.
        headers: Credential headers for the card URL.

    Returns:
        The extended card result, or ``None`` when there are no credentials or the card declares no extended card.
    """
    if not headers:
        return None
    try:
        card, _ = normalize_card(document)
    except (AttributeError, TypeError, KeyError, ValueError):
        return None
    if not declares_extended_card(card):
        return None
    return await fetch_extended_card(card, source_url, headers)


async def _with_extended_card(found: A2AFetchCardResponse, headers: Optional[Dict[str, str]]) -> A2AFetchCardResponse:
    """Add the extended card to a found response when the card declares one and credentials exist.

    Args:
        found: The ``found`` response for the public card.
        headers: Credential headers the caller supplied.

    Returns:
        The response, with the extended outcome, card, and added field paths set when an attempt was made.
        The extended request has its own deadline, so a slow extended card never discards the found public card.
    """
    if not headers or not found.card or not declares_extended_card(found.card):
        return found
    apply_extended_result(found, await fetch_extended_card(found.card, str(found.source_url), headers))
    return found


async def fetch_agent_card(base_url: str, path: Optional[str], headers: Optional[Dict[str, str]], if_none_match: Optional[str] = None) -> A2AFetchCardResponse:
    """Fetch, validate and normalize an Agent Card from an unregistered endpoint.

    Tries each candidate URL in order. Any answer other than a card moves to the next
    candidate, except a 401 or 403, which stops with ``auth_required`` so the caller can
    retry with credentials, and a blocked or failed request, which stops with ``unreachable``.
    The whole search, including DNS resolution of every candidate, shares one ``FEDERATION_TIMEOUT``
    deadline, and exceeding it also yields ``unreachable``.

    Args:
        base_url: Endpoint or direct card URL.
        path: Optional explicit card path.
        headers: Optional headers, for example credentials for an authenticated card.
        if_none_match: Optional stored ETag. A 304 answer returns outcome ``not_modified``.

    Returns:
        The normalized card with a suggested agent mapping, or a response naming why no card was returned.
    """
    found: Optional[A2AFetchCardResponse] = None
    try:
        async with asyncio.timeout(float(settings.federation_timeout)):
            for url in build_candidate_urls(base_url, path):
                fetched = await (_get_json(url, headers, if_none_match=if_none_match) if if_none_match else _get_json(url, headers))
                if fetched.status is None:
                    return _unreachable()
                if fetched.status == 304 and if_none_match:
                    return A2AFetchCardResponse(found=False, outcome="not_modified", source_url=url, etag=fetched.etag or if_none_match, max_age=fetched.max_age)
                if fetched.status in (401, 403):
                    return _auth_required(fetched.challenge)
                document = fetched.document
                if document is None or not is_agent_card(document):
                    continue
                found = _build_found_response(url, document, fetched.etag, fetched.max_age)
                if found:
                    break
    except TimeoutError:
        logger.warning("A2A card search for %s exceeded the total deadline", sanitize_url_for_logging(base_url))
        return _unreachable()
    if found is None:
        return _not_found()
    return await _with_extended_card(found, headers)


def same_origin(url: AnyHttpUrl, other: Optional[str]) -> bool:
    """Return whether a normalized URL and another URL share scheme, host, and port.

    Both URLs go through the same WHATWG parser the card fetch uses, so a URL
    that the fetch resolves to another host never matches.

    Args:
        url: Normalized URL that the card fetch uses.
        other: Second URL, or ``None``.

    Returns:
        ``True`` when both URLs have the same origin.

    Examples:
        >>> same_origin(AnyHttpUrl("https://a.example.com/card"), "https://a.example.com:443/rpc")
        True
        >>> same_origin(AnyHttpUrl("https://a.example.com"), "https://b.example.com")
        False
        >>> same_origin(AnyHttpUrl("https://a.example.com"), None)
        False
        >>> same_origin(AnyHttpUrl("https://evil.example\\\\@a.example.com/card"), "https://a.example.com/rpc")
        False
    """
    if not other:
        return False
    try:
        endpoint = TypeAdapter(AnyHttpUrl).validate_python(other)
    except ValidationError:
        return False
    return (url.scheme, url.host, url.port) == (endpoint.scheme, endpoint.host, endpoint.port)


class ExtendedCardResult(NamedTuple):
    """Outcome of fetching the authenticated extended Agent Card."""

    outcome: str
    document: Optional[Dict[str, Any]] = None
    card: Optional[Dict[str, Any]] = None
    etag: Optional[str] = None
    max_age: Optional[int] = None


def declares_extended_card(card: Dict[str, Any]) -> bool:
    """Return whether a normalized card declares an authenticated extended card.

    Args:
        card: Card in the 1.0 shape.

    Returns:
        ``True`` when ``capabilities.extendedAgentCard`` is true.

    Examples:
        >>> declares_extended_card({"capabilities": {"extendedAgentCard": True}})
        True
        >>> declares_extended_card({"capabilities": {}})
        False
    """
    capabilities = card.get("capabilities")
    return isinstance(capabilities, dict) and capabilities.get("extendedAgentCard") is True


def extended_card_additions(public: Dict[str, Any], extended: Dict[str, Any], prefix: str = "") -> List[str]:
    """List the dotted field paths where the extended card adds to or changes the public card.

    Nested objects are compared key by key. Lists and scalars are compared whole.

    Args:
        public: Normalized public card.
        extended: Normalized extended card.
        prefix: Path prefix for nested calls.

    Returns:
        Sorted dotted paths that exist only in the extended card or hold a different value.

    Examples:
        >>> extended_card_additions({"name": "a", "skills": [1]}, {"name": "a", "skills": [1, 2], "provider": {"organization": "x"}})
        ['provider', 'skills']
        >>> extended_card_additions({"capabilities": {"streaming": True}}, {"capabilities": {"streaming": True, "extensions": []}})
        ['capabilities.extensions']
    """
    paths: List[str] = []
    for key, value in extended.items():
        path = f"{prefix}{key}"
        if key not in public:
            paths.append(path)
        elif isinstance(value, dict) and isinstance(public[key], dict):
            paths.extend(extended_card_additions(public[key], value, f"{path}."))
        elif value != public[key]:
            paths.append(path)
    return sorted(paths)


def same_json(first: Any, second: Any) -> bool:
    """Return whether two JSON values are equal, without treating ``true`` as ``1``.

    Args:
        first: First JSON value.
        second: Second JSON value.

    Returns:
        ``True`` when both serialize to the same JSON.

    Examples:
        >>> same_json({"a": [1, 2]}, {"a": [1, 2]})
        True
        >>> same_json(True, 1)
        False
    """
    return json.dumps(first, sort_keys=True, separators=(",", ":")) == json.dumps(second, sort_keys=True, separators=(",", ":"))


def changed_card_paths(previous: Dict[str, Any], current: Dict[str, Any], prefix: str = "") -> List[str]:
    """List the dotted paths where two cards differ, including keys that one card lacks.

    Nested objects are compared key by key, as ``extended_card_additions`` does. Lists and
    scalars are compared whole. ``true`` and ``1`` count as different values.

    Args:
        previous: Card before the change.
        current: Card after the change.
        prefix: Path prefix for nested calls.

    Returns:
        Sorted dotted paths that exist in only one card or hold a different value.

    Examples:
        >>> changed_card_paths({"capabilities": {"streaming": True, "extensions": []}}, {"capabilities": {"streaming": False, "extensions": []}})
        ['capabilities.streaming']
        >>> changed_card_paths({"name": "a", "version": "1"}, {"name": "a", "iconUrl": "x"})
        ['iconUrl', 'version']
        >>> changed_card_paths({"flag": True}, {"flag": 1})
        ['flag']
    """
    paths: List[str] = []
    for key in set(previous) | set(current):
        path = f"{prefix}{key}"
        if key not in previous or key not in current:
            paths.append(path)
        elif isinstance(previous[key], dict) and isinstance(current[key], dict):
            paths.extend(changed_card_paths(previous[key], current[key], f"{path}."))
        elif not same_json(previous[key], current[key]):
            paths.append(path)
    return sorted(paths)


async def fetch_extended_card(card: Dict[str, Any], source_url: str, headers: Optional[Dict[str, str]]) -> ExtendedCardResult:
    """Fetch the authenticated extended card through the agent's JSON-RPC interface.

    Only the JSON-RPC binding is supported, because it is the binding ContextForge invokes.
    The headers go to the interface only when it shares an origin with the card URL they were meant for,
    so a card cannot redirect a credential to another host.

    Args:
        card: Normalized public card that declares ``capabilities.extendedAgentCard``.
        source_url: URL the public card came from.
        headers: Credential headers the caller supplied for the card URL.

    Returns:
        An ``ExtendedCardResult`` whose ``outcome`` is ``found``, ``auth_rejected`` or ``unavailable``.
    """
    try:
        interface = _select_interface(card)
        source = TypeAdapter(AnyHttpUrl).validate_python(source_url)
    except (IndexError, ValidationError):
        return ExtendedCardResult("unavailable")
    if str(interface.get("protocolBinding", _DEFAULT_PROTOCOL_BINDING)).upper() != _DEFAULT_PROTOCOL_BINDING:
        return ExtendedCardResult("unavailable")
    if headers and not same_origin(source, str(interface["url"])):
        return ExtendedCardResult("unavailable")
    legacy = str(interface.get("protocolVersion", "1.0")).startswith("0.")
    payload = {"jsonrpc": "2.0", "id": "1", "method": "agent/getAuthenticatedExtendedCard" if legacy else "GetExtendedAgentCard", "params": {}}
    fetched = await _get_json(str(interface["url"]), headers, payload)
    if fetched.status in (401, 403):
        return ExtendedCardResult("auth_rejected")
    result = fetched.document.get("result") if isinstance(fetched.document, dict) else None
    if fetched.status != 200 or not is_agent_card(result):
        return ExtendedCardResult("unavailable")
    try:
        normalized, _ = normalize_card(result)
    except (AttributeError, TypeError, KeyError, ValueError):
        return ExtendedCardResult("unavailable")
    return ExtendedCardResult("found", result, normalized, fetched.etag, fetched.max_age)
