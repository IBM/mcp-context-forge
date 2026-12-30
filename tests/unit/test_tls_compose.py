# -*- coding: utf-8 -*-
"""Location: ./tests/unit/test_tls_compose.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Regression tests for the Compose TLS workflows.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess


import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _compose_config(*files: str) -> dict:
    result = subprocess.run(
        ["docker", "compose", *sum((["-f", file] for file in files), []), "--profile", "tls", "config", "--format", "json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_nginx_tls_selects_http_or_https_gateway_scheme_per_compose_stack() -> None:
    nginx_only = _compose_config("docker-compose.yml")
    end_to_end = _compose_config("docker-compose.yml", "docker-compose.gateway-tls.yml")

    assert nginx_only["services"]["nginx_tls"]["environment"]["GATEWAY_SCHEME"] == "http"
    assert end_to_end["services"]["nginx_tls"]["environment"]["GATEWAY_SCHEME"] == "https"
    nginx_config = (REPO_ROOT / "infra/nginx/nginx-tls.conf").read_text(encoding="utf-8")
    entrypoint = (REPO_ROOT / "infra/nginx/docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "proxy_pass __GATEWAY_SCHEME__://gateway_backend;" in nginx_config
    assert 'sed -i "s/__GATEWAY_SCHEME__/$GATEWAY_SCHEME/g" "$NGINX_CONF"' in entrypoint


def test_compose_tls_e2e_pins_gateway_to_one_published_port() -> None:
    result = subprocess.run(
        ["make", "-n", "compose-tls-e2e"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert "--scale nginx=0 --scale gateway=1" in result.stdout


def test_nginx_tls_documents_unsupported_dynamic_resolution() -> None:
    config = (REPO_ROOT / "infra/nginx/nginx-tls.conf").read_text(encoding="utf-8")

    assert "server gateway:4444 max_fails=0;" in config
    assert "`resolve` is unsupported by the bundled nginx image" in config


def assert_gateway_origin_headers(config: str) -> None:
    """Check each proxy location that defines its own upstream headers."""
    locations = re.split(r"(?m)^\s*location\s+", config)[1:]
    proxied = [location for location in locations if re.search(r"(?m)^\s*proxy_pass ", location)]
    assert proxied
    for location in proxied:
        headers = re.findall(r"(?m)^\s*proxy_set_header\s+(X-Forwarded-\S+)\s+([^;]+);", location)
        expected = [("X-Forwarded-Proto", "$scheme"), ("X-Forwarded-Host", '""')]
        if not location.startswith("= /health "):
            expected.append(("X-Forwarded-For", "$proxy_add_x_forwarded_for"))
        assert sorted(headers) == sorted(expected), location.splitlines()[0]


@pytest.mark.parametrize("service", ["nginx", "nginx_tls"])
def test_compose_nginx_proxy_sets_origin_headers(service: str) -> None:
    """Check gateway origin headers in the nginx files mounted by Compose."""
    services = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    source = next(volume.split(":", 1)[0] for volume in services[service]["volumes"] if ":/etc/nginx/nginx.conf:" in volume)
    assert_gateway_origin_headers((REPO_ROOT / source).read_text(encoding="utf-8"))
