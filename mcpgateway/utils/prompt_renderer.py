# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/prompt_renderer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Submit prompt rendering to an allocation-limited Linux worker.
"""

# Future
from __future__ import annotations

# Standard
import asyncio
import atexit
from functools import partial
import logging
import os
import queue
import threading
import time
from typing import Any, Callable

# First-Party
from mcpgateway.config import settings
from mcpgateway.utils.prompt_render_worker import allocation_boundary_available, initialize_worker, PromptRenderLimitError, render_in_worker, RenderLimits, validate_inputs
from mcpgateway.utils.sandbox_pool import SandboxBusy, SandboxError, SandboxPool, SandboxTimeout, SandboxUnavailable

logger = logging.getLogger(__name__)
_LOCK = threading.Lock()
_POOL: PromptRenderPool | None = None
_POOL_KEY: tuple[int, int, int, bool, int] | None = None
_ADMISSION: threading.BoundedSemaphore | None = None


class PromptRenderPool:
    """Keep each active render in a separate killable worker slot."""

    def __init__(self, workers: int, memory_mb: int, inprocess: bool) -> None:
        """Create bounded worker slots without starting processes.

        Args:
            workers: Maximum simultaneous renders.
            memory_mb: Additional worker address space in MiB.
            inprocess: Enable the explicit development fallback.
        """
        self.inprocess = inprocess
        self.workers = 1 if inprocess else workers
        self._available: queue.Queue[tuple[int, SandboxPool | None]] = queue.Queue(self.workers)
        self._sandboxes: list[SandboxPool | None] = []
        self._failed: dict[int, str] = {}
        self._closed = threading.Event()
        self._slot_locks = [threading.Lock() for _ in range(self.workers)]
        for slot in range(self.workers):
            sandbox = (
                None
                if inprocess
                else SandboxPool(
                    name="prompt rendering",
                    workers_fn=lambda: 1,
                    timeout_fn=lambda: settings.prompt_render_timeout,
                    initializer=partial(initialize_worker, memory_mb * 1024 * 1024),
                    start_method="spawn",
                )
            )
            self._sandboxes.append(sandbox)
            self._available.put((slot, sandbox))
        if inprocess:
            logger.warning("Prompt rendering uses the explicit development fallback without enforced memory or execution-time limits")

    def start(self) -> None:
        """Warm every process before the gateway accepts requests."""
        try:
            for slot, sandbox in enumerate(self._sandboxes):
                with self._slot_locks[slot]:
                    if self._closed.is_set():
                        raise SandboxUnavailable("Prompt rendering pool is closed")
                    if sandbox is not None:
                        sandbox.start()
        except SandboxError:
            self.shutdown()
            raise

    def submit(self, fn: Callable[..., Any], *args: Any, deadline: float) -> Any:
        """Wait for a slot within the bounded admission deadline.

        Args:
            fn: The rendering worker entry point.
            *args: Trusted limits and bounded rendering inputs.
            deadline: Monotonic deadline for waiting for a worker.

        Returns:
            The bounded worker result.

        Raises:
            SandboxBusy: If no worker becomes available before the deadline.
            SandboxError: If the selected worker cannot complete rendering.
        """
        if self._closed.is_set():
            raise SandboxUnavailable("Prompt rendering pool is closed")
        remaining = deadline - time.monotonic()
        if remaining < 0 and settings.prompt_render_queue_timeout > 0:
            raise SandboxBusy("Prompt rendering exceeded the queue wait limit")
        try:
            slot, sandbox = self._available.get(timeout=max(remaining, 0))
        except queue.Empty as exc:
            raise SandboxBusy("Prompt rendering exceeded the queue wait limit") from exc
        try:
            with self._slot_locks[slot]:
                if self._closed.is_set():
                    raise SandboxUnavailable("Prompt rendering pool is closed")
                if sandbox is None:
                    return fn(*args)
                if slot in self._failed:
                    sandbox.start()
                    _record_restart(self._failed.pop(slot))
                return sandbox.submit(fn, *args)
        except SandboxBusy:
            raise
        except SandboxTimeout:
            self._failed[slot] = "timeout"
            raise
        except SandboxError:
            self._failed[slot] = "failure"
            raise
        finally:
            self._available.put((slot, sandbox))

    def shutdown(self) -> None:
        """Stop all rendering slots during application shutdown."""
        self._closed.set()
        for slot, sandbox in enumerate(self._sandboxes):
            with self._slot_locks[slot]:
                if sandbox is not None:
                    sandbox.shutdown()


def _get_pool() -> PromptRenderPool:
    """Get the configured pool or explicit development fallback.

    Returns:
        The pool owned by this gateway process.

    Raises:
        SandboxUnavailable: If the execution mode lacks the required boundary.
    """
    global _POOL, _POOL_KEY, _ADMISSION  # pylint: disable=global-statement
    available = allocation_boundary_available()
    fallback = settings.prompt_render_allow_inprocess_dev and settings.environment == "development"
    if settings.prompt_render_allow_inprocess_dev and not fallback:
        raise SandboxUnavailable("In-process prompt rendering is restricted to development")
    if not available and not fallback:
        raise SandboxUnavailable("Local prompt rendering requires Linux or a Linux container")
    key = (settings.prompt_render_workers, settings.prompt_render_memory_mb, settings.prompt_render_queue_size, not available, os.getpid())
    with _LOCK:
        if _POOL is None or _POOL_KEY != key:
            if _POOL is not None:
                _POOL.shutdown()
            _POOL = PromptRenderPool(key[0], key[1], key[3])
            _POOL_KEY = key
            _ADMISSION = threading.BoundedSemaphore(_POOL.workers + key[2])
        return _POOL


def start_prompt_pool() -> None:
    """Warm protected workers or report unavailable development rendering.

    Raises:
        SandboxError: If required worker isolation cannot start.
    """
    if not allocation_boundary_available() and not settings.prompt_render_allow_inprocess_dev and settings.environment == "development":
        logger.warning("Local prompt rendering is unavailable; use a Linux container or explicitly enable PROMPT_RENDER_ALLOW_INPROCESS_DEV")
        return
    _get_pool().start()


def _reserve() -> tuple[PromptRenderPool, threading.BoundedSemaphore, float]:
    """Reserve bounded active or waiting capacity before thread dispatch.

    Returns:
        The pool, admission permit, and queue deadline.

    Raises:
        SandboxBusy: If active and waiting capacity are exhausted.
        SandboxUnavailable: If rendering lacks the required boundary.
    """
    pool = _get_pool()
    with _LOCK:
        permit = _ADMISSION
        # The submission retains this permit after request cancellation.
        if permit is None or not permit.acquire(blocking=False):  # pylint: disable=consider-using-with
            raise SandboxBusy("Prompt rendering queue is full")
    return pool, permit, time.monotonic() + settings.prompt_render_queue_timeout


def render_failure_details(error: SandboxError) -> tuple[int, str]:
    """Map worker availability failures to retryable API responses.

    Args:
        error: A worker capacity, timeout, or availability failure.

    Returns:
        HTTP status and a safe public message.
    """
    if isinstance(error, SandboxBusy):
        return 503, "Prompt renderer is busy; retry later"
    if isinstance(error, SandboxTimeout):
        return 504, "Prompt rendering exceeded the execution time limit"
    return 503, "Prompt rendering sandbox is unavailable"


def _record_restart(reason: str) -> None:
    """Record a successful worker replacement without importing service cycles.

    Args:
        reason: The bounded failure category that required replacement.
    """
    # First-Party
    from mcpgateway.services.metrics import prompt_render_worker_restarts_counter  # pylint: disable=import-outside-toplevel

    prompt_render_worker_restarts_counter.labels(reason=reason).inc()


def _limits() -> RenderLimits:
    """Read the current trusted rendering limits.

    Returns:
        Source, argument, intermediate, output, and cache limits.
    """
    return RenderLimits(
        output=settings.max_prompt_size,
        intermediate=settings.prompt_render_max_intermediate_bytes,
        source=settings.content_max_prompt_size,
        arguments=settings.prompt_render_max_argument_bytes,
        cache_entries=settings.prompt_cache_size,
    )


def _submit(pool: PromptRenderPool, permit: threading.BoundedSemaphore, deadline: float, template: str, arguments: dict[str, str], limits: RenderLimits) -> str:
    """Submit reserved work and release capacity after the child finishes.

    Args:
        pool: Dedicated rendering pool.
        permit: Reserved admission capacity.
        deadline: Monotonic deadline for waiting for a slot.
        template: Template source.
        arguments: Caller-supplied arguments.
        limits: Trusted rendering limits.

    Returns:
        Bounded rendered text.

    Raises:
        PromptRenderLimitError: If the child rejects rendering.
        SandboxError: If the worker cannot complete rendering.
    """
    try:
        output, error = pool.submit(render_in_worker, template, arguments, limits, deadline=deadline)
        if error is not None or not isinstance(output, str):
            raise PromptRenderLimitError(error or "Prompt rendering failed")
        return output
    finally:
        permit.release()


def render_prompt(template: str, arguments: dict[str, str]) -> str:
    """Render a prompt synchronously within the worker boundary.

    Args:
        template: Template source.
        arguments: Caller-supplied arguments.

    Returns:
        Bounded rendered text.
    """
    limits = _limits()
    validate_inputs(template, arguments, limits)
    pool, permit, deadline = _reserve()
    return _submit(pool, permit, deadline, template, arguments, limits)


async def render_prompt_async(template: str, arguments: dict[str, str]) -> str:
    """Render with bounded queueing without blocking the event loop.

    Args:
        template: Template source.
        arguments: Caller-supplied arguments.

    Returns:
        Bounded rendered text.
    """
    limits = _limits()
    validate_inputs(template, arguments, limits)
    pool, permit, deadline = _reserve()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _submit, pool, permit, deadline, template, arguments, limits)
    except BaseException:
        permit.release()
        raise
    future.add_done_callback(_observe_future)
    # Request cancellation must not cancel the permit owner before it runs.
    return await asyncio.shield(future)


def _observe_future(future: asyncio.Future[str]) -> None:
    """Retrieve worker errors when the requesting coroutine is cancelled.

    Args:
        future: The worker submission owned by the executor thread.
    """
    if not future.cancelled():
        future.exception()


def shutdown_prompt_pool() -> None:
    """Stop rendering workers and clear parent admission state."""
    global _POOL, _POOL_KEY, _ADMISSION  # pylint: disable=global-statement
    with _LOCK:
        if _POOL is not None:
            _POOL.shutdown()
        _POOL = None
        _POOL_KEY = None
        _ADMISSION = None


atexit.register(shutdown_prompt_pool)
