# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_observability.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for observability module.
"""

# Standard
import asyncio
import inspect
import logging
import os
from unittest.mock import MagicMock, patch

# Third-Party
import pytest

# First-Party
from mcpgateway import observability
from mcpgateway.config import get_settings
from mcpgateway.observability import (
    BaggageSpanAttributePolicy,
    configure_baggage_span_attribute_policy,
    OpenTelemetryRequestMiddleware,
    create_span,
    extract_baggage_span_attribute_policy,
    FASTAPI_TELEMETRY_CONFIG,
    gateway_owns_request_span,
    inject_trace_context_headers,
    init_telemetry,
    otel_context_active,
    otel_tracing_enabled,
    trace_operation,
    upstream_request_context,
)
from mcpgateway.utils.trace_context import clear_trace_context, set_trace_context_from_teams, set_trace_session_id


class TestObservability:
    """Test cases for observability module."""

    def setup_method(self):
        """Reset environment before each test."""
        get_settings.cache_clear()
        configure_baggage_span_attribute_policy()
        # Clear relevant environment variables
        env_vars = [
            "OTEL_ENABLE_OBSERVABILITY",
            "OTEL_TRACES_EXPORTER",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_EXPORTER_OTLP_INSECURE",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EMIT_LANGFUSE_ATTRIBUTES",
            "OTEL_CAPTURE_IDENTITY_ATTRIBUTES",
            "LANGFUSE_OTEL_ENDPOINT",
            "LANGFUSE_OTEL_AUTH",
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "OTEL_COPY_RESOURCE_ATTRS_TO_SPANS",
            "OTEL_SYSTEM_TRACES_ENABLED",
        ]
        for var in env_vars:
            os.environ.pop(var, None)

        # Reset module-level state
        observability._TRACER = None

    def _enable_observability(self):
        """Helper to enable observability for tests."""
        os.environ["OTEL_ENABLE_OBSERVABILITY"] = "true"
        get_settings.cache_clear()

    def test_observability_disabled_by_default(self):
        """Test that observability is disabled by default."""
        result = init_telemetry()
        assert result is None

    def test_observability_disabled_explicitly(self):
        """Test that observability can be explicitly disabled."""
        os.environ["OTEL_ENABLE_OBSERVABILITY"] = "false"
        get_settings.cache_clear()
        result = init_telemetry()
        assert result is None

    def test_observability_disabled_with_none_exporter(self):
        """Test that observability is disabled when exporter is 'none'."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "none"
        get_settings.cache_clear()
        result = init_telemetry()
        assert result is None

    def test_observability_disabled_without_otlp_endpoint(self, monkeypatch):
        """Test that observability is disabled when OTLP endpoint is not configured."""
        self._enable_observability()
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        get_settings.cache_clear()
        result = init_telemetry()
        assert result is None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", False)
    def test_observability_graceful_degradation_when_otel_not_installed(self):
        """Test graceful degradation when OpenTelemetry is not installed."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://localhost:4317"
        get_settings.cache_clear()
        result = init_telemetry()
        assert result is None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.BatchSpanProcessor")
    def test_init_telemetry_otlp_grpc(self, mock_processor, mock_provider):
        """Test OTLP gRPC exporter initialization."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://localhost:4317"
        os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "grpc"
        get_settings.cache_clear()

        # Mock the provider instance
        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        # Mock OTLP_SPAN_EXPORTER
        mock_exporter = MagicMock()
        with patch("mcpgateway.observability.OTLP_SPAN_EXPORTER", mock_exporter):
            result = init_telemetry()

        # Verify exporter was created with correct endpoint
        mock_exporter.assert_called_once()
        call_kwargs = mock_exporter.call_args[1]
        assert call_kwargs["endpoint"] == "http://localhost:4317"
        assert result is not None

    def test_supports_exporter_kwarg_with_var_keyword(self):
        """Test _supports_exporter_kwarg returns True for exporters with **kwargs."""

        class ExporterWithKwargs:
            def __init__(self, endpoint=None, **kwargs):
                pass

        assert observability._supports_exporter_kwarg(ExporterWithKwargs, "insecure") is True

    def test_supports_exporter_kwarg_with_explicit_param(self):
        """Test _supports_exporter_kwarg returns True when kwarg is explicitly defined."""

        class ExporterWithInsecure:
            def __init__(self, endpoint=None, insecure=False):
                pass

        assert observability._supports_exporter_kwarg(ExporterWithInsecure, "insecure") is True

    def test_supports_exporter_kwarg_without_param(self):
        """Test _supports_exporter_kwarg returns False when kwarg is not supported."""

        class ExporterWithoutInsecure:
            def __init__(self, endpoint=None, headers=None):
                pass

        assert observability._supports_exporter_kwarg(ExporterWithoutInsecure, "insecure") is False

    def test_supports_exporter_kwarg_with_non_callable(self):
        """Test _supports_exporter_kwarg returns False for non-callable objects."""
        assert observability._supports_exporter_kwarg("not_a_callable", "insecure") is False
        assert observability._supports_exporter_kwarg(None, "insecure") is False
        assert observability._supports_exporter_kwarg(123, "insecure") is False

    def test_supports_exporter_kwarg_handles_typeerror(self):
        """Test _supports_exporter_kwarg handles TypeError from inspect.signature."""
        # Built-in types like int, str raise TypeError when inspect.signature is called
        assert observability._supports_exporter_kwarg(int, "insecure") is False
        assert observability._supports_exporter_kwarg(str, "insecure") is False
        assert observability._supports_exporter_kwarg(list, "insecure") is False

    def test_supports_exporter_kwarg_handles_valueerror(self):
        """Test _supports_exporter_kwarg handles ValueError from inspect.signature."""

        class ProblematicClass:
            """Class that causes ValueError when signature is inspected."""

            pass

        # Patch inspect.signature to raise ValueError
        with patch("inspect.signature", side_effect=ValueError("No signature available")):
            assert observability._supports_exporter_kwarg(ProblematicClass, "insecure") is False

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.BatchSpanProcessor")
    def test_init_telemetry_otlp_grpc_with_insecure_true(self, mock_processor, mock_provider):
        """Test OTLP gRPC exporter passes insecure=True when configured."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "collector.example.com:4317"
        os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "grpc"
        os.environ["OTEL_EXPORTER_OTLP_INSECURE"] = "true"
        get_settings.cache_clear()

        class FakeGrpcExporter:
            """Exporter with the insecure constructor kwarg used by gRPC OTLP."""

            calls = []

            def __init__(self, endpoint=None, headers=None, insecure=False, **kwargs):
                self.__class__.calls.append({"endpoint": endpoint, "headers": headers, "insecure": insecure, "kwargs": kwargs})

        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        with patch("mcpgateway.observability.OTLP_SPAN_EXPORTER", FakeGrpcExporter):
            result = init_telemetry()

        assert result is not None
        assert FakeGrpcExporter.calls[-1]["endpoint"] == "collector.example.com:4317"
        assert FakeGrpcExporter.calls[-1]["insecure"] is True

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.BatchSpanProcessor")
    def test_init_telemetry_otlp_grpc_without_insecure_support(self, mock_processor, mock_provider):
        """Test OTLP gRPC exporter omits insecure kwarg when not supported by exporter."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "collector.example.com:4317"
        os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "grpc"
        os.environ["OTEL_EXPORTER_OTLP_INSECURE"] = "true"
        get_settings.cache_clear()

        class FakeGrpcExporter:
            """Exporter without insecure kwarg (older OTLP versions)."""

            calls = []

            def __init__(self, endpoint=None, headers=None):
                self.__class__.calls.append({"endpoint": endpoint, "headers": headers})

        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        with patch("mcpgateway.observability.OTLP_SPAN_EXPORTER", FakeGrpcExporter):
            result = init_telemetry()

        assert result is not None
        assert FakeGrpcExporter.calls[-1]["endpoint"] == "collector.example.com:4317"
        assert "insecure" not in FakeGrpcExporter.calls[-1]

    def test_otlp_http_exporter_kwargs_preserve_real_exporter_certificate_defaults(self):
        """Test that HTTP OTLP exporter kwargs do not pass unsupported insecure TLS flags."""
        http_exporter_mod = pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
        exporter_cls = http_exporter_mod.OTLPSpanExporter

        kwargs = observability._otlp_exporter_kwargs(
            exporter_cls,
            endpoint="https://collector.example.com/v1/traces",
            headers=None,
            _protocol="http",
            insecure=True,
        )

        assert kwargs == {"endpoint": "https://collector.example.com/v1/traces", "headers": None}

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.BatchSpanProcessor")
    def test_init_telemetry_otlp_http_keeps_certificate_file_unset_for_insecure_setting(self, mock_processor, mock_provider):
        """Test that HTTP OTLP exporters do not receive an ineffective certificate_file flag."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "otlp"
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "https://collector.example.com/v1/traces"
        os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http"
        os.environ["OTEL_EXPORTER_OTLP_INSECURE"] = "true"

        class FakeHttpExporter:
            """Exporter with the certificate_file constructor kwarg used by HTTP OTLP."""

            calls = []

            def __init__(self, endpoint=None, headers=None, certificate_file="unset"):
                self.__class__.calls.append({"endpoint": endpoint, "headers": headers, "certificate_file": certificate_file})

        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        with patch("mcpgateway.observability.OTLP_SPAN_EXPORTER", None):
            with patch("mcpgateway.observability.HTTP_EXPORTER", FakeHttpExporter):
                result = init_telemetry()

        assert result is not None
        assert FakeHttpExporter.calls[-1]["endpoint"] == "https://collector.example.com/v1/traces"
        assert FakeHttpExporter.calls[-1]["certificate_file"] == "unset"

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_console_exporter(self, mock_processor, mock_provider, mock_exporter):
        """Test console exporter initialization."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"

        # Mock the provider instance
        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        result = init_telemetry()

        # Verify console exporter was created
        mock_exporter.assert_called_once()
        # Only 1 span processor (SimpleSpanProcessor) since OTEL_COPY_RESOURCE_ATTRS_TO_SPANS is not set
        provider_instance.add_span_processor.assert_called_once()
        assert result is not None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_with_resource_attr_copy_enabled(self, mock_processor, mock_provider, mock_exporter):
        """Test that ResourceAttributeSpanProcessor is added when OTEL_COPY_RESOURCE_ATTRS_TO_SPANS=true."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_COPY_RESOURCE_ATTRS_TO_SPANS"] = "true"

        # Mock the provider instance
        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        result = init_telemetry()

        # Verify 2 span processors: ResourceAttributeSpanProcessor + SimpleSpanProcessor
        assert provider_instance.add_span_processor.call_count == 2
        assert result is not None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_with_resource_attr_copy_disabled(self, mock_processor, mock_provider, mock_exporter):
        """Test that ResourceAttributeSpanProcessor is not added when OTEL_COPY_RESOURCE_ATTRS_TO_SPANS=false."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_COPY_RESOURCE_ATTRS_TO_SPANS"] = "false"

        # Mock the provider instance
        provider_instance = MagicMock()
        mock_provider.return_value = provider_instance

        result = init_telemetry()

        # Verify only 1 span processor (SimpleSpanProcessor)
        provider_instance.add_span_processor.assert_called_once()
        assert result is not None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    def test_otel_tracing_enabled_when_tracer_initialized(self):
        """Test otel_tracing_enabled returns True when tracer is initialized."""
        observability._TRACER = MagicMock()
        assert otel_tracing_enabled() is True

    def test_otel_tracing_enabled_when_tracer_not_initialized(self):
        """Test otel_tracing_enabled returns False when tracer is not initialized."""
        observability._TRACER = None
        assert otel_tracing_enabled() is False

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.trace")
    def test_otel_context_active_with_valid_span(self, mock_trace):
        """Test otel_context_active returns True when there's a valid span."""
        mock_span = MagicMock()
        mock_span_context = MagicMock()
        mock_span_context.is_valid = True
        mock_span.get_span_context.return_value = mock_span_context
        mock_trace.get_current_span.return_value = mock_span

        assert otel_context_active() is True

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.trace")
    def test_otel_context_active_with_invalid_span(self, mock_trace):
        """Test otel_context_active returns False when span is invalid."""
        mock_span = MagicMock()
        mock_span_context = MagicMock()
        mock_span_context.is_valid = False
        mock_span.get_span_context.return_value = mock_span_context
        mock_trace.get_current_span.return_value = mock_span

        assert otel_context_active() is False

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.trace")
    def test_otel_context_active_with_no_span(self, mock_trace):
        """Test otel_context_active returns False when there's no current span."""
        mock_trace.get_current_span.return_value = None
        assert otel_context_active() is False

    @patch("mcpgateway.observability.OTEL_AVAILABLE", False)
    def test_otel_context_active_when_otel_not_available(self):
        """Test otel_context_active returns False when OpenTelemetry is not available."""
        assert otel_context_active() is False

    @patch("mcpgateway.observability.otel_context_active", return_value=True)
    @patch("mcpgateway.observability.otel_inject")
    def test_inject_trace_context_headers_with_active_context(self, mock_inject, mock_active):
        """Test inject_trace_context_headers injects context when active."""
        headers = {"existing": "header"}
        result = inject_trace_context_headers(headers)

        assert "existing" in result
        assert result["existing"] == "header"
        mock_inject.assert_called_once()

    @patch("mcpgateway.observability.otel_context_active", return_value=False)
    def test_inject_trace_context_headers_without_active_context(self, mock_active):
        """Test inject_trace_context_headers returns headers unchanged when no active context."""
        headers = {"existing": "header"}
        result = inject_trace_context_headers(headers)

        assert result == {"existing": "header"}

    def test_inject_trace_context_headers_with_none_headers(self):
        """Test inject_trace_context_headers handles None headers."""
        result = inject_trace_context_headers(None)
        assert isinstance(result, dict)

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/a2a/invoke", True),
            ("/a2a/invoke/", True),
            ("/a2a/example-agent/invoke", True),
            ("/a2a/example-agent/invoke/", True),
            ("/a2a/example-agent/jsonrpc", True),
            ("/a2a/example-agent/jsonrpc/", True),
            ("/a2a", False),
            ("/a2a/example-agent", False),
            ("/a2a/example-agent/card/invoke", False),
            ("/a2a/example-agent/invoke/extra", False),
            ("/unrelated/invoke", False),
        ],
    )
    def test_should_trace_only_a2a_invoke_paths(self, path, expected):
        """Trace only the two supported A2A invocation route shapes."""
        assert observability._should_trace_request_path(path) is expected

    @pytest.fixture
    def real_api_propagator(self, monkeypatch):
        """Wire the real opentelemetry-api propagator into the observability module globals.

        The API package is a transitive core dependency (via ``mcp``), so these
        tests exercise the genuine composite propagator without the SDK extra.
        """
        otel_trace_api = pytest.importorskip("opentelemetry.trace")
        # Third-Party
        from opentelemetry import baggage as otel_baggage_api
        from opentelemetry.propagate import inject as real_inject

        monkeypatch.setattr(observability, "OTEL_AVAILABLE", True)
        monkeypatch.setattr(observability, "trace", otel_trace_api)
        monkeypatch.setattr(observability, "otel_inject", real_inject)
        monkeypatch.setattr(observability, "otel_baggage", otel_baggage_api)
        return otel_trace_api

    @pytest.mark.parametrize(
        ("baggage_enabled", "propagate_external", "expect_baggage"),
        [
            (False, False, False),
            (True, False, False),
            (False, True, False),
            (True, True, True),
        ],
    )
    def test_inject_gates_context_baggage_on_propagation_policy(self, monkeypatch, real_api_propagator, baggage_enabled, propagate_external, expect_baggage):
        """Context baggage reaches outbound headers only when both baggage settings allow it."""
        # Third-Party
        from opentelemetry import baggage as otel_baggage_api
        from opentelemetry import context as otel_context_api
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

        span_context = SpanContext(trace_id=0x0AF7651916CD43DD8448EB211C80319C, span_id=0x00F067AA0BA902B7, is_remote=False, trace_flags=TraceFlags(0x01))  # pragma: allowlist secret
        mock_settings = MagicMock()
        mock_settings.otel_baggage_enabled = baggage_enabled
        mock_settings.otel_baggage_propagate_to_external = propagate_external
        monkeypatch.setattr(observability, "get_settings", lambda: mock_settings)

        context_token = otel_context_api.attach(otel_baggage_api.set_baggage("review-marker", "internal"))
        try:
            with real_api_propagator.use_span(NonRecordingSpan(span_context)):
                result = inject_trace_context_headers({"Authorization": "Bearer keep"})
        finally:
            otel_context_api.detach(context_token)

        assert result["traceparent"] == "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"  # pragma: allowlist secret
        assert result["Authorization"] == "Bearer keep"
        assert ("baggage" in result) is expect_baggage
        if expect_baggage:
            assert "review-marker=internal" in result["baggage"]

    def test_inject_replaces_stale_propagation_headers_case_insensitively(self, monkeypatch, real_api_propagator):
        """Prepared mixed-case propagation headers are replaced by the active span context."""
        # Third-Party
        from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

        span_context = SpanContext(trace_id=0x0AF7651916CD43DD8448EB211C80319C, span_id=0x00F067AA0BA902B7, is_remote=False, trace_flags=TraceFlags(0x01))  # pragma: allowlist secret
        mock_settings = MagicMock()
        mock_settings.otel_baggage_enabled = False
        mock_settings.otel_baggage_propagate_to_external = False
        monkeypatch.setattr(observability, "get_settings", lambda: mock_settings)

        prepared = {
            "Traceparent": "00-11111111111111111111111111111111-2222222222222222-01",  # pragma: allowlist secret
            "TraceState": "stale=yes",
            "Baggage": "stale=baggage",
            "Authorization": "Bearer keep",
        }
        with real_api_propagator.use_span(NonRecordingSpan(span_context)):
            result = inject_trace_context_headers(prepared)

        lowered = {}
        for key, value in result.items():
            assert key.lower() not in lowered, f"conflicting duplicate header casing: {key}"
            lowered[key.lower()] = value
        assert lowered["traceparent"] == "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"  # pragma: allowlist secret
        assert "tracestate" not in lowered
        assert "baggage" not in lowered
        assert result["Authorization"] == "Bearer keep"

    @pytest.mark.parametrize(
        ("mark_ok", "expected_code", "expect_error_attributes"),
        [(True, "OK", False), (False, "ERROR", True)],
        ids=["ok_status_wins", "unset_status_errors"],
    )
    def test_create_span_cancellation_respects_ok_status(self, monkeypatch, mark_ok, expected_code, expect_error_attributes):
        """A cancellation leaves a span the caller marked OK untouched and still fails any other span."""
        trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
        export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export")
        memory_export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

        exporter = memory_export_sdk.InMemorySpanExporter()
        provider = trace_sdk.TracerProvider()
        provider.add_span_processor(export_sdk.SimpleSpanProcessor(exporter))
        monkeypatch.setattr(observability, "_TRACER", provider.get_tracer("cancel-status-test"))

        with pytest.raises(asyncio.CancelledError):
            with create_span("cancelled.op", {"op": "x"}) as span:
                if mark_ok:
                    observability.set_span_ok(span)
                raise asyncio.CancelledError()

        (finished,) = exporter.get_finished_spans()
        assert finished.status.status_code.name == expected_code
        assert ("error" in finished.attributes) is expect_error_attributes

    def test_create_span_ordinary_exception_marks_span_failed(self, monkeypatch):
        """An ordinary exception still marks the span as failed."""
        trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
        export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export")
        memory_export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

        exporter = memory_export_sdk.InMemorySpanExporter()
        provider = trace_sdk.TracerProvider()
        provider.add_span_processor(export_sdk.SimpleSpanProcessor(exporter))
        monkeypatch.setattr(observability, "_TRACER", provider.get_tracer("error-status-test"))

        with pytest.raises(RuntimeError):
            with create_span("failing.op", {"op": "x"}):
                raise RuntimeError("boom")

        (finished,) = exporter.get_finished_spans()
        assert finished.status.status_code.name == "ERROR"
        assert finished.attributes["error"] is True

    def test_set_span_ok_is_noop_without_span(self):
        """``set_span_ok`` ignores a missing span."""
        observability.set_span_ok(None)

    @pytest.mark.asyncio
    async def test_a2a_request_adopts_incoming_w3c_parent(self, monkeypatch):
        """The request and A2A spans remain children in the incoming W3C trace."""
        trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
        export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export")
        memory_export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

        exporter = memory_export_sdk.InMemorySpanExporter()
        provider = trace_sdk.TracerProvider()
        provider.add_span_processor(export_sdk.SimpleSpanProcessor(exporter))
        monkeypatch.setattr(observability, "_TRACER", provider.get_tracer("a2a-trace-test"))

        async def app(_scope, _receive, send):
            with create_span("a2a.invoke"):
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b""})

        middleware = OpenTelemetryRequestMiddleware(app)
        incoming_trace_id = "0af7651916cd43dd8448eb211c80319c"  # pragma: allowlist secret
        incoming_span_id = "b7ad6b7169203331"  # pragma: allowlist secret
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/a2a/example-agent/invoke",
            "headers": [(b"traceparent", f"00-{incoming_trace_id}-{incoming_span_id}-01".encode())],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            return None

        await middleware(scope, receive, send)

        spans = {span.name: span for span in exporter.get_finished_spans()}
        request_span = spans["POST /a2a/example-agent/invoke"]
        invoke_span = spans["a2a.invoke"]
        assert f"{request_span.context.trace_id:032x}" == incoming_trace_id
        assert f"{request_span.parent.span_id:016x}" == incoming_span_id
        assert invoke_span.context.trace_id == request_span.context.trace_id
        assert invoke_span.parent.span_id == request_span.context.span_id
        assert invoke_span.context.span_id != request_span.context.span_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("incoming_headers", [[], [(b"traceparent", b"malformed")]])
    async def test_a2a_request_handles_missing_or_malformed_context(self, monkeypatch, incoming_headers):
        """Missing or malformed W3C context safely creates a new root span."""
        trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
        export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export")
        memory_export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

        exporter = memory_export_sdk.InMemorySpanExporter()
        provider = trace_sdk.TracerProvider()
        provider.add_span_processor(export_sdk.SimpleSpanProcessor(exporter))
        monkeypatch.setattr(observability, "_TRACER", provider.get_tracer("a2a-safe-context-test"))

        async def app(_scope, _receive, send):
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        middleware = OpenTelemetryRequestMiddleware(app)
        scope = {"type": "http", "method": "POST", "path": "/a2a/invoke", "headers": incoming_headers}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            return None

        await middleware(scope, receive, send)

        (request_span,) = exporter.get_finished_spans()
        assert request_span.context.is_valid
        assert request_span.parent is None

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_instruments_httpx_clients(self, mock_processor, mock_provider, mock_exporter):
        """httpx/httpx2 client instrumentors are invoked when httpx instrumentation is enabled."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_HTTPX_INSTRUMENTATION_ENABLED"] = "true"
        get_settings.cache_clear()

        mock_provider.return_value = MagicMock()
        httpx_instrumentor = MagicMock()
        httpx2_instrumentor = MagicMock()

        with patch("mcpgateway.observability.HTTPX_INSTRUMENTOR", httpx_instrumentor), patch("mcpgateway.observability.HTTPX2_INSTRUMENTOR", httpx2_instrumentor):
            result = init_telemetry()

        assert result is not None
        httpx_instrumentor.return_value.instrument.assert_called_once_with()
        httpx2_instrumentor.return_value.instrument.assert_called_once_with()

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_httpx_instrumentation_failure_is_nonfatal(self, mock_processor, mock_provider, mock_exporter, caplog):
        """A failing httpx instrumentor logs a warning and telemetry still initializes."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_HTTPX_INSTRUMENTATION_ENABLED"] = "true"
        get_settings.cache_clear()

        mock_provider.return_value = MagicMock()
        httpx_instrumentor = MagicMock()
        httpx_instrumentor.return_value.instrument.side_effect = RuntimeError("boom")

        with patch("mcpgateway.observability.HTTPX_INSTRUMENTOR", httpx_instrumentor), patch("mcpgateway.observability.HTTPX2_INSTRUMENTOR", None), caplog.at_level(logging.WARNING):
            result = init_telemetry()

        assert result is not None
        assert any("Failed to instrument httpx clients" in record.message for record in caplog.records)

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_redis_instrumentation_success(self, mock_processor, mock_provider, mock_exporter):
        """Redis instrumentor is invoked when otel_redis_instrumentation_enabled is True."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_REDIS_INSTRUMENTATION_ENABLED"] = "true"
        get_settings.cache_clear()

        mock_provider.return_value = MagicMock()
        redis_instrumentor = MagicMock()

        with patch("mcpgateway.observability.REDIS_INSTRUMENTOR", redis_instrumentor):
            result = init_telemetry()

        assert result is not None
        redis_instrumentor.return_value.instrument.assert_called_once_with()

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_redis_instrumentation_failure_is_nonfatal(self, mock_processor, mock_provider, mock_exporter, caplog):
        """A failing redis instrumentor logs a warning and telemetry still initializes."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_REDIS_INSTRUMENTATION_ENABLED"] = "true"
        get_settings.cache_clear()

        mock_provider.return_value = MagicMock()
        redis_instrumentor = MagicMock()
        redis_instrumentor.return_value.instrument.side_effect = RuntimeError("redis instrument boom")

        with patch("mcpgateway.observability.REDIS_INSTRUMENTOR", redis_instrumentor), caplog.at_level(logging.WARNING):
            result = init_telemetry()

        assert result is not None
        assert any("Failed to instrument redis clients" in record.message for record in caplog.records)

    @patch("mcpgateway.observability.OTEL_AVAILABLE", True)
    @patch("mcpgateway.observability.ConsoleSpanExporter")
    @patch("mcpgateway.observability.TracerProvider")
    @patch("mcpgateway.observability.SimpleSpanProcessor")
    def test_init_telemetry_redis_instrumentation_package_unavailable(self, mock_processor, mock_provider, mock_exporter, caplog):
        """When REDIS_INSTRUMENTOR is None (package absent), a warning is logged and init succeeds."""
        self._enable_observability()
        os.environ["OTEL_TRACES_EXPORTER"] = "console"
        os.environ["OTEL_REDIS_INSTRUMENTATION_ENABLED"] = "true"
        get_settings.cache_clear()

        mock_provider.return_value = MagicMock()

        with patch("mcpgateway.observability.REDIS_INSTRUMENTOR", None), caplog.at_level(logging.WARNING):
            result = init_telemetry()

        assert result is not None
        assert any("redis instrumentation enabled but package unavailable" in record.message for record in caplog.records)


class TestRequestMiddlewareTraceEnvelope:
    """Tests for trace-envelope publication in OpenTelemetryRequestMiddleware."""

    @staticmethod
    def _make_scope(headers=None):
        return {
            "type": "http",
            "path": "/mcp",
            "method": "POST",
            "headers": list(headers or []),
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
            "http_version": "1.1",
            "query_string": b"",
        }

    @staticmethod
    def _make_app(captured):
        async def app(scope, _receive, send):
            captured["headers"] = list(scope.get("headers", []))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            return None

        return app, receive, send

    @staticmethod
    def _fake_inject(carrier):
        carrier["traceparent"] = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        carrier["tracestate"] = "congo=t61rcWkgMzE"

    @pytest.mark.asyncio
    async def test_middleware_publishes_trace_envelope_when_no_remote_parent(self):
        """Without a valid inbound traceparent, the new root span context is added to the ASGI headers."""
        captured = {}
        app, receive, send = self._make_app(captured)
        scope = self._make_scope([(b"content-type", b"application/json")])

        mock_trace = MagicMock()
        mock_trace.get_current_span.return_value.get_span_context.return_value = MagicMock(is_valid=False, is_remote=False)

        with (
            patch("mcpgateway.observability._TRACER", MagicMock()),
            patch("mcpgateway.observability.OTEL_AVAILABLE", True),
            patch("mcpgateway.observability.trace", mock_trace),
            patch("mcpgateway.observability.otel_extract", return_value=MagicMock()),
            patch("mcpgateway.observability.otel_inject", side_effect=self._fake_inject),
        ):
            middleware = OpenTelemetryRequestMiddleware(app)
            await middleware(scope, receive, send)

        headers = captured["headers"]
        assert (b"traceparent", b"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") in headers
        assert (b"tracestate", b"congo=t61rcWkgMzE") in headers

    @pytest.mark.asyncio
    async def test_middleware_publishes_envelope_when_span_context_inspection_fails(self):
        """If remote-parent detection raises, the request is treated as root and the envelope is published."""
        captured = {}
        app, receive, send = self._make_app(captured)
        scope = self._make_scope()

        mock_trace = MagicMock()
        mock_trace.get_current_span.side_effect = RuntimeError("boom")

        with (
            patch("mcpgateway.observability._TRACER", MagicMock()),
            patch("mcpgateway.observability.OTEL_AVAILABLE", True),
            patch("mcpgateway.observability.trace", mock_trace),
            patch("mcpgateway.observability.otel_extract", return_value=MagicMock()),
            patch("mcpgateway.observability.otel_inject", side_effect=self._fake_inject),
        ):
            middleware = OpenTelemetryRequestMiddleware(app)
            await middleware(scope, receive, send)

        assert (b"traceparent", b"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") in captured["headers"]

    @pytest.mark.asyncio
    async def test_middleware_does_not_publish_envelope_with_valid_remote_parent(self):
        """A valid remote traceparent leaves the inbound headers untouched."""
        captured = {}
        app, receive, send = self._make_app(captured)
        original_headers = [(b"traceparent", b"00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01")]
        scope = self._make_scope(original_headers)

        mock_trace = MagicMock()
        mock_trace.get_current_span.return_value.get_span_context.return_value = MagicMock(is_valid=True, is_remote=True)

        with (
            patch("mcpgateway.observability._TRACER", MagicMock()),
            patch("mcpgateway.observability.OTEL_AVAILABLE", True),
            patch("mcpgateway.observability.trace", mock_trace),
            patch("mcpgateway.observability.otel_extract", return_value=MagicMock()),
            patch("mcpgateway.observability.otel_inject") as mock_inject,
        ):
            middleware = OpenTelemetryRequestMiddleware(app)
            await middleware(scope, receive, send)

        mock_inject.assert_not_called()
        assert captured["headers"] == original_headers

    @pytest.mark.asyncio
    async def test_middleware_envelope_publication_failure_is_nonfatal(self):
        """If publishing the envelope raises, the request still proceeds with headers untouched."""
        captured = {}
        app, receive, send = self._make_app(captured)
        original_headers = [(b"content-type", b"application/json")]
        scope = self._make_scope(original_headers)

        mock_trace = MagicMock()
        mock_trace.get_current_span.return_value.get_span_context.return_value = MagicMock(is_valid=False, is_remote=False)

        with (
            patch("mcpgateway.observability._TRACER", MagicMock()),
            patch("mcpgateway.observability.OTEL_AVAILABLE", True),
            patch("mcpgateway.observability.trace", mock_trace),
            patch("mcpgateway.observability.otel_extract", return_value=MagicMock()),
            patch("mcpgateway.observability.otel_inject", side_effect=RuntimeError("boom")),
        ):
            middleware = OpenTelemetryRequestMiddleware(app)
            await middleware(scope, receive, send)

        assert captured["headers"] == original_headers


INBOUND_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"  # pragma: allowlist secret


@pytest.fixture
def fake_legacy_instana(monkeypatch):
    """Install an ``instana`` stand-in whose tracer mirrors the Instana 3.11 signatures.

    The fake exposes the same ``span_context``-only signatures as Instana < 3.12,
    backed by the real OpenTelemetry context API, so no Instana dependency is needed.
    """
    pytest.importorskip("opentelemetry.trace")
    # Standard
    from contextlib import contextmanager
    import sys
    import types

    # Third-Party
    from opentelemetry import trace as otel_trace_api

    class SpanContext(otel_trace_api.SpanContext):
        """Legacy Instana span context (extra kwargs accepted and ignored)."""

        def __new__(cls, trace_id, span_id, is_remote, trace_flags=None, trace_state=None, **_kwargs):
            return super().__new__(cls, trace_id, span_id, is_remote, trace_flags, trace_state)

    class FakeSpan(otel_trace_api.NonRecordingSpan):
        def __init__(self, ctx, parent_id):
            super().__init__(ctx)
            self.parent_id = parent_id

    counter = {"id": 0x1000}

    class InstanaTracer:
        """Legacy tracer: only ``span_context``; ``context=`` raises TypeError."""

        def start_span(self, name, span_context=None, kind=None, attributes=None, links=None, start_time=None, record_exception=True, set_status_on_exception=True):
            parent = span_context if span_context else otel_trace_api.get_current_span().get_span_context()
            counter["id"] += 1
            if parent is not None and parent.is_valid:
                ctx = SpanContext(parent.trace_id, counter["id"], False)
                return FakeSpan(ctx, parent.span_id)
            return FakeSpan(SpanContext(counter["id"], counter["id"], False), None)

        @contextmanager
        def start_as_current_span(self, name, span_context=None, kind=None, attributes=None, links=None, start_time=None, record_exception=True, set_status_on_exception=True, end_on_exit=True):
            span = self.start_span(name, span_context=span_context, kind=kind)
            with otel_trace_api.use_span(span, end_on_exit=end_on_exit) as current:
                yield current

    tracer_mod = types.ModuleType("instana.tracer")
    tracer_mod.InstanaTracer = InstanaTracer
    span_context_mod = types.ModuleType("instana.span_context")
    span_context_mod.SpanContext = SpanContext
    ids_mod = types.ModuleType("instana.util.ids")
    ids_mod.hex_id = lambda value: format(int(value), "016x") if int(value) < (1 << 64) else format(int(value), "032x")
    ids_mod.hex_id_limited = lambda value: format(int(value), "032x")[-16:]
    monkeypatch.setitem(sys.modules, "instana.tracer", tracer_mod)
    monkeypatch.setitem(sys.modules, "instana.span_context", span_context_mod)
    monkeypatch.setitem(sys.modules, "instana.util.ids", ids_mod)
    return InstanaTracer


class TestLegacyInstanaContextCompat:
    """Process-wide adapter for legacy Instana tracers rejecting ``context=``."""

    @staticmethod
    def _inbound_context():
        # Third-Party
        from opentelemetry.propagate import extract

        return extract({"traceparent": INBOUND_TRACEPARENT})

    def test_cached_instance_start_span_accepts_context(self, fake_legacy_instana):
        """Instances created before adaptation (e.g. FastAPI/MCP SDK caches) are covered."""
        cached = fake_legacy_instana()
        with pytest.raises(TypeError, match="unexpected keyword argument 'context'"):
            cached.start_span("pre", context=self._inbound_context())

        assert observability.ensure_legacy_instana_context_compat() is True
        span = cached.start_span("GET /health", context=self._inbound_context(), kind=None)
        assert span.get_span_context().trace_id == 0x0AF7651916CD43DD8448EB211C80319C & ((1 << 64) - 1)
        assert span.parent_id == 0xB7AD6B7169203331

    def test_start_as_current_span_accepts_context_and_restores(self, fake_legacy_instana):
        """``start_as_current_span(context=...)`` parents correctly and restores the outer context."""
        # Third-Party
        from opentelemetry import context as otel_context_api
        from opentelemetry import trace as otel_trace_api

        observability.ensure_legacy_instana_context_compat()
        tracer = fake_legacy_instana()
        before = otel_context_api.get_current()
        with tracer.start_as_current_span("mcp", context=self._inbound_context()) as span:
            assert span.parent_id == 0xB7AD6B7169203331
            assert otel_trace_api.get_current_span() is span
            child = tracer.start_span("child")
            assert child.parent_id == span.get_span_context().span_id
            assert child.get_span_context().trace_id == span.get_span_context().trace_id
        assert otel_context_api.get_current() is before

    def test_context_restored_when_body_raises(self, fake_legacy_instana):
        """Application failures inside the span propagate and the context is restored."""
        # Third-Party
        from opentelemetry import context as otel_context_api

        observability.ensure_legacy_instana_context_compat()
        before = otel_context_api.get_current()
        with pytest.raises(RuntimeError, match="app"):
            with fake_legacy_instana().start_as_current_span("x", context=self._inbound_context()):
                raise RuntimeError("app")
        assert otel_context_api.get_current() is before

    def test_explicit_empty_context_creates_root(self, fake_legacy_instana):
        """An explicit context without a span roots a new trace rather than inheriting the ambient span."""
        # Third-Party
        from opentelemetry.context import Context

        observability.ensure_legacy_instana_context_compat()
        tracer = fake_legacy_instana()
        with tracer.start_as_current_span("outer") as outer:
            span = tracer.start_span("root", context=Context())
        outer_context = outer.get_span_context()
        root_context = span.get_span_context()
        # Semantic check only: a new trace, not the ambient one (Instana may encode the
        # missing parent as None or 0, so the parent_id representation is not asserted).
        assert root_context.is_valid
        assert root_context.trace_id != outer_context.trace_id
        assert span.parent_id != outer_context.span_id

    def test_context_none_uses_current(self, fake_legacy_instana):
        """``context=None`` keeps the legacy ambient-parent behavior."""
        observability.ensure_legacy_instana_context_compat()
        tracer = fake_legacy_instana()
        with tracer.start_as_current_span("outer") as outer:
            span = tracer.start_span("inner", context=None)
        assert span.parent_id == outer.get_span_context().span_id

    def test_idempotent(self, fake_legacy_instana):
        """Repeated initialization wraps each method exactly once."""
        assert observability.ensure_legacy_instana_context_compat() is True
        first = (fake_legacy_instana.start_span, fake_legacy_instana.start_as_current_span)
        assert observability.ensure_legacy_instana_context_compat() is True
        assert (fake_legacy_instana.start_span, fake_legacy_instana.start_as_current_span) == first
        assert first[0].__wrapped__.__name__ == "start_span"
        assert not hasattr(first[0].__wrapped__, "__wrapped__")

    def test_unrelated_type_error_propagates(self, fake_legacy_instana):
        """Unrelated TypeErrors from the tracer are not swallowed or retried."""
        observability.ensure_legacy_instana_context_compat()
        with pytest.raises(TypeError):
            fake_legacy_instana().start_span("x", context=self._inbound_context(), bogus=True)

    def test_noop_for_modern_instana(self, monkeypatch):
        """Instana >= 3.20 (converts foreign parents itself) is left untouched."""
        # Standard
        import sys
        import types

        class InstanaTracer:
            def start_span(self, name, context=None, kind=None):
                return (name, context)

            def start_as_current_span(self, name, context=None, kind=None):
                return (name, context)

        tracer_mod = types.ModuleType("instana.tracer")
        tracer_mod.InstanaTracer = InstanaTracer
        span_context_mod = types.ModuleType("instana.span_context")
        span_context_mod.SpanContext = object
        version_mod = types.ModuleType("instana.version")
        version_mod.VERSION = "3.20.0"
        monkeypatch.setitem(sys.modules, "instana.tracer", tracer_mod)
        monkeypatch.setitem(sys.modules, "instana.span_context", span_context_mod)
        monkeypatch.setitem(sys.modules, "instana.version", version_mod)
        original = (InstanaTracer.__dict__["start_span"], InstanaTracer.__dict__["start_as_current_span"])

        assert observability.ensure_legacy_instana_context_compat() is False
        assert (InstanaTracer.__dict__["start_span"], InstanaTracer.__dict__["start_as_current_span"]) == original

    def test_noop_without_instana(self, monkeypatch):
        """No Instana loaded (ordinary OTel tracers): no-op and Instana is not imported."""
        # Standard
        import sys

        monkeypatch.delitem(sys.modules, "instana.tracer", raising=False)
        monkeypatch.delitem(sys.modules, "instana.span_context", raising=False)
        assert observability.ensure_legacy_instana_context_compat() is False
        assert "instana.tracer" not in sys.modules

    def test_noop_for_sdk_tracer(self):
        """Standard OpenTelemetry SDK tracers are never patched."""
        trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
        tracer_cls = getattr(trace_sdk, "Tracer", None)
        if tracer_cls is None:
            tracer_mod = getattr(trace_sdk, "tracer", None)
            if tracer_mod is not None:
                tracer_cls = getattr(tracer_mod, "Tracer", None)
        if tracer_cls is None:
            pytest.skip("OpenTelemetry SDK Tracer not exposed in this version")
        before = tracer_cls.__dict__["start_span"]
        observability.ensure_legacy_instana_context_compat()
        assert tracer_cls.__dict__["start_span"] is before

    def test_init_telemetry_applies_adapter_even_when_disabled(self, fake_legacy_instana, monkeypatch):
        """Adapter runs process-wide even when ContextForge OTEL is disabled (FastAPI/MCP still trace)."""
        monkeypatch.setenv("OTEL_ENABLE_OBSERVABILITY", "false")
        get_settings.cache_clear()
        try:
            assert init_telemetry() is None
        finally:
            get_settings.cache_clear()
        assert getattr(fake_legacy_instana.start_span, observability._LEGACY_INSTANA_COMPAT_MARKER, False)

    def test_init_telemetry_tolerates_adapter_failure(self, monkeypatch):
        """Adapter errors are logged, never fatal."""
        monkeypatch.setattr(observability, "ensure_legacy_instana_context_compat", MagicMock(side_effect=RuntimeError("boom")))
        monkeypatch.setenv("OTEL_ENABLE_OBSERVABILITY", "false")
        get_settings.cache_clear()
        try:
            assert init_telemetry() is None
        finally:
            get_settings.cache_clear()

    def test_uninspectable_method_skipped(self, monkeypatch):
        """Methods whose signature cannot be introspected are left alone."""
        # Standard
        import sys
        import types

        class InstanaTracer:
            start_span = print  # builtin: no introspectable span_context signature
            start_as_current_span = print

        tracer_mod = types.ModuleType("instana.tracer")
        tracer_mod.InstanaTracer = InstanaTracer
        span_context_mod = types.ModuleType("instana.span_context")
        span_context_mod.SpanContext = object
        monkeypatch.setitem(sys.modules, "instana.tracer", tracer_mod)
        monkeypatch.setitem(sys.modules, "instana.span_context", span_context_mod)
        assert observability.ensure_legacy_instana_context_compat() is False
        assert InstanaTracer.start_span is print


@pytest.fixture
def fake_instana_pre_3_20(monkeypatch):
    """Install an ``instana`` stand-in that mirrors Instana 3.12 to 3.19.

    ``start_span`` accepts ``context=`` but raises ``TypeError`` when the parent span
    context is not an Instana ``SpanContext``, as ``instana/tracer.py`` does in those releases.
    """
    pytest.importorskip("opentelemetry.trace")
    # Standard
    from contextlib import contextmanager
    import sys
    import types

    # Third-Party
    from opentelemetry import trace as otel_trace_api

    class SpanContext(otel_trace_api.SpanContext):
        """Instana span context (extra kwargs accepted and ignored)."""

        def __new__(cls, trace_id, span_id, is_remote, trace_flags=None, trace_state=None, **_kwargs):
            return super().__new__(cls, trace_id, span_id, is_remote, trace_flags, trace_state)

    class FakeSpan(otel_trace_api.NonRecordingSpan):
        def __init__(self, ctx, parent_id):
            super().__init__(ctx)
            self.parent_id = parent_id

    counter = {"id": 0x2000}

    class InstanaTracer:
        """Tracer whose ``start_span`` rejects non-Instana parents."""

        def _create_span(self, context):
            span = otel_trace_api.get_current_span(context)
            parent = None if span is otel_trace_api.INVALID_SPAN else span.get_span_context()
            if parent and not isinstance(parent, SpanContext):
                raise TypeError("parent_context must be an Instana SpanContext or None.")
            counter["id"] += 1
            if parent is not None and parent.is_valid:
                return FakeSpan(SpanContext(parent.trace_id, counter["id"], False), parent.span_id)
            return FakeSpan(SpanContext(counter["id"], counter["id"], False), None)

        def start_span(self, name, context=None, kind=None, attributes=None, links=None, start_time=None, record_exception=True, set_status_on_exception=True):
            return self._create_span(context)

        @contextmanager
        def start_as_current_span(self, name, context=None, kind=None, attributes=None, links=None, start_time=None, record_exception=True, set_status_on_exception=True, end_on_exit=True):
            span = self._create_span(context)
            with otel_trace_api.use_span(span, end_on_exit=end_on_exit) as current:
                yield current

    tracer_mod = types.ModuleType("instana.tracer")
    tracer_mod.InstanaTracer = InstanaTracer
    span_context_mod = types.ModuleType("instana.span_context")
    span_context_mod.SpanContext = SpanContext
    ids_mod = types.ModuleType("instana.util.ids")
    ids_mod.hex_id = lambda value: format(int(value), "016x") if int(value) < (1 << 64) else format(int(value), "032x")
    ids_mod.hex_id_limited = lambda value: format(int(value), "032x")[-16:]
    version_mod = types.ModuleType("instana.version")
    version_mod.VERSION = "3.15.0"
    monkeypatch.setitem(sys.modules, "instana.tracer", tracer_mod)
    monkeypatch.setitem(sys.modules, "instana.span_context", span_context_mod)
    monkeypatch.setitem(sys.modules, "instana.util.ids", ids_mod)
    monkeypatch.setitem(sys.modules, "instana.version", version_mod)
    return InstanaTracer


class TestInstanaForeignParentCompat:
    """Adapter for Instana 3.12 to 3.19, which reject a plain OpenTelemetry parent span context."""

    TRACE_ID_LOW = 0x0AF7651916CD43DD8448EB211C80319C & ((1 << 64) - 1)
    PARENT_SPAN_ID = 0xB7AD6B7169203331

    @staticmethod
    def _inbound_context():
        # Third-Party
        from opentelemetry.propagate import extract

        return extract({"traceparent": INBOUND_TRACEPARENT})

    def test_unadapted_tracer_rejects_traceparent(self, fake_instana_pre_3_20):
        """The fake reproduces the production failure before the adapter runs."""
        with pytest.raises(TypeError, match="parent_context must be an Instana SpanContext or None"):
            fake_instana_pre_3_20().start_span("GET /health", context=self._inbound_context())

    def test_cached_instance_start_span_accepts_traceparent(self, fake_instana_pre_3_20):
        """Instances created before adaptation accept a traceparent parent and keep the parent span ID."""
        cached = fake_instana_pre_3_20()
        assert observability.ensure_legacy_instana_context_compat() is True
        span = cached.start_span("GET /health", context=self._inbound_context())
        assert span.parent_id == self.PARENT_SPAN_ID
        assert span.get_span_context().trace_id == self.TRACE_ID_LOW

    def test_start_as_current_span_accepts_traceparent_and_restores(self, fake_instana_pre_3_20):
        """``start_as_current_span`` parents correctly, including its children, and restores the outer context."""
        # Third-Party
        from opentelemetry import context as otel_context_api
        from opentelemetry import trace as otel_trace_api

        observability.ensure_legacy_instana_context_compat()
        tracer = fake_instana_pre_3_20()
        before = otel_context_api.get_current()
        with tracer.start_as_current_span("mcp", context=self._inbound_context()) as span:
            assert span.parent_id == self.PARENT_SPAN_ID
            assert otel_trace_api.get_current_span() is span
            child = tracer.start_span("child")
            assert child.parent_id == span.get_span_context().span_id
        assert otel_context_api.get_current() is before

    def test_context_restored_when_body_raises(self, fake_instana_pre_3_20):
        """Application failures inside the span propagate and the context is restored."""
        # Third-Party
        from opentelemetry import context as otel_context_api

        observability.ensure_legacy_instana_context_compat()
        before = otel_context_api.get_current()
        with pytest.raises(RuntimeError, match="app"):
            with fake_instana_pre_3_20().start_as_current_span("x", context=self._inbound_context()):
                raise RuntimeError("app")
        assert otel_context_api.get_current() is before

    def test_ambient_foreign_parent_with_context_none(self, fake_instana_pre_3_20):
        """A plain OpenTelemetry span in the ambient context no longer breaks ``context=None`` calls."""
        # Third-Party
        from opentelemetry import trace as otel_trace_api

        observability.ensure_legacy_instana_context_compat()
        foreign = otel_trace_api.get_current_span(self._inbound_context()).get_span_context()
        with otel_trace_api.use_span(otel_trace_api.NonRecordingSpan(foreign)):
            span = fake_instana_pre_3_20().start_span("inner")
        assert span.parent_id == self.PARENT_SPAN_ID

    def test_positional_context_is_normalized(self, fake_instana_pre_3_20):
        """A positionally passed ``context`` is converted as well."""
        observability.ensure_legacy_instana_context_compat()
        span = fake_instana_pre_3_20().start_span("x", self._inbound_context())
        assert span.parent_id == self.PARENT_SPAN_ID

    def test_baggage_survives_conversion(self, fake_instana_pre_3_20):
        """Other context values, such as baggage, stay in the rebuilt context."""
        # Third-Party
        from opentelemetry import baggage as otel_baggage

        captured = {}
        original = fake_instana_pre_3_20.start_span

        def spy(self, name, context=None, **kwargs):
            captured["baggage"] = otel_baggage.get_baggage("tenant", context)
            return original(self, name, context=context, **kwargs)

        fake_instana_pre_3_20.start_span = spy
        observability.ensure_legacy_instana_context_compat()
        context = otel_baggage.set_baggage("tenant", "t1", self._inbound_context())
        fake_instana_pre_3_20().start_span("x", context=context)
        assert captured["baggage"] == "t1"

    def test_context_not_injected_without_foreign_parent(self, fake_instana_pre_3_20):
        """A call without ``context`` and without an ambient parent adds no ``context`` keyword."""
        captured = {}
        original = fake_instana_pre_3_20.start_span

        def spy(self, name, **kwargs):
            captured["kwargs"] = kwargs
            return original(self, name, **kwargs)

        fake_instana_pre_3_20.start_span = spy
        observability.ensure_legacy_instana_context_compat()
        fake_instana_pre_3_20().start_span("x")
        assert "context" not in captured["kwargs"]

    def test_context_without_parent_passes_through_unchanged(self, fake_instana_pre_3_20):
        """Empty and ``None`` contexts are not rebuilt."""
        # Third-Party
        from opentelemetry.context import Context

        empty = Context()
        assert observability._normalize_instana_parent_context(empty, observability.sys.modules["instana.span_context"].SpanContext) is empty
        assert observability._normalize_instana_parent_context(None, observability.sys.modules["instana.span_context"].SpanContext) is None
        observability.ensure_legacy_instana_context_compat()
        assert fake_instana_pre_3_20().start_span("root", context=empty).parent_id is None

    def test_instana_native_parent_passes_through_unchanged(self, fake_instana_pre_3_20):
        """A context that already holds an Instana parent is not rebuilt."""
        # Third-Party
        from opentelemetry import trace as otel_trace_api

        span_context_cls = observability.sys.modules["instana.span_context"].SpanContext
        native = otel_trace_api.set_span_in_context(otel_trace_api.NonRecordingSpan(span_context_cls(1, 2, False)))
        assert observability._normalize_instana_parent_context(native, span_context_cls) is native

    def test_idempotent(self, fake_instana_pre_3_20):
        """Repeated initialization wraps each method exactly once."""
        assert observability.ensure_legacy_instana_context_compat() is True
        first = (fake_instana_pre_3_20.start_span, fake_instana_pre_3_20.start_as_current_span)
        assert observability.ensure_legacy_instana_context_compat() is True
        assert (fake_instana_pre_3_20.start_span, fake_instana_pre_3_20.start_as_current_span) == first
        for method in first:
            assert not getattr(method.__wrapped__, observability._INSTANA_PARENT_NORMALIZER_MARKER, False)
            assert getattr(method, observability._INSTANA_PARENT_NORMALIZER_MARKER, False)

    def test_unrelated_type_error_propagates(self, fake_instana_pre_3_20):
        """Unrelated TypeErrors from the tracer are not swallowed or retried."""
        observability.ensure_legacy_instana_context_compat()
        with pytest.raises(TypeError, match="bogus"):
            fake_instana_pre_3_20().start_span("x", context=self._inbound_context(), bogus=True)

    @pytest.mark.parametrize("version_text", ["3.12.0", "3.19.9"])
    def test_wrapped_at_range_boundaries(self, fake_instana_pre_3_20, monkeypatch, version_text):
        """The first and last affected Instana releases are wrapped."""
        # Standard
        import sys

        monkeypatch.setattr(sys.modules["instana.version"], "VERSION", version_text)
        assert observability.ensure_legacy_instana_context_compat() is True
        assert fake_instana_pre_3_20().start_span("x", context=self._inbound_context()).parent_id == self.PARENT_SPAN_ID

    def test_missing_version_module_is_wrapped(self, fake_instana_pre_3_20, monkeypatch):
        """Without ``instana.version`` in ``sys.modules`` the version is unknown and the tracer is wrapped."""
        # Standard
        import sys

        monkeypatch.delitem(sys.modules, "instana.version")
        assert observability.ensure_legacy_instana_context_compat() is True
        assert fake_instana_pre_3_20().start_span("x", context=self._inbound_context()).parent_id == self.PARENT_SPAN_ID

    def test_invalid_parent_span_context_yields_root_span(self, fake_instana_pre_3_20):
        """A parent span with an invalid span context produces a root span."""
        # Third-Party
        from opentelemetry import trace as otel_trace_api

        observability.ensure_legacy_instana_context_compat()
        invalid = otel_trace_api.set_span_in_context(otel_trace_api.NonRecordingSpan(otel_trace_api.INVALID_SPAN_CONTEXT))
        span = fake_instana_pre_3_20().start_span("x", context=invalid)
        assert span.parent_id is None

    @pytest.mark.parametrize("version_text", ["3.20.0", "3.21.4", "4.0.0"])
    def test_noop_for_instana_3_20_and_later(self, fake_instana_pre_3_20, monkeypatch, version_text):
        """Instana 3.20 and later convert the parent themselves, so the tracer stays unpatched."""
        # Standard
        import sys

        monkeypatch.setattr(sys.modules["instana.version"], "VERSION", version_text)
        original = (fake_instana_pre_3_20.__dict__["start_span"], fake_instana_pre_3_20.__dict__["start_as_current_span"])
        assert observability.ensure_legacy_instana_context_compat() is False
        assert (fake_instana_pre_3_20.__dict__["start_span"], fake_instana_pre_3_20.__dict__["start_as_current_span"]) == original

    @pytest.mark.parametrize("version_text", ["", "unknown", "3"])
    def test_unknown_version_is_wrapped(self, fake_instana_pre_3_20, monkeypatch, version_text):
        """An unreadable Instana version is wrapped, because converting a valid parent twice is harmless."""
        # Standard
        import sys

        monkeypatch.setattr(sys.modules["instana.version"], "VERSION", version_text)
        assert observability.ensure_legacy_instana_context_compat() is True
        assert fake_instana_pre_3_20().start_span("x", context=self._inbound_context()).parent_id == self.PARENT_SPAN_ID


def test_upstream_request_context_is_a_noop_without_otel_baggage(monkeypatch):
    """Without OTEL baggage support the context manager yields without touching the context."""
    monkeypatch.setattr(observability, "otel_baggage", None)
    with upstream_request_context():
        reached = True
    assert reached


@pytest.mark.parametrize(
    ("scope", "tracing_enabled", "expected"),
    [
        pytest.param({"type": "http", "path": "/rpc"}, True, True, id="traced-path"),
        pytest.param({"type": "http", "path": "/servers/abc123/mcp"}, True, True, id="server-alias"),
        pytest.param({"type": "http", "path": "/tools/abc"}, True, False, id="rest-route"),
        pytest.param({"type": "http", "path": "/health"}, True, True, id="health-probe"),
        pytest.param({"type": "http", "path": "/healthz"}, True, True, id="healthz-probe"),
        pytest.param({"type": "http", "path": "/ready"}, True, True, id="readiness-probe"),
        pytest.param({"type": "http", "path": "/health/"}, True, True, id="probe-trailing-slash"),
        pytest.param({"type": "http", "path": "/health/security"}, True, False, id="not-a-probe"),
        pytest.param({"type": "http", "path": "/health"}, False, False, id="probe-gateway-tracing-off"),
        pytest.param({"type": "websocket", "path": "/rpc"}, True, False, id="websocket"),
        pytest.param({"type": "http", "path": "/rpc"}, False, False, id="gateway-tracing-off"),
        pytest.param({"type": "http"}, True, False, id="missing-path"),
    ],
)
def test_gateway_owns_request_span(monkeypatch, scope, tracing_enabled, expected):
    """FastAPI skips its server span only when OpenTelemetryRequestMiddleware creates one."""
    monkeypatch.setattr(observability, "_TRACER", MagicMock() if tracing_enabled else None)

    assert gateway_owns_request_span(scope) is expected


_GATEWAY_SCOPE = "gateway-under-test"


def _record_server_spans(monkeypatch, telemetry, method, path):
    """Send 1 request through a bare FastAPI app with the gateway middleware and return its server spans and status."""
    otel_trace = pytest.importorskip("opentelemetry.trace")
    trace_sdk = pytest.importorskip("opentelemetry.sdk.trace")
    export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export")
    memory_export_sdk = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

    # Third-Party
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Mount, Route

    exporter = memory_export_sdk.InMemorySpanExporter()
    provider = trace_sdk.TracerProvider()
    provider.add_span_processor(export_sdk.SimpleSpanProcessor(exporter))
    monkeypatch.setattr(observability, "_TRACER", provider.get_tracer(_GATEWAY_SCOPE))

    app = FastAPI(telemetry={**telemetry, "tracer_provider": provider})

    @app.post("/rpc")
    async def rpc():
        return {"ok": True}

    @app.post("/servers/{server_id}/mcp")
    async def server_mcp(server_id: str):
        return {"id": server_id}

    @app.post("/a2a/invoke")
    async def a2a_invoke():
        raise HTTPException(status_code=500, detail="upstream failed")

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/tools/{tool_id}")
    async def get_tool(tool_id: str):
        return {"id": tool_id}

    async def mcp_endpoint(_request):
        return PlainTextResponse("ok")

    app.router.routes.append(Mount("/mcp", app=Starlette(routes=[Route("/{path:path}", mcp_endpoint, methods=["POST"])])))
    app.add_middleware(OpenTelemetryRequestMiddleware)

    response = TestClient(app).request(method, path)
    provider.force_flush()
    server_spans = [span for span in exporter.get_finished_spans() if span.kind == otel_trace.SpanKind.SERVER]
    return response.status_code, server_spans


@pytest.mark.parametrize(
    ("method", "path", "expected_status", "expected_server_spans"),
    [
        pytest.param("POST", "/rpc", 200, [(_GATEWAY_SCOPE, "POST /rpc", "OK")], id="traced-path"),
        pytest.param("POST", "/servers/abc123/mcp", 200, [(_GATEWAY_SCOPE, "POST /servers/abc123/mcp", "OK")], id="server-alias"),
        pytest.param("POST", "/mcp/", 200, [(_GATEWAY_SCOPE, "POST /mcp/", "OK")], id="mounted-mcp-app"),
        pytest.param("POST", "/a2a/invoke", 500, [(_GATEWAY_SCOPE, "POST /a2a/invoke", "ERROR")], id="traced-path-server-error"),
        pytest.param("GET", "/health", 200, [], id="probe-path-no-span"),
        pytest.param("GET", "/tools/abc", 200, [("fastapi", "GET /tools/{tool_id}", "UNSET")], id="untraced-rest-route"),
    ],
)
def test_fastapi_telemetry_config_leaves_one_server_span_per_request(monkeypatch, method, path, expected_status, expected_server_spans):
    """With FASTAPI_TELEMETRY_CONFIG, each request has 1 server span: from the gateway on traced paths, from FastAPI elsewhere, none on probe paths."""
    status_code, server_spans = _record_server_spans(monkeypatch, FASTAPI_TELEMETRY_CONFIG, method, path)

    assert status_code == expected_status
    assert [(span.instrumentation_scope.name, span.name, span.status.status_code.name) for span in server_spans] == expected_server_spans


def test_fastapi_default_telemetry_duplicates_the_gateway_server_span(monkeypatch):
    """Control case: FastAPI defaults add a second server span on gateway-traced paths."""
    _status_code, server_spans = _record_server_spans(monkeypatch, {}, "POST", "/rpc")

    scopes = sorted(span.instrumentation_scope.name for span in server_spans)
    assert scopes == sorted(["fastapi", _GATEWAY_SCOPE]), f"FastAPI default tracing changed. FASTAPI_TELEMETRY_CONFIG may no longer be needed. Server span scopes: {scopes}"
