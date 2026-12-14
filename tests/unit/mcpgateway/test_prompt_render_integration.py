# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_prompt_render_integration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify prompt rendering configuration, API errors, and application lifecycle.
"""

# Standard
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
from pydantic import ValidationError
import pytest
from starlette.requests import Request

# First-Party
from mcpgateway.config import Settings
from mcpgateway.utils.sandbox_pool import SandboxBusy, SandboxTimeout, SandboxUnavailable


def test_prompt_legacy_configuration_ranges():
    """Preserve positive legacy cache, output, and timeout values."""
    configured = Settings(prompt_cache_size=1024, max_prompt_size=32 * 1024 * 1024, prompt_render_timeout=120, _env_file=None)
    assert configured.prompt_cache_size == 1024
    assert configured.max_prompt_size == 32 * 1024 * 1024
    assert configured.prompt_render_timeout == 120
    assert Settings(prompt_render_timeout=0.25, _env_file=None).prompt_render_timeout == 0.25


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_prompt_fallback_rejects_shared_environments(environment):
    """Reject the development override in production and staging."""
    with pytest.raises(ValidationError, match="requires ENVIRONMENT=development"):
        Settings(environment=environment, prompt_render_allow_inprocess_dev=True, _env_file=None)


@pytest.mark.parametrize(
    "field,value",
    [("prompt_cache_size", 0), ("max_prompt_size", -1), ("prompt_render_timeout", 0), ("prompt_render_timeout", float("inf")), ("prompt_render_queue_size", -1), ("prompt_render_queue_timeout", 61)],
)
def test_prompt_configuration_rejects_invalid_limits(field, value):
    """Reject non-positive legacy limits and invalid bounded queue settings."""
    with pytest.raises(ValidationError):
        Settings(**{field: value}, _env_file=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status", [(SandboxBusy("full"), 503), (SandboxTimeout("deadline"), 504), (SandboxUnavailable("unavailable"), 503)])
async def test_prompt_endpoint_maps_worker_failures(monkeypatch, error, status):
    """Return retryable statuses without classifying worker failures as invalid input."""
    # First-Party
    from mcpgateway import main

    monkeypatch.setattr(main, "prompt_service", SimpleNamespace(get_prompt=AsyncMock(side_effect=error)))
    monkeypatch.setattr(main, "get_scoped_resource_access_context", lambda request, user: ("reader@example.com", None))
    request = Request({"type": "http", "headers": []})
    response = await inspect.unwrap(main.get_prompt)(request, "prompt", {"who": "World"}, MagicMock(), {"email": "reader@example.com"})
    assert response.status_code == status
    assert response.headers.get("Retry-After") == ("1" if status == 503 else None)


@pytest.mark.asyncio
async def test_prompt_pool_lifecycle_start_and_shutdown(monkeypatch):
    """Warm prompt workers before bootstrap and stop them during shutdown."""
    # First-Party
    from mcpgateway import main

    # Local
    from tests.unit.mcpgateway.test_main import _stub_lifespan_dependencies

    _stub_lifespan_dependencies(monkeypatch, main)
    calls = []
    hooks = ("start_validation_pool", "start_cel_pool", "start_prompt_pool", "shutdown_validation_pool", "shutdown_cel_pool", "shutdown_prompt_pool")
    for name in hooks:
        monkeypatch.setattr(main, name, lambda name=name: calls.append(name))
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", AsyncMock(side_effect=lambda: calls.append("bootstrap_db")))
    async with main.lifespan(main.app):
        assert calls == ["start_validation_pool", "start_cel_pool", "start_prompt_pool", "bootstrap_db"]
    assert calls[4:] == ["shutdown_validation_pool", "shutdown_cel_pool", "shutdown_prompt_pool"]


@pytest.mark.asyncio
async def test_prompt_pool_startup_failure_aborts_boot(monkeypatch):
    """Refuse to start the gateway when protected prompt workers cannot start."""
    # First-Party
    from mcpgateway import main

    # Local
    from tests.unit.mcpgateway.test_main import _stub_lifespan_dependencies

    _stub_lifespan_dependencies(monkeypatch, main)

    def fail():
        """Reject the simulated allocation boundary."""
        raise SandboxUnavailable("allocation boundary unavailable")

    monkeypatch.setattr(main, "start_prompt_pool", fail)
    bootstrap = AsyncMock()
    monkeypatch.setattr("mcpgateway.bootstrap_db.main", bootstrap)
    with pytest.raises(SandboxUnavailable):
        async with main.lifespan(main.app):
            pytest.fail("gateway started without prompt isolation")
    bootstrap.assert_not_awaited()
