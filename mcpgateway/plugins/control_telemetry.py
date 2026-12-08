# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/plugins/control_telemetry.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Accumulator and emitter for CPEX control-execution telemetry.

Mirrors the structure of ``record_plugin_metrics()`` in ``plugins/utils.py``
but consumes **trusted** ``ControlExecutionRecord`` fields rather than
untrusted plugin metadata.  All bounds and sanitization follow the same
principles of bounded cardinality and field-level sanitization applied
throughout the plugin telemetry pipeline (see ``plugins/utils.py`` for the
shared ``_safe_str``/``_safe_num`` helpers and field-name allowlists).

Architecture
------------
One ``ControlTelemetryAccumulator`` is created per ``invoke_tool()`` call,
collects records from both ``tool_pre_invoke`` and ``tool_post_invoke`` hooks,
and is then flushed via ``record_control_telemetry()`` into two sinks:

  - Internal DB: a ``cpex.control.summary`` span + one ``cpex.control.result``
    child span per record, all batched in a single DB session.
  - OTel SDK: equivalent child spans under the active trace context (no-op
    when OTel is disabled or no context is active).

Feature gate
------------
The feature is a no-op when:

  - ``CPEX_CONTROL_TELEMETRY_ENABLED=false`` (config setting).

Existing ``tool.invoke`` spans, ``plugin.metrics.*`` spans, and CPEX
violation/on_error handling are untouched.
"""

# Standard
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import logging
import math
from typing import Any, Optional

# First-Party
from mcpgateway.plugins.utils import _IDENTIFIER_RE  # re-use the same identifier validator

logger = logging.getLogger(__name__)

# ── Bounds (mirrors _MAX_PLUGIN_KEYS / _MAX_PLUGINS_PER_CALL in utils.py) ──────
_MAX_RECORDS_PER_HOOK = 64  # max ControlExecutionRecords consumed per invoke_hook call
_MAX_RECORDS_PER_CALL = 128  # cap across pre + post combined
_MAX_REASON_LEN = 256  # CPEX already bounds this; enforce again defensively
_MAX_ERROR_CODE_LEN = 256
_MAX_CONFIG_KEYS = 64
_MAX_CONFIG_KEY_LEN = 128  # per-key byte cap before joining
_MAX_CONFIG_KEYS_JOINED_LEN = 4096  # max total byte length of the joined config_keys string

# Statuses that represent controls that actually ran (exclude disabled/skipped/cancelled).
_ACTIVE_STATUSES = frozenset({"completed", "error", "timeout"})

# Config-key sanitization: allow printable identifier-like characters only.
# Commas are the joining delimiter so must be excluded; control characters
# (CR, LF, NUL, tab, …) and non-ASCII are rejected to prevent log injection and
# telemetry-ambiguity attacks through key names.  The pattern deliberately does
# NOT use _IDENTIFIER_RE (which allows dots and hyphens) because config-key names
# are opaque tokens whose cardinality and format are determined by CPEX control
# authors, not the gateway; the charset is the safest defensible subset.
_CONFIG_KEY_RE = _IDENTIFIER_RE  # re-use: ^[A-Za-z0-9_.-]{1,64}$
_MAX_DENIAL_METRICS = 16


# ---------------------------------------------------------------------------
# ControlTelemetryAccumulator
# ---------------------------------------------------------------------------


@dataclass
class ControlTelemetryAccumulator:
    """Invocation-local accumulator for CPEX execution records.

    One instance per ``invoke_tool()`` call.  Never shared across requests.
    Collect pre-hook records first, then post-hook records.

    Usage::

        acc = ControlTelemetryAccumulator()
        ...
        pre_result, _ = await plugin_manager.invoke_hook(TOOL_PRE_INVOKE, ...)
        acc.add(pre_result, hook="pre")
        ...
        post_result, _ = await plugin_manager.invoke_hook(TOOL_POST_INVOKE, ...)
        acc.add(post_result, hook="post")
        ...
        record_control_telemetry(trace_id, acc, tool_name=name, agent_id=...)

    Examples:
        >>> acc = ControlTelemetryAccumulator()
        >>> acc.records
        []
        >>> acc.effective_allowed
        True
    """

    _records: list[tuple[str, Any]] = field(default_factory=list)
    _pre_denied: bool = False
    _post_denied: bool = False
    _plugin_errored: bool = False  # True when a PluginError (outage) was caught on any hook
    _plugin_error_hook: str = ""  # "pre" | "post" | "" — which hook the error occurred on
    _truncated: int = 0  # records dropped due to per-call cap OR per-hook cap
    _export_cap_dropped: int = 0  # records dropped at emit time by the per-invocation export cap
    _denial_details: dict[int, dict[str, Any]] = field(default_factory=dict)

    def add(self, result: Any, *, hook: str) -> None:
        """Consume executions from one ``invoke_hook`` result.

        Args:
            result: ``PluginResult`` from ``invoke_hook`` (may be None on early exit).
            hook: ``"pre"`` or ``"post"`` — enforcement point tag for each record.
        """
        try:
            records = list(getattr(result, "executions", None) or [])
        except Exception:  # noqa: BLE001
            records = []
        self._add_records(records, hook=hook)

        # Track denial at each phase independently.
        # Use a guarded read — continue_processing may be a descriptor that raises.
        try:
            denied = result is not None and not getattr(result, "continue_processing", True)
        except Exception:  # noqa: BLE001
            denied = False
        if denied:
            self.mark_denied(hook=hook)

    def _add_records(self, records: list[Any], *, hook: str) -> list[Any]:
        """Append bounded execution records and return records accepted for telemetry."""
        incoming = _select_control_records([(hook, rec) for rec in records], _MAX_RECORDS_PER_HOOK)
        self._truncated += len(records) - len(incoming)
        combined = self._records + incoming
        self._records = _select_control_records(combined, _MAX_RECORDS_PER_CALL)
        self._truncated += len(combined) - len(self._records)
        retained = {id(entry) for entry in self._records}
        retained_records = {id(rec) for _, rec in self._records}
        self._denial_details = {key: value for key, value in self._denial_details.items() if key in retained_records}
        return [entry[1] for entry in incoming if id(entry) in retained]

    def add_violation(self, exception: Any, *, hook: str) -> None:
        """Consume safe CPEX denial data from a raised ``PluginViolationError``.

        Works with released CPEX versions that do not yet expose
        ``denial_outcome``.  Framework execution records retain the complete
        control chain; the safe denial outcome supplements its denying record
        with protocol status and explicitly opted-in numeric/boolean metrics.
        """
        self.mark_denied(hook=hook)
        try:
            records = list(getattr(exception, "executions", None) or [])
        except Exception:  # noqa: BLE001
            records = []
        accepted = self._add_records(records, hook=hook)

        try:
            outcome = getattr(exception, "denial_outcome", None)
            outcome_record = getattr(outcome, "execution", None)
        except Exception:  # noqa: BLE001
            return
        if outcome_record is None:
            return

        target = next((record for record in reversed(accepted) if _same_control_record(record, outcome_record)), None)
        if target is None:
            appended = self._add_records([outcome_record], hook=hook)
            target = appended[0] if appended else None
        if target is not None:
            self._denial_details[id(target)] = _safe_denial_details(outcome)

    def denial_details_for(self, record: Any) -> dict[str, Any]:
        """Return safe protocol details associated with one denial record."""
        return dict(self._denial_details.get(id(record), {}))

    def export_records(self, max_results: int) -> list[tuple[str, Any]]:
        """Select bounded records, retaining denials ahead of allowing controls.

        Preserve execution order among selected records. A zero cap explicitly
        disables result spans; the denied summary is still emitted.

        Args:
            max_results: Maximum number of result records to export.

        Returns:
            Selected hook/record pairs shared by both telemetry sinks.
        """
        return _select_control_records(self._records, max_results)

    def mark_denied(self, *, hook: str) -> None:
        """Explicitly mark a denial when ``violations_as_exceptions=True`` causes
        ``invoke_hook()`` to raise before returning, so ``add()`` is never called.

        Call this from the ``except PluginViolationError`` handler immediately
        after catching the exception and before re-raising.

        Args:
            hook: ``"pre"`` or ``"post"`` — which enforcement point was denied.

        Examples:
            >>> acc = ControlTelemetryAccumulator()
            >>> acc.mark_denied(hook="pre")
            >>> acc.pre_denied
            True
            >>> acc.effective_allowed
            False
        """
        if hook == "pre":
            self._pre_denied = True
        else:
            self._post_denied = True

    def mark_plugin_error(self, *, hook: str = "") -> None:
        """Explicitly record that a ``PluginError`` (outage/crash/misconfiguration) occurred.

        Call this from the ``except PluginError`` handler before re-raising so that
        the emitted summary span carries ``cpex.control.plugin_error=True``.  This
        distinguishes a plugin infrastructure failure from both a successful allow
        decision and a deliberate policy denial (``result.allowed=False`` via
        ``mark_denied()``).

        When the failing plugin is first in the chain the accumulator may have no
        records and no denial flags — without this flag ``record_control_telemetry()``
        would silently skip emission.  Including ``_plugin_errored`` in the empty-guard
        ensures the summary span is always emitted so the outage is visible in dashboards.

        Because a ``PluginError`` makes the control-chain decision *indeterminate*
        (neither allowed nor denied), ``aggregate()`` omits ``cpex.control.result.allowed``
        when this flag is set and no explicit denial flag is present.  Downstream dashboards
        must treat the absence of ``result.allowed`` as "decision unknown" rather than
        as an allow.

        Args:
            hook: ``"pre"`` or ``"post"`` — which enforcement point the error occurred on.
                  Used to derive ``enforcement_point`` when no records exist.  Pass ``""``
                  when the hook is unknown or not applicable.

        Examples:
            >>> acc = ControlTelemetryAccumulator()
            >>> acc.mark_plugin_error(hook="pre")
            >>> acc.plugin_errored
            True
            >>> acc.plugin_error_hook
            'pre'
        """
        self._plugin_errored = True
        if hook in ("pre", "post"):
            self._plugin_error_hook = hook

    @property
    def plugin_errored(self) -> bool:
        """True when a ``PluginError`` was caught on any hook during this invocation.

        Returns:
            True if any plugin raised ``PluginError``; False otherwise.
        """
        return self._plugin_errored

    @property
    def plugin_error_hook(self) -> str:
        """The hook on which the ``PluginError`` occurred (``"pre"``, ``"post"``, or ``""``).

        Returns:
            Hook name string, or empty string when not set.
        """
        return self._plugin_error_hook

    @property
    def records(self) -> list[tuple[str, Any]]:
        """All accumulated ``(hook, ControlExecutionRecord)`` pairs.

        Returns:
            A new list of ``(hook_str, record)`` tuples.
        """
        return list(self._records)

    @property
    def pre_denied(self) -> bool:
        """True when the pre-invoke hook chain produced a denial.

        Returns:
            True if pre-hook denied; False otherwise.
        """
        return self._pre_denied

    @property
    def post_denied(self) -> bool:
        """True when the post-invoke hook chain produced a denial.

        Returns:
            True if post-hook denied; False otherwise.
        """
        return self._post_denied

    @property
    def truncated(self) -> int:
        """Total records dropped across all three truncation tiers:

        - Tier 1: per-hook cap (``_MAX_RECORDS_PER_HOOK``)
        - Tier 2: per-call accumulation cap (``_MAX_RECORDS_PER_CALL``)
        - Tier 3: per-invocation export cap (``CPEX_CONTROL_TELEMETRY_MAX_RESULTS``)

        Tier-3 drops are recorded by ``mark_export_cap_dropped()`` after the
        export cap is applied in ``record_control_telemetry()``.

        Returns:
            Total count of dropped records (0 when no overflow on any tier).
        """
        return self._truncated + self._export_cap_dropped

    def mark_export_cap_dropped(self, count: int) -> None:
        """Record the number of records silently dropped by the export cap.

        Idempotent: the first call with ``count > 0`` sets the value; subsequent
        calls on the same accumulator are no-ops.  This prevents ``cpex.control.truncated``
        from being inflated when ``record_control_telemetry()`` is called more than once
        on the same accumulator (e.g. on a retry path or in tests).

        Args:
            count: Number of records that exceeded ``CPEX_CONTROL_TELEMETRY_MAX_RESULTS``
                   and were not exported to any sink.

        Examples:
            >>> acc = ControlTelemetryAccumulator()
            >>> acc.mark_export_cap_dropped(5)
            >>> acc.truncated
            5
            >>> acc.mark_export_cap_dropped(5)  # second call is a no-op
            >>> acc.truncated
            5
        """
        if count > 0 and self._export_cap_dropped == 0:
            self._export_cap_dropped = count

    @property
    def effective_allowed(self) -> bool:
        """True only if neither the pre nor post hook chain produced a denial.

        Note: a ``PluginError`` outage does **not** set ``effective_allowed=False``.
        Enforcement decisions and infrastructure failures are intentionally distinct.
        Check ``plugin_errored`` to detect the latter.

        Returns:
            True when the overall control chain allowed the invocation.
        """
        return not self._pre_denied and not self._post_denied

    def aggregate(self) -> dict[str, Any]:
        """Compute aggregate scalar attributes from all accumulated records.

        Returns a ``dict`` of ``cpex.control.*`` attributes safe for span
        attachment.  Only uses trusted ``ControlExecutionRecord`` fields —
        never plugin metadata.

        Count semantics:

        - ``invocation_count``: controls that *actually ran* — status in
          ``{completed, error, timeout}``.  Disabled, skipped, and cancelled
          records are excluded (matches CPEX semantics).
        - ``records_received``: total records accumulated before any export
          cap is applied.  Includes disabled/skipped/cancelled.
        - ``results_count``: records that will actually be exported to sinks,
          i.e. ``min(records_received, CPEX_CONTROL_TELEMETRY_MAX_RESULTS)``.
          Downstream operators can derive ``records_dropped = records_received
          - results_count + truncated`` to understand total loss.

        Returns:
            Dictionary of aggregate control telemetry attributes.
        """
        invocation_count = 0
        matched_count = 0
        applied_count = 0
        total_duration_ns = 0
        error_count = 0
        timeout_count = 0

        for _hook, rec in self._records:
            try:
                status = str(getattr(rec, "status", ""))
                if status in _ACTIVE_STATUSES:
                    invocation_count += 1
                if getattr(rec, "matched", None) is True:
                    matched_count += 1
                if getattr(rec, "applied", False):
                    applied_count += 1
                total_duration_ns += int(getattr(rec, "duration_ns", 0))
                if status == "error":
                    error_count += 1
                elif status == "timeout":
                    timeout_count += 1
            except Exception:  # noqa: BLE001
                logger.debug("Failed to aggregate one ControlExecutionRecord", exc_info=True)

        records_received = len(self._records)
        # results_count = records exported after the per-invocation cap (not raw accumulated count).
        results_count = min(records_received, _get_max_results())

        result: dict[str, Any] = {
            "cpex.control.invocation_count": invocation_count,
            "cpex.control.matched_count": matched_count,
            "cpex.control.applied_count": applied_count,
            "cpex.control.records_received": records_received,
            "cpex.control.results_count": results_count,
            "cpex.control.duration_ns": total_duration_ns,  # nanoseconds — OTel unit suffix convention
            "cpex.control.error_count": error_count,
            "cpex.control.timeout_count": timeout_count,
        }
        # cpex.control.result.allowed is the overall enforcement decision.
        # When a PluginError occurred and no explicit denial was also set, the decision
        # is INDETERMINATE — the chain did not complete normally so we cannot assert
        # "allowed".  Omitting the key signals "unknown" to dashboards rather than
        # implying a clean allow.  If a denial flag was also set (unusual but possible),
        # the denial takes precedence and we do emit result.allowed=False.
        decision_indeterminate = self._plugin_errored and self.effective_allowed
        if not decision_indeterminate:
            result["cpex.control.result.allowed"] = self.effective_allowed

        # cpex.control.plugin_error distinguishes a plugin infrastructure failure
        # (PluginError: crash/timeout/misconfiguration) from both a successful allow
        # and a deliberate policy denial (result.allowed=False).  Only emitted when
        # mark_plugin_error() was called; absent means no outage occurred.
        if self._plugin_errored:
            result["cpex.control.plugin_error"] = True
        return result


# ---------------------------------------------------------------------------
# record_control_telemetry — public entry point
# ---------------------------------------------------------------------------


def record_control_telemetry(
    trace_id: Optional[str],
    accumulator: "ControlTelemetryAccumulator",
    *,
    tool_name: str = "",
    agent_id: str = "",
    binding_name: str = "",
) -> None:
    """Emit CPEX control-execution telemetry for one tool invocation.

    Best-effort (L4): never raises into the request path.
    Mirrors ``record_plugin_metrics()`` — same sink ordering, same session pattern.

    Args:
        trace_id: Optional internal DB trace ID from ``current_trace_id.get()``.
            OTel export uses its own active context even when this is absent.
        accumulator: Populated ``ControlTelemetryAccumulator`` for this invocation.
        tool_name: Tool name from the CF side (trusted, not from plugin output).
        agent_id: Agent/user identifier from the CF side (trusted).
        binding_name: Gateway/server binding name (trusted).
    """
    if not accumulator.records and not accumulator.pre_denied and not accumulator.post_denied and not accumulator.plugin_errored:
        # Nothing ran and no error/denial flag set — no-op, don't emit empty spans.
        # plugin_errored is included so a PluginError on the first plugin in the chain
        # (where no records were appended before the raise) still emits a summary span.
        return

    try:
        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        if not getattr(settings, "cpex_control_telemetry_enabled", False):
            return

        # Build aggregate attributes — all from trusted CF + CPEX sources
        aggregate = accumulator.aggregate()
        aggregate.update(
            {
                "cpex.control.type": "tool",
                "cpex.control.tool.name": _safe_str(tool_name, 128),
                "cpex.control.binding.name": _safe_str(binding_name, 128),
                "cpex.control.enforcement_point": _enforcement_point(accumulator),
            }
        )
        # cpex.control.agent.id contains the authenticated user email — a high-cardinality
        # PII field.  Opt-in only (CPEX_CONTROL_TELEMETRY_EMIT_AGENT_ID=false by default)
        # until Phase 5 central attribute-policy wiring provides a redaction boundary.
        if _emit_agent_id_enabled():
            aggregate["cpex.control.agent.id"] = _safe_str(agent_id, 128)
        # Compute and record export-cap (tier-3) drops before building the summary span.
        # records_received is the count before any export cap; results_count is the cap-bounded
        # export count. The difference is the number of records omitted by selection.
        records_received = aggregate.get("cpex.control.records_received", 0)
        max_results = _get_max_results()
        export_cap_dropped = max(0, records_received - max_results)
        if export_cap_dropped:
            accumulator.mark_export_cap_dropped(export_cap_dropped)

        # cpex.control.truncated now covers all three tiers (hook cap + call cap + export cap).
        if accumulator.truncated:
            aggregate["cpex.control.truncated"] = accumulator.truncated

        # ── Optional: flattened cpex.control.results.<name>.* attributes ─────
        # Off by default (CPEX_CONTROL_TELEMETRY_FLATTEN_RESULTS=false).
        # Only emit when downstream tooling requires dynamic key names.
        # The fixed-schema child spans remain the internal source of truth.
        if getattr(settings, "cpex_control_telemetry_flatten_results", False):
            flattened = _build_flattened_attributes(accumulator, _get_max_results())
            aggregate.update(flattened)

        # ── Sink 1: internal DB — summary span + per-control child spans ──────
        # The DB trace ID is independent of the active OTel context.
        if trace_id and getattr(settings, "cpex_control_telemetry_db_enabled", True):
            # First-Party
            from mcpgateway.services.observability_service import ObservabilityService  # pylint: disable=import-outside-toplevel,cyclic-import

            service = ObservabilityService()
            _emit_db_spans(service, trace_id, aggregate, accumulator)

        # ── Sink 2: OTel SDK — child spans under the active trace context ─────
        _emit_otel_spans(aggregate, accumulator)

    except Exception:  # noqa: BLE001  — L4: best-effort, never raises
        logger.debug("record_control_telemetry failed", exc_info=True)


# ---------------------------------------------------------------------------
# DB sink helper
# ---------------------------------------------------------------------------


def _emit_db_spans(
    service: Any,
    trace_id: str,
    aggregate: dict[str, Any],
    accumulator: "ControlTelemetryAccumulator",
) -> None:
    """Write summary + per-control DB spans in a single session.

    Args:
        service: ObservabilityService instance.
        trace_id: Active trace identifier.
        aggregate: Pre-built aggregate attribute dict.
        accumulator: Source of per-control records.
    """
    # First-Party
    from mcpgateway.db import SessionLocal  # pylint: disable=import-outside-toplevel

    db = None
    try:
        db = SessionLocal()

        # Summary span
        summary_id = service.start_span(
            trace_id=trace_id,
            name="cpex.control.summary",
            kind="internal",
            resource_type="control",
            resource_name="summary",
            attributes=aggregate,
            commit=False,
            obs_db=db,
        )
        service.end_span(summary_id, status="ok", commit=False, obs_db=db)

        # Per-control child spans — linked to summary via parent_span_id so trace
        # UIs render them nested under the summary rather than as siblings.
        max_results = _get_max_results()
        for hook, rec in accumulator.export_records(max_results):
            attrs = _per_control_attributes(hook, rec, accumulator.denial_details_for(rec))
            if not attrs:
                continue
            span_id = service.start_span(
                trace_id=trace_id,
                name="cpex.control.result",
                parent_span_id=summary_id,
                kind="internal",
                resource_type="control",
                resource_name=attrs.get("cpex.control.name", ""),
                attributes=attrs,
                commit=False,
                obs_db=db,
            )
            service.end_span(span_id, status="ok", commit=False, obs_db=db)

        db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("Failed to write control telemetry DB spans", exc_info=True)
        if db:
            try:
                db.rollback()
            except Exception:  # nosec B110
                pass
    finally:
        if db:
            try:
                db.close()
            except Exception:  # nosec B110
                pass


# ---------------------------------------------------------------------------
# OTel sink helper
# ---------------------------------------------------------------------------


def _emit_otel_spans(aggregate: dict[str, Any], accumulator: "ControlTelemetryAccumulator") -> None:
    """Emit control telemetry through the OTel SDK when a trace context is active.

    Args:
        aggregate: Pre-built aggregate attribute dict.
        accumulator: Source of per-control records.
    """
    try:
        # First-Party
        from mcpgateway.observability import (  # pylint: disable=import-outside-toplevel
            create_span,
            otel_context_active,
            otel_tracing_enabled,
        )

        if not otel_tracing_enabled() or not otel_context_active():
            return

        with create_span("cpex.control.summary", dict(aggregate)):
            max_results = _get_max_results()
            for hook, rec in accumulator.export_records(max_results):
                attrs = _per_control_attributes(hook, rec, accumulator.denial_details_for(rec))
                if attrs:
                    with create_span("cpex.control.result", attrs):
                        pass
    except Exception:  # noqa: BLE001
        logger.debug("OTel control telemetry export failed", exc_info=True)


# ---------------------------------------------------------------------------
# Per-control attribute builder
# ---------------------------------------------------------------------------


def _per_control_attributes(hook: str, rec: Any, denial_details: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Build the fixed-schema attribute dict for one ControlExecutionRecord.

    Only uses trusted CPEX record fields.  Never accesses plugin metadata.
    Returns empty dict on any error so callers can skip cleanly.

    Args:
        hook: Enforcement-point tag (``"pre"`` or ``"post"``).
        rec: A ``ControlExecutionRecord`` instance.
        denial_details: Safe protocol details attached to a framework denial outcome.

    Returns:
        Attribute dict or empty dict on error.
    """
    try:
        attrs: dict[str, Any] = {
            # Identity fields — from trusted CPEX framework PluginRef config
            "cpex.control.name": _safe_str(str(rec.plugin_name), 64),
            "cpex.control.plugin_id": _safe_str(str(rec.plugin_id), 64),
            "cpex.control.plugin_kind": _safe_str(str(rec.plugin_kind), 32),
            "cpex.control.hook_name": _safe_str(str(rec.hook_name), 64),
            "cpex.control.mode": _safe_str(str(rec.mode), 32),
            # Execution outcome fields
            "cpex.control.status": _safe_str(str(rec.status), 32),
            "cpex.control.enforcement_point": hook,
            "cpex.control.result.allowed": bool(rec.effective_allow),
            "cpex.control.duration_ns": int(rec.duration_ns),  # nanoseconds — OTel unit suffix convention
            "cpex.control.matched": rec.matched if rec.matched is not None else False,
            "cpex.control.applied": bool(rec.applied),
            "cpex.control.payload_modified": bool(rec.payload_modified),
        }
        # requested_allow: only emit when present (None means not applicable to this mode)
        if rec.requested_allow is not None:
            attrs["cpex.control.result.requested_allowed"] = bool(rec.requested_allow)
        # Artifact identity — only emit when CPEX record carries them (optional fields)
        artifact_name = getattr(rec, "artifact_name", None)
        if artifact_name:
            attrs["cpex.control.artifact.name"] = _safe_str(artifact_name, 128)
        artifact_id = getattr(rec, "artifact_id", None)
        if artifact_id:
            attrs["cpex.control.artifact.id"] = _safe_str(artifact_id, 128)
        # Optional free-text fields — gated by CPEX_CONTROL_TELEMETRY_EMIT_REASON (default: false).
        # reason and error_code can contain PII, tool argument values, or exception content.
        # They are opt-in until Phase 5 central attribute-policy wiring provides a redaction
        # boundary.  Set CPEX_CONTROL_TELEMETRY_EMIT_REASON=true only in environments where
        # these fields are known safe and the observability sink is appropriately secured.
        if _emit_reason_enabled():
            reason = getattr(rec, "reason", None)
            if reason:
                attrs["cpex.control.result.reason"] = _safe_str(reason, _MAX_REASON_LEN)
            error_code = getattr(rec, "error_code", None)
            if error_code:
                attrs["cpex.control.result.error_code"] = _safe_str(error_code, _MAX_ERROR_CODE_LEN)
        config_keys = getattr(rec, "config_keys", None)
        if config_keys:
            # Key names only (CPEX never includes values).
            # _sanitize_config_key() validates each key against _CONFIG_KEY_RE:
            # commas, CR/LF, control chars, non-ASCII, and secret-shaped text are
            # rejected (key dropped entirely, not truncated) to prevent CSV ambiguity
            # and log/telemetry injection.  The joined string is also byte-bounded.
            safe_keys = [s for k in config_keys[:_MAX_CONFIG_KEYS] if (s := _sanitize_config_key(k)) is not None]
            if safe_keys:
                joined = ",".join(safe_keys)
                attrs["cpex.control.config.keys"] = _safe_str(joined, _MAX_CONFIG_KEYS_JOINED_LEN)
        # What the control found, as subtype codes such as ["hap","aws_access_key_id"];
        # same key and JSON-array format as agent controls. Left off when it found nothing.
        detections = getattr(rec, "detections", None)
        if detections:
            safe_detections = [s for d in detections[:_MAX_CONFIG_KEYS] if (s := _sanitize_config_key(d)) is not None]
            if safe_detections:
                attrs["controls.detections"] = json.dumps(safe_detections)
        if denial_details:
            for key, value in denial_details.items():
                attrs[f"cpex.control.result.{key}"] = value
        return attrs
    except Exception:  # noqa: BLE001
        logger.debug("Failed to build per-control attributes", exc_info=True)
        return {}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _same_control_record(left: Any, right: Any) -> bool:
    """Return whether two trusted CPEX records identify the same control execution."""
    try:
        return (
            getattr(left, "plugin_id", None) == getattr(right, "plugin_id", None)
            and getattr(left, "plugin_name", None) == getattr(right, "plugin_name", None)
            and getattr(left, "hook_name", None) == getattr(right, "hook_name", None)
            and getattr(left, "effective_allow", None) is False
        )
    except Exception:  # noqa: BLE001
        return False


def _select_control_records(records: list[tuple[str, Any]], limit: int) -> list[tuple[str, Any]]:
    """Keep denying records within a cap, preserving the selected execution order.

    Args:
        records: Hook/record pairs in execution order.
        limit: Maximum number of records to retain; zero retains none.

    Returns:
        Denying records and the earliest remaining controls, in execution order.
    """
    if limit <= 0:
        return []
    if len(records) <= limit:
        return list(records)
    selected: set[int] = set()
    for index, (_, record) in enumerate(records):
        try:
            if getattr(record, "effective_allow", None) is False:
                selected.add(index)
                if len(selected) == limit:
                    break
        except Exception:  # noqa: BLE001
            logger.debug("Unable to read control decision during bounded selection")
    for index in range(len(records)):
        if len(selected) == limit:
            break
        selected.add(index)
    return [entry for index, entry in enumerate(records) if index in selected]


def _safe_denial_details(outcome: Any) -> dict[str, Any]:
    """Project a CPEX denial outcome into bounded, non-sensitive telemetry fields.

    Exact primitive types reject subclasses and coercion, matching the CPEX
    opt-in contract. Metric names must be static and values non-sensitive;
    numeric type validation alone cannot establish privacy.
    """
    # pylint: disable=unidiomatic-typecheck
    try:
        details: dict[str, Any] = {}
        violation_code = getattr(outcome, "violation_code", None)
        execution_code = getattr(getattr(outcome, "execution", None), "error_code", None)
        for code in (violation_code, execution_code):
            if type(code) is str and _IDENTIFIER_RE.fullmatch(code):
                details["error_code"] = code
                break

        mcp_error_code = getattr(outcome, "mcp_error_code", None)
        if type(mcp_error_code) is int and -(2**31) <= mcp_error_code <= (2**31 - 1):
            details["mcp_error_code"] = mcp_error_code

        http_status_code = getattr(outcome, "http_status_code", None)
        if type(http_status_code) is int and 100 <= http_status_code <= 599:
            details["http_status_code"] = http_status_code

        metadata = getattr(outcome, "metadata", None)
        if isinstance(metadata, Mapping) and len(metadata) <= _MAX_DENIAL_METRICS:
            for key, value in metadata.items():
                if type(key) is not str or not _IDENTIFIER_RE.fullmatch(key):
                    continue
                if type(value) is bool or (type(value) is int and -(2**63) <= value <= 2**63 - 1) or (type(value) is float and math.isfinite(value)):
                    details[f"metadata.{key}"] = value
        return details
    except Exception:  # noqa: BLE001
        return {}


def _safe_str(value: Any, max_len: int) -> str:
    """Truncate ``value`` to ``max_len`` UTF-8 bytes.  Never raises.

    Args:
        value: Value to stringify and truncate.
        max_len: Maximum byte length of the result.

    Returns:
        String truncated to ``max_len`` bytes (with trailing ``...`` if cut).
    """
    s = str(value) if not isinstance(value, str) else value
    encoded = s.encode("utf-8")
    if len(encoded) <= max_len:
        return s
    return encoded[: max_len - 3].decode("utf-8", errors="ignore") + "..."


def _sanitize_config_key(raw: Any) -> Optional[str]:
    """Validate and return a single config-key name, or ``None`` if unsafe.

    Config-key names are opaque tokens from CPEX control configuration.  Even
    though CPEX only stores key *names* (never values), a malicious or
    misconfigured control could supply key names that contain:

    - Commas — ambiguous in the CSV join used for the attribute value.
    - CR/LF/NUL/TAB — log-injection and telemetry-injection vectors.
    - Non-ASCII / multibyte sequences — encoding ambiguity.
    - Secret-shaped text (e.g. ``my_api_key=sk-abc123``) that leaks sensitive
      strings into span attributes.

    Safe set: ASCII letters, digits, underscores, dots, and hyphens — matching
    ``_CONFIG_KEY_RE`` (``^[A-Za-z0-9_.-]{1,64}$``).  The per-key byte cap
    ``_MAX_CONFIG_KEY_LEN`` is applied first so an oversized key is rejected
    rather than silently truncated into something that looks valid.

    Args:
        raw: Raw key candidate (will be coerced to ``str``).

    Returns:
        The validated key string if safe, ``None`` otherwise.

    Examples:
        >>> _sanitize_config_key("my_key")
        'my_key'
        >>> _sanitize_config_key("bad,key") is None
        True
        >>> _sanitize_config_key("bad\\nkey") is None
        True
        >>> _sanitize_config_key("") is None
        True
    """
    try:
        key = str(raw)
        # Byte-cap first — an oversized key is silently dropped, not truncated.
        if len(key.encode("utf-8")) > _MAX_CONFIG_KEY_LEN:
            return None
        if _CONFIG_KEY_RE.match(key):
            return key
        return None
    except Exception:  # noqa: BLE001
        return None


def _enforcement_point(acc: "ControlTelemetryAccumulator") -> str:
    """Derive the enforcement-point label from which hooks contributed records.

    Three fallback tiers (in priority order):

    1. Accumulated records — any ``"pre"`` or ``"post"`` tag in the records list.
    2. Denial flags — set by ``mark_denied()`` when ``violations_as_exceptions=True``
       raises before a record is appended.
    3. Plugin-error hook — set by ``mark_plugin_error(hook=)`` when a ``PluginError``
       fires before any record is appended (e.g. first-plugin crash).

    Args:
        acc: The populated accumulator.

    Returns:
        One of ``"pre"``, ``"post"``, ``"pre+post"``, or ``"none"``.
    """
    has_pre = any(h == "pre" for h, _ in acc.records) or acc.pre_denied or acc.plugin_error_hook == "pre"
    has_post = any(h == "post" for h, _ in acc.records) or acc.post_denied or acc.plugin_error_hook == "post"
    if has_pre and has_post:
        return "pre+post"
    if has_pre:
        return "pre"
    if has_post:
        return "post"
    return "none"


def _get_max_results() -> int:
    """Read the configured per-invocation result cap.

    Returns:
        Maximum number of per-control result records to export (default 32).
    """
    try:
        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        return int(getattr(settings, "cpex_control_telemetry_max_results", 32))
    except Exception:  # noqa: BLE001
        return 32


def _emit_reason_enabled() -> bool:
    """Return True when free-form execution reasons and error codes may be emitted.

    These fields are opt-in (default: False) because they may contain PII, tool argument
    values, or exception content that should not leave the process without passing through
    a redaction boundary.  Enable via ``CPEX_CONTROL_TELEMETRY_EMIT_REASON=true`` only in
    environments where the observability sink is appropriately secured. Validated
    identifier codes from denial outcomes are emitted independently of this flag.

    Returns:
        True when ``cpex_control_telemetry_emit_reason`` is set to True in settings.

    Examples:
        >>> isinstance(_emit_reason_enabled(), bool)
        True
    """
    try:
        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        return bool(getattr(settings, "cpex_control_telemetry_emit_reason", False))
    except Exception:  # noqa: BLE001
        return False


def _emit_agent_id_enabled() -> bool:
    """Return True when ``cpex.control.agent.id`` emission is enabled.

    The agent ID is the authenticated caller email — a high-cardinality PII field.
    Opt-in only (default: False) until Phase 5 central attribute-policy wiring
    provides a redaction boundary.  Enable via
    ``CPEX_CONTROL_TELEMETRY_EMIT_AGENT_ID=true`` only in environments where
    the observability sink is appropriately secured.

    Returns:
        True when ``cpex_control_telemetry_emit_agent_id`` is set to True in settings.

    Examples:
        >>> isinstance(_emit_agent_id_enabled(), bool)
        True
    """
    try:
        # First-Party
        from mcpgateway.config import settings  # pylint: disable=import-outside-toplevel

        return bool(getattr(settings, "cpex_control_telemetry_emit_agent_id", False))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Flattened-results projection helper
# ---------------------------------------------------------------------------


def _build_flattened_attributes(
    accumulator: "ControlTelemetryAccumulator",
    max_results: int,
) -> dict[str, Any]:
    """Build flattened ``cpex.control.results.<name>.*`` attributes (optional projection).

    This is a **projection layer only** — the fixed-schema child spans emitted by
    ``_emit_db_spans`` / ``_emit_otel_spans`` remain the internal source of truth.
    Enabled only when ``CPEX_CONTROL_TELEMETRY_FLATTEN_RESULTS=true``.

    Safety rules (mirrors issue #5785 spec):
    - ``plugin_name`` is validated against ``_IDENTIFIER_RE`` before use in a key.
    - Collisions (two records with the same sanitized name) → both dropped; a bounded
      counter ``cpex.control.results._collision_count`` is emitted instead.
    - Bounded to ``max_results`` records.
    - Never raises.

    Args:
        accumulator: The populated ``ControlTelemetryAccumulator``.
        max_results: Maximum records to flatten.

    Returns:
        Dict of flattened attributes, empty on error or when nothing to flatten.
    """
    try:
        result: dict[str, Any] = {}
        collision_count = 0
        seen_names: set[str] = set()

        for hook, rec in accumulator.export_records(max_results):
            try:
                raw_name = str(getattr(rec, "plugin_name", ""))
                # Validate and sanitize the name segment used in the attribute key
                if not _IDENTIFIER_RE.match(raw_name):
                    logger.debug("Skipping flatten for record: plugin_name %r is not a valid identifier", raw_name)
                    continue

                if raw_name in seen_names:
                    # Collision: two records with the same plugin_name — drop both
                    logger.debug("Flatten collision for plugin_name %r — dropping both records", raw_name)
                    # Remove previously written keys for this name
                    to_remove = [k for k in result if k.startswith(f"cpex.control.results.{raw_name}.")]
                    for k in to_remove:
                        del result[k]
                    collision_count += 1
                    continue
                seen_names.add(raw_name)

                prefix = f"cpex.control.results.{raw_name}"
                result[f"{prefix}.name"] = _safe_str(raw_name, 64)
                result[f"{prefix}.status"] = _safe_str(str(getattr(rec, "status", "")), 32)
                result[f"{prefix}.enforcement_point"] = hook
                result[f"{prefix}.result.allowed"] = bool(getattr(rec, "effective_allow", True))
                result[f"{prefix}.duration_ns"] = int(getattr(rec, "duration_ns", 0))  # nanoseconds — OTel unit suffix convention

                artifact_name = getattr(rec, "artifact_name", None)
                if artifact_name:
                    result[f"{prefix}.artifact.name"] = _safe_str(artifact_name, 128)

                artifact_id = getattr(rec, "artifact_id", None)
                if artifact_id:
                    result[f"{prefix}.artifact.id"] = _safe_str(artifact_id, 128)

                config_keys = getattr(rec, "config_keys", None)
                if config_keys:
                    safe_keys = [s for k in config_keys[:_MAX_CONFIG_KEYS] if (s := _sanitize_config_key(k)) is not None]
                    if safe_keys:
                        joined = ",".join(safe_keys)
                        result[f"{prefix}.config.keys"] = _safe_str(joined, _MAX_CONFIG_KEYS_JOINED_LEN)

                # reason/error_code gated by CPEX_CONTROL_TELEMETRY_EMIT_REASON (default: false)
                if _emit_reason_enabled():
                    reason = getattr(rec, "reason", None)
                    if reason:
                        result[f"{prefix}.result.reason"] = _safe_str(reason, _MAX_REASON_LEN)

                    error_code = getattr(rec, "error_code", None)
                    if error_code:
                        result[f"{prefix}.result.error_code"] = _safe_str(error_code, _MAX_ERROR_CODE_LEN)
            except Exception:  # noqa: BLE001
                logger.debug("Failed to flatten one ControlExecutionRecord", exc_info=True)

        if collision_count:
            result["cpex.control.results._collision_count"] = collision_count

        return result
    except Exception:  # noqa: BLE001
        logger.debug("_build_flattened_attributes failed", exc_info=True)
        return {}
