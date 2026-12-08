# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/plugins/plugins/external_clamav/test_clamav_remote.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for ClamAVRemotePlugin (direct import, eicar_only mode).
"""

# Standard
import socket
import types
from unittest.mock import MagicMock

# Third-Party
from cpex.framework import (
    GlobalContext,
    PluginConfig,
    PluginContext,
    ResourceHookType,
    ResourcePostFetchPayload,
    ResourcePreFetchPayload,
)
import pytest

# First-Party
from mcpgateway.common.models import Message, PromptResult, ResourceContent, TextContent
from plugins.external.clamav_server import clamav_plugin
from plugins.external.clamav_server.clamav_plugin import ClamAVRemotePlugin

EICAR = "X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


def _mk_plugin(block_on_positive: bool = True) -> ClamAVRemotePlugin:
    cfg = PluginConfig(
        name="clamav",
        kind="plugins.external.clamav_server.clamav_plugin.ClamAVRemotePlugin",
        hooks=[ResourceHookType.RESOURCE_PRE_FETCH, ResourceHookType.RESOURCE_POST_FETCH],
        config={
            "mode": "eicar_only",
            "block_on_positive": block_on_positive,
        },
    )
    return ClamAVRemotePlugin(cfg)


def _mk_clamd_plugin(mode: str) -> ClamAVRemotePlugin:
    cfg = PluginConfig(
        name="clamav-remote",
        kind="plugins.external.clamav_server.clamav_plugin.ClamAVRemotePlugin",
        hooks=[ResourceHookType.RESOURCE_PRE_FETCH, ResourceHookType.RESOURCE_POST_FETCH],
        config={
            "mode": mode,
            "clamd_host": "127.0.0.1",
            "clamd_port": 3310,
            "clamd_socket": "/tmp/clamd.ctl",
            "timeout_seconds": 0.5,
        },
    )
    return ClamAVRemotePlugin(cfg)


def _fake_socket(monkeypatch, failure: str) -> MagicMock:
    """Replace the plugin's socket module with a factory that fails during setup.

    Args:
        monkeypatch: Pytest monkeypatch fixture.
        failure: Which setup call raises, ``connect`` or ``settimeout``.

    Returns:
        The socket instance the factory returns.
    """
    sock = MagicMock(name="clamd_socket")
    if failure == "connect":
        sock.connect.side_effect = ConnectionRefusedError(10061, "Connection refused")
    else:
        sock.settimeout.side_effect = OSError(10060, "Timeout while setting socket timeout")
    # socket.socket.__exit__ closes the descriptor; a bare MagicMock would not.
    sock.__enter__.return_value = sock
    sock.__exit__.side_effect = lambda *exc_info: (sock.close(), False)[1]
    fake_module = types.SimpleNamespace(
        AF_INET=socket.AF_INET,
        AF_UNIX=getattr(socket, "AF_UNIX", 1),
        SOCK_STREAM=socket.SOCK_STREAM,
        socket=MagicMock(return_value=sock),
    )
    monkeypatch.setattr(clamav_plugin, "socket", fake_module)
    return sock


@pytest.mark.asyncio
async def test_resource_pre_fetch_blocks_on_eicar(tmp_path):
    p = tmp_path / "eicar.txt"
    p.write_text(EICAR)
    plugin = _mk_plugin(True)
    ctx = PluginContext(global_context=GlobalContext(request_id="r1"))
    payload = ResourcePreFetchPayload(uri=f"file://{p}")
    res = await plugin.resource_pre_fetch(payload, ctx)
    assert res.violation is not None
    assert res.violation.code == "CLAMAV_INFECTED"


@pytest.mark.asyncio
async def test_resource_post_fetch_blocks_on_eicar_text():
    plugin = _mk_plugin(True)
    ctx = PluginContext(global_context=GlobalContext(request_id="r2"))
    rc = ResourceContent(type="resource", id="123", uri="test://mem", mime_type="text/plain", text=EICAR)
    payload = ResourcePostFetchPayload(uri="test://mem", content=rc)
    res = await plugin.resource_post_fetch(payload, ctx)
    assert res.violation is not None
    assert res.violation.code == "CLAMAV_INFECTED"


@pytest.mark.asyncio
async def test_non_blocking_mode_reports_metadata(tmp_path):
    p = tmp_path / "eicar2.txt"
    p.write_text(EICAR)
    plugin = _mk_plugin(False)
    ctx = PluginContext(global_context=GlobalContext(request_id="r3"))
    payload = ResourcePreFetchPayload(uri=f"file://{p}")
    res = await plugin.resource_pre_fetch(payload, ctx)
    assert res.violation is None
    assert res.metadata is not None
    assert res.metadata.get("clamav", {}).get("infected") is True


@pytest.mark.asyncio
async def test_prompt_post_fetch_blocks_on_eicar_text():
    plugin = _mk_plugin(True)
    # Third-Party
    from cpex.framework import PromptPosthookPayload

    pr = PromptResult(
        messages=[
            Message(
                role="assistant",
                content=TextContent(type="text", text=EICAR),
            )
        ]
    )
    ctx = PluginContext(global_context=GlobalContext(request_id="r4"))
    payload = PromptPosthookPayload(prompt_id="p", result=pr)
    res = await plugin.prompt_post_fetch(payload, ctx)
    assert res.violation is not None
    assert res.violation.code == "CLAMAV_INFECTED"


@pytest.mark.asyncio
async def test_tool_post_invoke_blocks_on_eicar_string():
    plugin = _mk_plugin(True)
    # Third-Party
    from cpex.framework import ToolPostInvokePayload

    ctx = PluginContext(global_context=GlobalContext(request_id="r5"))
    payload = ToolPostInvokePayload(name="t", result={"text": EICAR})
    res = await plugin.tool_post_invoke(payload, ctx)
    assert res.violation is not None
    assert res.violation.code == "CLAMAV_INFECTED"


@pytest.mark.asyncio
async def test_health_stats_counters():
    # Non-blocking to allow multiple attempts to pass and count
    plugin = _mk_plugin(False)
    ctx = PluginContext(global_context=GlobalContext(request_id="r6"))

    # 1) resource_post_fetch with EICAR -> attempted +1, infected +1
    rc = ResourceContent(type="resource", id="123", uri="test://mem", mime_type="text/plain", text=EICAR)
    payload_r = ResourcePostFetchPayload(uri="test://mem", content=rc)
    await plugin.resource_post_fetch(payload_r, ctx)

    # 2) prompt_post_fetch with EICAR -> attempted +1, infected +1 (total attempted=2, infected=2)
    # Third-Party
    from cpex.framework import PromptPosthookPayload

    pr = PromptResult(
        messages=[
            Message(
                role="assistant",
                content=TextContent(type="text", text=EICAR),
            )
        ]
    )
    payload_p = PromptPosthookPayload(prompt_id="p", result=pr)
    await plugin.prompt_post_fetch(payload_p, ctx)

    # 3) tool_post_invoke with one EICAR and one clean string -> attempted +2, infected +1
    # Third-Party
    from cpex.framework import ToolPostInvokePayload

    payload_t = ToolPostInvokePayload(name="t", result={"a": EICAR, "b": "clean"})
    await plugin.tool_post_invoke(payload_t, ctx)

    h = plugin.health()
    stats = h.get("stats", {})
    assert stats.get("attempted") == 4
    assert stats.get("infected") == 3
    assert stats.get("blocked") == 0
    assert stats.get("errors") == 0


@pytest.mark.parametrize("failure", ["connect", "settimeout"])
@pytest.mark.parametrize("mode", ["clamd_tcp", "clamd_unix"])
@pytest.mark.asyncio
async def test_scan_closes_socket_when_connection_setup_fails(monkeypatch, failure, mode):
    """A refused or untimed connection must close the socket before the error leaves the scan call."""
    sock = _fake_socket(monkeypatch, failure)
    plugin = _mk_clamd_plugin(mode)
    ctx = PluginContext(global_context=GlobalContext(request_id="leak-scan"))
    content = ResourceContent(type="resource", id="1", uri="test://mem", mime_type="text/plain", text="payload")
    payload = ResourcePostFetchPayload(uri="test://mem", content=content)

    result = await plugin.resource_post_fetch(payload, ctx)

    assert sock.close.called, "socket.close() was not called after a failed connection setup"
    assert result.violation is None
    assert result.metadata["clamav"]["detail"].startswith("ERROR:")


@pytest.mark.parametrize("failure", ["connect", "settimeout"])
@pytest.mark.parametrize("mode", ["clamd_tcp", "clamd_unix"])
def test_health_closes_socket_when_connection_setup_fails(monkeypatch, failure, mode):
    """Health probes must close the socket and report an unreachable daemon, not raise."""
    sock = _fake_socket(monkeypatch, failure)
    plugin = _mk_clamd_plugin(mode)

    status = plugin.health()

    assert sock.close.called, "socket.close() was not called after a failed connection setup"
    assert status["clamd_reachable"] is False
