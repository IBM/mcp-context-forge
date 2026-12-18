# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/utils/test_mcp_proxy_client.py
Copyright contributors to the MCP-CONTEXT-FORGE project.
SPDX-License-Identifier: Apache-2.0

Unit tests for ``mcpgateway.utils.mcp_proxy_client``.

All transports are mocked at the module-under-test boundary — no network,
no live handshake.  ``sse_client`` is patched with a plain Mock returning a
mock async context manager because the real SDK function is an
``@asynccontextmanager`` that performs HTTP on entry.

Run:
    uv run pytest tests/unit/mcpgateway/utils/test_mcp_proxy_client.py -v
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import hashlib
import json
import subprocess  # nosec B404
import sys
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

# Third-Party
import httpx2
from mcp import Client
from mcp.server.lowlevel import Server
from mcp.shared._httpx_utils import stream_within_origin
from mcp.shared.exceptions import MCPError
import mcp_types as types
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY
import pytest

# First-Party
from mcpgateway.common.validators import MCP_ENVELOPE_META_KEYS
from mcpgateway.config import settings
from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client
from mcpgateway.utils.streamable_http_compat import ErrorResponseHook

_URL = "http://upstream.example.com/mcp"
_HEADERS = {"Authorization": "Bearer test-token"}


@pytest.mark.asyncio
async def test_default_transport_is_streamablehttp_and_mode_comes_from_settings() -> None:
    """Given no transport/mode arguments, when the client is built, then the
    streamable-http ACM is used and Client receives
    ``settings.mcp_client_connect_mode``."""
    client_cls = MagicMock(name="Client")
    transport_acm = MagicMock(name="streamable_http_acm")

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=transport_acm) as shc,
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
    ):
        async with mcp_proxy_client(_URL, headers=_HEADERS) as client:
            assert client is client_cls.return_value.__aenter__.return_value

    shc.assert_called_once()
    assert shc.call_args.args[0] == _URL
    assert "http_client" in shc.call_args.kwargs
    client_cls.assert_called_once()
    assert client_cls.call_args.args[0] is transport_acm
    assert client_cls.call_args.kwargs["mode"] == settings.mcp_client_connect_mode


@pytest.mark.asyncio
async def test_explicit_mode_is_threaded_into_client() -> None:
    """Given mode="legacy", when the client is built, then Client receives
    mode="legacy" instead of the settings default."""
    client_cls = MagicMock(name="Client")

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=MagicMock()),
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
    ):
        async with mcp_proxy_client(_URL, mode="legacy"):
            pass

    client_cls.assert_called_once()
    assert client_cls.call_args.kwargs["mode"] == "legacy"


@pytest.mark.asyncio
async def test_sse_transport_builds_client_from_sse_client() -> None:
    """Given transport="sse", when the client is built, then sse_client is
    called with the url and headers, its ACM is handed to Client, and the
    streamable-http path is not touched."""
    client_cls = MagicMock(name="Client")
    sse_acm = MagicMock(name="sse_acm")

    with (
        patch("mcpgateway.utils.mcp_proxy_client.sse_client", return_value=sse_acm) as sse_mock,
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client") as shc,
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
    ):
        async with mcp_proxy_client(_URL, headers=_HEADERS, transport="sse"):
            pass

    sse_mock.assert_called_once()
    assert sse_mock.call_args.args[0] == _URL
    assert sse_mock.call_args.kwargs["headers"] == _HEADERS
    shc.assert_not_called()
    client_cls.assert_called_once()
    assert client_cls.call_args.args[0] is sse_acm
    assert client_cls.call_args.kwargs["mode"] == settings.mcp_client_connect_mode


@pytest.mark.asyncio
async def test_explicit_streamablehttp_transport_matches_default_path() -> None:
    """Given transport="streamablehttp" explicitly, when the client is built,
    then the streamable-http path is used and sse_client is not touched."""
    client_cls = MagicMock(name="Client")
    transport_acm = MagicMock(name="streamable_http_acm")

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=transport_acm) as shc,
        patch("mcpgateway.utils.mcp_proxy_client.sse_client") as sse_mock,
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
    ):
        async with mcp_proxy_client(_URL, transport="streamablehttp"):
            pass

    shc.assert_called_once()
    sse_mock.assert_not_called()
    client_cls.assert_called_once()
    assert client_cls.call_args.args[0] is transport_acm


@pytest.mark.asyncio
async def test_default_factory_path_constructs_valid_four_param_timeout() -> None:
    """Given no httpx_client_factory, when the client is built, then the
    default httpx2.AsyncClient is constructed with a fully-specified
    four-parameter httpx2.Timeout (httpx2 rejects partial Timeouts)."""
    client_cls = MagicMock(name="Client")
    transport_acm = MagicMock(name="streamable_http_acm")

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=transport_acm) as shc,
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
    ):
        async with mcp_proxy_client(_URL, timeout=30.0):
            pass

    shc.assert_called_once()
    http_client = shc.call_args.kwargs["http_client"]
    timeout = http_client.timeout
    assert timeout.connect == 10.0  # min(30.0, 10.0)
    assert timeout.read == 30.0  # max(30.0, 30.0)
    assert timeout.write == settings.httpx_write_timeout
    assert timeout.pool == settings.httpx_pool_timeout


async def test_factory_failure_raises_runtime_error() -> None:
    """A failing httpx_client_factory surfaces as RuntimeError (lines 100-101)."""
    # Third-Party
    import pytest

    # First-Party
    from mcpgateway.utils.mcp_proxy_client import mcp_proxy_client

    def bad_factory(**_kwargs):
        raise ValueError("boom")

    with pytest.raises(RuntimeError, match="Failed to create"):
        async with mcp_proxy_client("http://x.example/mcp", httpx_client_factory=bad_factory):
            pass


def _response(method: str, status: int, body: bytes = b"", content_type: str = "application/json") -> httpx2.Response:
    """Build a response as the httpx2 event hook would see it."""
    return httpx2.Response(status, request=httpx2.Request(method, "https://upstream.example.com/mcp"), content=body, headers={"content-type": content_type})


_SDK_STAND_IN = MCPError(code=-32603, message="Server returned an error response")
_REAL_UPSTREAM_ERROR = MCPError(code=-32602, message="Invalid params from the strict upstream")


@pytest.mark.asyncio
async def test_error_response_hook_translates_failed_post() -> None:
    """A POST answered 401 turns the SDK's generic error into HTTPStatusError 401, even when group-wrapped."""
    hook = ErrorResponseHook()
    await hook._get_error(_response("POST", 401))  # pylint: disable=protected-access

    status_error = hook.to_transport_error(BaseExceptionGroup("task group", [_SDK_STAND_IN]))

    assert isinstance(status_error, httpx2.HTTPStatusError)
    assert status_error.response.status_code == 401


@pytest.mark.asyncio
async def test_error_response_hook_forgets_error_after_successful_post() -> None:
    """A JSON-RPC error carried by a later 200 POST must not be blamed on an earlier 4xx."""
    hook = ErrorResponseHook()
    await hook._get_error(_response("POST", 401))  # pylint: disable=protected-access
    await hook._get_error(_response("POST", 200, b'{"jsonrpc": "2.0", "id": 2, "result": {}}'))  # pylint: disable=protected-access

    assert hook.to_transport_error(_SDK_STAND_IN) is None


@pytest.mark.asyncio
async def test_error_response_hook_ignores_get_stream_and_delete_and_non_sdk_errors() -> None:
    """Tolerated 405s on the GET stream / DELETE close, and non-MCPError failures, are left alone."""
    hook = ErrorResponseHook()
    await hook._get_error(_response("GET", 405))  # pylint: disable=protected-access
    await hook._get_error(_response("DELETE", 405))  # pylint: disable=protected-access
    assert hook.to_transport_error(_SDK_STAND_IN) is None

    await hook._get_error(_response("POST", 500))  # pylint: disable=protected-access
    assert hook.to_transport_error(RuntimeError("not from the SDK")) is None


@pytest.mark.asyncio
async def test_error_response_hook_leaves_a_real_json_rpc_error_alone() -> None:
    """A 2026-era server mirrors -32602 onto HTTP 400 but the body carries the real error: it must pass through."""
    body = b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid params from the strict upstream"}}'
    hook = ErrorResponseHook()
    await hook._get_error(_response("POST", 400, body))  # pylint: disable=protected-access

    assert hook.to_transport_error(_REAL_UPSTREAM_ERROR) is None
    assert hook.to_transport_error(BaseExceptionGroup("task group", [_REAL_UPSTREAM_ERROR])) is None


_JSON_RPC_ERROR_BODY = b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Invalid params from the strict upstream"}}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, content_type",
    [
        pytest.param(b'{"detail": "Not authenticated"}', "application/json", id="not_json_rpc"),
        pytest.param(_JSON_RPC_ERROR_BODY, "text/plain", id="json_rpc_error_under_wrong_content_type"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602}}', "application/json", id="json_rpc_error_missing_message"),
        pytest.param(b"<html>Unauthorized</html>", "text/html", id="html_rejection"),
    ],
)
async def test_error_response_hook_translates_bodies_the_sdk_does_not_read_as_json_rpc(body: bytes, content_type: str) -> None:
    """Whatever the SDK will not accept as a JSON-RPC error (wrong content type, invalid envelope, not JSON-RPC) is the stand-in case: translate it."""
    hook = ErrorResponseHook()
    await hook._get_error(_response("POST", 401, body, content_type))  # pylint: disable=protected-access

    status_error = hook.to_transport_error(_SDK_STAND_IN)

    assert isinstance(status_error, httpx2.HTTPStatusError)
    assert status_error.response.status_code == 401


_SDK_PARSE_STAND_IN = MCPError(code=-32700, message="Failed to parse JSON response: ...")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, content_type, translated",
    [
        pytest.param(b"not json", "application/json", True, id="malformed_json_body"),
        pytest.param(b'{"detail": "ok"}', "application/json", True, id="json_but_not_json_rpc"),
        pytest.param(b"boom", "text/plain", True, id="unexpected_content_type"),
        pytest.param(_JSON_RPC_ERROR_BODY, "application/json", False, id="real_json_rpc_error"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 1, "result": {}}', "application/json", False, id="real_json_rpc_result"),
        pytest.param(b"data: {}\n\n", "text/event-stream", False, id="sse_body_cannot_be_inspected"),
    ],
)
async def test_error_response_hook_translates_a_2xx_body_the_sdk_cannot_read(body: bytes, content_type: str, translated: bool) -> None:
    """A 2xx whose body the SDK cannot read as JSON-RPC makes the SDK invent an error; that one becomes a DecodingError. Readable bodies are left alone."""
    hook = ErrorResponseHook()
    await hook._get_error(_response("POST", 200, body, content_type))  # pylint: disable=protected-access

    transport_error = hook.to_transport_error(_SDK_PARSE_STAND_IN)

    if translated:
        assert isinstance(transport_error, httpx2.DecodingError), repr(transport_error)
        assert "not a JSON-RPC message" in str(transport_error)
    else:
        assert transport_error is None


def _unwrap(exc: BaseException) -> BaseException:
    """Return the leaf of a task-group wrapped exception."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, content_type, body, expected",
    [
        pytest.param(400, "application/json", _JSON_RPC_ERROR_BODY, ("mcp", -32602), id="real_error_passes_through"),
        pytest.param(401, "text/plain", _JSON_RPC_ERROR_BODY, ("http", 401), id="wrong_content_type_is_an_http_rejection"),
        pytest.param(401, "application/json", b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602}}', ("http", 401), id="invalid_envelope_is_an_http_rejection"),
        pytest.param(401, "application/json", b'{"detail": "Not authenticated"}', ("http", 401), id="plain_rejection"),
    ],
)
async def test_sdk_parsing_decides_what_the_hook_translates(status: int, content_type: str, body: bytes, expected: tuple) -> None:
    """Through the real SDK transport: only a body the SDK reads as a JSON-RPC error reaches the caller as MCPError; the rest become HTTPStatusError."""

    def answer(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, content=body, headers={"content-type": content_type})

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(answer), **{k: v for k, v in kwargs.items() if v is not None})

    with pytest.raises(BaseException) as exc_info:  # noqa: B017 - the leaf type is asserted below
        async with mcp_proxy_client(_URL, mode="legacy", httpx_client_factory=factory):
            pass

    leaf = _unwrap(exc_info.value)
    if expected[0] == "mcp":
        assert isinstance(leaf, MCPError), repr(leaf)
        assert leaf.error.code == expected[1]
    else:
        assert isinstance(leaf, httpx2.HTTPStatusError), repr(leaf)
        assert leaf.response.status_code == expected[1]


_INITIALIZE_RESULT = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "mock-upstream", "version": "1"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, content_type, body, expected",
    [
        pytest.param(400, "application/json", _JSON_RPC_ERROR_BODY, ("mcp", -32602), id="real_invalid_params_at_400"),
        pytest.param(200, "application/json", b'{"jsonrpc": "2.0", "id": 2, "error": {"code": -32700, "message": "Parse error"}}', ("mcp", -32700), id="real_parse_error_envelope"),
        pytest.param(200, "application/json", b"not json", ("decoding", None), id="malformed_json_body"),
        pytest.param(200, "text/plain", b"boom", ("decoding", None), id="unexpected_content_type"),
    ],
)
async def test_a_failing_tool_call_after_a_good_handshake_keeps_only_real_upstream_errors(status: int, content_type: str, body: bytes, expected: tuple) -> None:
    """Through the real SDK: after a successful handshake, a tools/call answer the SDK cannot read becomes a DecodingError, while a real JSON-RPC error keeps its code, -32700 included."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        message = json.loads(request.content)
        if message.get("method") == "initialize":
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": _INITIALIZE_RESULT})
        if "id" not in message:
            return httpx2.Response(202)
        return httpx2.Response(status, content=body, headers={"content-type": content_type})

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(answer), **{k: v for k, v in kwargs.items() if v is not None})

    with pytest.raises(BaseException) as exc_info:  # noqa: B017 - the leaf type is asserted below
        async with mcp_proxy_client(_URL, mode="legacy", httpx_client_factory=factory) as client:
            await client.call_tool("strict", {})

    leaf = _unwrap(exc_info.value)
    if expected[0] == "mcp":
        assert isinstance(leaf, MCPError), repr(leaf)
        assert leaf.error.code == expected[1]
    else:
        assert isinstance(leaf, httpx2.DecodingError), repr(leaf)


def _redirecting_factory(location: str, seen: list[str]):
    """Build a client factory whose upstream answers every request with a 307 to ``location``."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(307, headers={"location": location})

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(answer), **{k: v for k, v in kwargs.items() if v is not None})

    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["streamablehttp", "sse"])
async def test_cross_origin_redirect_surfaces_status_error_and_is_not_followed(transport: str) -> None:
    """A redirect off the registered origin fails as HTTPStatusError 307 and no request reaches the target."""
    seen: list[str] = []
    factory = _redirecting_factory("http://other.example.com/mcp/", seen)

    with pytest.raises(BaseException) as exc_info:  # noqa: B017 - the leaf type is asserted below
        async with mcp_proxy_client(_URL, mode="legacy", httpx_client_factory=factory, transport=transport):
            pass

    leaf = _unwrap(exc_info.value)
    assert isinstance(leaf, httpx2.HTTPStatusError), repr(leaf)
    assert leaf.response.status_code == 307
    assert leaf.response.headers["location"] == "http://other.example.com/mcp/"
    assert all("other.example.com" not in url for url in seen)


@pytest.mark.asyncio
async def test_error_response_hook_ignores_followed_redirect_and_never_rewrites_unrelated_errors() -> None:
    """A same-origin redirect the SDK follows is no failure; unrelated errors and cancellation pass through."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/mcp":
            return httpx2.Response(307, headers={"location": "/mcp/"})
        return httpx2.Response(202)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    hook = ErrorResponseHook().install(client)
    async with client, stream_within_origin(client, "POST", _URL, json={}) as response:
        assert response.status_code == 202

    assert hook.to_transport_error(_SDK_STAND_IN) is None
    assert hook.to_transport_error(RuntimeError("unrelated")) is None
    assert hook.to_transport_error(asyncio.CancelledError()) is None


@pytest.mark.asyncio
async def test_error_response_hook_translates_final_redirect_but_never_cancellation() -> None:
    """A redirect off the registered origin is kept and translated for the SDK's stand-in error only."""

    def answer(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(307, headers={"location": "http://other.example.com/mcp"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    hook = ErrorResponseHook().install(client)
    async with client, stream_within_origin(client, "POST", _URL, json={}) as response:
        assert response.status_code == 307

    translated = hook.to_transport_error(_SDK_STAND_IN)
    assert isinstance(translated, httpx2.HTTPStatusError)
    assert translated.response.status_code == 307
    assert hook.to_transport_error(RuntimeError("unrelated")) is None
    assert hook.to_transport_error(asyncio.CancelledError()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "streamablehttp"])
@pytest.mark.parametrize("assigned_id", [None, "assigned-upstream"])
async def test_session_capture_and_real_initialization_span(monkeypatch, transport, assigned_id):
    """Capture upstream IDs during the handshake and finish initialization before tool execution."""
    pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    # Standard
    from contextlib import asynccontextmanager

    # Third-Party
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    # First-Party
    from mcpgateway import observability
    from mcpgateway.utils.streamable_http_compat import UpstreamSessionInfo

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(observability, "_TRACER", provider.get_tracer(__name__))
    info = UpstreamSessionInfo()

    @asynccontextmanager
    async def handshake(*_args, **_kwargs):
        if assigned_id:
            if transport == "sse":
                info.capture_sse(assigned_id)
            else:
                await info.capture_response(httpx2.Response(200, headers={"Mcp-Session-Id": assigned_id}))
        yield MagicMock()

    client_cls = MagicMock()

    async def enter(*_args):
        async with handshake():
            return MagicMock()

    client_cls.return_value.__aenter__.side_effect = enter
    with (
        patch("mcpgateway.utils.mcp_proxy_client.Client", client_cls),
        patch("mcpgateway.utils.mcp_proxy_client.sse_client", return_value=MagicMock()) as sse_mock,
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=MagicMock()),
    ):
        async with mcp_proxy_client(_URL, transport=transport, session_info=info):
            spans = exporter.get_finished_spans()
            assert len(spans) == 1
            assert spans[0].name == "mcp.client.initialize"
            assert spans[0].attributes.get("gateway.upstream.session_id") == (hashlib.sha256(assigned_id.encode()).hexdigest()[:16] if assigned_id else None)
            assert info.session_id == assigned_id
        if transport == "sse":
            assert sse_mock.call_args.kwargs["on_session_created"] == info.capture_sse
    provider.shutdown()


@pytest.mark.asyncio
async def test_session_info_response_hook_retains_only_assigned_id():
    """Capture IDs through real HTTP response hooks without replacing them on unrelated responses."""
    # First-Party
    from mcpgateway.utils.streamable_http_compat import UpstreamSessionInfo

    info = UpstreamSessionInfo()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda request: httpx2.Response(200, headers={"Mcp-Session-Id": "upstream"}))) as client:
        info.install(client)
        await client.get(_URL)
    await info.capture_response(httpx2.Response(200))
    await info.capture_response(httpx2.Response(503, headers={"Mcp-Session-Id": "unassigned"}))
    assert info.session_id == "upstream"


@pytest.mark.parametrize("enabled,external", [(False, False), (True, False), (True, True)])
def test_upstream_request_context_limits_sdk_baggage(monkeypatch, enabled, external):
    """Constrain SDK injection to external baggage policy and restore the caller context."""
    pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    # Third-Party
    from opentelemetry import baggage, context
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    # First-Party
    from mcpgateway import observability
    from mcpgateway.config import settings

    monkeypatch.setattr(observability, "get_settings", lambda: settings)
    monkeypatch.setattr(settings, "otel_baggage_enabled", enabled)
    monkeypatch.setattr(settings, "otel_baggage_propagate_to_external", external)
    token = context.attach(baggage.set_baggage("tenant.id", "tenant-a"))
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(observability.RequestRootFilteringSpanProcessor(SimpleSpanProcessor(exporter), system_traces_enabled=True))
    try:
        with provider.get_tracer(__name__).start_as_current_span("request") as parent:
            with observability.upstream_request_context():
                assert observability.trace.get_current_span() is parent
                assert baggage.get_baggage("tenant.id") == ("tenant-a" if enabled and external else None)
                with provider.get_tracer(__name__).start_as_current_span("sdk") as sdk_span:
                    assert sdk_span.attributes["baggage.tenant.id"] == "tenant-a"
            assert baggage.get_baggage("tenant.id") == "tenant-a"
    finally:
        context.detach(token)
        provider.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_caller_envelope_meta_is_not_relayed_to_a_handshake_upstream(mode: str) -> None:
    """A handshake-era upstream never receives the caller's 2026-07-28 envelope;
    a modern one gets the stamped envelope, with the caller's capabilities."""
    seen: dict = {}

    async def call_tool(ctx, params):
        seen.update(ctx.meta or {})
        return types.CallToolResult(content=[])

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=[types.Tool(name="ping", input_schema={"type": "object"})])

    server = Server("upstream", on_call_tool=call_tool, on_list_tools=list_tools)
    envelope = {
        PROTOCOL_VERSION_META_KEY: "2026-07-28",
        CLIENT_INFO_META_KEY: {"name": "caller", "version": "1"},
        CLIENT_CAPABILITIES_META_KEY: {"elicitation": {"form": {}}},
    }

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client"),
        patch("mcpgateway.utils.mcp_proxy_client.Client", lambda _transport, **kwargs: Client(server, **kwargs)),
    ):
        async with mcp_proxy_client(_URL, mode=mode) as client:
            await client.call_tool("ping", {}, meta={**envelope, "x-custom": "kept"})

    assert seen["x-custom"] == "kept"
    if mode == "legacy":
        assert not MCP_ENVELOPE_META_KEYS & seen.keys()
    else:
        assert seen[CLIENT_CAPABILITIES_META_KEY] == envelope[CLIENT_CAPABILITIES_META_KEY]


def test_module_imports_in_a_fresh_interpreter() -> None:
    """The module must not import ``mcpgateway.services`` at load time: that package imports this module back."""
    result = subprocess.run([sys.executable, "-c", "import mcpgateway.utils.mcp_proxy_client"], check=False, capture_output=True, text=True)  # nosec B603
    assert result.returncode == 0, result.stderr


def _pinned_target(url: str = _URL):
    """Build a pinned target for ``url`` that dials a documentation address.

    Args:
        url: URL the target was validated for.

    Returns:
        PinnedTarget: A pinned target for the URL's hostname.
    """
    # First-Party
    from mcpgateway.utils.ssrf_pinning import PinnedTarget

    parsed = urlparse(url)
    return PinnedTarget(validated_url=url, hostname=parsed.hostname, original_authority=parsed.netloc, resolved_ips=("203.0.113.10",))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["streamablehttp", "sse"])
async def test_caller_pinned_target_skips_resolution_and_pins_client(transport) -> None:
    """Given a target the caller already validated, no second DNS lookup runs and the client dials the pinned address."""
    # First-Party
    from mcpgateway.utils.ssrf_pinning import SniPinningTransport

    target = _pinned_target()

    with (
        patch("mcpgateway.utils.ssrf_pinning.resolve_pinned_target") as resolve,
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=MagicMock()) as shc,
        patch("mcpgateway.utils.mcp_proxy_client.sse_client", return_value=MagicMock()) as sse,
        patch("mcpgateway.utils.mcp_proxy_client.Client", side_effect=RuntimeError("stop")),
    ):
        with pytest.raises(RuntimeError, match="stop"):
            async with mcp_proxy_client(_URL, transport=transport, pinned_target=target):
                pass

    resolve.assert_not_called()
    if transport == "sse":
        client = sse.call_args.kwargs["httpx_client_factory"]()
    else:
        client = shc.call_args.kwargs["http_client"]
    assert isinstance(client._transport, SniPinningTransport)  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_caller_pinned_target_for_another_host_is_refused() -> None:
    """Given a target validated for another host, the connection is refused before any client is built."""
    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client") as shc,
        pytest.raises(RuntimeError, match="different host"),
    ):
        async with mcp_proxy_client(_URL, pinned_target=_pinned_target("http://other.example.com/mcp")):
            pass

    shc.assert_not_called()


@pytest.mark.asyncio
async def test_caller_pinned_target_leaves_prepinned_factory_unwrapped() -> None:
    """Given a target and a factory that already pins, the factory's own transport and limits survive."""
    # First-Party
    from mcpgateway.utils.ssrf_pinning import SniPinningTransport

    target = _pinned_target()
    own_limits = httpx2.Limits(max_connections=7)
    own_transport = SniPinningTransport(sni_hostname=target.hostname, pinned_hosts=target.resolved_ips, verify=True, limits=own_limits)

    def factory(headers=None, timeout=None, auth=None):
        return httpx2.AsyncClient(headers=headers, transport=own_transport)

    with (
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=MagicMock()) as shc,
        patch("mcpgateway.utils.mcp_proxy_client.Client", side_effect=RuntimeError("stop")),
        pytest.raises(RuntimeError, match="stop"),
    ):
        async with mcp_proxy_client(_URL, httpx_client_factory=factory, pinned_target=target):
            pass

    assert shc.call_args.kwargs["http_client"]._transport is own_transport  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_default_factory_path_honors_skip_ssl_verify(monkeypatch) -> None:
    """Given SKIP_SSL_VERIFY=true and no factory, the pinned client is built with verification off."""
    # First-Party
    from mcpgateway.utils.ssrf_pinning import PinnedTarget

    monkeypatch.setattr(settings, "skip_ssl_verify", True)
    real_client_kwargs = PinnedTarget.client_kwargs
    seen = {}

    def spy(self, *, verify, limits=None):
        seen["verify"] = verify
        return real_client_kwargs(self, verify=verify, limits=limits)

    with (
        patch.object(PinnedTarget, "client_kwargs", spy),
        patch("mcpgateway.utils.mcp_proxy_client.streamable_http_client", return_value=MagicMock()),
        patch("mcpgateway.utils.mcp_proxy_client.Client", side_effect=RuntimeError("stop")),
        pytest.raises(RuntimeError, match="stop"),
    ):
        async with mcp_proxy_client(_URL, pinned_target=_pinned_target()):
            pass

    assert seen["verify"] is False
