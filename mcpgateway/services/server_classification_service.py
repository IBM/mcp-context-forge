# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/services/server_classification_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Server Classification Service.
Hot/cold classification for gated auto-refresh polling. The original
implementation extracted per-URL recency signals from the upstream MCP
session pool; with the pool replaced by UpstreamSessionRegistry (#4205)
that signal is no longer directly available. Until the rebuild lands,
each classification cycle purges Redis classification state so
``should_poll_server`` always returns True (same behaviour as disabling
the feature flag) — prevents the regression that would occur if we
published an "everything cold" result.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import time
from typing import Dict, Iterable, List, Literal, Optional, TYPE_CHECKING

# First-Party
from mcpgateway.config import settings

if TYPE_CHECKING:
    # Third-Party
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)


@dataclass
class ClassificationMetadata:
    """Metadata about a classification run."""

    total_servers: int
    hot_cap: int
    hot_actual: int
    eligible_count: int  # Servers with recent-use signal (currently always 0 post-#4205)
    timestamp: float
    underutilized_reason: Optional[str] = None


@dataclass
class ClassificationResult:
    """Result of server classification."""

    hot_servers: List[str]
    cold_servers: List[str]
    metadata: ClassificationMetadata


class ServerClassificationService:
    """Manages hot/cold server classification for gated auto-refresh polling.

    Classification historically used per-URL usage metrics from the upstream
    session pool to pick the top 20% of most-recently-used servers as "hot"
    (auto-refreshed more aggressively). The pool is gone as of #4205; its
    replacement ``UpstreamSessionRegistry`` keys by downstream-session id
    rather than URL, so the old signal is no longer directly extractable.

    Until the classification logic is rewritten against registry metrics +
    audit data, each classification cycle actively PURGES the classification
    keys from Redis. ``get_server_classification`` then returns ``None`` for
    every URL, and ``should_poll_server`` falls through to "poll now" — the
    same outcome as disabling the feature flag. This avoids the regression
    that would occur if we published an "everything cold" result: with the
    flag enabled, cold classification pins every gateway to the longer
    ``cold_server_check_interval``, starving previously-hot gateways of
    auto-refresh.

    Multi-worker coordination (leader election, Redis key management,
    heartbeat) stays in place so the eventual rebuild drops in without
    startup-sequence surgery.
    """

    # Redis key templates
    CLASSIFICATION_HOT_KEY = "mcpgateway:server_classification:hot"
    CLASSIFICATION_COLD_KEY = "mcpgateway:server_classification:cold"
    CLASSIFICATION_METADATA_KEY = "mcpgateway:server_classification:metadata"
    CLASSIFICATION_TIMESTAMP_KEY = "mcpgateway:server_classification:timestamp"
    POLL_STATE_KEY_TEMPLATE = "mcpgateway:server_poll_state:{scope_hash}:last_{poll_type}"
    LEADER_KEY = "mcpgateway:server_classification:leader"

    # Lua script for atomic leader lock acquire-or-renew.
    # Executes as a single atomic operation in Redis, preventing the race where
    # the key expires between a GET and EXPIRE in separate round-trips.
    _LEADER_LOCK_SCRIPT = """
    if redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]), 'NX') then
        return 1
    end
    if redis.call('GET', KEYS[1]) == ARGV[1] then
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
        return 1
    end
    return 0
    """

    def __init__(self, redis_client: Optional[Redis] = None):
        """Initialize classification service.

        Args:
            redis_client: Redis client for state management (optional for single-worker)
        """
        self._redis = redis_client
        self._classification_task: Optional[asyncio.Task] = None
        self._instance_id = f"classifier_{id(self)}"
        # TTL = 3x interval gives ample margin for classification + sleep.
        # Classification is idempotent (deterministic algorithm), so even if the lock
        # expires and a second worker classifies concurrently, the result is identical.
        self._leader_ttl = int(settings.gateway_auto_refresh_interval * 3)
        self._running = False
        self._error_backoff_seconds: float = 30.0  # Back off duration on loop errors (override in tests)
        self._leader_lock_sha: Optional[str] = None  # Cached SHA for leader lock Lua script

    async def start(self) -> None:
        """Start background classification loop (if enabled)."""
        if not settings.hot_cold_classification_enabled:
            logger.info("Hot/cold classification disabled")
            return

        if self._running:
            logger.warning("Classification service already running")
            return

        self._running = True
        self._classification_task = asyncio.create_task(self._run_classification_loop())
        self._classification_task.add_done_callback(self._on_classification_task_done)
        logger.info(f"Server classification service started (instance={self._instance_id}, redis={'enabled' if self._redis else 'disabled'})")

    def _on_classification_task_done(self, task: asyncio.Task) -> None:
        """Callback when the classification background task exits unexpectedly."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("Classification background task died: %s", exc, exc_info=exc)
        self._running = False

    async def stop(self) -> None:
        """Stop background classification."""
        self._running = False
        if self._classification_task:
            self._classification_task.cancel()
            try:
                await self._classification_task
            except asyncio.CancelledError:
                logger.info("Classification task cancelled")
            except Exception as e:
                # Task already died with an error — don't let it crash shutdown
                logger.warning("Classification task had failed: %s", e)

    async def _run_classification_loop(self) -> None:
        """Background loop: classify servers periodically with leader election."""
        while self._running:
            try:
                # Leader election (Redis-based for multi-worker, local-only otherwise)
                is_leader = await self._try_acquire_leader_lock()

                if is_leader:
                    logger.debug("Classification leader acquired (instance=%s)", self._instance_id)
                    # Classification is idempotent (deterministic algorithm on shared pool state),
                    # so concurrent execution by multiple workers produces identical results.
                    # Leader election reduces redundant work; it is not a correctness requirement.
                    # Timeout prevents unbounded runs from holding the loop.
                    try:
                        await asyncio.wait_for(self._perform_classification(), timeout=self._leader_ttl * 0.8)
                    except asyncio.TimeoutError:
                        logger.warning("Classification timed out after %.0fs, skipping this cycle", self._leader_ttl * 0.8)
                    # Renew lock after classification to keep it alive during sleep
                    await self._try_acquire_leader_lock()
                else:
                    logger.debug("Not classification leader, skipping (instance=%s)", self._instance_id)

                await asyncio.sleep(settings.gateway_auto_refresh_interval)

            except asyncio.CancelledError:
                logger.info("Classification loop cancelled")
                break
            except Exception as e:
                logger.error("Classification loop error: %s", e, exc_info=True)
                await asyncio.sleep(self._error_backoff_seconds)  # Back off on error

    async def _try_acquire_leader_lock(self) -> bool:
        """Try to acquire or renew leader lock for classification.

        Uses an atomic Lua script that either acquires a new lock (SET NX)
        or renews the TTL if this instance already holds it. The script
        runs as a single Redis transaction, preventing the race where the
        key expires between a GET and EXPIRE in separate round-trips.

        Returns:
            True if this instance is leader, False otherwise
        """
        if not self._redis:
            # Single-worker mode (no Redis), always leader
            return True

        try:
            # Load Lua script on first call (cached by Redis server via SHA)
            if self._leader_lock_sha is None:
                self._leader_lock_sha = await self._redis.script_load(self._LEADER_LOCK_SCRIPT)

            try:
                result = await self._redis.evalsha(self._leader_lock_sha, 1, self.LEADER_KEY, self._instance_id, str(self._leader_ttl))
            except Exception as evalsha_err:
                # Handle NOSCRIPT (Redis restarted / SCRIPT FLUSH) by re-registering
                if "NOSCRIPT" in str(evalsha_err):
                    logger.debug("Lua script evicted, re-registering")
                    self._leader_lock_sha = await self._redis.script_load(self._LEADER_LOCK_SCRIPT)
                    result = await self._redis.evalsha(self._leader_lock_sha, 1, self.LEADER_KEY, self._instance_id, str(self._leader_ttl))
                else:
                    raise
            return result == 1
        except Exception as e:
            logger.warning("Failed to acquire leader lock: %s", e)
            return False  # Fail safe: don't classify on error

    async def _perform_classification(self) -> None:
        """Perform a classification cycle.

        #4205: the pool-derived per-URL usage signal no longer exists, so we
        cannot compute a meaningful hot/cold split. Publishing the old
        "everything cold" stub result would REGRESS production behaviour —
        should_poll_server() reads "cold" from Redis and applies the longer
        cold_server_check_interval, starving previously-hot gateways of
        auto-refresh.

        Instead we actively PURGE any existing classification state from
        Redis each cycle. get_server_classification() then returns None
        for every URL and should_poll_server() falls through to "return
        True" — same effect as disabling the feature flag, without needing
        every deployment to change its config.

        Background: the classification loop + leader election + heartbeat
        remain running so the rebuild (tracked as a #4205 follow-up) can
        drop straight in without startup-sequence surgery.
        """
        if self._redis:
            try:
                await self._redis.delete(
                    self.CLASSIFICATION_HOT_KEY,
                    self.CLASSIFICATION_COLD_KEY,
                    self.CLASSIFICATION_METADATA_KEY,
                    self.CLASSIFICATION_TIMESTAMP_KEY,
                )
            except Exception as exc:  # noqa: BLE001
                # Warn rather than debug: the whole point of this cycle is to KEEP the
                # classification keys absent so should_poll_server falls through to
                # "poll now". A sustained purge failure re-opens the exact regression
                # this method exists to prevent (#4205 follow-up). See the docstring.
                logger.warning(
                    "Classification key purge failed (%s: %s); stale hot/cold state may linger in Redis and bias should_poll_server toward the cold schedule",
                    type(exc).__name__,
                    exc,
                )

    async def get_server_classification(self, url: str) -> Optional[str]:
        """Get classification for a server (hot/cold).

        Args:
            url: Server URL

        Returns:
            "hot", "cold", or None if not classified
        """
        if not self._redis:
            return None  # No Redis, classification not available

        try:
            is_hot = await self._redis.sismember(self.CLASSIFICATION_HOT_KEY, url)
            if is_hot:
                return "hot"

            is_cold = await self._redis.sismember(self.CLASSIFICATION_COLD_KEY, url)
            if is_cold:
                return "cold"

            return None  # Not yet classified
        except Exception as e:
            logger.warning("Failed to get classification for %s: %s", url, e)
            return None  # Fail open

    async def get_classifications(self, urls: Iterable[str]) -> Dict[str, Optional[str]]:
        """Return hot/cold classification for each URL in one Redis round trip.

        URLs that are unclassified, or that cannot be looked up (flag off, no Redis,
        or a Redis error), map to None. This method never raises.

        Args:
            urls: Gateway or upstream server URLs.

        Returns:
            Mapping of each distinct URL to "hot", "cold", or None.
        """
        unique_urls = list(dict.fromkeys(url for url in urls if url))
        result: Dict[str, Optional[str]] = {url: None for url in unique_urls}

        if not unique_urls or not settings.hot_cold_classification_enabled or not self._redis:
            return result

        try:
            hot_members, cold_members = await asyncio.gather(
                self._redis.smembers(self.CLASSIFICATION_HOT_KEY),
                self._redis.smembers(self.CLASSIFICATION_COLD_KEY),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load server classifications: %s", exc)
            return result

        hot = {_redis_member_as_text(member) for member in (hot_members or [])}
        cold = {_redis_member_as_text(member) for member in (cold_members or [])}
        for url in unique_urls:
            if url in hot:
                result[url] = "hot"
            elif url in cold:
                result[url] = "cold"
        return result

    def _poll_state_key(self, url: str, poll_type: str, gateway_id: str = "") -> str:
        """Build the Redis key for poll-state tracking.

        Includes gateway_id when provided so that distinct gateways sharing the
        same upstream URL track their refresh schedules independently.
        """
        scope = f"{url}\0{gateway_id}" if gateway_id else url
        scope_hash = hashlib.sha256(scope.encode()).hexdigest()[:32]
        return self.POLL_STATE_KEY_TEMPLATE.format(scope_hash=scope_hash, poll_type=poll_type)

    async def should_poll_server(self, url: str, poll_type: Literal["health", "tool_discovery"], gateway_id: str = "") -> bool:
        """Determine if server should be polled now based on classification.

        Args:
            url: Server URL
            poll_type: Type of poll (health or tool_discovery)
            gateway_id: Optional gateway ID for per-gateway poll tracking

        Returns:
            True if should poll now, False otherwise
        """
        if not settings.hot_cold_classification_enabled:
            return True  # Feature disabled, always poll

        if not self._redis:
            return True  # No Redis, always poll (single-worker mode)

        try:
            classification = await self.get_server_classification(url)
            if classification is None:
                return True  # Not yet classified, poll anyway

            last_poll_key = self._poll_state_key(url, poll_type, gateway_id)
            last_poll_str = await self._redis.get(last_poll_key)

            if last_poll_str is None:
                # Never polled, should poll now (caller must call mark_poll_completed after)
                return True

            last_poll = float(last_poll_str)
            now = time.time()
            if not 0 < last_poll <= now + 60:
                last_poll = 0.0  # treat as never polled; prevents manipulation via future timestamps
            elapsed = now - last_poll

            # Determine interval based on classification
            interval = settings.hot_server_check_interval if classification == "hot" else settings.cold_server_check_interval

            should_poll = elapsed >= interval

            return should_poll

        except Exception as e:
            logger.warning("Error checking poll status for %s: %s", url, e)
            return True  # Fail open: poll on error

    async def mark_poll_completed(self, url: str, poll_type: Literal["health", "tool_discovery"], gateway_id: str = "") -> None:
        """Record that a poll was actually performed.

        Call this AFTER the poll/refresh succeeds, not at decision time.
        This prevents wasting poll slots when downstream throttling skips the refresh.

        Args:
            url: Server URL
            poll_type: Type of poll
            gateway_id: Optional gateway ID for per-gateway poll tracking
        """
        if not self._redis:
            return

        try:
            classification = await self.get_server_classification(url)
            interval = settings.hot_server_check_interval if classification == "hot" else settings.cold_server_check_interval

            last_poll_key = self._poll_state_key(url, poll_type, gateway_id)
            await self._redis.set(last_poll_key, time.time(), ex=int(interval * 2))  # Expire after 2x interval
        except Exception as e:
            logger.warning("Failed to update poll timestamp for %s: %s", url, e)


def _redis_member_as_text(member: object) -> str:
    """Decode a Redis set member to text.

    Args:
        member: Value returned by SMEMBERS.

    Returns:
        UTF-8 text, with invalid bytes replaced.
    """
    if isinstance(member, bytes):
        return member.decode("utf-8", errors="replace")
    return str(member)


def catalog_refresh_interval_seconds(
    refresh_interval_seconds: Optional[int] = None,
    classification: Optional[str] = None,
    *,
    global_interval: Optional[int] = None,
    classification_enabled: Optional[bool] = None,
) -> int:
    """Return the effective catalog auto-refresh interval in seconds.

    The last-refresh throttle uses the per-gateway interval when set, otherwise
    the global default. When hot/cold classification is active and the gateway is
    classified, the classification gate also has to elapse (hot = 1x global,
    cold = 3x global). The effective interval is the longer of those constraints
    so the reported next refresh matches when both checks will allow a poll.

    Args:
        refresh_interval_seconds: Per-gateway override, or None for the default.
        classification: "hot", "cold", or None when not classified.
        global_interval: Global default interval. Defaults to settings.gateway_auto_refresh_interval.
        classification_enabled: Whether the feature flag is on. Defaults to the live setting.

    Returns:
        Effective interval in seconds, at least 1.
    """
    default_interval = int(settings.gateway_auto_refresh_interval if global_interval is None else global_interval)
    base = int(refresh_interval_seconds) if refresh_interval_seconds is not None else default_interval
    flag_on = settings.hot_cold_classification_enabled if classification_enabled is None else classification_enabled
    if flag_on and classification in {"hot", "cold"}:
        classified_interval = default_interval if classification == "hot" else default_interval * 3
        base = max(base, int(classified_interval))
    return max(1, base)


def catalog_next_refresh_at(last_refresh_at: Optional[datetime], interval_seconds: int) -> Optional[datetime]:
    """Return when the next catalog refresh is due from last_refresh_at.

    Args:
        last_refresh_at: Time of the last successful refresh, or None if never refreshed.
        interval_seconds: Effective refresh interval in seconds.

    Returns:
        last_refresh_at + interval with a UTC timezone, or None when there is
        no successful refresh to measure from.
    """
    if last_refresh_at is None:
        return None
    stamp = last_refresh_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp + timedelta(seconds=int(interval_seconds))
