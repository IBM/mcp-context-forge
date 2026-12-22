# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_config.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Test the configuration module.
Author: Mihai Criveti
"""

# Standard
import logging
import os
from pathlib import Path
from typing import NamedTuple
from unittest.mock import MagicMock, patch

# Third-Party
from pydantic import SecretStr, ValidationError

# Third-party
import pytest

# First-Party
from mcpgateway.config import (
    get_settings,
    Settings,
)
from mcpgateway.schemas import GatewayCreate, GatewayUpdate


@pytest.mark.parametrize("configured, expected", [(None, True), ("true", True), ("false", False)])
def test_admin_ui_deprecation_notice_flag(monkeypatch, configured, expected):
    """Enable the notice by default and respect environment overrides."""
    monkeypatch.delenv("MCPGATEWAY_UI_DEPRECATION_NOTICE_ENABLED", raising=False)
    if configured is not None:
        monkeypatch.setenv("MCPGATEWAY_UI_DEPRECATION_NOTICE_ENABLED", configured)
    configured_settings = Settings(_env_file=None)
    assert configured_settings.mcpgateway_ui_deprecation_notice_enabled is expected


def test_root_policy_configuration_validation():
    with pytest.raises(ValidationError):
        Settings(root_allow_file_scheme=True, root_allowed_file_prefixes=[], _env_file=None)
    with pytest.raises(ValidationError):
        Settings(root_allowed_schemes=["file"], _env_file=None)
    with pytest.raises(ValidationError):
        Settings(root_allowed_file_prefixes=["/workspace/../secret"], _env_file=None)

    settings = Settings(root_allowed_schemes=["HTTPS"], _env_file=None)
    assert settings.root_allowed_schemes == ["https"]


# --------------------------------------------------------------------------- #
#                          Settings field parsers                             #
# --------------------------------------------------------------------------- #
def test_parse_allowed_origins_json_and_csv():
    """Validator should accept JSON array *or* comma-separated string."""
    s_json = Settings(allowed_origins='["https://a.com", "https://b.com"]', environment="development", _env_file=None)
    assert s_json.allowed_origins == {"https://a.com", "https://b.com"}

    s_csv = Settings(allowed_origins="https://x.com , https://y.com", environment="development", _env_file=None)
    assert s_csv.allowed_origins == {"https://x.com", "https://y.com"}


@pytest.mark.parametrize("threshold", [0, 600, 3600])
def test_oauth_token_refresh_threshold_accepts_bounds(threshold):
    """Operators can configure a bounded token retrieval refresh window."""
    settings = Settings(oauth_token_refresh_threshold_seconds=threshold, environment="development", _env_file=None)
    assert settings.oauth_token_refresh_threshold_seconds == threshold


@pytest.mark.parametrize("threshold", [-1, 3601])
def test_oauth_token_refresh_threshold_rejects_outside_bounds(threshold):
    """Invalid refresh windows fail configuration validation."""
    with pytest.raises(ValidationError):
        Settings(oauth_token_refresh_threshold_seconds=threshold, environment="development", _env_file=None)


def test_oauth_redirect_allowed_origin_accepts_exact_https_origin():
    """OAuth redirect allowlist accepts one exact HTTPS origin."""
    settings = Settings(oauth_redirect_allowed_origin="https://a.com:8443", environment="development", _env_file=None)
    assert settings.oauth_redirect_allowed_origin == "https://a.com:8443"


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "http://app.example.com",
        "https://user@app.example.com",
        "https://app.example.com/path",
        "https://app.example.com?query=value",
        "https://app.example.com\\path",
        "https://[::1",
    ],
)
def test_oauth_redirect_allowed_origin_rejects_non_origins(origin):
    """OAuth redirect allowlist rejects unsafe or non-origin entries."""
    with pytest.raises(ValueError, match="OAuth redirect"):
        Settings(oauth_redirect_allowed_origin=origin, environment="development", _env_file=None)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://user:password@ui.example.com", "credentials"),  # pragma: allowlist secret
        ("https://ui.example.com/app?tenant=one", "query string"),
        ("https://ui.example.com/app#fragment", "fragment"),
    ],
)
def test_ui_base_url_rejects_unsafe_components(url, message):
    """Frontend base URL must not carry credentials or URL suffix state."""
    with pytest.raises(ValueError, match=message):
        Settings(ui_base_url=url, environment="development", _env_file=None)


def test_ui_base_url_allows_path_prefix():
    """Frontend base URL may include a deployment path prefix."""
    configured = Settings(ui_base_url="https://ui.example.com/contextforge", environment="development", _env_file=None)
    assert str(configured.ui_base_url) == "https://ui.example.com/contextforge"


@pytest.mark.parametrize(
    "suffix, expected",
    [
        ("/app", "/"),
        ("/app/", "/"),
        ("/contextforge/app/", "/contextforge"),
        ("/app/app", "/app"),
        ("/app/app/", "/app"),
        ("/contextforge/app/app", "/contextforge/app"),
        ("/contextforge/app/app/app/", "/contextforge/app/app"),
    ],
)
def test_ui_base_url_removes_only_frontend_mount(caplog, suffix, expected):
    """Full frontend roots retain deployment path segments named app."""
    caplog.set_level(logging.WARNING, logger="mcpgateway.config")
    configured = Settings(ui_base_url=f"https://ui.example.com{suffix}", environment="development", _env_file=None)
    assert str(configured.ui_base_url) == f"https://ui.example.com{expected}"
    assert "removing the trailing /app" in caplog.text


def test_ui_base_url_preserves_similar_path():
    """Deployment prefixes that merely contain app remain unchanged."""
    configured = Settings(ui_base_url="https://ui.example.com/myapp", environment="development", _env_file=None)
    assert str(configured.ui_base_url) == "https://ui.example.com/myapp"


def test_ui_base_url_treats_blank_string_as_unset():
    """Blank environment override preserves gateway UI fallback behavior."""
    configured = Settings(ui_base_url="", environment="development", _env_file=None)
    assert configured.ui_base_url is None


@pytest.mark.parametrize(
    ("admin_api_enabled", "expected_password_route"),
    [
        (True, "legacy /admin routes"),
        (False, "frontend /app/forgot-password and /app/reset-password/{token} routes"),
    ],
)
def test_smtp_without_ui_base_url_warns_about_frontend_routes(caplog, admin_api_enabled, expected_password_route):
    """SMTP fallback warning describes active invitation and password routes."""
    caplog.set_level(logging.WARNING, logger="mcpgateway.config")

    Settings(smtp_enabled=True, ui_base_url=None, mcpgateway_admin_api_enabled=admin_api_enabled, environment="development", _env_file=None)

    warnings = [record.getMessage() for record in caplog.records]
    assert any("SMTP_ENABLED=true while UI_BASE_URL is unset" in message for message in warnings)
    assert any("/app/accept-invitation/{token}" in message for message in warnings)
    assert any(expected_password_route in message for message in warnings)


@pytest.mark.parametrize(
    "overrides",
    [
        {"smtp_enabled": False, "ui_base_url": None},
        {"smtp_enabled": True, "ui_base_url": "https://ui.example.com/contextforge"},
    ],
)
def test_frontend_route_warning_only_for_smtp_fallback(caplog, overrides):
    """Configured UI links and disabled SMTP do not produce fallback warnings."""
    caplog.set_level(logging.WARNING, logger="mcpgateway.config")

    Settings(environment="development", _env_file=None, **overrides)

    assert not any("SMTP_ENABLED=true while UI_BASE_URL is unset" in record.getMessage() for record in caplog.records)


# --------------------------------------------------------------------------- #
#                         SSO field validators                            #
# --------------------------------------------------------------------------- #
def test_parse_sso_entra_admin_groups_json_and_csv():
    """sso_entra_admin_groups should accept JSON array or comma-separated string."""
    # Test JSON format
    s_json = Settings(sso_entra_admin_groups='["admin", "superadmin"]', environment="development", _env_file=None)
    assert s_json.sso_entra_admin_groups == ["admin", "superadmin"]


def test_ratelimiter_redis_url_defaults():
    """Test rate limiter Redis config defaults to None."""
    s = Settings(environment="development", _env_file=None)
    assert s.ratelimiter_redis_url is None
    assert s.ratelimiter_redis_max_connections == 50
    assert s.ratelimiter_redis_socket_timeout == 2.0


def test_csrf_cookie_name_default_matches_env_example():
    """CSRF_COOKIE_NAME in .env.example must equal config.py's csrf_cookie_name default.

    Operators who copy .env.example (documented first step in README) must get
    the same cookie name CSRFMiddleware and the Admin UI JS already hardcode
    (`mcpgateway_csrf_token`). A stale .env.example value silently breaks CSRF
    validation for every real deployment even though code defaults are correct
    (see #5739).
    """
    import re

    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }

    repo_root = os.path.join(os.path.dirname(__file__), "..", "..", "..")
    env_example_path = os.path.normpath(os.path.join(repo_root, ".env.example"))

    assert os.path.exists(env_example_path), f".env.example not found at {env_example_path}"

    with open(env_example_path, encoding="utf-8") as f:
        content = f.read()

    match = re.search(r"^CSRF_COOKIE_NAME=(.+)$", content, re.MULTILINE)
    assert match, "CSRF_COOKIE_NAME not found in .env.example"
    env_example_value = match.group(1).strip()

    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert env_example_value == s.csrf_cookie_name, f".env.example CSRF_COOKIE_NAME={env_example_value!r} does not match config.py default={s.csrf_cookie_name!r}"
        assert s.ratelimiter_redis_socket_connect_timeout == 2.0


def test_admin_csrf_cookie_name_matches_config_default():
    """ADMIN_CSRF_COOKIE_NAME in admin.py must equal config.py's csrf_cookie_name default.

    admin.py reads and writes the CSRF cookie via a module-level constant
    instead of settings.csrf_cookie_name, so it does not track operator
    overrides of CSRF_COOKIE_NAME -- it only happens to work today because the
    constant and the settings default are both "mcpgateway_csrf_token". This
    pins that coincidence so any future drift between them (the exact class of
    bug behind #5739 and #4712) fails a test instead of silently breaking the
    admin CSRF flow.
    """
    # First-Party
    from mcpgateway import admin

    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }

    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert admin.ADMIN_CSRF_COOKIE_NAME == s.csrf_cookie_name, f"admin.ADMIN_CSRF_COOKIE_NAME={admin.ADMIN_CSRF_COOKIE_NAME!r} does not match config.py default={s.csrf_cookie_name!r}"


def test_oauth_router_csrf_cookie_name_matches_config_default():
    """ADMIN_CSRF_COOKIE_NAME in routers/oauth_router.py must equal config.py's csrf_cookie_name default.

    oauth_router.py independently duplicates the same constant as admin.py
    (see test_admin_csrf_cookie_name_matches_config_default) rather than
    reading settings.csrf_cookie_name. Both copies must stay pinned to the
    settings default to avoid the class of drift that produced #5739 and
    #4712.
    """
    # First-Party
    from mcpgateway.routers import oauth_router

    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }

    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert oauth_router.ADMIN_CSRF_COOKIE_NAME == s.csrf_cookie_name, (
            f"oauth_router.ADMIN_CSRF_COOKIE_NAME={oauth_router.ADMIN_CSRF_COOKIE_NAME!r} does not match config.py default={s.csrf_cookie_name!r}"
        )


def test_admin_csrf_header_name_matches_config_default():
    """ADMIN_CSRF_HEADER_NAME in admin.py must equal config.py's csrf_token_name default.

    ``enforce_admin_csrf`` reads the submitted token via this module-level
    constant rather than settings.csrf_token_name, so it does not track
    operator overrides of CSRF_TOKEN_NAME -- the symmetrical gap to the cookie
    constants pinned above. Compared case-insensitively because HTTP header
    names are case-insensitive (RFC 7230) and the constant is deliberately
    lowercased for ``request.headers.get``.
    """
    # First-Party
    from mcpgateway import admin

    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }

    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert admin.ADMIN_CSRF_HEADER_NAME.casefold() == s.csrf_token_name.casefold(), (
            f"admin.ADMIN_CSRF_HEADER_NAME={admin.ADMIN_CSRF_HEADER_NAME!r} does not match config.py default={s.csrf_token_name!r}"
        )


def test_oauth_router_csrf_header_name_matches_config_default():
    """ADMIN_CSRF_HEADER_NAME in routers/oauth_router.py must equal config.py's csrf_token_name default.

    oauth_router.py duplicates the constant independently of admin.py (see
    test_admin_csrf_header_name_matches_config_default). Both copies must stay
    pinned to the settings default. Case-insensitive for the same reason.
    """
    # First-Party
    from mcpgateway.routers import oauth_router

    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }

    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert oauth_router.ADMIN_CSRF_HEADER_NAME.casefold() == s.csrf_token_name.casefold(), (
            f"oauth_router.ADMIN_CSRF_HEADER_NAME={oauth_router.ADMIN_CSRF_HEADER_NAME!r} does not match config.py default={s.csrf_token_name!r}"
        )


def _csrf_warnings(caplog):
    """Collect CSRF configuration warnings emitted during Settings construction.

    Args:
        caplog: pytest caplog fixture.

    Returns:
        List of formatted warning messages mentioning the CSRF name mismatch.
    """
    return [rec.getMessage() for rec in caplog.records if "CSRF CONFIGURATION WARNING" in rec.getMessage()]


def test_csrf_name_override_warns_at_startup(caplog):
    """Overriding CSRF_COOKIE_NAME/CSRF_TOKEN_NAME must warn loudly at startup.

    Both settings govern CSRFMiddleware only; the Admin UI JS and the per-route
    CSRF dependencies hardcode the defaults. An override desynchronizes them,
    which shows up as intermittent 403 CSRF_TOKEN_INVALID on non-/admin browser
    writes rather than an obvious failure. Fail loudly at boot instead.
    """
    caplog.set_level("WARNING", logger="mcpgateway.config")

    Settings(csrf_cookie_name="csrf_token", csrf_token_name="X-Probe-Csrf", environment="development", _env_file=None)

    warnings = _csrf_warnings(caplog)
    assert any("CSRF_COOKIE_NAME" in msg and "csrf_token" in msg for msg in warnings), warnings
    assert any("CSRF_TOKEN_NAME" in msg and "X-Probe-Csrf" in msg for msg in warnings), warnings


def test_csrf_default_names_do_not_warn(caplog):
    """The default (and only supported) names must not produce startup noise."""
    caplog.set_level("WARNING", logger="mcpgateway.config")

    Settings(environment="development", _env_file=None)

    assert _csrf_warnings(caplog) == []


def test_csrf_token_name_case_variant_does_not_warn(caplog):
    """A header name differing only in case is functionally identical, so must not warn.

    HTTP header names are case-insensitive (RFC 7230) and Starlette normalizes
    them, so CSRF_TOKEN_NAME=x-csrf-token behaves exactly like the default.
    admin.py and oauth_router.py in fact hardcode the lowercase spelling.
    """
    caplog.set_level("WARNING", logger="mcpgateway.config")

    Settings(csrf_token_name="x-csrf-token", environment="development", _env_file=None)

    assert _csrf_warnings(caplog) == []


def test_csrf_cookie_name_case_variant_warns(caplog):
    """A cookie name differing only in case is a real desync, so must warn.

    Cookie names are case-sensitive (RFC 6265): the browser would hold
    MCPGateway_CSRF_Token and mcpgateway_csrf_token as two distinct cookies.
    This pins the asymmetry against a well-meaning blanket casefold that would
    silence a genuine mismatch.
    """
    caplog.set_level("WARNING", logger="mcpgateway.config")

    Settings(csrf_cookie_name="MCPGateway_CSRF_Token", environment="development", _env_file=None)

    warnings = _csrf_warnings(caplog)
    assert any("CSRF_COOKIE_NAME" in msg for msg in warnings), warnings


def test_csrf_name_override_silent_when_csrf_disabled(caplog):
    """With CSRF_ENABLED=false the names are inert, so the warning is noise."""
    caplog.set_level("WARNING", logger="mcpgateway.config")

    Settings(csrf_enabled=False, csrf_cookie_name="csrf_token", environment="development", _env_file=None)

    assert _csrf_warnings(caplog) == []


def test_ratelimiter_redis_url_set():
    """Test rate limiter Redis URL can be configured."""
    s = Settings(
        ratelimiter_redis_url="redis://localhost:6380/0",
        ratelimiter_redis_max_connections=100,
        ratelimiter_redis_socket_timeout=5.0,
        ratelimiter_redis_socket_connect_timeout=3.0,
        environment="development",
        _env_file=None,
    )
    assert s.ratelimiter_redis_url == "redis://localhost:6380/0"
    assert s.ratelimiter_redis_max_connections == 100
    assert s.ratelimiter_redis_socket_timeout == 5.0
    assert s.ratelimiter_redis_socket_connect_timeout == 3.0


def test_ratelimiter_redis_url_validation_rejects_invalid_scheme():
    """Test rate limiter Redis URL validation rejects invalid schemes."""
    from pydantic import ValidationError
    import pytest

    with pytest.raises(ValidationError, match="must start with redis:// or rediss://"):
        Settings(ratelimiter_redis_url="http://localhost:6379", environment="development", _env_file=None)

    with pytest.raises(ValidationError, match="must start with redis:// or rediss://"):
        Settings(ratelimiter_redis_url="postgresql://localhost:5432", environment="development", _env_file=None)


def test_ratelimiter_redis_url_validation_accepts_valid_schemes():
    """Test rate limiter Redis URL validation accepts redis:// and rediss://."""
    s1 = Settings(ratelimiter_redis_url="redis://localhost:6379/0", environment="development", _env_file=None)
    assert s1.ratelimiter_redis_url == "redis://localhost:6379/0"

    s2 = Settings(ratelimiter_redis_url="rediss://localhost:6379/0", environment="development", _env_file=None)
    assert s2.ratelimiter_redis_url == "rediss://localhost:6379/0"

    # Test CSV format
    s_csv = Settings(sso_entra_admin_groups="admin, superadmin", environment="development", _env_file=None)
    assert s_csv.sso_entra_admin_groups == ["admin", "superadmin"]

    # Test empty list
    s_empty = Settings(sso_entra_admin_groups="", environment="development", _env_file=None)
    assert s_empty.sso_entra_admin_groups == []


def test_sso_entra_graph_fallback_settings_defaults_and_overrides():
    """Graph fallback settings should expose sane defaults and accept overrides."""
    defaults = Settings(environment="development", _env_file=None)
    assert defaults.sso_entra_graph_api_enabled is True
    assert defaults.sso_entra_graph_api_timeout == 10
    assert defaults.sso_entra_graph_api_max_groups == 0

    custom = Settings(sso_entra_graph_api_enabled=False, sso_entra_graph_api_timeout=25, sso_entra_graph_api_max_groups=500, environment="development", _env_file=None)
    assert custom.sso_entra_graph_api_enabled is False
    assert custom.sso_entra_graph_api_timeout == 25
    assert custom.sso_entra_graph_api_max_groups == 500


def test_sso_entra_graph_timeout_and_max_groups_validation():
    """Graph fallback timeout and max_groups should enforce configured bounds."""
    with pytest.raises(ValidationError):
        Settings(sso_entra_graph_api_timeout=0, environment="development", _env_file=None)

    with pytest.raises(ValidationError):
        Settings(sso_entra_graph_api_max_groups=-1, environment="development", _env_file=None)


@pytest.mark.parametrize("bad_value", [0, 11, 100])
def test_uaid_max_federation_hops_rejects_out_of_range(bad_value):
    """`uaid_max_federation_hops` must stay within `1..=10`.

    Without this test a future edit that raised the ceiling or relaxed
    the floor would silently let an operator configure an unsafe
    federation hop range.
    """
    # Third-Party
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(uaid_max_federation_hops=bad_value, environment="development", _env_file=None)


@pytest.mark.parametrize("good_value", [1, 5, 10])
def test_uaid_max_federation_hops_accepts_bounds(good_value):
    """Boundary values (1 and 10) plus the default (5) must all be accepted.

    Inclusive bounds — regression guard against an off-by-one on the
    `le=10` constraint.
    """
    settings = Settings(uaid_max_federation_hops=good_value, environment="development", _env_file=None)
    assert settings.uaid_max_federation_hops == good_value


def test_parse_siem_destinations_input_variants(monkeypatch):
    """siem_destinations parser should normalize supported value shapes."""
    assert Settings.parse_siem_destinations(None) == []
    assert Settings.parse_siem_destinations(123) == []
    assert Settings.parse_siem_destinations("   ") == []

    from_list = Settings.parse_siem_destinations([{"name": "d1"}, "skip"])
    assert from_list == [{"name": "d1"}]

    from_dict = Settings.parse_siem_destinations({"destinations": [{"name": "d2"}]})
    assert from_dict == [{"name": "d2"}]
    assert Settings.parse_siem_destinations({"unexpected": "value"}) == []

    from_json_list = Settings.parse_siem_destinations('[{"name":"d3"}]')
    assert from_json_list == [{"name": "d3"}]

    from_json_dict = Settings.parse_siem_destinations('{"destinations":[{"name":"d4"}]}')
    assert from_json_dict == [{"name": "d4"}]
    assert Settings.parse_siem_destinations("{}") == []

    from_nested_json = Settings.parse_siem_destinations('{"siem_export":{"destinations":[{"name":"d5"}]}}')
    assert from_nested_json == [{"name": "d5"}]

    from_yaml = Settings.parse_siem_destinations("- name: d6\n  type: webhook\n")
    assert from_yaml == [{"name": "d6", "type": "webhook"}]

    from_yaml_dict = Settings.parse_siem_destinations("destinations:\n  - name: d7\n    type: webhook\n")
    assert from_yaml_dict == [{"name": "d7", "type": "webhook"}]

    from_yaml_nested = Settings.parse_siem_destinations("siem_export:\n  destinations:\n    - name: d8\n      type: webhook\n")
    assert from_yaml_nested == [{"name": "d8", "type": "webhook"}]

    # Force YAML parser failure after JSON parsing fails.
    import yaml

    monkeypatch.setattr(yaml, "safe_load", lambda _raw: (_ for _ in ()).throw(ValueError("bad yaml")))
    assert Settings.parse_siem_destinations("{not valid json or yaml}") == []


def test_load_siem_destinations_from_file(tmp_path: Path):
    """Settings should load SIEM destinations from the configured file."""
    cfg = tmp_path / "siem.json"
    cfg.write_text('[{"name":"file-dest","type":"webhook","url":"https://example.com/hook"}]', encoding="utf-8")

    settings = Settings(
        siem_destinations=[],
        siem_destinations_file=str(cfg),
        environment="development",
        _env_file=None,
    )

    assert settings.siem_destinations == [{"name": "file-dest", "type": "webhook", "url": "https://example.com/hook"}]


def test_load_siem_destinations_missing_file(tmp_path: Path):
    """Missing SIEM destination config file should not raise."""
    missing = tmp_path / "does-not-exist.json"
    settings = Settings(
        siem_destinations=[],
        siem_destinations_file=str(missing),
        environment="development",
        _env_file=None,
    )

    assert settings.siem_destinations == []


# --------------------------------------------------------------------------- #
#                          database / CORS helpers                            #
# --------------------------------------------------------------------------- #
def test_database_settings_sqlite_and_non_sqlite(tmp_path: Path) -> None:
    """connect_args differs for sqlite vs everything else."""
    # sqlite -> check_same_thread flag present
    db_file = tmp_path / "foo" / "bar.db"
    url = f"sqlite:///{db_file}"
    s_sqlite = Settings(database_url=url, environment="development", _env_file=None)
    assert s_sqlite.database_settings["connect_args"] == {"check_same_thread": False}

    # non-sqlite -> empty connect_args
    s_pg = Settings(database_url="postgresql://u:p@db/test", environment="development", _env_file=None)  # pragma: allowlist secret
    assert s_pg.database_settings["connect_args"] == {}


def test_validate_database_creates_missing_parent(tmp_path: Path) -> None:
    db_file = tmp_path / "newdir" / "db.sqlite"
    url = f"sqlite:///{db_file}"
    s = Settings(database_url=url, environment="development", _env_file=None)

    # Parent shouldn't exist yet
    assert not db_file.parent.exists()
    s.validate_database()
    # Now it *must* exist
    assert db_file.parent.exists()


def test_validate_transport_accepts_and_rejects():
    Settings(transport_type="http", environment="development", _env_file=None).validate_transport()  # should not raise

    with pytest.raises(ValueError):
        Settings(transport_type="bogus", environment="development", _env_file=None).validate_transport()


def test_cors_settings_branches():
    """cors_settings property returns CORS configuration based on cors_enabled flag."""
    # Test with cors_enabled = True (default)
    s_enabled = Settings(cors_enabled=True, environment="development", _env_file=None)
    result = s_enabled.cors_settings
    assert result["allow_methods"] == ["*"]
    assert result["allow_headers"] == ["*"]
    assert result["allow_credentials"] is True
    assert s_enabled.allowed_origins.issubset(set(result["allow_origins"]))

    # Test with cors_enabled = False
    s_disabled = Settings(cors_enabled=False, environment="development", _env_file=None)
    result = s_disabled.cors_settings
    assert result == {}  # Empty dict when disabled


# --------------------------------------------------------------------------- #
#                           get_settings LRU cache                            #
# --------------------------------------------------------------------------- #
@patch("mcpgateway.config.Settings")
def test_get_settings_is_lru_cached(mock_settings):
    """Constructor must run only once regardless of repeated calls."""
    get_settings.cache_clear()

    try:
        inst1 = MagicMock()
        inst1.validate_transport.return_value = None
        inst1.validate_database.return_value = None

        inst2 = MagicMock()
        mock_settings.side_effect = [inst1, inst2]

        assert get_settings() is inst1
        assert get_settings() is inst1  # cached
        assert mock_settings.call_count == 1
    finally:
        get_settings.cache_clear()


# --------------------------------------------------------------------------- #
#                       Keep the user-supplied baseline                       #
# --------------------------------------------------------------------------- #
# High-entropy test secrets — must pass the entropy gate (score ≥ 3.5)
_TEST_JWT_SECRET = "T3stJwtS3cr3t!XyZ#9kPqR@vW2mN8hL"  # pragma: allowlist secret
_TEST_ENC_SECRET = "T3stEncS3cr3t!XyZ#9kPqR@vW2mN8hL"  # pragma: allowlist secret


def test_settings_default_values():
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "APP_DOMAIN": "http://localhost",
        "EMAIL_AUTH_ENABLED": "false",  # Avoid password gate — this test checks field defaults, not auth
    }

    with patch.dict(os.environ, dummy_env, clear=True):
        settings = Settings(environment="development", _env_file=None)

        assert settings.app_name == "ContextForge"
        assert settings.host == "127.0.0.1"
        assert settings.port == 4444
        assert settings.database_url == "sqlite:///./mcp.db"
        assert settings.basic_auth_user == "admin"
        assert settings.basic_auth_password == SecretStr("changeme")
        assert settings.auth_required is True
        assert settings.jwt_secret_key.get_secret_value() == _TEST_JWT_SECRET
        assert settings.auth_encryption_secret.get_secret_value() == _TEST_ENC_SECRET
        assert str(settings.app_domain) == "http://localhost/"
        assert settings.metrics_delete_raw_after_rollup is True
        assert settings.metrics_delete_raw_after_rollup_hours == 1
        assert settings.metrics_cleanup_interval_hours == 1
        assert settings.metrics_retention_days == 7
        assert settings.metrics_rollup_late_data_hours == 1


def test_api_key_property():
    settings = Settings(basic_auth_user="u", basic_auth_password="p")
    assert settings.api_key == "u:p"


# --------------------------------------------------------------------------- #
#                MCPGATEWAY_SKIP_MIGRATIONS — settings field & env override    #
# --------------------------------------------------------------------------- #
def test_skip_migrations_defaults_to_false():
    """Library default keeps the in-pod bootstrap path on so users running
    the gateway image directly (no migration runner in front) still get a
    populated schema. Helm chart and compose overlays ship with the env
    set to True when they pair with a dedicated migration step.
    """
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
    }
    with patch.dict(os.environ, dummy_env, clear=True):
        settings = Settings(environment="development", _env_file=None)
        assert settings.mcpgateway_skip_migrations is False


def test_skip_migrations_env_true_flips_flag():
    """MCPGATEWAY_SKIP_MIGRATIONS=true → in-pod bootstrap is suppressed."""
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
        "MCPGATEWAY_SKIP_MIGRATIONS": "true",
    }
    with patch.dict(os.environ, dummy_env, clear=True):
        settings = Settings(environment="development", _env_file=None)
        assert settings.mcpgateway_skip_migrations is True


def test_skip_migrations_env_false_keeps_flag_off():
    """Explicit MCPGATEWAY_SKIP_MIGRATIONS=false matches the default."""
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",
        "MCPGATEWAY_SKIP_MIGRATIONS": "false",
    }
    with patch.dict(os.environ, dummy_env, clear=True):
        settings = Settings(environment="development", _env_file=None)
        assert settings.mcpgateway_skip_migrations is False


def test_supports_transport_properties():
    s_all = Settings(transport_type="all")
    assert (s_all.supports_http, s_all.supports_websocket, s_all.supports_sse) == (True, True, True)

    s_http = Settings(transport_type="http")
    assert (s_http.supports_http, s_http.supports_websocket, s_http.supports_sse) == (True, False, False)

    s_ws = Settings(transport_type="ws")
    assert (s_ws.supports_http, s_ws.supports_websocket, s_ws.supports_sse) == (False, True, False)


# --------------------------------------------------------------------------- #
#                          Response Compression                               #
# --------------------------------------------------------------------------- #
def test_compression_default_values():
    """Test that compression settings have correct defaults."""
    s = Settings(environment="development", _env_file=None)
    assert s.compression_enabled is True
    assert s.compression_minimum_size == 500
    assert s.compression_gzip_level == 6
    assert s.compression_brotli_quality == 4
    assert s.compression_zstd_level == 3


def test_compression_custom_values():
    """Test that compression settings can be customized."""
    s = Settings(
        compression_enabled=False,
        compression_minimum_size=1000,
        compression_gzip_level=9,
        compression_brotli_quality=11,
        compression_zstd_level=22,
        environment="development",
        _env_file=None,
    )
    assert s.compression_enabled is False
    assert s.compression_minimum_size == 1000
    assert s.compression_gzip_level == 9
    assert s.compression_brotli_quality == 11
    assert s.compression_zstd_level == 22


def test_compression_minimum_size_validation():
    """Test that compression_minimum_size validates >= 0."""
    # Valid: 0 is allowed (compress all responses)
    s = Settings(compression_minimum_size=0, environment="development", _env_file=None)
    assert s.compression_minimum_size == 0

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_minimum_size=-1, environment="development", _env_file=None)
    assert "greater than or equal to 0" in str(exc_info.value).lower()


def test_compression_gzip_level_validation():
    """Test that gzip level validates 1-9 range."""
    for level in [1, 6, 9]:
        s = Settings(compression_gzip_level=level, environment="development", _env_file=None)
        assert s.compression_gzip_level == level

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_gzip_level=0, environment="development", _env_file=None)
    assert "greater than or equal to 1" in str(exc_info.value).lower()

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_gzip_level=10, environment="development", _env_file=None)
    assert "less than or equal to 9" in str(exc_info.value).lower()


def test_compression_brotli_quality_validation():
    """Test that brotli quality validates 0-11 range."""
    for quality in [0, 4, 11]:
        s = Settings(compression_brotli_quality=quality, environment="development", _env_file=None)
        assert s.compression_brotli_quality == quality

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_brotli_quality=-1, environment="development", _env_file=None)
    assert "greater than or equal to 0" in str(exc_info.value).lower()

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_brotli_quality=12, environment="development", _env_file=None)
    assert "less than or equal to 11" in str(exc_info.value).lower()


def test_compression_zstd_level_validation():
    """Test that zstd level validates 1-22 range."""
    for level in [1, 3, 22]:
        s = Settings(compression_zstd_level=level, environment="development", _env_file=None)
        assert s.compression_zstd_level == level

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_zstd_level=0, environment="development", _env_file=None)
    assert "greater than or equal to 1" in str(exc_info.value).lower()

    with pytest.raises(ValidationError) as exc_info:
        Settings(compression_zstd_level=23, environment="development", _env_file=None)
    assert "less than or equal to 22" in str(exc_info.value).lower()


# --------------------------------------------------------------------------- #
#                    _normalize_env_list_vars                                  #
# --------------------------------------------------------------------------- #
def test_normalize_env_list_vars_empty_value():
    """Empty env var should be converted to '[]'."""
    # First-Party
    from mcpgateway.config import _normalize_env_list_vars

    with patch.dict(os.environ, {"SSO_TRUSTED_DOMAINS": ""}, clear=False):
        _normalize_env_list_vars()
        assert os.environ["SSO_TRUSTED_DOMAINS"] == "[]"


def test_normalize_env_list_vars_valid_json():
    """Valid JSON array should be left as-is."""
    # First-Party
    from mcpgateway.config import _normalize_env_list_vars

    with patch.dict(os.environ, {"SSO_TRUSTED_DOMAINS": '["a.com", "b.com"]'}, clear=False):
        _normalize_env_list_vars()
        assert os.environ["SSO_TRUSTED_DOMAINS"] == '["a.com", "b.com"]'


def test_normalize_env_list_vars_csv():
    """CSV value should be converted to JSON array."""
    # First-Party
    from mcpgateway.config import _normalize_env_list_vars

    with patch.dict(os.environ, {"SSO_TRUSTED_DOMAINS": "a.com, b.com"}, clear=False):
        _normalize_env_list_vars()
        # Third-Party
        import meteorjson as orjson

        result = orjson.loads(os.environ["SSO_TRUSTED_DOMAINS"])
        assert result == ["a.com", "b.com"]


def test_normalize_env_list_vars_invalid_json_bracket():
    """Value starting with '[' but not valid JSON should fall through to CSV."""
    # First-Party
    from mcpgateway.config import _normalize_env_list_vars

    with patch.dict(os.environ, {"SSO_TRUSTED_DOMAINS": "[not-valid-json"}, clear=False):
        _normalize_env_list_vars()
        # Third-Party
        import meteorjson as orjson

        result = orjson.loads(os.environ["SSO_TRUSTED_DOMAINS"])
        assert result == ["[not-valid-json"]


# --------------------------------------------------------------------------- #
#                      x_frame_options validator                               #
# --------------------------------------------------------------------------- #
def test_x_frame_options_null_returns_none():
    """x_frame_options set to 'null' or 'none' should return None."""
    s = Settings(x_frame_options="null", environment="development", _env_file=None)
    assert s.x_frame_options is None

    s2 = Settings(x_frame_options="None", environment="development", _env_file=None)
    assert s2.x_frame_options is None


def test_x_frame_options_normal_value():
    """Normal x_frame_options value should be preserved."""
    s = Settings(x_frame_options="DENY", environment="development", _env_file=None)
    assert s.x_frame_options == "DENY"


def test_x_frame_options_empty_string_returns_none():
    """Empty-string x_frame_options should be normalized to None (allow embedding)."""
    s = Settings(x_frame_options="", environment="development", _env_file=None)
    assert s.x_frame_options is None


def test_x_frame_options_whitespace_only_returns_none():
    """Whitespace-only x_frame_options should be normalized to None (allow embedding)."""
    s = Settings(x_frame_options="   ", environment="development", _env_file=None)
    assert s.x_frame_options is None


def test_x_frame_options_none_value_returns_none():
    """x_frame_options set to None should return None."""
    s = Settings(x_frame_options=None, environment="development", _env_file=None)
    assert s.x_frame_options is None


# --------------------------------------------------------------------------- #
#                      parse_allowed_roots                                     #
# --------------------------------------------------------------------------- #
def test_parse_allowed_roots_json():
    """JSON array string should be parsed into list."""
    s = Settings(allowed_roots='["/api", "/v2"]', environment="development", _env_file=None)
    assert s.allowed_roots == ["/api", "/v2"]


def test_parse_allowed_roots_json_non_list_falls_back_to_csv():
    """Valid JSON that is not a list should fall back to comma-splitting (config.py:648->654)."""
    s = Settings(allowed_roots='{"root": "/api"}', environment="development", _env_file=None)
    assert s.allowed_roots == ['{"root": "/api"}']


def test_parse_allowed_roots_csv():
    """CSV string should be parsed into list."""
    s = Settings(allowed_roots="/api, /v2", environment="development", _env_file=None)
    assert s.allowed_roots == ["/api", "/v2"]


def test_parse_allowed_roots_empty():
    """Empty string should return empty list."""
    s = Settings(allowed_roots="", environment="development", _env_file=None)
    assert s.allowed_roots == []


def test_parse_allowed_roots_list_passthrough():
    """List input should be passed through unchanged."""


def test_gateway_create_rejects_always_blocked_ssrf_token_url():
    """Gateway creation should reject OAuth token URLs in always-blocked SSRF ranges."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="blocked-oauth-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "token_url": "http://169.254.169.254/latest/meta-data/",
            },
        )

    assert "OAuth config token_url" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_gateway_create_rejects_localhost_token_url_when_disabled(monkeypatch):
    """Gateway creation should reject localhost OAuth token URLs when localhost SSRF access is disabled."""
    from mcpgateway.config import settings

    monkeypatch.setattr(settings, "ssrf_allow_localhost", False)

    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="blocked-oauth-gateway-localhost",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "token_url": "http://127.0.0.1/token",
            },
        )

    assert "OAuth config token_url" in str(exc_info.value)
    assert "localhost" in str(exc_info.value).lower()


def test_gateway_update_rejects_ssrf_token_url():
    """Gateway update should reject OAuth token URLs blocked by SSRF rules."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayUpdate(
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "token_url": "http://169.254.169.254/latest/meta-data/",
            },
        )

    assert "OAuth config token_url" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_gateway_create_rejects_oauth_authorization_servers_with_blocked_urls():
    """Gateway creation should reject blocked URLs inside oauth_config.authorization_servers."""
    from pydantic import ValidationError

    from mcpgateway.schemas import GatewayCreate

    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="blocked-oauth-authorization-servers",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "token_url": "https://issuer.example/token",
                "authorization_servers": ["http://169.254.169.254/latest/meta-data/"],
            },
        )

    assert "OAuth config authorization_servers[0]" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_gateway_create_rejects_ssrf_redirect_uri():
    """Gateway creation should reject blocked oauth_config.redirect_uri (issue #407 Gap B)."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="blocked-oauth-redirect-uri",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "grant_type": "authorization_code",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "authorization_url": "https://issuer.example/authorize",
                "token_url": "https://issuer.example/token",
                "redirect_uri": "http://169.254.169.254/latest/meta-data/",
            },
        )

    assert "OAuth config redirect_uri" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_gateway_create_rejects_ssrf_jwks_uri():
    """Gateway creation should reject blocked oauth_config.jwks_uri (issue #407 Gap B)."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="blocked-oauth-jwks-uri",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "grant_type": "client_credentials",
                "client_id": "client-id",
                "client_secret": "test-client-secret",  # pragma: allowlist secret
                "token_url": "https://issuer.example/token",
                "jwks_uri": "http://169.254.169.254/.well-known/jwks.json",
            },
        )

    assert "OAuth config jwks_uri" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_gateway_update_accepts_safe_public_oauth_token_url():
    """Gateway update should allow safe public OAuth token URLs."""
    from mcpgateway.schemas import GatewayUpdate

    updated = GatewayUpdate(
        auth_type="oauth",
        oauth_config={
            "grant_type": "client_credentials",
            "client_id": "client-id",
            "client_secret": "test-client-secret",  # pragma: allowlist secret
            "token_url": "https://issuer.example/token",
        },
    )

    assert updated.oauth_config is not None
    assert updated.oauth_config["token_url"] == "https://issuer.example/token"


# --------------------------------------------------------------------------- #
#                      validate_secrets branches                               #
# --------------------------------------------------------------------------- #
def test_validate_secrets_non_secretstr_input():
    """Passing a plain string for jwt_secret_key should return SecretStr."""
    s = Settings(jwt_secret_key=_TEST_JWT_SECRET, environment="development", _env_file=None)
    assert isinstance(s.jwt_secret_key, SecretStr)
    assert s.jwt_secret_key.get_secret_value() == _TEST_JWT_SECRET


def test_validate_secrets_weak_secret_raises_in_all_envs():
    """Known-weak secret raises SecurityConfigurationError in every environment.

    ``"changeme"`` is 8 chars — below the 32-char length floor — so ``"too short"``
    fires before the weak-value check.  Both are valid rejection reasons; the test
    asserts either message to remain correct regardless of check ordering.
    """
    # Standard
    from mcpgateway.config import SecurityConfigurationError

    for env in ("development", "staging", "production"):
        with pytest.raises(SecurityConfigurationError) as exc_info:
            Settings(
                jwt_secret_key="changeme",  # nosec B106
                environment=env,
                _env_file=None,
            )
        msg = str(exc_info.value)
        assert "too short" in msg or "known-weak/default value" in msg


def test_validate_secrets_low_entropy_raises():
    """Low-entropy secret raises SecurityConfigurationError even outside WEAK_VALUES.

    The entropy gate (score < 3.5) is unconditional — it fires in every
    environment regardless of client_mode.  To reach the entropy check the secret
    must first pass the length floor (≥ 32 chars), so we use a long repetitive
    string that is not in WEAK_VALUES but has near-zero entropy.
    """
    from mcpgateway.config import SecurityConfigurationError

    # 32 × 'a': long enough to pass the length floor, not in WEAK_VALUES, but
    # Shannon entropy ≈ 0 — ensures the "low entropy" branch is hit.
    low_entropy_secret = "a" * 32
    with pytest.raises(SecurityConfigurationError, match="low entropy"):
        Settings(jwt_secret_key=low_entropy_secret, environment="development", _env_file=None)


def test_validate_secrets_direct_call_non_secretstr_value():
    """Cover validate_secrets branch where v is not a SecretStr (config.py:691)."""

    class _Info:
        field_name = "jwt_secret_key"
        data = {"client_mode": True}

    out = Settings.validate_secrets("plain-secret", _Info())
    assert isinstance(out, SecretStr)
    assert out.get_secret_value() == "plain-secret"


# --------------------------------------------------------------------------- #
#                      validate_admin_password branches                        #
# --------------------------------------------------------------------------- #
def test_validate_admin_password_plain_string():
    """Plain string password should be wrapped as SecretStr."""
    s = Settings(basic_auth_password="StrongP@ss1!", environment="development", _env_file=None)  # pragma: allowlist secret
    assert isinstance(s.basic_auth_password, SecretStr)
    assert s.basic_auth_password.get_secret_value() == "StrongP@ss1!"


def test_validate_admin_password_short_warns():
    """Short password should trigger warning."""
    s = Settings(basic_auth_password="ab", environment="development", _env_file=None)
    assert s.basic_auth_password.get_secret_value() == "ab"


def test_validate_admin_password_high_complexity():
    """Complex password with 3+ categories passes without extra warning."""
    s = Settings(basic_auth_password="Abc123!@#", environment="development", _env_file=None)  # pragma: allowlist secret
    assert s.basic_auth_password.get_secret_value() == "Abc123!@#"


def test_validate_admin_password_low_complexity():
    """Low complexity password triggers warning."""
    s = Settings(basic_auth_password="alllower", environment="development", _env_file=None)  # pragma: allowlist secret
    assert s.basic_auth_password.get_secret_value() == "alllower"


def test_validate_admin_password_direct_call_plain_string():
    """Cover validate_admin_password branch where v is not a SecretStr (config.py:726)."""

    class _Info:
        data = {"client_mode": True}

    out = Settings.validate_admin_password("plain", _Info())
    assert isinstance(out, SecretStr)
    assert out.get_secret_value() == "plain"


# --------------------------------------------------------------------------- #
#                      validate_cors_origins                                   #
# --------------------------------------------------------------------------- #
def test_validate_cors_origins_empty_set():
    """Empty set allowed_origins should work."""
    s = Settings(allowed_origins=set(), environment="development", _env_file=None)
    assert s.allowed_origins == set()


def test_validate_cors_origins_valid_set():
    """Valid origins set should be preserved."""
    origins = {"http://localhost:3000", "https://example.com"}
    s = Settings(allowed_origins=origins, environment="development", _env_file=None)
    assert s.allowed_origins == origins


def test_validate_cors_origins_wildcard_warns():
    """Wildcard origin should trigger warning."""
    s = Settings(allowed_origins={"*"}, environment="development", _env_file=None)
    assert "*" in s.allowed_origins


def test_validate_cors_origins_invalid_format_warns():
    """Origin without http:// or https:// should trigger warning."""
    s = Settings(allowed_origins={"example.com"}, environment="development", _env_file=None)
    assert "example.com" in s.allowed_origins


def test_validate_cors_origins_none_passthrough_direct_call():
    """Directly cover the validator branch returning None (config.py:767)."""

    # This branch is not reachable through Settings() because _parse_allowed_origins
    # turns inputs into a set, but we still want to keep the validator logic covered.
    class _Info:
        data = {"client_mode": True}

    assert Settings.validate_cors_origins(None, _Info()) is None


def test_validate_cors_origins_invalid_type_direct_call():
    """Directly cover the validator raising ValueError for invalid types (config.py:769)."""

    class _Info:
        data = {"client_mode": True}

    with pytest.raises(ValueError, match="allowed_origins must be a set or list of strings"):
        Settings.validate_cors_origins(123, _Info())


# --------------------------------------------------------------------------- #
#                      validate_database_url                                   #
# --------------------------------------------------------------------------- #
def test_validate_database_url_weak_password_warns():
    """Database URL with weak password triggers warning."""
    s = Settings(database_url="postgresql://admin:password123@localhost/db", environment="development", _env_file=None)  # pragma: allowlist secret
    assert "postgresql" in s.database_url


def test_validate_database_url_sqlite_info():
    """SQLite URL triggers info message."""
    s = Settings(database_url="sqlite:///./test.db", environment="development", _env_file=None)
    assert s.database_url == "sqlite:///./test.db"


# --------------------------------------------------------------------------- #
#                      validate_security_combinations                          #
# --------------------------------------------------------------------------- #
def test_security_combinations_ui_no_auth():
    """UI enabled without auth should warn."""
    s = Settings(auth_required=False, mcpgateway_ui_enabled=True, environment="development", _env_file=None)
    assert s.auth_required is False


def test_security_combinations_ssl_no_dev():
    """SSL verification disabled outside dev should warn."""
    s = Settings(skip_ssl_verify=True, dev_mode=False, environment="development", _env_file=None)
    assert s.skip_ssl_verify is True


def test_security_combinations_debug_no_dev():
    """Debug enabled outside dev should warn."""
    s = Settings(debug=True, dev_mode=False, environment="development", _env_file=None)
    assert s.debug is True


_STRONG_JWT = "a-strong-jwt-secret-that-is-long-enough-and-unique-xxxx"  # nosec B105  # pragma: allowlist secret
_STRONG_CLAIMS = "a-strong-claims-secret-long-enough-and-unique-yyyy"  # nosec B105  # pragma: allowlist secret


def _signing_settings(**overrides):
    return Settings(jwt_secret_key=_STRONG_JWT, identity_sign_claims=True, environment="development", _env_file=None, **overrides)


def test_identity_sign_claims_requires_secret():
    """Claim signing without a dedicated secret refuses startup."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="identity_claims_secret"):
        _signing_settings()


def test_identity_sign_claims_rejects_weak_secret():
    """A short or weak claims secret refuses startup."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="identity_claims_secret"):
        _signing_settings(identity_claims_secret="changeme")  # nosec B106  # pragma: allowlist secret


def test_identity_sign_claims_rejects_jwt_secret_reuse():
    """Reusing JWT_SECRET_KEY as the claims secret refuses startup."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="jwt_secret_key"):
        _signing_settings(identity_claims_secret=_STRONG_JWT)


def test_identity_sign_claims_accepts_dedicated_secret():
    """A strong, dedicated claims secret is accepted."""
    s = _signing_settings(identity_claims_secret=_STRONG_CLAIMS)
    assert s.identity_claims_secret.get_secret_value() == _STRONG_CLAIMS


def test_identity_claims_secret_weak_with_global_flag_off():
    """A weak claims secret refuses startup even when global signing is off."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="identity_claims_secret"):
        Settings(jwt_secret_key=_STRONG_JWT, identity_sign_claims=False, identity_claims_secret="changeme", environment="development", _env_file=None)  # nosec B106  # pragma: allowlist secret


def test_identity_claims_secret_jwt_reuse_with_global_flag_off():
    """Reusing JWT_SECRET_KEY as the claims secret refuses startup even when global signing is off."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="jwt_secret_key"):
        Settings(jwt_secret_key=_STRONG_JWT, identity_sign_claims=False, identity_claims_secret=_STRONG_JWT, environment="development", _env_file=None)


def test_identity_sign_claims_off_ignores_secret():
    """Without claim signing, no claims secret is required."""
    s = Settings(jwt_secret_key=_STRONG_JWT, identity_sign_claims=False, environment="development", _env_file=None)
    assert s.identity_claims_secret is None


# --------------------------------------------------------------------------- #
#                      get_security_warnings                                   #
# --------------------------------------------------------------------------- #
def test_get_security_warnings_many():
    """Get security warnings with multiple issues triggered."""
    s = Settings(
        auth_required=False,
        skip_ssl_verify=True,
        debug=True,
        dev_mode=False,
        token_expiry=1440,  # Max allowed value (was 20000)
        tool_rate_limit=2000,
        environment="development",
        _env_file=None,
    )
    warnings = s.get_security_warnings()
    assert len(warnings) >= 3
    assert any("Authentication is disabled" in w for w in warnings)
    assert any("SSL" in w for w in warnings)
    assert any("Debug" in w for w in warnings)


def test_get_security_warnings_clean():
    """Minimal warnings with secure settings."""
    s = Settings(
        auth_required=True,
        skip_ssl_verify=False,
        debug=False,
        dev_mode=False,
        basic_auth_user="custom_admin",
        basic_auth_password="StrongP@ss1!XYZ",  # pragma: allowlist secret
        allowed_origins={"https://example.com"},
        token_expiry=60,
        tool_rate_limit=100,
        environment="development",
        _env_file=None,
    )
    warnings = s.get_security_warnings()
    # Should have very few warnings (may have SQLite warning)
    assert not any("Authentication is disabled" in w for w in warnings)


def test_get_security_warnings_dev_mode():
    """Dev mode should generate a warning."""
    s = Settings(dev_mode=True, environment="development", _env_file=None)
    warnings = s.get_security_warnings()
    assert any("Development mode" in w for w in warnings)


def test_get_security_warnings_long_token():
    """Very long token expiry should generate a warning."""
    s = Settings(token_expiry=1440, environment="development", _env_file=None)  # Max allowed value
    warnings = s.get_security_warnings()
    # Should NOT have token expiry warning since 1440 < 10080
    assert not any("token expiry" in w for w in warnings)


def test_get_security_warnings_high_rate_limit():
    """Very high rate limit should generate a warning."""
    s = Settings(tool_rate_limit=5000, environment="development", _env_file=None)
    warnings = s.get_security_warnings()
    assert any("rate limit" in w for w in warnings)


def test_get_security_warnings_wildcard_cors():
    """Wildcard CORS origin should generate a warning."""
    s = Settings(cors_enabled=True, allowed_origins={"*"}, environment="development", _env_file=None)
    warnings = s.get_security_warnings()
    assert any("CORS allows all origins" in w for w in warnings)


# --------------------------------------------------------------------------- #
#                      get_security_status                                     #
# --------------------------------------------------------------------------- #
def test_get_security_status():
    """get_security_status should return a dict with all expected keys."""
    s = Settings(auth_required=True, environment="development", _env_file=None)
    status = s.get_security_status()
    assert "secure_secrets" in status
    assert "auth_enabled" in status
    assert "ssl_verification" in status
    assert "debug_disabled" in status
    assert "cors_restricted" in status
    assert "ui_protected" in status
    assert "warnings" in status
    assert "security_score" in status
    assert isinstance(status["security_score"], int)
    assert 0 <= status["security_score"] <= 100


# --------------------------------------------------------------------------- #
#                    _parse_allowed_origins quote stripping                     #
# --------------------------------------------------------------------------- #
def test_parse_allowed_origins_quoted_string():
    """Outer quotes should be stripped from allowed_origins string."""
    s = Settings(allowed_origins='"https://a.com,https://b.com"', environment="development", _env_file=None)
    assert "https://a.com" in s.allowed_origins
    assert "https://b.com" in s.allowed_origins


# --------------------------------------------------------------------------- #
#                      validate_log_level                                       #
# --------------------------------------------------------------------------- #
def test_validate_log_level_invalid():
    """Invalid log level should raise ValueError."""
    # Third-Party
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(log_level="TRACE", environment="development", _env_file=None)


def test_validate_log_level_case_insensitive():
    """Log level should be case-insensitive and uppercased."""
    s = Settings(log_level="debug", environment="development", _env_file=None)
    assert s.log_level == "DEBUG"


# --------------------------------------------------------------------------- #
#                    _parse_sso_issuers                                        #
# --------------------------------------------------------------------------- #
def test_parse_sso_issuers_none():
    """None should return empty list."""
    s = Settings(sso_issuers=None, environment="development", _env_file=None)
    assert s.sso_issuers == []


def test_parse_sso_issuers_list():
    """List input should pass through."""
    s = Settings(sso_issuers=["https://issuer.com"], environment="development", _env_file=None)
    assert len(s.sso_issuers) == 1
    assert str(s.sso_issuers[0]).rstrip("/") == "https://issuer.com"


def test_parse_sso_issuers_json_string():
    """JSON array string should be parsed."""
    s = Settings(sso_issuers='["https://a.com", "https://b.com"]', environment="development", _env_file=None)
    assert len(s.sso_issuers) == 2
    urls = [str(u).rstrip("/") for u in s.sso_issuers]
    assert "https://a.com" in urls
    assert "https://b.com" in urls


def test_parse_sso_issuers_csv_string():
    """CSV string should be parsed."""
    s = Settings(sso_issuers="https://a.com, https://b.com", environment="development", _env_file=None)
    assert len(s.sso_issuers) == 2
    urls = [str(u).rstrip("/") for u in s.sso_issuers]
    assert "https://a.com" in urls
    assert "https://b.com" in urls


def test_parse_sso_issuers_empty_string():
    """Empty string should return empty list."""
    s = Settings(sso_issuers="", environment="development", _env_file=None)
    assert s.sso_issuers == []


def test_parse_sso_issuers_invalid_json():
    """Invalid JSON starting with '[' should raise ValueError."""
    # Third-Party
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(sso_issuers="[invalid", environment="development", _env_file=None)


def test_parse_sso_issuers_invalid_type():
    """Non-string/list/None type should raise ValueError."""
    # Third-Party
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(sso_issuers=123, environment="development", _env_file=None)


# --------------------------------------------------------------------------- #
#                    gateway_tool_name_separator                                #
# --------------------------------------------------------------------------- #
def test_gateway_tool_name_separator_invalid():
    """Invalid separator should default to '-'."""
    s = Settings(gateway_tool_name_separator="invalid", environment="development", _env_file=None)
    assert s.gateway_tool_name_separator == "-"


def test_gateway_tool_name_separator_valid():
    """Valid separators should be preserved."""
    for sep in ["-", "--", "_", "."]:
        s = Settings(gateway_tool_name_separator=sep, environment="development", _env_file=None)
        assert s.gateway_tool_name_separator == sep


# --------------------------------------------------------------------------- #
#                    custom_well_known_files                                    #
# --------------------------------------------------------------------------- #
def test_custom_well_known_files_empty():
    """Empty well_known_custom_files should return empty dict."""
    s = Settings(well_known_custom_files="", environment="development", _env_file=None)
    assert s.custom_well_known_files == {}


def test_custom_well_known_files_valid_json():
    """Valid JSON should be parsed into dict."""
    s = Settings(well_known_custom_files='{"robots.txt": "User-agent: *"}', environment="development", _env_file=None)
    assert s.custom_well_known_files == {"robots.txt": "User-agent: *"}


def test_custom_well_known_files_invalid_json():
    """Invalid JSON should return empty dict."""
    s = Settings(well_known_custom_files="not-valid-json", environment="development", _env_file=None)
    assert s.custom_well_known_files == {}


# --------------------------------------------------------------------------- #
#                    _auto_enable_security_txt                                  #
# --------------------------------------------------------------------------- #
def test_auto_enable_security_txt_with_content():
    """security_txt_enabled should be True when content is provided."""
    s = Settings(well_known_security_txt="Contact: security@example.com", environment="development", _env_file=None)
    assert s.well_known_security_txt_enabled is True


def test_auto_enable_security_txt_empty():
    """security_txt_enabled should be False when content is empty."""
    s = Settings(well_known_security_txt="", environment="development", _env_file=None)
    assert s.well_known_security_txt_enabled is False


def test_auto_enable_security_txt_falls_back_to_bool_value_direct_call():
    """Directly cover fallback branch when well_known_security_txt is missing from validator context (config.py:1699)."""

    class _Info:
        data = {}

    assert Settings._auto_enable_security_txt(True, _Info()) is True
    assert Settings._auto_enable_security_txt(False, _Info()) is False


# --------------------------------------------------------------------------- #
#                    _parse_list_from_env                                       #
# --------------------------------------------------------------------------- #
def test_parse_list_from_env_none():
    """None should return empty list."""
    s = Settings(sso_entra_admin_groups=None, environment="development", _env_file=None)
    assert s.sso_entra_admin_groups == []


def test_parse_list_from_env_invalid_json_fallback():
    """Invalid JSON starting with '[' should fall back to CSV parsing."""
    s = Settings(sso_entra_admin_groups="[not-valid", environment="development", _env_file=None)
    assert s.sso_entra_admin_groups == ["[not-valid"]


def test_parse_list_from_env_invalid_type():
    """Non-string/list/None type should raise ValueError."""
    # Third-Party
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(sso_entra_admin_groups=123, environment="development", _env_file=None)


def test_ui_hide_sections_csv_aliases_and_invalid_values():
    """UI section hide list should normalize aliases and ignore invalid values."""
    s = Settings(
        mcpgateway_ui_hide_sections="prompts,CATALOG,a2a,invalid,prompts",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections == ["prompts", "servers", "agents"]


def test_ui_hide_sections_json_array_input():
    """UI section hide list should accept JSON array input."""
    s = Settings(
        mcpgateway_ui_hide_sections='["tools", "resources"]',
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections == ["tools", "resources"]


def test_ui_hide_sections_empty_tokens_stripped():
    """Empty tokens from double commas should be ignored."""
    s = Settings(
        mcpgateway_ui_hide_sections="tools,,prompts,",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections == ["tools", "prompts"]


def test_ui_hide_sections_accepts_extended_sections():
    """Extended admin tabs should be accepted as valid hideable sections."""
    s = Settings(
        mcpgateway_ui_hide_sections="overview,roots,mcp-registry,metrics,plugins,export-import,logs,version-info,maintenance",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections == [
        "overview",
        "roots",
        "mcp-registry",
        "metrics",
        "plugins",
        "export-import",
        "logs",
        "version-info",
        "maintenance",
    ]


def test_ui_hide_sections_empty_default(monkeypatch):
    """Default value should be empty list."""
    monkeypatch.delenv("MCPGATEWAY_UI_HIDE_SECTIONS", raising=False)
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ui_hide_sections == []


def test_ui_hide_header_items_json_normalization():
    """UI header hide list should normalize case and deduplicate values."""
    s = Settings(
        mcpgateway_ui_hide_header_items='["logout", "THEME_TOGGLE", "logout", "invalid"]',
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_header_items == ["logout", "theme_toggle"]


def test_ui_hide_header_items_csv_input():
    """UI header hide list should accept CSV input."""
    s = Settings(
        mcpgateway_ui_hide_header_items="logout,team_selector",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_header_items == ["logout", "team_selector"]


def test_ui_hide_header_items_empty_default(monkeypatch):
    """Default value should be empty list."""
    monkeypatch.delenv("MCPGATEWAY_UI_HIDE_HEADER_ITEMS", raising=False)
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ui_hide_header_items == []


def test_ui_embedded_default_false():
    """Embedded mode should default to False."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ui_embedded is False


def test_ui_hide_sections_admin_csv():
    """Admin section hide list should normalize aliases and ignore invalid values."""
    s = Settings(
        mcpgateway_ui_hide_sections_admin="prompts,CATALOG,a2a,invalid,prompts",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections_admin == ["prompts", "servers", "agents"]


def test_ui_hide_sections_admin_json_array():
    """Admin section hide list should accept JSON array input."""
    s = Settings(
        mcpgateway_ui_hide_sections_admin='["tools", "resources"]',
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_sections_admin == ["tools", "resources"]


def test_ui_hide_sections_admin_empty_default(monkeypatch):
    """Admin section hide list should default to empty list."""
    monkeypatch.delenv("MCPGATEWAY_UI_HIDE_SECTIONS_ADMIN", raising=False)
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ui_hide_sections_admin == []


def test_ui_hide_header_items_admin_csv():
    """Admin header hide list should accept CSV input and normalize."""
    s = Settings(
        mcpgateway_ui_hide_header_items_admin="logout,THEME_TOGGLE,invalid",
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_header_items_admin == ["logout", "theme_toggle"]


def test_ui_hide_header_items_admin_json_array():
    """Admin header hide list should accept JSON array input."""
    s = Settings(
        mcpgateway_ui_hide_header_items_admin='["logout", "theme_toggle"]',
        environment="development",
        _env_file=None,
    )
    assert s.mcpgateway_ui_hide_header_items_admin == ["logout", "theme_toggle"]


def test_ui_hide_header_items_admin_empty_default(monkeypatch):
    """Admin header hide list should default to empty list."""
    monkeypatch.delenv("MCPGATEWAY_UI_HIDE_HEADER_ITEMS_ADMIN", raising=False)
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ui_hide_header_items_admin == []


# --------------------------------------------------------------------------- #
#                    validate_database (non-sqlite)                            #
# --------------------------------------------------------------------------- #
def test_validate_database_non_sqlite():
    """Non-SQLite databases should skip directory creation."""
    s = Settings(database_url="postgresql://u:p@host/db", environment="development", _env_file=None)  # pragma: allowlist secret
    s.validate_database()  # Should not raise or try to create dirs


# --------------------------------------------------------------------------- #
#                    __init__ passthrough headers                               #
# --------------------------------------------------------------------------- #
def test_init_passthrough_headers_json():
    """DEFAULT_PASSTHROUGH_HEADERS as JSON should be parsed."""
    with patch.dict(os.environ, {"DEFAULT_PASSTHROUGH_HEADERS": '["X-Custom", "X-Other"]'}, clear=False):
        s = Settings(environment="development", _env_file=None)
        assert s.default_passthrough_headers == ["X-Custom", "X-Other"]


def test_init_passthrough_headers_json_not_array_falls_back_to_csv():
    """Non-array JSON falls back to comma-separated header parsing."""
    with patch.dict(os.environ, {"DEFAULT_PASSTHROUGH_HEADERS": '{"a": 1}'}, clear=False):
        s = Settings(environment="development", _env_file=None)
        assert s.default_passthrough_headers == ['{"a": 1}']


def test_init_passthrough_headers_default():
    """Missing DEFAULT_PASSTHROUGH_HEADERS should use safe defaults."""
    env = {k: v for k, v in os.environ.items() if k != "DEFAULT_PASSTHROUGH_HEADERS"}
    with patch.dict(os.environ, env, clear=True):
        s = Settings(environment="development", _env_file=None)
        assert s.default_passthrough_headers == ["X-Tenant-Id", "X-Trace-Id"]


# --------------------------------------------------------------------------- #
#                    __init__ CORS environment-aware defaults                   #
# --------------------------------------------------------------------------- #
def test_init_cors_development_env():
    """Development environment should get expanded CORS origins."""
    env = {k: v for k, v in os.environ.items() if k != "ALLOWED_ORIGINS"}
    with patch.dict(os.environ, env, clear=True):
        s = Settings(environment="development", _env_file=None)
        # Should include localhost variants
        assert any("localhost" in o for o in s.allowed_origins)


def test_init_cors_production_env():
    """Production environment should get domain-based CORS origins."""
    env = {k: v for k, v in os.environ.items() if k != "ALLOWED_ORIGINS"}
    with patch.dict(os.environ, env, clear=True):
        s = Settings(
            environment="production",
            app_domain="https://myapp.com",
            jwt_secret_key="x3Kp!mQ8rZvN2wLsA5dYfB7cEjGhTuIo",  # pragma: allowlist secret
            auth_encryption_secret="F4nRqW9kMpXzD1sVbYcL6eHjOuAtG2wC",  # pragma: allowlist secret
            _env_file=None,
        )
        # Production origins should be based on app_domain
        assert len(s.allowed_origins) >= 1


# --------------------------------------------------------------------------- #
#                    generate_settings_schema                                  #
# --------------------------------------------------------------------------- #
def test_generate_settings_schema():
    """generate_settings_schema should return a valid JSON schema dict."""
    # First-Party
    from mcpgateway.config import generate_settings_schema

    schema = generate_settings_schema()
    assert isinstance(schema, dict)
    assert "properties" in schema
    assert "title" in schema


# --------------------------------------------------------------------------- #
#                    client_mode bypasses security checks                      #
# --------------------------------------------------------------------------- #
def test_client_mode_skips_security_warnings():
    """client_mode=True stores the flag; entropy gate still enforced (GHSA-8pcq-mx48-hjvj).

    client_mode no longer bypasses the unconditional entropy check — weak
    secrets are rejected in every environment and every mode.  The test
    verifies that Settings() succeeds when a real secret is supplied and
    that the client_mode flag is stored correctly.
    """
    s = Settings(
        client_mode=True,
        jwt_secret_key=_TEST_JWT_SECRET,
        basic_auth_password="x",
        environment="development",
        _env_file=None,
    )
    assert s.client_mode is True


# --------------------------------------------------------------------------- #
#                    log_summary                                               #
# --------------------------------------------------------------------------- #
def test_log_summary():
    """log_summary should log settings without raising."""
    s = Settings(environment="development", _env_file=None)
    s.log_summary()


# --------------------------------------------------------------------------- #
#                    proxy auth warning in __init__                            #
# --------------------------------------------------------------------------- #
def test_proxy_auth_warning():
    """Disabled MCP client auth with trust_proxy_auth=False should warn."""
    s = Settings(mcp_client_auth_enabled=False, trust_proxy_auth=False, environment="development", _env_file=None)
    assert s.mcp_client_auth_enabled is False


def test_proxy_auth_trust_requires_explicit_ack():
    """Proxy trust should fail closed without TRUST_PROXY_AUTH_DANGEROUSLY."""
    s = Settings(
        mcp_client_auth_enabled=False,
        trust_proxy_auth=True,
        trust_proxy_auth_dangerously=False,
        environment="development",
        _env_file=None,
    )
    assert s.trust_proxy_auth is False


def test_proxy_auth_trust_enabled_with_explicit_ack():
    """Proxy trust should stay enabled when dangerous mode is explicitly acknowledged."""
    s = Settings(
        mcp_client_auth_enabled=False,
        trust_proxy_auth=True,
        trust_proxy_auth_dangerously=True,
        environment="development",
        _env_file=None,
    )
    assert s.trust_proxy_auth is True


def test_mcp_require_auth_defaults_to_auth_required_true():
    """When unset, MCP_REQUIRE_AUTH should follow AUTH_REQUIRED=true."""
    s = Settings(auth_required=True, mcp_require_auth=None, environment="development", _env_file=None)
    assert s.mcp_require_auth is True


def test_mcp_require_auth_defaults_to_auth_required_false():
    """When unset, MCP_REQUIRE_AUTH should follow AUTH_REQUIRED=false."""
    s = Settings(auth_required=False, mcp_require_auth=None, environment="development", _env_file=None)
    assert s.mcp_require_auth is False


def test_auth_required_true_with_explicit_mcp_permissive_warns(caplog):
    """AUTH_REQUIRED=true with explicit MCP_REQUIRE_AUTH=false should warn."""
    caplog.set_level("WARNING", logger="mcpgateway.config")

    s = Settings(
        auth_required=True,
        mcp_require_auth=False,
        environment="development",
        _env_file=None,
    )

    assert s.auth_required is True
    assert s.mcp_require_auth is False
    assert any("AUTH_REQUIRED=true but MCP_REQUIRE_AUTH=false" in rec.message for rec in caplog.records)


def test_allow_unauthenticated_admin_warns_when_auth_disabled(caplog):
    """Explicit unauthenticated-admin override should emit warning when auth is disabled."""
    caplog.set_level("WARNING", logger="mcpgateway.config")

    s = Settings(
        auth_required=False,
        allow_unauthenticated_admin=True,
        environment="development",
        _env_file=None,
    )

    assert s.auth_required is False
    assert s.allow_unauthenticated_admin is True
    assert any("ALLOW_UNAUTHENTICATED_ADMIN=true acknowledged" in rec.message for rec in caplog.records)


# --------------------------------------------------------------------------- #
#                    Ed25519 key derivation                                    #
# --------------------------------------------------------------------------- #
def test_derive_ed25519_public_key():
    """Valid Ed25519 private key should auto-derive public key."""
    # Third-Party
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    private_key = ed25519.Ed25519PrivateKey.generate()
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()

    s = Settings(ed25519_private_key=pem, environment="development", _env_file=None)
    assert s.ed25519_public_key is not None
    assert "PUBLIC KEY" in s.ed25519_public_key


def test_derive_ed25519_invalid_key_warns():
    """Invalid PEM data should log warning but not raise."""
    s = Settings(ed25519_private_key="not-a-valid-pem-key", environment="development", _env_file=None)  # pragma: allowlist secret
    assert s.ed25519_public_key is None


def test_derive_ed25519_non_ed25519_key_is_ignored():
    """Non-Ed25519 keys should be ignored by the derive_public_keys model validator (config.py:2074)."""
    # Third-Party
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key = ec.generate_private_key(ec.SECP256R1())
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()

    s = Settings(ed25519_private_key=pem, environment="development", _env_file=None)
    assert s.ed25519_public_key is None


# --------------------------------------------------------------------------- #
#                    direct_proxy feature flag defaults                         #
# --------------------------------------------------------------------------- #
def test_direct_proxy_enabled_default_false():
    """mcpgateway_direct_proxy_enabled should default to False."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_direct_proxy_enabled is False


def test_direct_proxy_timeout_default_30():
    """mcpgateway_direct_proxy_timeout should default to 30."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_direct_proxy_timeout == 30


def test_ws_relay_feature_default_false():
    """mcpgateway_ws_relay_enabled should default to False."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_ws_relay_enabled is False


def test_reverse_proxy_feature_default_false():
    """mcpgateway_reverse_proxy_enabled should default to False."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcpgateway_reverse_proxy_enabled is False


def test_hot_server_check_interval_property():
    """hot_server_check_interval should be auto-derived from gateway_auto_refresh_interval."""
    # First-Party
    from mcpgateway.config import Settings

    s = Settings(gateway_auto_refresh_interval=60, environment="development", _env_file=None)
    # hot_server_check_interval defaults to gateway_auto_refresh_interval
    assert s.hot_server_check_interval == 60


def test_gateway_create_oauth_config_non_dict_raises():
    """Test that oauth_config must be a dict object."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config="not a dict",  # Should be dict
        )
    assert "oauth_config must be an object" in str(exc_info.value)


def test_gateway_create_oauth_config_non_string_url_field_raises():
    """Test that oauth_config URL fields must be strings."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "token_url": 12345,  # Should be string
                "client_id": "test-client",
                "client_secret": "test-secret",  # pragma: allowlist secret
            },
        )
    assert "oauth_config.token_url must be a string URL" in str(exc_info.value)


def test_gateway_create_oauth_config_authorization_servers_non_list_raises():
    """Test that oauth_config.authorization_servers must be a list."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "authorization_servers": "not a list",  # Should be list
                "client_id": "test-client",
                "client_secret": "test-secret",  # pragma: allowlist secret
            },
        )
    assert "oauth_config.authorization_servers must be a list" in str(exc_info.value)


def test_gateway_create_oauth_config_authorization_servers_non_string_item_raises():
    """Test that oauth_config.authorization_servers items must be strings."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={
                "authorization_servers": ["https://auth.example.com", 12345],  # Second item not string
                "client_id": "test-client",
                "client_secret": "test-secret",  # pragma: allowlist secret
            },
        )
    assert "oauth_config.authorization_servers[1] must be a string URL" in str(exc_info.value)


@pytest.mark.parametrize("bad", [12345, [], ["https://a.example.com"] * 6, ["https://a.example.com", 7]])
def test_gateway_create_oauth_config_token_issuer_bad_shape_raises(bad):
    """oauth_config.token_issuer must be a URL string or a bounded list of URL strings."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={"token_issuer": bad, "client_id": "test-client", "client_secret": "test-secret"},  # pragma: allowlist secret
        )
    assert "oauth_config.token_issuer must be a URL string or a list" in str(exc_info.value)


def test_gateway_create_oauth_config_token_issuer_accepts_string_and_list():
    """A valid token_issuer string or list passes validation unchanged."""
    for value in ("https://login.example.com", ["https://a.example.com", "https://b.example.com"]):
        gateway = GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={"token_issuer": value, "client_id": "test-client", "client_secret": "test-secret"},  # pragma: allowlist secret
        )
        assert gateway.oauth_config["token_issuer"] == value


@pytest.mark.parametrize("value", ["http://idp", "http://idp:8080/oidc", ["http://idp", "https://login.example.com"]])
def test_gateway_create_oauth_config_token_issuer_accepts_unresolvable_internal_host(value, monkeypatch):
    """token_issuer accepts an issuer on an internal host that does not resolve.

    The gateway never fetches token_issuer; it only compares the value with
    the token iss claim. SSRF and DNS checks must not reject it, even with
    SSRF_DNS_FAIL_CLOSED enabled (issue #7665).

    The unit conftest resolves every host to a public IP, so this test makes
    the idp host unresolvable to reproduce the reporter's environment.
    """
    # Standard
    import socket

    def unresolvable_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host == "idp":
            raise socket.gaierror("Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 443))]

    monkeypatch.setattr("mcpgateway.common.validators.socket.getaddrinfo", unresolvable_getaddrinfo)

    gateway = GatewayCreate(
        name="test-gateway",
        url="https://example.com/sse",
        auth_type="oauth",
        oauth_config={"token_issuer": value, "client_id": "test-client", "client_secret": "test-secret"},  # pragma: allowlist secret
    )
    assert gateway.oauth_config["token_issuer"] == value


@pytest.mark.parametrize("bad", ["idp", "http://", "ftp://idp.example.com", "//idp.example.com"])
def test_gateway_create_oauth_config_token_issuer_rejects_malformed_url(bad):
    """token_issuer skips SSRF and DNS checks only; the URL must stay well formed."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={"token_issuer": bad, "client_id": "test-client", "client_secret": "test-secret"},  # pragma: allowlist secret
        )
    assert "OAuth config token_issuer" in str(exc_info.value)


def test_gateway_create_oauth_config_issuer_still_ssrf_checked():
    """Fetched fields keep the full SSRF validation; only token_issuer skips it (issue #7665)."""
    with pytest.raises(ValidationError) as exc_info:
        GatewayCreate(
            name="test-gateway",
            url="https://example.com/sse",
            auth_type="oauth",
            oauth_config={"issuer": "http://169.254.169.254/latest/meta-data/", "client_id": "test-client", "client_secret": "test-secret"},  # pragma: allowlist secret
        )
    assert "OAuth config issuer" in str(exc_info.value)
    assert "SSRF protection" in str(exc_info.value)


def test_oauth_manager_non_string_token_url_raises():
    """Test that OAuthManager raises error for non-string token_url."""
    from mcpgateway.services.oauth_manager import OAuthError, OAuthManager

    manager = OAuthManager()
    credentials = {
        "client_id": "test-client",
        "client_secret": "test-secret",  # pragma: allowlist secret
        "token_url": 12345,  # Not a string
    }

    with pytest.raises(OAuthError, match="OAuth configuration missing valid token_url"):
        import asyncio

        asyncio.run(manager._client_credentials_flow(credentials))


# --------------------------------------------------------------------------- #
#                    UAID Security Configuration                               #
# --------------------------------------------------------------------------- #
def test_uaid_allow_all_domains_defaults_false(monkeypatch):
    """Verify UAID_ALLOW_ALL_DOMAINS defaults to False (secure default)."""
    monkeypatch.delenv("UAID_ALLOW_ALL_DOMAINS", raising=False)
    settings = Settings(environment="development", _env_file=None)
    assert settings.uaid_allow_all_domains is False


def test_uaid_forward_auth_defaults_true():
    """Verify UAID_FORWARD_AUTH defaults to True (auth forwarding enabled)."""
    settings = Settings(environment="development", _env_file=None)
    assert settings.uaid_forward_auth is True


def test_uaid_allow_all_domains_can_be_enabled():
    """Verify UAID_ALLOW_ALL_DOMAINS can be explicitly enabled (dev mode)."""
    settings = Settings(uaid_allow_all_domains=True, environment="development", _env_file=None)
    assert settings.uaid_allow_all_domains is True


# UAID Domain Allowlist Validation Tests
def test_uaid_allowed_domains_rejects_localhost():
    """Verify validator rejects localhost in domain allowlist."""
    with pytest.raises(ValueError, match="loopback address"):
        Settings(uaid_allowed_domains=["example.com", "localhost"], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_127_0_0_1():
    """Verify validator rejects 127.0.0.1 in domain allowlist."""
    with pytest.raises(ValueError, match="loopback address"):
        Settings(uaid_allowed_domains=["127.0.0.1"], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_link_local():
    """Verify validator rejects link-local addresses (169.254.x.x)."""
    with pytest.raises(ValueError, match="link-local address"):
        Settings(uaid_allowed_domains=["169.254.1.1"], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_private_ips():
    """Verify validator rejects private IP ranges."""
    # Test various private IP ranges
    private_ips = ["10.0.0.1", "192.168.1.1", "172.16.0.1"]
    for ip in private_ips:
        with pytest.raises(ValueError, match="private IP range"):
            Settings(uaid_allowed_domains=[ip], environment="development", _env_file=None)


def test_uaid_allowed_domains_172_range_boundary():
    """Verify only the private 172.16/12 range is rejected."""
    with pytest.raises(ValueError, match="private IP range"):
        Settings(uaid_allowed_domains=["172.20.1.1"], environment="development", _env_file=None)

    settings = Settings(uaid_allowed_domains=["172.32.1.1"], environment="development", _env_file=None)
    assert settings.uaid_allowed_domains == ["172.32.1.1"]


def test_uaid_allowed_domains_rejects_whitespace():
    """Verify validator rejects domains with whitespace."""
    with pytest.raises(ValueError, match="contains whitespace"):
        Settings(uaid_allowed_domains=["example.com", "bad domain.com"], environment="development", _env_file=None)


def test_uaid_allowed_domains_accepts_valid_domains():
    """Verify validator accepts valid public domain names."""
    valid_domains = ["example.com", "gateway.acme.org", "api.partner.io"]
    settings = Settings(uaid_allowed_domains=valid_domains, environment="development", _env_file=None)
    assert settings.uaid_allowed_domains == valid_domains


def test_uaid_allowed_domains_accepts_empty_list():
    """Verify validator accepts empty list (fail-closed default)."""
    settings = Settings(uaid_allowed_domains=[], environment="development", _env_file=None)
    assert settings.uaid_allowed_domains == []


def test_uaid_config_warns_on_contradictory_settings(caplog):
    """Verify warning when both allow_all and allowlist are set."""
    import logging

    # Capture warnings from the config logger
    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        settings = Settings(uaid_allow_all_domains=True, uaid_allowed_domains=["example.com"], environment="development", _env_file=None)

    # Should create settings successfully but log warning
    assert settings.uaid_allow_all_domains is True
    assert settings.uaid_allowed_domains == ["example.com"]

    # Check warning was logged in config module
    assert any("Configuration conflict" in record.message for record in caplog.records), f"Expected warning not found. Log records: {[r.message for r in caplog.records]}"


def test_uaid_allowed_domains_rejects_ipv6_with_brackets():
    """Verify validator rejects IPv6 loopback with bracket notation."""
    with pytest.raises(ValueError, match="loopback address"):
        Settings(uaid_allowed_domains=["[::1]"], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_ipv6_zero_with_brackets():
    """Verify validator rejects IPv6 zero address with bracket notation."""
    with pytest.raises(ValueError, match="loopback address"):
        Settings(uaid_allowed_domains=["[::0]"], environment="development", _env_file=None)


def test_uaid_allowed_domains_multiple_invalid():
    """Verify validator reports all invalid domains when multiple are present."""
    with pytest.raises(ValueError, match="localhost.*127.0.0.1"):
        Settings(uaid_allowed_domains=["localhost", "127.0.0.1", "example.com"], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_loopback_with_port():
    """Verify validator rejects loopback addresses with ports."""
    loopback_with_ports = ["localhost:4444", "127.0.0.1:4444", "[::1]:8080"]
    for domain in loopback_with_ports:
        with pytest.raises(ValueError, match="loopback address"):
            Settings(uaid_allowed_domains=[domain], environment="development", _env_file=None)


def test_uaid_allowed_domains_rejects_link_local_with_port():
    """Verify validator rejects link-local addresses with ports."""
    with pytest.raises(ValueError, match="link-local address"):
        Settings(uaid_allowed_domains=["169.254.1.1:8080"], environment="development", _env_file=None)


def test_uaid_allowed_domains_accepts_valid_with_port():
    """Verify validator accepts valid public domains with ports."""
    settings = Settings(uaid_allowed_domains=["example.com:8443", "gateway.io:4444"], environment="development", _env_file=None)
    assert settings.uaid_allowed_domains == ["example.com:8443", "gateway.io:4444"]


def _pw_heartbeat_warned(caplog):
    """Return True if the primary-worker heartbeat/lease-ttl warning was logged."""
    return any("PRIMARY_WORKER_HEARTBEAT_INTERVAL" in r.getMessage() for r in caplog.records)


def test_primary_worker_heartbeat_warns_when_too_slow(caplog):
    """redis backend: warn when heartbeat_interval >= lease_ttl/2 (lease can expire before renewal)."""
    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings(primary_worker_election_backend="redis", primary_worker_lease_ttl=15, primary_worker_heartbeat_interval=8, _env_file=None)
    assert _pw_heartbeat_warned(caplog)


def test_primary_worker_heartbeat_ok_when_fast_enough(caplog):
    """No warning when heartbeat < lease_ttl/2 on the redis backend."""
    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings(primary_worker_election_backend="redis", primary_worker_lease_ttl=15, primary_worker_heartbeat_interval=5, _env_file=None)
    assert not _pw_heartbeat_warned(caplog)


def test_primary_worker_heartbeat_not_checked_for_filelock(caplog):
    """The heartbeat/lease-ttl check only applies to the redis backend, not filelock."""
    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings(primary_worker_election_backend="filelock", primary_worker_lease_ttl=15, primary_worker_heartbeat_interval=8, _env_file=None)
    assert not _pw_heartbeat_warned(caplog)


def test_primary_worker_heartbeat_warns_at_exact_boundary(caplog):
    """Boundary: heartbeat_interval == lease_ttl/2 warns (the requirement is strictly less than)."""
    # Integer fields, so use an even ttl to hit the exact half: 7 == 14/2.
    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings(primary_worker_election_backend="redis", primary_worker_lease_ttl=14, primary_worker_heartbeat_interval=7, _env_file=None)
    assert _pw_heartbeat_warned(caplog)


# ---------------------------------------------------------------------------
#  GHSA-8pcq-mx48-hjvj — Unconditional secret enforcement regression tests
# ---------------------------------------------------------------------------


def test_placeholder_secret_raises_in_development():
    """__REPLACE_ME__ placeholder is rejected even in development."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="unset placeholder"):
        Settings(
            jwt_secret_key="__REPLACE_ME__run_init-secrets_before_starting",
            environment="development",
            _env_file=None,
        )


def test_placeholder_secret_raises_in_staging():
    """__REPLACE_ME__ placeholder is rejected in staging."""
    from mcpgateway.config import SecurityConfigurationError

    # Use a placeholder long enough (≥ 32 chars) to reach the placeholder check
    # rather than the length-floor check.
    with pytest.raises(SecurityConfigurationError, match="unset placeholder"):
        Settings(
            jwt_secret_key="__REPLACE_ME__padding-to-reach-32-chars-x",
            environment="staging",
            _env_file=None,
        )


def test_placeholder_secret_raises_in_production():
    """__REPLACE_ME__ placeholder is rejected in production."""
    from mcpgateway.config import SecurityConfigurationError

    # Use a placeholder long enough (≥ 32 chars) to reach the placeholder check
    # rather than the length-floor check.
    with pytest.raises(SecurityConfigurationError, match="unset placeholder"):
        Settings(
            jwt_secret_key="__REPLACE_ME__padding-to-reach-32-chars-x",
            environment="production",
            _env_file=None,
        )


def test_weak_secret_raises_in_staging():
    """Known-weak secret is rejected in staging (was already rejected there before fix)."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError):
        Settings(
            jwt_secret_key="my-test-key-but-now-longer-than-32-bytes",  # nosec B106
            environment="staging",
            _env_file=None,
        )


def test_weak_auth_encryption_secret_raises_in_development():
    """Known-weak auth_encryption_secret is rejected unconditionally (including development).

    ``"my-test-salt"`` is 12 chars — below the 32-char length floor — so ``"too short"``
    fires before the weak-value check.  The test accepts either rejection reason.
    """
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError) as exc_info:
        Settings(
            auth_encryption_secret="my-test-salt",  # nosec B106  # pragma: allowlist secret
            environment="development",
            _env_file=None,
        )
    msg = str(exc_info.value)
    assert "too short" in msg or "known-weak/default value" in msg


def test_weak_auth_encryption_secret_long_enough_raises_in_development():
    """Known-weak auth_encryption_secret that is ≥32 chars is still rejected in development.

    Exercises the ``is_weak`` branch of ``validate_security_combinations`` for
    ``auth_encryption_secret``.  ``"my-test-key-but-now-longer-than-32-bytes"`` is in
    ``WEAK_VALUES`` and is long enough to pass the length floor, so the rejection reason
    must be ``"known-weak/default value"``, not ``"too short"``.
    """
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="known-weak/default value"):
        Settings(
            auth_encryption_secret="my-test-key-but-now-longer-than-32-bytes",  # nosec B106  # pragma: allowlist secret
            environment="development",
            _env_file=None,
        )


def test_placeholder_auth_encryption_secret_raises_in_development():
    """__REPLACE_ME__ placeholder on auth_encryption_secret is rejected in development.

    Exercises the ``is_placeholder`` branch of ``validate_security_combinations`` for
    ``auth_encryption_secret`` specifically.  Uses a value ≥32 chars so the length floor
    is not hit first.
    """
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="unset placeholder"):
        Settings(
            auth_encryption_secret="__REPLACE_ME__padding-to-reach-32-chars-x",  # nosec B106  # pragma: allowlist secret
            environment="development",
            _env_file=None,
        )


def test_strong_secrets_accepted_in_all_envs():
    """Strong, non-placeholder secrets pass validation in every environment."""
    strong_jwt = "a-strong-jwt-secret-that-is-long-enough-and-unique-xxxx"  # nosec B105
    strong_enc = "a-strong-enc-secret-that-is-long-enough-and-unique-xxxx"  # nosec B105

    for env in ("development", "staging", "production"):
        s = Settings(
            jwt_secret_key=strong_jwt,
            auth_encryption_secret=strong_enc,
            environment=env,
            _env_file=None,
        )
        assert s.jwt_secret_key.get_secret_value() == strong_jwt
        assert s.auth_encryption_secret.get_secret_value() == strong_enc


def test_empty_secret_raises():
    """Empty jwt_secret_key is rejected unconditionally."""
    from mcpgateway.config import SecurityConfigurationError

    with pytest.raises(SecurityConfigurationError, match="secret is empty"):
        Settings(
            jwt_secret_key="   ",
            environment="development",
            _env_file=None,
        )


def test_init_secrets_patch_mode_writes_strong_values(tmp_path):
    """init_secrets ensure_env_file_secrets replaces placeholder values with strong ones."""
    env_file = tmp_path / ".env"
    env_file.write_text("JWT_SECRET_KEY=__REPLACE_ME__run_init-secrets_before_starting\nAUTH_ENCRYPTION_SECRET=__REPLACE_ME__run_init-secrets_before_starting\n")

    import os as _os

    from mcpgateway.scripts.init_secrets import ensure_env_file_secrets

    # Patch os.environ to isolate the test
    env_backup_jwt = _os.environ.pop("JWT_SECRET_KEY", None)
    env_backup_enc = _os.environ.pop("AUTH_ENCRYPTION_SECRET", None)
    try:
        generated = ensure_env_file_secrets(env_file=str(env_file))
    finally:
        if env_backup_jwt is not None:
            _os.environ["JWT_SECRET_KEY"] = env_backup_jwt
        if env_backup_enc is not None:
            _os.environ["AUTH_ENCRYPTION_SECRET"] = env_backup_enc

    assert "JWT_SECRET_KEY" in generated
    assert "AUTH_ENCRYPTION_SECRET" in generated

    new_jwt = generated["JWT_SECRET_KEY"]
    new_enc = generated["AUTH_ENCRYPTION_SECRET"]

    # Generated values must be non-trivially long (token_urlsafe(32) → 43 chars)
    assert len(new_jwt) >= 32
    assert len(new_enc) >= 32

    # Must not be placeholder or known-weak
    assert not new_jwt.lower().startswith("__replace_me__")
    assert new_jwt.lower() != "changeme"

    # Running Settings() with the generated values must succeed
    s = Settings(
        jwt_secret_key=new_jwt,
        auth_encryption_secret=new_enc,
        environment="development",
        _env_file=None,
    )
    assert s.jwt_secret_key.get_secret_value() == new_jwt


def test_cross_process_consistency_simulated():
    """Verify that a token signed with the same secret the gateway Settings sees is accepted.

    This is a regression guard against any future per-process random generation
    that would desync the gateway's validator from sibling bootstrap containers
    (e.g. register_fast_time) that read JWT_SECRET_KEY from the environment directly.
    """
    import os as _os

    strong_secret = "cross-process-consistency-test-secret-64-chars-long-XXXXXXXX"  # nosec B105  # pragma: allowlist secret

    old_jwt = _os.environ.get("JWT_SECRET_KEY")
    old_enc = _os.environ.get("AUTH_ENCRYPTION_SECRET")
    try:
        _os.environ["JWT_SECRET_KEY"] = strong_secret
        _os.environ["AUTH_ENCRYPTION_SECRET"] = strong_secret

        from mcpgateway.config import get_settings

        get_settings.cache_clear()
        s = get_settings()

        # The secret that Settings loaded must be exactly the env-var value —
        # no per-process random divergence allowed.
        assert s.jwt_secret_key.get_secret_value() == strong_secret
    finally:
        if old_jwt is not None:
            _os.environ["JWT_SECRET_KEY"] = old_jwt
        else:
            _os.environ.pop("JWT_SECRET_KEY", None)
        if old_enc is not None:
            _os.environ["AUTH_ENCRYPTION_SECRET"] = old_enc
        else:
            _os.environ.pop("AUTH_ENCRYPTION_SECRET", None)

        from mcpgateway.config import get_settings as _gs

        _gs.cache_clear()


def test_alembic_env_import_does_not_require_secrets():
    """Importing mcpgateway.alembic.env must not construct Settings().

    alembic env.py defers all imports of mcpgateway.config and mcpgateway.db
    into lazy helper functions (_configure_url / _get_metadata) so that
    commands like ``alembic current`` and ``alembic heads`` work on a fresh
    checkout that has no secrets configured.  This test verifies that the
    module-level import path is safe even when environment variables are absent.
    """
    import importlib
    import os
    import sys

    # Pop any previously cached module to force a fresh import.
    sys.modules.pop("mcpgateway.alembic.env", None)

    # Remove the real secret env-vars so that Settings() would raise if called.
    env_backup = {}
    for key in ("JWT_SECRET_KEY", "AUTH_ENCRYPTION_SECRET"):
        env_backup[key] = os.environ.pop(key, None)

    try:
        # This must not raise SecurityConfigurationError — the module-level code
        # must not call Settings() at import time.
        env_mod = importlib.import_module("mcpgateway.alembic.env")
        # Basic sanity: the module exposes the expected helpers.
        assert callable(env_mod.run_migrations_offline)
        assert callable(env_mod.run_migrations_online)
        assert callable(env_mod._inside_alembic)
        # When imported outside Alembic CLI, _inside_alembic() must return False.
        assert env_mod._inside_alembic() is False
    finally:
        # Restore env-vars.
        for key, val in env_backup.items():
            if val is not None:
                os.environ[key] = val
        sys.modules.pop("mcpgateway.alembic.env", None)


def test_csrf_secret_key_is_a_secret_and_falls_back_to_jwt_secret():
    """CSRF key must be SecretStr, and must still inherit the JWT secret when unset."""
    # Third-Party
    from pydantic import SecretStr

    # First-Party
    from mcpgateway.config import Settings

    jwt_value = "config-test-jwt-canary-DO-NOT-USE-IN-PRODUCTION-0123456789"  # pragma: allowlist secret
    cfg = Settings(jwt_secret_key=jwt_value, database_url="sqlite:///:memory:", environment="development")

    assert isinstance(cfg.csrf_secret_key, SecretStr)
    # The fallback still fires: SecretStr("") is truthy, so a naive
    # `if not self.csrf_secret_key` would silently leave the key empty.
    assert cfg.csrf_secret_key.get_secret_value() == jwt_value

    explicit = "config-test-csrf-canary-DO-NOT-USE-IN-PRODUCTION-0123456789"  # pragma: allowlist secret
    cfg2 = Settings(
        jwt_secret_key=jwt_value,
        csrf_secret_key=explicit,
        database_url="sqlite:///:memory:",
        environment="development",
    )
    assert cfg2.csrf_secret_key.get_secret_value() == explicit


def test_min_secret_length_below_floor_raises_validation_error():
    """Regression: MIN_SECRET_LENGTH=0 (or any value < 32) must raise ValidationError at
    Settings() construction time, not silently pass through to validate_security_combinations().

    The field uses Field(ge=_MIN_SECRET_LENGTH) so the guard lives at the Pydantic layer —
    the error is ValidationError, not SecurityConfigurationError.
    """
    # Standard
    import os

    # Third-Party
    from pydantic import ValidationError

    # First-Party
    from mcpgateway.config import Settings

    strong = "a" * 8 + "B" * 8 + "1" * 8 + "!" * 8  # 32 chars, mixed entropy
    import secrets as _secrets

    strong = _secrets.token_urlsafe(32)

    with pytest.raises(ValidationError) as exc_info:
        Settings(
            jwt_secret_key=strong,
            auth_encryption_secret=strong,
            min_secret_length=0,
            database_url="sqlite:///:memory:",
            environment="development",
        )
    # Confirm the error is about min_secret_length, not some other field
    assert "min_secret_length" in str(exc_info.value).lower() or "greater than or equal" in str(exc_info.value).lower()


# --------------------------------------------------------------------------- #
#                    mcp_client_connect_mode                                     #
# --------------------------------------------------------------------------- #
def test_mcp_client_connect_mode_defaults_to_auto():
    """Library default is 'auto'."""
    s = Settings(_env_file=None)
    assert s.mcp_client_connect_mode == "auto"


@pytest.mark.parametrize("valid_value", ["auto", "legacy"])
def test_mcp_client_connect_mode_accepts_valid_values(valid_value):
    """Both 'auto' and 'legacy' must be accepted explicitly."""
    s = Settings(mcp_client_connect_mode=valid_value, _env_file=None)
    assert s.mcp_client_connect_mode == valid_value


def test_mcp_client_connect_mode_rejects_invalid_value():
    """An invalid value must raise ValidationError at Settings construction."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(mcp_client_connect_mode="bogus", _env_file=None)
    assert "mcp_client_connect_mode" in str(exc_info.value)


def test_mcp_client_connect_mode_env_var_honored(monkeypatch):
    """MCP_CLIENT_CONNECT_MODE=legacy must be honoured."""
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",  # Avoid the auth-gated password checks; this test covers the connect mode only
        "MCP_CLIENT_CONNECT_MODE": "legacy",
    }
    monkeypatch.delenv("MCP_CLIENT_CONNECT_MODE", raising=False)
    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert s.mcp_client_connect_mode == "legacy"


# --------------------------------------------------------------------------- #
#                    mcp_inbound_protocol_mode                                  #
# --------------------------------------------------------------------------- #
def test_mcp_inbound_protocol_mode_defaults_to_auto():
    """Library default is 'auto'."""
    s = Settings(_env_file=None)
    assert s.mcp_inbound_protocol_mode == "auto"


@pytest.mark.parametrize("valid_value", ["auto", "legacy"])
def test_mcp_inbound_protocol_mode_accepts_valid_values(valid_value):
    """Both 'auto' and 'legacy' must be accepted explicitly."""
    s = Settings(mcp_inbound_protocol_mode=valid_value, _env_file=None)
    assert s.mcp_inbound_protocol_mode == valid_value


def test_mcp_inbound_protocol_mode_rejects_invalid_value():
    """An invalid value must raise ValidationError at Settings construction."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(mcp_inbound_protocol_mode="bogus", _env_file=None)
    assert "mcp_inbound_protocol_mode" in str(exc_info.value)


def test_mcp_inbound_protocol_mode_env_var_honored(monkeypatch):
    """MCP_INBOUND_PROTOCOL_MODE=legacy must be honoured."""
    dummy_env = {
        "JWT_SECRET_KEY": _TEST_JWT_SECRET,
        "AUTH_ENCRYPTION_SECRET": _TEST_ENC_SECRET,
        "EMAIL_AUTH_ENABLED": "false",  # Avoid the auth-gated password checks; this test covers the protocol mode only
        "MCP_INBOUND_PROTOCOL_MODE": "legacy",
    }
    monkeypatch.delenv("MCP_INBOUND_PROTOCOL_MODE", raising=False)
    with patch.dict(os.environ, dummy_env, clear=True):
        s = Settings(_env_file=None)
        assert s.mcp_inbound_protocol_mode == "legacy"


# --------------------------------------------------------------------------- #
#                    _parse_mcp_origin_sets                                    #
# --------------------------------------------------------------------------- #
# _parse_allowed_origins (unified validator for allowed_origins, mcp_allowed_origins,
# mcp_allowed_hosts)
# --------------------------------------------------------------------------- #
def test_parse_mcp_origin_sets_json_array():
    """JSON array string is parsed into a set."""
    result = Settings._parse_allowed_origins('["https://a.com","https://b.com"]')
    assert result == {"https://a.com", "https://b.com"}


def test_parse_mcp_origin_sets_csv_string():
    """Comma-separated string is parsed into a set."""
    result = Settings._parse_allowed_origins("https://x.com , https://y.com")
    assert result == {"https://x.com", "https://y.com"}


def test_parse_mcp_origin_sets_empty_string():
    """Blank string returns empty set."""
    assert Settings._parse_allowed_origins("") == set()
    assert Settings._parse_allowed_origins("   ") == set()


def test_parse_mcp_origin_sets_quoted_string():
    """Outer quote pair is stripped before parsing."""
    result = Settings._parse_allowed_origins('"https://a.com,https://b.com"')
    assert "https://a.com" in result
    assert "https://b.com" in result


def test_parse_mcp_origin_sets_set_passthrough():
    """An already-parsed set is returned as-is."""
    assert Settings._parse_allowed_origins({"https://a.com"}) == {"https://a.com"}


def test_parse_mcp_origin_sets_list_passthrough():
    """A list is converted to a set."""
    assert Settings._parse_allowed_origins(["https://a.com", "https://b.com"]) == {"https://a.com", "https://b.com"}


def test_parse_mcp_origin_sets_unknown_type_returns_empty():
    """An unrecognised type (e.g. int) falls back to empty set."""
    assert Settings._parse_allowed_origins(42) == set()  # type: ignore[arg-type]


def test_mcp_allowed_origins_settings_field():
    """mcp_allowed_origins is parsed correctly when passed to Settings."""
    s = Settings(mcp_allowed_origins="https://trusted.example.com", environment="development", _env_file=None)
    assert "https://trusted.example.com" in s.mcp_allowed_origins


def test_mcp_allowed_hosts_settings_field():
    """mcp_allowed_hosts is parsed correctly when passed to Settings."""
    s = Settings(mcp_allowed_hosts="myapp.example.com:4444,myapp.example.com:*", environment="development", _env_file=None)
    assert "myapp.example.com:4444" in s.mcp_allowed_hosts
    assert "myapp.example.com:*" in s.mcp_allowed_hosts


def test_mcp_allowed_origins_default_empty():
    """mcp_allowed_origins defaults to empty set."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcp_allowed_origins == set()


def test_mcp_allowed_hosts_default_empty():
    """mcp_allowed_hosts defaults to empty set."""
    s = Settings(environment="development", _env_file=None)
    assert s.mcp_allowed_hosts == set()


def test_argon2id_defaults_meet_owasp_floor(monkeypatch):
    """The test suite lowers Argon2id cost through env vars; the shipped defaults must stay at or above the OWASP minimum (CWE-916)."""
    monkeypatch.delenv("ARGON2ID_TIME_COST", raising=False)
    monkeypatch.delenv("ARGON2ID_MEMORY_COST", raising=False)
    s = Settings(environment="development", _env_file=None)
    assert s.argon2id_time_cost >= 2
    assert s.argon2id_memory_cost >= 19456  # KiB (19 MiB)


class _TestEndpointSetting(NamedTuple):
    """One ``/admin/gateways/test`` setting: its field, and an env value with the value it parses to."""

    field: str
    legacy_value: str
    legacy_expected: object
    new_value: str
    new_expected: object
    constructor_value: object


_TEST_ENDPOINT_ENV = {
    "ALLOWED_HOSTS": _TestEndpointSetting("gateway_test_allowed_hosts", '["a.example.com"]', ["a.example.com"], '["b.example.com"]', ["b.example.com"], ["c.example.com"]),
    "ALLOW_REGISTERED_ONLY": _TestEndpointSetting("gateway_test_allow_registered_only", "false", False, "true", True, False),
    "DNS_TIMEOUT": _TestEndpointSetting("gateway_test_dns_timeout", "7", 7.0, "9", 9.0, 11.0),
}


def _clear_test_endpoint_env(monkeypatch):
    """Remove every name of the ``/admin/gateways/test`` settings from the environment."""
    for name in _TEST_ENDPOINT_ENV:
        monkeypatch.delenv(f"GATEWAY_TEST_{name}", raising=False)
        monkeypatch.delenv(f"MCP_SERVER_TEST_{name}", raising=False)


@pytest.mark.parametrize("suffix", sorted(_TEST_ENDPOINT_ENV))
def test_mcp_server_test_endpoint_settings_accept_both_prefixes(monkeypatch, suffix):
    """Read the MCP-server name, the legacy gateway name, and prefer the MCP-server name (#6544)."""
    setting = _TEST_ENDPOINT_ENV[suffix]
    legacy, new = f"GATEWAY_TEST_{suffix}", f"MCP_SERVER_TEST_{suffix}"
    _clear_test_endpoint_env(monkeypatch)

    monkeypatch.setenv(legacy, setting.legacy_value)
    assert getattr(Settings(_env_file=None), setting.field) == setting.legacy_expected

    monkeypatch.delenv(legacy)
    monkeypatch.setenv(new, setting.new_value)
    assert getattr(Settings(_env_file=None), setting.field) == setting.new_expected

    monkeypatch.setenv(legacy, setting.legacy_value)
    assert getattr(Settings(_env_file=None), setting.field) == setting.new_expected


@pytest.mark.parametrize("suffix", sorted(_TEST_ENDPOINT_ENV))
def test_mcp_server_test_endpoint_settings_accept_field_names(monkeypatch, suffix):
    """Keep every field name usable as a constructor argument."""
    setting = _TEST_ENDPOINT_ENV[suffix]
    _clear_test_endpoint_env(monkeypatch)
    assert getattr(Settings(_env_file=None, **{setting.field: setting.constructor_value}), setting.field) == setting.constructor_value


def test_mcp_server_test_endpoint_settings_environment_beats_dotenv_across_prefixes(monkeypatch, tmp_path):
    """A variable in the environment beats the .env file, even when the file uses the MCP_SERVER_ name (#6544)."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("MCP_SERVER_TEST_DNS_TIMEOUT=7\n")
    monkeypatch.delenv("MCP_SERVER_TEST_DNS_TIMEOUT", raising=False)
    monkeypatch.setenv("GATEWAY_TEST_DNS_TIMEOUT", "9")
    assert Settings(_env_file=str(dotenv)).gateway_test_dns_timeout == 9.0

    monkeypatch.delenv("GATEWAY_TEST_DNS_TIMEOUT")
    assert Settings(_env_file=str(dotenv)).gateway_test_dns_timeout == 7.0

    dotenv.write_text("GATEWAY_TEST_DNS_TIMEOUT=6\nMCP_SERVER_TEST_DNS_TIMEOUT=7\n")
    assert Settings(_env_file=str(dotenv)).gateway_test_dns_timeout == 7.0


_CONFLICT_WARNING = "are both set with different values"


@pytest.mark.parametrize("suffix", sorted(_TEST_ENDPOINT_ENV))
def test_conflicting_test_endpoint_names_in_the_environment_log_a_warning(monkeypatch, caplog, suffix):
    """Warn, without printing the values, when both names differ within the environment (#6544)."""
    setting = _TEST_ENDPOINT_ENV[suffix]
    _clear_test_endpoint_env(monkeypatch)
    monkeypatch.setenv(f"GATEWAY_TEST_{suffix}", setting.legacy_value)
    monkeypatch.setenv(f"MCP_SERVER_TEST_{suffix}", setting.new_value)

    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings(_env_file=None)

    warning = next(record.getMessage() for record in caplog.records if _CONFLICT_WARNING in record.getMessage())
    assert f"MCP_SERVER_TEST_{suffix}" in warning and f"GATEWAY_TEST_{suffix}" in warning and "the environment" in warning
    assert setting.legacy_value not in warning and setting.new_value not in warning


def test_conflicting_test_endpoint_names_in_the_dotenv_file_log_a_warning(monkeypatch, caplog, tmp_path):
    """Warn when both names differ within the .env file (#6544)."""
    _clear_test_endpoint_env(monkeypatch)
    (tmp_path / ".env").write_text("GATEWAY_TEST_DNS_TIMEOUT=6\nmcp_server_test_dns_timeout=7\n")
    monkeypatch.chdir(tmp_path)

    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings()

    assert any(_CONFLICT_WARNING in record.getMessage() and "the .env file" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "dotenv_text, environment",
    [
        pytest.param("", {"GATEWAY_TEST_DNS_TIMEOUT": "7", "MCP_SERVER_TEST_DNS_TIMEOUT": "7"}, id="same-value-in-the-environment"),
        pytest.param("", {"GATEWAY_TEST_DNS_TIMEOUT": "7"}, id="one-name-only"),
        pytest.param("MCP_SERVER_TEST_DNS_TIMEOUT=7\n", {"GATEWAY_TEST_DNS_TIMEOUT": "9"}, id="different-names-in-different-sources"),
    ],
)
def test_no_warning_unless_both_names_differ_within_one_source(monkeypatch, caplog, tmp_path, dotenv_text, environment):
    """A source that agrees with itself, or sets one name, does not warn. The environment-over-.env rule needs no warning."""
    _clear_test_endpoint_env(monkeypatch)
    (tmp_path / ".env").write_text(dotenv_text)
    monkeypatch.chdir(tmp_path)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    with caplog.at_level(logging.WARNING, logger="mcpgateway.config"):
        Settings()

    assert not any(_CONFLICT_WARNING in record.getMessage() for record in caplog.records)
