# -*- coding: utf-8 -*-
"""Location: ./tests/unit/test_gunicorn_config.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the ``gunicorn.config.py`` ``post_fork`` hook.

Covers two concerns of the hook:

- **Engine / Redis pool reset on fork** (``TestPostForkHook``): each worker
  disposes the inherited SQLAlchemy engine pool and resets the Redis client.

- **Per-worker WORKER_ID rebind (#4557)**: the load-bearing fix behind PR #4981.
  With ``--preload``, ``mcpgateway.services.session_affinity.WORKER_ID`` is
  captured at import time in the master process, so every forked worker would
  otherwise inherit ``{hostname}:1`` (the master's PID). A shared WORKER_ID
  collapses the per-worker pub/sub channels and makes every forwarded request
  execute on all workers in the container (24x broadcast amplification observed
  in #4557). The ``post_fork`` hook recomputes WORKER_ID per worker to restore
  single-executor forwarding, and wraps the rebind in a broad ``except`` that
  logs a ``warning`` referencing #4557 so silent fallback can't drift production
  back into the amplification state.
"""

# Future
from __future__ import annotations

# Standard
import importlib.util
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# Third-Party
from gunicorn.config import Config
import pytest

# Load gunicorn.config.py as a module (it has a dot in the name, so we need importlib)
project_root = Path(__file__).parent.parent.parent
gunicorn_config_path = project_root / "gunicorn.config.py"

spec = importlib.util.spec_from_file_location("gunicorn_config", gunicorn_config_path)
gunicorn_config = importlib.util.module_from_spec(spec)
sys.modules["gunicorn_config"] = gunicorn_config
spec.loader.exec_module(gunicorn_config)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_GUNICORN_CONFIG_PATH = _REPO_ROOT / "gunicorn.config.py"


def _load_gunicorn_config():
    """Import ``gunicorn.config`` from the repo root by file path.

    ``gunicorn.config.py`` sits at the repo root, not on ``sys.path``, so
    a plain ``import gunicorn.config`` doesn't reach it. Loading via spec
    keeps the test hermetic and avoids polluting ``sys.modules`` with a
    name that collides with the real ``gunicorn`` package.
    """
    spec = importlib.util.spec_from_file_location("_gunicorn_config_under_test", _GUNICORN_CONFIG_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_fake_server() -> SimpleNamespace:
    """Build a minimal gunicorn-server stand-in exposing ``log.info/warning/error``."""
    return SimpleNamespace(log=MagicMock())


def test_gateway_worker_disables_proxy_headers():
    """Keep Uvicorn worker defaults and normalize proxy headers in the gateway."""
    config = Config()
    config.set("worker_class", gunicorn_config.worker_class)
    config.set("forwarded_allow_ips", "192.0.2.10")
    worker_class = config.worker_class
    assert worker_class.CONFIG_KWARGS == {**worker_class.__bases__[0].CONFIG_KWARGS, "proxy_headers": False}
    with patch("uvicorn.workers.logging"):
        worker = worker_class(0, 0, [], None, 30, config, MagicMock())
    try:
        assert worker.config.proxy_headers is False
    finally:
        worker.tmp.close()


@pytest.fixture
def fake_worker() -> SimpleNamespace:
    """A gunicorn-worker stand-in with a stable PID."""
    return SimpleNamespace(pid=4242)


class TestPostForkHook:
    """Test the post_fork() hook in gunicorn.config.py."""

    def test_post_fork_disposes_engine_with_close_false(self):
        """Test that post_fork() calls engine.dispose(close=False) successfully."""
        # Mock server and worker
        mock_server = MagicMock()
        mock_worker = MagicMock()
        mock_worker.pid = 12345

        # Mock the engine
        mock_engine = MagicMock()
        mock_db_module = MagicMock()
        mock_db_module.engine = mock_engine

        mock_redis_module = MagicMock()

        with patch.dict("sys.modules", {"mcpgateway.db": mock_db_module, "mcpgateway.utils.redis_client": mock_redis_module}):
            gunicorn_config.post_fork(mock_server, mock_worker)

        # Verify engine.dispose(close=False) was called
        mock_engine.dispose.assert_called_once_with(close=False)

        # Verify logging
        mock_server.log.info.assert_any_call("Worker spawned (pid: %s)", 12345)
        mock_server.log.info.assert_any_call("SQLAlchemy engine pool reset for worker %s", 12345)

    def test_post_fork_logs_warning_on_engine_dispose_failure(self):
        """Test that post_fork() logs warning when engine.dispose() fails."""
        mock_server = MagicMock()
        mock_worker = MagicMock()
        mock_worker.pid = 12345

        # Mock engine that raises exception on dispose
        mock_engine = MagicMock()
        mock_engine.dispose.side_effect = RuntimeError("Connection pool error")
        mock_db_module = MagicMock()
        mock_db_module.engine = mock_engine

        mock_redis_module = MagicMock()

        with patch.dict("sys.modules", {"mcpgateway.db": mock_db_module, "mcpgateway.utils.redis_client": mock_redis_module}):
            # Should not raise - exception is caught
            gunicorn_config.post_fork(mock_server, mock_worker)

        # Verify the engine-pool warning was logged. Search among all warning calls
        # rather than asserting it was the only one: post_fork may emit other warnings
        # (e.g. the affinity rebind) depending on configuration, so assert_called_once()
        # would be brittle.
        engine_warnings = [c for c in mock_server.log.warning.call_args_list if c.args and "Failed to reset SQLAlchemy engine pool" in str(c.args[0])]
        assert engine_warnings, "expected a warning about engine pool reset failure"
        warning_call = engine_warnings[0].args
        assert "Connection pool error" in str(warning_call[1])

    def test_post_fork_resets_redis_client(self):
        """Test that post_fork() resets Redis client state."""
        mock_server = MagicMock()
        mock_worker = MagicMock()
        mock_worker.pid = 12345

        mock_engine = MagicMock()
        mock_db_module = MagicMock()
        mock_db_module.engine = mock_engine

        mock_reset_client = MagicMock()
        mock_redis_module = MagicMock()
        mock_redis_module._reset_client = mock_reset_client

        with patch.dict("sys.modules", {"mcpgateway.db": mock_db_module, "mcpgateway.utils.redis_client": mock_redis_module}):
            gunicorn_config.post_fork(mock_server, mock_worker)

        # Verify Redis client reset was called
        mock_reset_client.assert_called_once()

    def test_post_fork_handles_redis_import_error(self):
        """Test that post_fork() handles Redis ImportError gracefully."""
        mock_server = MagicMock()
        mock_worker = MagicMock()
        mock_worker.pid = 12345

        mock_engine = MagicMock()
        mock_db_module = MagicMock()
        mock_db_module.engine = mock_engine

        # Simulate redis_client module not available by not including it in sys.modules
        with patch.dict("sys.modules", {"mcpgateway.db": mock_db_module, "mcpgateway.utils.redis_client": None}):
            # Should not raise - ImportError is caught
            gunicorn_config.post_fork(mock_server, mock_worker)

        # Should still complete successfully
        mock_server.log.info.assert_any_call("Worker spawned (pid: %s)", 12345)
        mock_server.log.info.assert_any_call("SQLAlchemy engine pool reset for worker %s", 12345)


def test_get_worker_id_reads_live_pid(monkeypatch):
    """``get_worker_id()`` derives the id from the live PID at call time."""
    # First-Party
    from mcpgateway.services import session_affinity

    monkeypatch.setattr(session_affinity.os, "getpid", lambda: 4242)
    assert session_affinity.get_worker_id() == f"{socket.gethostname()}:4242"


def test_post_fork_does_not_rebind_worker_id_constant_enabled(fake_worker, monkeypatch):
    """With the affinity flag on, ``post_fork`` must not set a module-level ``WORKER_ID``."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services import session_affinity

    monkeypatch.setattr(settings, "mcpgateway_session_affinity_enabled", True)
    cfg = _load_gunicorn_config()
    cfg.post_fork(_make_fake_server(), fake_worker)
    assert not hasattr(session_affinity, "WORKER_ID")


def test_post_fork_does_not_rebind_worker_id_constant_disabled(fake_worker, monkeypatch):
    """With the affinity flag off, ``post_fork`` likewise sets no ``WORKER_ID``."""
    # First-Party
    from mcpgateway.config import settings
    from mcpgateway.services import session_affinity

    monkeypatch.setattr(settings, "mcpgateway_session_affinity_enabled", False)
    cfg = _load_gunicorn_config()
    cfg.post_fork(_make_fake_server(), fake_worker)
    assert not hasattr(session_affinity, "WORKER_ID")


class TestOnStartingHook:
    """Test the on_starting() hook in gunicorn.config.py."""

    def test_on_starting_normalizes_digit_ssl_version(self, monkeypatch):
        """Test that string digit ssl_version (e.g. '5') is converted to int."""
        monkeypatch.setenv("SSL", "true")
        cfg_module = _load_gunicorn_config()

        mock_server = _make_fake_server()
        mock_cfg = MagicMock()
        mock_cfg.ssl_version = "5"
        mock_server.cfg = mock_cfg

        cfg_module.on_starting(mock_server)
        mock_cfg.set.assert_called_once_with("ssl_version", 5)

    def test_on_starting_normalizes_protocol_constant_name(self, monkeypatch):
        """Test that PROTOCOL_* name is resolved to ssl constant."""
        import ssl
        monkeypatch.setenv("SSL", "true")
        cfg_module = _load_gunicorn_config()

        mock_server = _make_fake_server()
        mock_cfg = MagicMock()
        mock_cfg.ssl_version = "PROTOCOL_TLS"
        mock_server.cfg = mock_cfg

        cfg_module.on_starting(mock_server)
        mock_cfg.set.assert_called_once_with("ssl_version", ssl.PROTOCOL_TLS)

    def test_on_starting_unrecognized_ssl_version_logs_warning_and_does_not_crash(self, monkeypatch):
        """Test that unrecognized string ssl_version logs a warning, does not set, and does not crash."""
        monkeypatch.setenv("SSL", "true")
        cfg_module = _load_gunicorn_config()

        mock_server = _make_fake_server()
        mock_cfg = MagicMock()
        mock_cfg.ssl_version = "NOT_A_VALID_SSL_VERSION"
        mock_server.cfg = mock_cfg

        cfg_module.on_starting(mock_server)
        mock_cfg.set.assert_not_called()
        assert mock_server.log.warning.called
        warning_call_args = mock_server.log.warning.call_args
        assert "Unrecognized SSL_VERSION value" in str(warning_call_args)

    def test_on_starting_exception_in_normalization_logs_warning(self, monkeypatch):
        """Test that exceptions during normalization log a warning and don't crash."""
        monkeypatch.setenv("SSL", "true")
        cfg_module = _load_gunicorn_config()

        mock_server = _make_fake_server()
        mock_cfg = MagicMock()
        mock_cfg.ssl_version = "5"
        mock_cfg.set.side_effect = RuntimeError("failed to set")
        mock_server.cfg = mock_cfg

        cfg_module.on_starting(mock_server)
        assert mock_server.log.warning.called
        warning_msg = str(mock_server.log.warning.call_args)
        assert "Failed to normalize Gunicorn ssl_version setting" in warning_msg

    def test_on_starting_ssl_disabled_skips_normalization(self, monkeypatch):
        """Test that when SSL is false/unset, normalization is skipped."""
        monkeypatch.setenv("SSL", "false")
        cfg_module = _load_gunicorn_config()

        mock_server = _make_fake_server()
        mock_cfg = MagicMock()
        mock_cfg.ssl_version = "5"
        mock_server.cfg = mock_cfg

        cfg_module.on_starting(mock_server)
        mock_cfg.set.assert_not_called()
