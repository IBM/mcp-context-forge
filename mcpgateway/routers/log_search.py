# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/routers/log_search.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Log Search API Router.

This module provides REST API endpoints for searching and analyzing structured logs,
security events, audit trails, and performance metrics.
"""

# Standard
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

# Third-Party
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, desc, false, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql import func as sa_func

# First-Party
from mcpgateway.auth_context import get_scoped_resource_access_context
from mcpgateway.common.query_params import QueryAggregation, QueryIdentifierDottedComponent, QueryUserIdentifierNoDescription
from mcpgateway.config import settings
from mcpgateway.db import (
    AuditTrail,
    get_db,
    PerformanceMetric,
    Permissions,
    SecurityEvent,
    StructuredLogEntry,
)
from mcpgateway.middleware.rbac import check_permission_inline, get_current_user_with_permissions, require_permission
from mcpgateway.services.audit_trail_service import DataClassification
from mcpgateway.services.log_aggregator import get_log_aggregator

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/logs", tags=["logs"])

MIN_PERFORMANCE_RANGE_HOURS = 5.0 / 60.0
_DEFAULT_AGGREGATION_KEY = "5m"
_AGGREGATION_LEVELS: Dict[str, Dict[str, Any]] = {
    "5m": {"minutes": 5, "label": "5-minute windows"},
    "24h": {"minutes": 24 * 60, "label": "24-hour windows"},
}


def _align_to_window(dt: datetime, window_minutes: int) -> datetime:
    """Align a datetime down to the nearest aggregation window boundary.

    Args:
        dt: Datetime to align
        window_minutes: Aggregation window size in minutes

    Returns:
        datetime: Aligned datetime at window boundary
    """
    timestamp = dt.astimezone(timezone.utc)
    total_minutes = int(timestamp.timestamp() // 60)
    aligned_minutes = (total_minutes // window_minutes) * window_minutes
    return datetime.fromtimestamp(aligned_minutes * 60, tz=timezone.utc)


def _deduplicate_metrics(metrics: List[PerformanceMetric]) -> List[PerformanceMetric]:
    """Ensure a single metric per component/operation/window.

    Args:
        metrics: List of performance metrics to deduplicate

    Returns:
        List[PerformanceMetric]: Deduplicated metrics sorted by window_start
    """
    if not metrics:
        return []

    deduped: Dict[Tuple[str, str, datetime], PerformanceMetric] = {}
    for metric in metrics:
        component = metric.component or ""
        operation = metric.operation_type or ""
        key = (component, operation, metric.window_start)
        existing = deduped.get(key)
        if existing is None or metric.timestamp > existing.timestamp:
            deduped[key] = metric

    return sorted(deduped.values(), key=lambda m: m.window_start, reverse=True)


def _expand_component_filters(components: List[str]) -> List[str]:
    """Expand component filters to include aliases for backward compatibility.

    Args:
        components: Component filter values from the request

    Returns:
        List of component values including aliases
    """
    normalized = {component for component in components if component}
    if "http_gateway" in normalized or "gateway" in normalized:
        normalized.update({"http_gateway", "gateway"})
    return list(normalized)


def _aggregate_custom_windows(
    aggregator,
    window_minutes: int,
    db: Session,
) -> None:
    """Aggregate metrics using custom window duration.

    Args:
        aggregator: Log aggregator instance
        window_minutes: Window size in minutes
        db: Database session
    """
    window_delta = timedelta(minutes=window_minutes)
    window_duration_seconds = window_minutes * 60

    sample_row = db.execute(
        select(PerformanceMetric.window_start, PerformanceMetric.window_end)
        .where(PerformanceMetric.window_duration_seconds == window_duration_seconds)
        .order_by(desc(PerformanceMetric.window_start))
        .limit(1)
    ).first()

    needs_rebuild = False
    if sample_row:
        sample_start, sample_end = sample_row
        if sample_start is not None and sample_end is not None:
            start_utc = sample_start if sample_start.tzinfo else sample_start.replace(tzinfo=timezone.utc)
            end_utc = sample_end if sample_end.tzinfo else sample_end.replace(tzinfo=timezone.utc)
            duration = int((end_utc - start_utc).total_seconds())
            if duration != window_duration_seconds:
                needs_rebuild = True
            aligned_start = _align_to_window(start_utc, window_minutes)
            if aligned_start != start_utc:
                needs_rebuild = True

    if needs_rebuild:
        db.execute(delete(PerformanceMetric).where(PerformanceMetric.window_duration_seconds == window_duration_seconds))
        db.commit()
        sample_row = None

    max_existing = None
    if not needs_rebuild:
        max_existing = db.execute(select(sa_func.max(PerformanceMetric.window_start)).where(PerformanceMetric.window_duration_seconds == window_duration_seconds)).scalar()

    if max_existing:
        current_start = max_existing if max_existing.tzinfo else max_existing.replace(tzinfo=timezone.utc)
        current_start = current_start + window_delta
    else:
        earliest_log = db.execute(select(sa_func.min(StructuredLogEntry.timestamp))).scalar()
        if not earliest_log:
            return
        if earliest_log.tzinfo is None:
            earliest_log = earliest_log.replace(tzinfo=timezone.utc)
        current_start = _align_to_window(earliest_log, window_minutes)

    reference_end = datetime.now(timezone.utc)

    # Collect all window starts for the full range, then perform a single batched aggregation
    window_starts: List[datetime] = []
    while current_start < reference_end:
        window_starts.append(current_start)
        current_start = current_start + window_delta

    # Limit to prevent memory issues; keep most recent windows (trim oldest)
    max_windows = 10000
    if len(window_starts) > max_windows:
        logger.warning(
            "Window list truncated from %d to %d windows; keeping most recent",
            len(window_starts),
            max_windows,
        )
        window_starts = window_starts[-max_windows:]

    # Delegate to aggregator batch method to avoid per-window recomputation
    # Note: window_starts must be contiguous and aligned; sparse lists will generate extra windows
    if window_starts:
        batch_succeeded = False
        if hasattr(aggregator, "aggregate_all_components_batch"):
            try:
                aggregator.aggregate_all_components_batch(window_starts=window_starts, window_minutes=window_minutes, db=db)
                batch_succeeded = True
            except Exception:
                logger.exception("Batch aggregation failed; falling back to per-window aggregation")
                # Rollback failed transaction before attempting fallback (required for PostgreSQL)
                db.rollback()
        if not batch_succeeded:
            # Backwards-compatible fallback: iterate windows (less efficient)
            for ws in window_starts:
                aggregator.aggregate_all_components(window_start=ws, window_end=ws + window_delta, db=db)


# Request/Response Models
class LogSearchRequest(BaseModel):
    """Log search request parameters."""

    search_text: Optional[str] = Field(None, description="Text search query")
    level: Optional[List[str]] = Field(None, description="Log levels to filter")
    component: Optional[List[str]] = Field(None, description="Components to filter")
    category: Optional[List[str]] = Field(None, description="Categories to filter")
    correlation_id: Optional[str] = Field(None, description="Correlation ID to filter")
    user_id: Optional[str] = Field(None, description="User ID to filter")
    start_time: Optional[datetime] = Field(None, description="Start timestamp")
    end_time: Optional[datetime] = Field(None, description="End timestamp")
    min_duration_ms: Optional[float] = Field(None, description="Minimum duration")
    max_duration_ms: Optional[float] = Field(None, description="Maximum duration")
    has_error: Optional[bool] = Field(None, description="Filter for errors")
    limit: int = Field(100, ge=1, le=1000, description="Maximum results")
    offset: int = Field(0, ge=0, description="Result offset")
    sort_by: str = Field("timestamp", description="Field to sort by")
    sort_order: str = Field("desc", description="Sort order (asc/desc)")


class LogEntry(BaseModel):
    """Log entry response model."""

    id: str
    timestamp: datetime
    level: str
    component: str
    message: str
    correlation_id: Optional[str] = None
    user_id: Optional[str] = None
    user_email: Optional[str] = None
    duration_ms: Optional[float] = None
    operation_type: Optional[str] = None
    request_path: Optional[str] = None
    request_method: Optional[str] = None
    is_security_event: bool = False
    error_details: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(from_attributes=True)


class LogSearchResponse(BaseModel):
    """Log search response."""

    total: int
    results: List[LogEntry]


class CorrelationTraceRequest(BaseModel):
    """Correlation trace request."""

    correlation_id: str


class CorrelationTraceResponse(BaseModel):
    """Correlation trace response with all related logs."""

    correlation_id: str
    total_duration_ms: Optional[float]
    log_count: int
    error_count: int
    logs: List[LogEntry]
    security_events: List[Dict[str, Any]]
    audit_trails: List[Dict[str, Any]]
    performance_metrics: Optional[Dict[str, Any]]


class SecurityEventResponse(BaseModel):
    """Security event response model."""

    id: str
    timestamp: datetime
    event_type: str
    severity: str
    category: str
    user_id: Optional[str]
    client_ip: str
    description: str
    threat_score: float
    action_taken: Optional[str]
    resolved: bool

    model_config = ConfigDict(from_attributes=True)


class AuditTrailResponse(BaseModel):
    """Audit trail response model."""

    id: str
    timestamp: datetime
    correlation_id: Optional[str] = None
    action: str
    resource_type: str
    resource_id: Optional[str]
    resource_name: Optional[str] = None
    user_id: str
    user_email: Optional[str] = None
    success: bool
    requires_review: bool
    data_classification: Optional[str]

    model_config = ConfigDict(from_attributes=True)


class ActivityItem(BaseModel):
    """Unified feed entry derived from AuditTrail or SecurityEvent rows.

    The server owns presentation: title, description, and status are rendered
    here and MUST NOT be re-derived by clients (contract: #5129 / #5944).
    """

    id: str
    timestamp: datetime
    source: Literal["audit", "security"]
    title: str
    description: str
    status: Literal["success", "error", "warning", "info"]
    resource_type: str
    resource_name: str
    actor: str
    correlation_id: str

    model_config = ConfigDict(from_attributes=True)


class ActivityListResponse(BaseModel):
    """Response envelope for GET /api/logs/activity."""

    items: List[ActivityItem]
    has_more: bool = False
    visibility_scope: str


_ACTION_VERBS = {
    "create": "created",
    "update": "updated",
    "delete": "deleted",
    "read": "accessed",
    "execute": "executed",
    "login": "logged in",
    "view": "viewed",
    "invoke": "invoked",
    "browse": "browsed",
    "activate": "enabled",
    "deactivate": "disabled",
}
# Irregulars: gateways are registered/deregistered, not created/deleted, in product language.
# The set_*_state entries are a fallback only -- _state_transition() renders these actions
# whenever new_values carries recognisable state; this text is used solely when it doesn't
# (missing/malformed new_values), so a state-change row never falls through to the naive
# token scan and reproduces "Tool set tool state".
_ACTION_OVERRIDES = {
    "create_gateway": "registered",
    "delete_gateway": "deregistered",
    "set_gateway_state": "state updated",
    "set_tool_state": "state updated",
    "set_prompt_state": "state updated",
    "set_resource_state": "state updated",
}
# Transition verbs that are already fully conjugated past tense ("went offline") -- unlike
# "created"/"updated"/participle verbs, these must not be prefixed with "was" in prose.
_NO_WAS_VERBS = frozenset({"went offline", "came online"})
_FAILURE_INFINITIVES = {
    "create": "create",
    "update": "update",
    "delete": "delete",
    "read": "read",
    "execute": "execute",
    "login": "log in",
    "view": "view",
    "invoke": "invoke",
    "browse": "browse",
    "activate": "enable",
    "deactivate": "disable",
}
_FAILURE_OVERRIDES = {"create_gateway": "register", "delete_gateway": "deregister"}
_ACTION_MODIFIERS = {"bulk": "bulk "}
_READ_VERBS = frozenset({"read", "view", "browse", "execute", "invoke"})
_RESOURCE_LABELS = {
    # Values are the mid-sentence form (lowercase, except acronyms like MCP/A2A that
    # never lowercase); _sentence_case() upper-cases the first letter where a rendered
    # string needs to start with the label.
    "gateway": "MCP server",
    "server": "virtual server",
    "tool": "tool",
    "resource": "resource",
    "prompt": "prompt",
    "plugin": "plugin",
    "mcp_server": "MCP server",  # inert forward-compat; no current writer emits this resource_type
    "a2a_agent": "A2A agent",  # inert: a2a_service writes this to StructuredLog, not AuditTrail
}
_SEVERITY_STATUS = {"critical": "error", "high": "error", "medium": "warning", "low": "info"}


def _sentence_case(label: str) -> str:
    """Capitalize a resource label for sentence-initial use without breaking acronyms.

    Args:
        label: Resource label in its natural mid-sentence form (e.g. ``"tool"``, ``"MCP server"``).

    Returns:
        str: The label with its first letter capitalized, unless it already starts
        uppercase (acronyms like ``"MCP"`` / ``"A2A"`` must never be lowercased).

    Examples:
        >>> _sentence_case("tool")
        'Tool'
        >>> _sentence_case("MCP server")
        'MCP server'
        >>> _sentence_case("A2A agent")
        'A2A agent'
    """
    return label if label[:1].isupper() else label[0].upper() + label[1:]


_STATE_ACTIONS = frozenset({"set_gateway_state", "set_tool_state", "set_prompt_state", "set_resource_state"})


def _resolve_verb(action: str, table: Dict[str, str], overrides: Dict[str, str]) -> Tuple[str, Optional[str]]:
    """Resolve an audit action into a rendered verb and its head verb.

    Composite actions (``create_gateway``, ``bulk_create_tools``) are scanned token by
    token so a trailing resource noun never leaks into the rendered text -- repeating
    the resource is the exact "Gateway set gateway state" bug this resolver exists to
    avoid. Anything after the first recognised verb token is discarded on purpose.

    Args:
        action: Raw audit action value (e.g. ``create_gateway``, ``BULK_CREATE_TOOLS``).
        table: Verb lookup to consult (present tense or infinitive, depending on caller).
        overrides: Exact-match irregulars consulted before the generic token scan.

    Returns:
        Tuple of (rendered verb text, head verb key or None if unmapped).

    Examples:
        >>> _resolve_verb("create_gateway", _ACTION_VERBS, _ACTION_OVERRIDES)
        ('registered', 'create')
        >>> _resolve_verb("bulk_create_tools", _ACTION_VERBS, _ACTION_OVERRIDES)
        ('bulk created', 'create')
        >>> _resolve_verb("view_prompt_details", _ACTION_VERBS, _ACTION_OVERRIDES)
        ('viewed', 'view')
        >>> _resolve_verb("something_unmapped", _ACTION_VERBS, _ACTION_OVERRIDES)
        ('something unmapped', None)
    """
    key = action.lower()
    if key in overrides:
        return overrides[key], key.split("_")[0]
    if key in table:
        return table[key], key
    prefix = ""
    for token in key.split("_"):
        if token in _ACTION_MODIFIERS:
            prefix += _ACTION_MODIFIERS[token]
            continue
        if token in table:
            return prefix + table[token], token
        break
    return action.replace("_", " "), None


def _state_transition(row: AuditTrail) -> Optional[Tuple[str, str]]:
    """Render a ``set_*_state`` audit row from its recorded new values.

    ``set_gateway_state`` and ``set_tool_state`` carry both ``enabled`` and
    ``reachable``; ``set_prompt_state`` and ``set_resource_state`` carry only
    ``enabled``. Presence of ``reachable`` (rather than the action name) decides
    whether a row can render as an online/offline transition.

    Args:
        row: Audit trail ORM row whose ``action`` is a state-change action.

    Returns:
        Tuple of (verb, status), or None if the action isn't a state change or
        ``new_values`` carries no recognisable state.

    Examples:
        >>> from types import SimpleNamespace
        >>> _state_transition(SimpleNamespace(action="set_gateway_state", new_values={"enabled": True, "reachable": False}))
        ('went offline', 'warning')
        >>> _state_transition(SimpleNamespace(action="set_gateway_state", new_values={"enabled": True, "reachable": True}))
        ('came online', 'success')
        >>> _state_transition(SimpleNamespace(action="set_prompt_state", new_values={"enabled": False}))
        ('disabled', 'success')
        >>> _state_transition(SimpleNamespace(action="set_gateway_state", new_values=None)) is None
        True
        >>> _state_transition(SimpleNamespace(action="update_gateway", new_values={"enabled": True})) is None
        True
    """
    if row.action not in _STATE_ACTIONS:
        return None
    new_values = row.new_values if isinstance(row.new_values, dict) else {}
    if new_values.get("enabled") is False:
        return "disabled", "success"
    if new_values.get("reachable") is False:
        return "went offline", "warning"
    if new_values.get("reachable") is True:
        return "came online", "success"
    if new_values.get("enabled") is True:
        return "enabled", "success"
    return None


def _as_utc(ts: datetime) -> datetime:
    """Return a timezone-aware UTC datetime.

    SQLite hands back naive datetimes; the feed merges rows from two tables and
    the contract promises ISO 8601, so a missing offset is pinned to UTC here.

    Args:
        ts: Timestamp that may be naive or timezone-aware.

    Returns:
        datetime: The same instant, guaranteed timezone-aware.

    Examples:
        >>> from datetime import datetime, timezone
        >>> _as_utc(datetime(2025, 1, 1)).tzinfo == timezone.utc
        True
    """
    return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _audit_to_activity(row: AuditTrail) -> ActivityItem:
    """Render an audit trail row as a feed entry.

    Args:
        row: Audit trail ORM row.

    Returns:
        ActivityItem: Feed entry with server-rendered title, description and status.
    """
    label = _RESOURCE_LABELS.get(row.resource_type) or row.resource_type.replace("_", " ").capitalize()
    actor = row.user_email or row.user_id or ""
    resource_name = row.resource_name or row.resource_id or ""
    name_part = f" '{resource_name}'" if resource_name else ""
    # System-generated rows (e.g. the health-check reachability transition) have no
    # human actor; "went offline by system" reads worse than omitting the clause.
    by_part = f" by {actor}" if actor and actor != "system" else ""

    transition = _state_transition(row)
    verb, head_verb = _resolve_verb(row.action, _ACTION_VERBS, _ACTION_OVERRIDES)
    if transition is not None:
        verb, _transition_status = transition

    if not row.success:
        status = "error"
    elif row.requires_review:
        status = "warning"
    elif transition is not None:
        status = transition[1]
    elif head_verb in _READ_VERBS:
        status = "info"
    else:
        status = "success"

    context = row.context if isinstance(row.context, dict) else {}
    writer_description = context.get("description") if isinstance(context.get("description"), str) else None

    if status == "error":
        infinitive, failure_head = _resolve_verb(row.action, _FAILURE_INFINITIVES, _FAILURE_OVERRIDES)
        if row.action in _STATE_ACTIONS:
            title = f"Failed to update {label} state"
            description = f"{_sentence_case(label)}{name_part} state update failed."
        elif failure_head is not None:
            title = f"Failed to {infinitive} {label}"
            description = f"{_sentence_case(label)}{name_part} failed to {infinitive}."
        else:
            action_text = row.action.replace("_", " ")
            title = f"{_sentence_case(label)} {action_text} failed"
            description = f"{_sentence_case(label)}{name_part} {action_text} failed."
        if row.error_message:
            description += f" {row.error_message}"
    else:
        title = f"{_sentence_case(label)} {verb}"
        if writer_description:
            description = writer_description
        elif verb in _NO_WAS_VERBS:
            description = f"{_sentence_case(label)}{name_part} {verb}{by_part}."
        else:
            description = f"{_sentence_case(label)}{name_part} was {verb}{by_part}."

    return ActivityItem(
        id=f"audit:{row.id}",
        timestamp=_as_utc(row.timestamp),
        source="audit",
        title=title,
        description=description,
        status=status,
        resource_type=row.resource_type,
        resource_name=resource_name,
        actor=actor,
        correlation_id=row.correlation_id or "",
    )


def _security_to_activity(row: SecurityEvent) -> ActivityItem:
    """Render a security event row as a feed entry.

    Args:
        row: Security event ORM row.

    Returns:
        ActivityItem: Feed entry with status derived from event severity.
    """
    return ActivityItem(
        id=f"security:{row.id}",
        timestamp=_as_utc(row.timestamp),
        source="security",
        title=row.event_type.replace("_", " ").capitalize(),
        description=row.description,
        status=_SEVERITY_STATUS.get((row.severity or "").lower(), "info"),
        resource_type=row.category or "",
        resource_name=row.user_email or "",
        actor=row.user_email or "system",
        correlation_id=row.correlation_id or "",
    )


class PerformanceMetricResponse(BaseModel):
    """Performance metric response model."""

    id: str
    timestamp: datetime
    component: str
    operation_type: str
    window_start: datetime
    window_end: datetime
    request_count: int
    error_count: int
    error_rate: float
    avg_duration_ms: float
    min_duration_ms: float
    max_duration_ms: float
    p50_duration_ms: float
    p95_duration_ms: float
    p99_duration_ms: float

    model_config = ConfigDict(from_attributes=True)


# API Endpoints
@router.post("/search", response_model=LogSearchResponse)
@require_permission("logs:read", global_only=True)
async def search_logs(request: LogSearchRequest, user=Depends(get_current_user_with_permissions), db: Session = Depends(get_db)) -> LogSearchResponse:
    """Search structured logs with filters and pagination.

    Args:
        request: Search parameters
        user: Current authenticated user
        db: Database session

    Returns:
        Search results with pagination

    Raises:
        HTTPException: On database or validation errors
    """
    try:
        # Build base query
        stmt = select(StructuredLogEntry)

        # Apply filters
        conditions = []

        if request.search_text:
            conditions.append(or_(StructuredLogEntry.message.ilike(f"%{request.search_text}%"), StructuredLogEntry.component.ilike(f"%{request.search_text}%")))

        if request.level:
            conditions.append(StructuredLogEntry.level.in_(request.level))

        if request.component:
            components = _expand_component_filters(request.component)
            conditions.append(StructuredLogEntry.component.in_(components))

        # Note: category field doesn't exist in StructuredLogEntry
        # if request.category:
        #     conditions.append(StructuredLogEntry.category.in_(request.category))

        if request.correlation_id:
            conditions.append(StructuredLogEntry.correlation_id == request.correlation_id)

        if request.user_id:
            conditions.append(StructuredLogEntry.user_id == request.user_id)

        if request.start_time:
            conditions.append(StructuredLogEntry.timestamp >= request.start_time)

        if request.end_time:
            conditions.append(StructuredLogEntry.timestamp <= request.end_time)

        if request.min_duration_ms is not None:
            conditions.append(StructuredLogEntry.duration_ms >= request.min_duration_ms)

        if request.max_duration_ms is not None:
            conditions.append(StructuredLogEntry.duration_ms <= request.max_duration_ms)

        if request.has_error is not None:
            if request.has_error:
                conditions.append(StructuredLogEntry.error_details.isnot(None))
            else:
                conditions.append(StructuredLogEntry.error_details.is_(None))

        if conditions:
            stmt = stmt.where(and_(*conditions))

        # Get total count
        count_stmt = select(sa_func.count()).select_from(stmt.subquery())
        total = db.execute(count_stmt).scalar() or 0

        # Apply sorting
        sort_column = getattr(StructuredLogEntry, request.sort_by, StructuredLogEntry.timestamp)
        if request.sort_order == "desc":
            stmt = stmt.order_by(desc(sort_column))
        else:
            stmt = stmt.order_by(sort_column)

        # Apply pagination
        stmt = stmt.limit(request.limit).offset(request.offset)

        # Execute query
        results = db.execute(stmt).scalars().all()

        # Convert to response models
        log_entries = [
            LogEntry(
                id=str(log.id),
                timestamp=log.timestamp,
                level=log.level,
                component=log.component,
                message=log.message,
                correlation_id=log.correlation_id,
                user_id=log.user_id,
                user_email=log.user_email,
                duration_ms=log.duration_ms,
                operation_type=log.operation_type,
                request_path=log.request_path,
                request_method=log.request_method,
                is_security_event=log.is_security_event,
                error_details=log.error_details,
            )
            for log in results
        ]

        return LogSearchResponse(total=total, results=log_entries)

    except Exception as e:
        logger.error(f"Log search failed: {e}")
        raise HTTPException(status_code=500, detail="Log search failed")


@router.get("/trace/{correlation_id}", response_model=CorrelationTraceResponse)
@require_permission("logs:read", global_only=True)
async def trace_correlation_id(correlation_id: str, user=Depends(get_current_user_with_permissions), db: Session = Depends(get_db)) -> CorrelationTraceResponse:
    """Get all logs and events for a correlation ID.

    Args:
        correlation_id: Correlation ID to trace
        user: Current authenticated user
        db: Database session

    Returns:
        Complete trace of all related logs and events

    Raises:
        HTTPException: On database or validation errors
    """
    try:
        # Get structured logs
        log_stmt = select(StructuredLogEntry).where(StructuredLogEntry.correlation_id == correlation_id).order_by(StructuredLogEntry.timestamp)

        logs = db.execute(log_stmt).scalars().all()

        # Get security events
        security_stmt = select(SecurityEvent).where(SecurityEvent.correlation_id == correlation_id).order_by(SecurityEvent.timestamp)

        security_events = db.execute(security_stmt).scalars().all()

        # Get audit trails
        audit_stmt = select(AuditTrail).where(AuditTrail.correlation_id == correlation_id).order_by(AuditTrail.timestamp)

        audit_trails = db.execute(audit_stmt).scalars().all()

        # Calculate metrics
        durations = [log.duration_ms for log in logs if log.duration_ms is not None]
        total_duration = sum(durations) if durations else None
        error_count = sum(1 for log in logs if log.error_details)

        # Get performance metrics (if any aggregations exist)
        perf_metrics = None
        if logs:
            component = logs[0].component
            operation = logs[0].operation_type
            if component and operation:
                perf_stmt = (
                    select(PerformanceMetric)
                    .where(and_(PerformanceMetric.component == component, PerformanceMetric.operation_type == operation))
                    .order_by(desc(PerformanceMetric.window_start))
                    .limit(1)
                )

                perf = db.execute(perf_stmt).scalar_one_or_none()
                if perf:
                    perf_metrics = {
                        "avg_duration_ms": perf.avg_duration_ms,
                        "p95_duration_ms": perf.p95_duration_ms,
                        "p99_duration_ms": perf.p99_duration_ms,
                        "error_rate": perf.error_rate,
                    }

        return CorrelationTraceResponse(
            correlation_id=correlation_id,
            total_duration_ms=total_duration,
            log_count=len(logs),
            error_count=error_count,
            logs=[
                LogEntry(
                    id=str(log.id),
                    timestamp=log.timestamp,
                    level=log.level,
                    component=log.component,
                    message=log.message,
                    correlation_id=log.correlation_id,
                    user_id=log.user_id,
                    user_email=log.user_email,
                    duration_ms=log.duration_ms,
                    operation_type=log.operation_type,
                    request_path=log.request_path,
                    request_method=log.request_method,
                    is_security_event=log.is_security_event,
                    error_details=log.error_details,
                )
                for log in logs
            ],
            security_events=[
                {
                    "id": str(event.id),
                    "timestamp": event.timestamp.isoformat(),
                    "event_type": event.event_type,
                    "severity": event.severity,
                    "description": event.description,
                    "threat_score": event.threat_score,
                }
                for event in security_events
            ],
            audit_trails=[
                {
                    "id": str(audit.id),
                    "timestamp": audit.timestamp.isoformat(),
                    "action": audit.action,
                    "resource_type": audit.resource_type,
                    "resource_id": audit.resource_id,
                    "success": audit.success,
                }
                for audit in audit_trails
            ],
            performance_metrics=perf_metrics,
        )

    except Exception as e:
        logger.error(f"Correlation trace failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Correlation trace failed")


@router.get("/security-events", response_model=List[SecurityEventResponse])
@require_permission("security:read", global_only=True)
async def get_security_events(
    severity: Optional[List[str]] = Query(None),
    event_type: Optional[List[str]] = Query(None),
    resolved: Optional[bool] = Query(None),
    start_time: Optional[datetime] = Query(None),
    end_time: Optional[datetime] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user=Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> List[SecurityEventResponse]:
    """Get security events with filters.

    Args:
        severity: Filter by severity levels
        event_type: Filter by event types
        resolved: Filter by resolution status
        start_time: Start timestamp
        end_time: End timestamp
        limit: Maximum results
        offset: Result offset
        user: Current authenticated user
        db: Database session

    Returns:
        List of security events

    Raises:
        HTTPException: On database or validation errors
    """
    try:
        stmt = select(SecurityEvent)

        conditions = []
        if severity:
            conditions.append(SecurityEvent.severity.in_(severity))
        if event_type:
            conditions.append(SecurityEvent.event_type.in_(event_type))
        if resolved is not None:
            conditions.append(SecurityEvent.resolved == resolved)
        if start_time:
            conditions.append(SecurityEvent.timestamp >= start_time)
        if end_time:
            conditions.append(SecurityEvent.timestamp <= end_time)

        if conditions:
            stmt = stmt.where(and_(*conditions))

        stmt = stmt.order_by(desc(SecurityEvent.timestamp)).limit(limit).offset(offset)

        events = db.execute(stmt).scalars().all()

        return [
            SecurityEventResponse(
                id=str(event.id),
                timestamp=event.timestamp,
                event_type=event.event_type,
                severity=event.severity,
                category=event.category,
                user_id=event.user_id,
                client_ip=event.client_ip,
                description=event.description,
                threat_score=event.threat_score,
                action_taken=event.action_taken,
                resolved=event.resolved,
            )
            for event in events
        ]

    except Exception as e:
        logger.error(f"Security events query failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Security events query failed")


@router.get("/audit-trails", response_model=List[AuditTrailResponse])
@require_permission("audit:read", global_only=True)
async def get_audit_trails(
    action: Optional[List[str]] = Query(None),
    resource_type: Optional[List[str]] = Query(None),
    # user_id accepts both email addresses and service-account identifiers. The audit
    # trail stores fallback strings like "unknown", str(user), and JWT `sub` claims
    # (see mcpgateway/main.py:get_user_email and services/audit_trail_service.py);
    # an email-only regex would reject legitimate platform events.
    user_id: QueryUserIdentifierNoDescription = None,
    requires_review: Optional[bool] = Query(None),
    start_time: Optional[datetime] = Query(None),
    end_time: Optional[datetime] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    user=Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> List[AuditTrailResponse]:
    """Get audit trails with filters.

    Args:
        action: Filter by actions
        resource_type: Filter by resource types
        user_id: Filter by user ID
        requires_review: Filter by review requirement
        start_time: Start timestamp
        end_time: End timestamp
        limit: Maximum results
        offset: Result offset
        user: Current authenticated user
        db: Database session

    Returns:
        List of audit trail entries

    Raises:
        HTTPException: On database or validation errors
    """
    try:
        stmt = select(AuditTrail)

        conditions = []
        if action:
            conditions.append(AuditTrail.action.in_(action))
        if resource_type:
            conditions.append(AuditTrail.resource_type.in_(resource_type))
        if user_id:
            conditions.append(AuditTrail.user_id == user_id)
        if requires_review is not None:
            conditions.append(AuditTrail.requires_review == requires_review)
        if start_time:
            conditions.append(AuditTrail.timestamp >= start_time)
        if end_time:
            conditions.append(AuditTrail.timestamp <= end_time)

        if conditions:
            stmt = stmt.where(and_(*conditions))

        stmt = stmt.order_by(desc(AuditTrail.timestamp)).limit(limit).offset(offset)

        trails = db.execute(stmt).scalars().all()

        return [
            AuditTrailResponse(
                id=str(trail.id),
                timestamp=trail.timestamp,
                correlation_id=trail.correlation_id,
                action=trail.action,
                resource_type=trail.resource_type,
                resource_id=trail.resource_id,
                resource_name=trail.resource_name,
                user_id=trail.user_id,
                user_email=trail.user_email,
                success=trail.success,
                requires_review=trail.requires_review,
                data_classification=trail.data_classification,
            )
            for trail in trails
        ]

    except Exception as e:
        logger.error(f"Audit trails query failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Audit trails query failed")


def _activity_before_condition(
    model: type[AuditTrail] | type[SecurityEvent],
    source: str,
    row_id: ColumnElement[str],
    before: datetime,
    before_id: str,
) -> ColumnElement[bool]:
    """Select rows older than the cursor in feed order.

    Args:
        model: Activity source model.
        source: Activity ID prefix for the model.
        row_id: ID expression with the same collation as the query order.
        before: Cursor timestamp in UTC.
        before_id: Source-qualified cursor ID.

    Returns:
        SQL condition for rows after the cursor in descending order.
    """
    cursor_source, _, cursor_row_id = before_id.partition(":")
    older = model.timestamp < before
    if source < cursor_source:
        return model.timestamp <= before
    if source == cursor_source:
        return or_(older, and_(model.timestamp == before, row_id < cursor_row_id))
    return older


@router.get("/activity", response_model=ActivityListResponse)
@require_permission("audit:read")
async def get_activity_feed(
    request: Request,
    limit: int = Query(50, ge=1, le=100),
    since: Optional[datetime] = Query(None),
    user=Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
    before: Annotated[datetime | None, Query(description="ISO 8601 timestamp of the last item on the previous page. Requires before_id.")] = None,
    before_id: Annotated[str | None, Query(pattern=r"^(audit|security):[^\s\x00-\x1f\x7f]{1,36}$", max_length=45, description="Source-qualified ID of that item. Requires before.")] = None,
) -> ActivityListResponse:
    """Get the recent activity feed as a union of audit trails and security events.

    Entry is gated by ``audit:read``. Security events are additive: they are included
    only when the caller also holds ``security:read``, and their absence narrows the
    feed rather than rejecting the request.

    Args:
        request: Incoming request, used to resolve token-scoped access context.
        limit: Maximum number of merged items to return.
        since: Only return items strictly newer than this timestamp.
        user: Current authenticated user.
        db: Database session.
        before: Only return items older than the cursor in feed order.
        before_id: Source-qualified ID for timestamp ties at the cursor.

    Returns:
        ActivityListResponse: Newest-first merged feed entries.

    Raises:
        HTTPException: On database or validation errors
    """
    if (before is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="before and before_id must be supplied together")
    if before is not None:
        try:
            before = _as_utc(before)
        except OverflowError as exc:
            raise HTTPException(status_code=422, detail="before is outside the supported UTC range") from exc

    try:
        user_email, token_teams = get_scoped_resource_access_context(request, user)
        is_admin_feed = token_teams is None
        # Match Python string order for both the SQL cursor and the per-source limit.
        collation = "C" if db.get_bind().dialect.name == "postgresql" else "BINARY"
        audit_id = AuditTrail.id.collate(collation)

        conditions = []
        if since:
            conditions.append(AuditTrail.timestamp > since)
        if before is not None and before_id is not None:
            conditions.append(_activity_before_condition(AuditTrail, "audit", audit_id, before, before_id))
        if not is_admin_feed:
            # Filtered in SQL so restricted-row counts are not observable to non-admins.
            # The IS NULL arm is required: a bare != silently drops NULL-classified rows.
            # Only `restricted` is filtered; `confidential` rows stay visible and already
            # render as a warning via requires_review.
            conditions.append(or_(AuditTrail.data_classification.is_(None), AuditTrail.data_classification != DataClassification.RESTRICTED.value))
            # AuditTrail has no owner_email/visibility columns, so scoping is team-based
            # rather than the usual get_scoped_resource_access_context
            # public+team+own-private shape. A NULL team_id means "the writer passed no
            # team" (e.g. tool_service bulk imports), not "public", so those rows are
            # visible only to their actor. A missing email cannot match an actor.
            null_team_own = and_(AuditTrail.team_id.is_(None), AuditTrail.user_email == user_email) if user_email else false()
            if token_teams:
                conditions.append(or_(null_team_own, AuditTrail.team_id.in_(token_teams)))
            else:
                conditions.append(null_team_own)

        stmt = select(AuditTrail)
        if conditions:
            stmt = stmt.where(and_(*conditions))
        audit_rows = db.execute(stmt.order_by(desc(AuditTrail.timestamp), audit_id.desc()).limit(limit + 1)).scalars().all()

        security_rows = []
        # check_any_team mirrors what the decorator's team resolver picks for this route
        # (no team kwarg on a read endpoint -> any-team aggregation).
        can_read_security = await check_permission_inline(user, Permissions.SECURITY_READ, check_any_team=True, db=db, request=request)
        if can_read_security:
            if is_admin_feed or user_email:
                security_id = SecurityEvent.id.collate(collation)
                sec_conditions = []
                if since:
                    sec_conditions.append(SecurityEvent.timestamp > since)
                if before is not None and before_id is not None:
                    sec_conditions.append(_activity_before_condition(SecurityEvent, "security", security_id, before, before_id))
                if not is_admin_feed:
                    # SecurityEvent has no team_id, so non-admins see only their own events.
                    sec_conditions.append(SecurityEvent.user_email == user_email)
                sstmt = select(SecurityEvent)
                if sec_conditions:
                    sstmt = sstmt.where(and_(*sec_conditions))
                security_rows = db.execute(sstmt.order_by(desc(SecurityEvent.timestamp), security_id.desc()).limit(limit + 1)).scalars().all()

        # A visible item beyond the page limit indicates that another page exists.
        items = [_audit_to_activity(row) for row in audit_rows] + [_security_to_activity(row) for row in security_rows]
        items.sort(key=lambda i: (i.timestamp, i.id), reverse=True)

        # Keep actor and team identifiers private while binding pages to their visibility.
        visibility = json.dumps([user_email, None if is_admin_feed else sorted(set(token_teams or [])), bool(can_read_security and (is_admin_feed or user_email))])
        key = settings.jwt_secret_key
        secret = key.get_secret_value() if hasattr(key, "get_secret_value") else key
        visibility_scope = hmac.digest(secret.encode(), b"activity-feed:v1:" + visibility.encode(), "sha256").hex()
        return ActivityListResponse(items=items[:limit], has_more=len(items) > limit, visibility_scope=visibility_scope)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Activity feed query failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Activity feed query failed")


@router.get("/performance-metrics", response_model=List[PerformanceMetricResponse])
@require_permission("metrics:read")
async def get_performance_metrics(
    component: QueryIdentifierDottedComponent = None,
    operation: QueryIdentifierDottedComponent = None,
    hours: float = Query(24.0, ge=MIN_PERFORMANCE_RANGE_HOURS, le=1000.0, description="Historical window to display"),
    aggregation: QueryAggregation = _DEFAULT_AGGREGATION_KEY,
    user=Depends(get_current_user_with_permissions),
    db: Session = Depends(get_db),
) -> List[PerformanceMetricResponse]:
    """Get performance metrics.

    Args:
        component: Filter by component
        operation: Filter by operation
        aggregation: Aggregation level (5m, 1h, 1d, 7d)
        hours: Hours of history
        user: Current authenticated user
        db: Database session

    Returns:
        List of performance metrics

    Raises:
        HTTPException: On database or validation errors
    """
    try:
        aggregation_config = _AGGREGATION_LEVELS.get(aggregation, _AGGREGATION_LEVELS[_DEFAULT_AGGREGATION_KEY])
        window_minutes = aggregation_config["minutes"]
        window_duration_seconds = window_minutes * 60

        if settings.metrics_aggregation_enabled:
            try:
                aggregator = get_log_aggregator()
                if aggregation == "5m":
                    aggregator.backfill(hours=hours, db=db)
                else:
                    _aggregate_custom_windows(
                        aggregator=aggregator,
                        window_minutes=window_minutes,
                        db=db,
                    )
            except Exception as agg_error:  # pragma: no cover - defensive logging
                logger.warning("On-demand metrics aggregation failed: %s", agg_error)

        stmt = select(PerformanceMetric).where(PerformanceMetric.window_duration_seconds == window_duration_seconds)

        if component:
            stmt = stmt.where(PerformanceMetric.component == component)
        if operation:
            stmt = stmt.where(PerformanceMetric.operation_type == operation)

        stmt = stmt.order_by(desc(PerformanceMetric.window_start), desc(PerformanceMetric.timestamp))

        metrics = db.execute(stmt).scalars().all()

        metrics = _deduplicate_metrics(metrics)

        return [
            PerformanceMetricResponse(
                id=str(metric.id),
                timestamp=metric.timestamp,
                component=metric.component,
                operation_type=metric.operation_type,
                window_start=metric.window_start,
                window_end=metric.window_end,
                request_count=metric.request_count,
                error_count=metric.error_count,
                error_rate=metric.error_rate,
                avg_duration_ms=metric.avg_duration_ms,
                min_duration_ms=metric.min_duration_ms,
                max_duration_ms=metric.max_duration_ms,
                p50_duration_ms=metric.p50_duration_ms,
                p95_duration_ms=metric.p95_duration_ms,
                p99_duration_ms=metric.p99_duration_ms,
            )
            for metric in metrics
        ]

    except Exception as e:
        logger.error(f"Performance metrics query failed: {e}")
        raise HTTPException(status_code=500, detail="Performance metrics query failed")
