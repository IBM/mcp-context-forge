# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/prompt_renderer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Submit prompt rendering to an allocation-limited Linux worker.
"""

# Standard
import asyncio
import atexit
from functools import partial
import threading

# First-Party
from mcpgateway.config import settings
from mcpgateway.utils.prompt_render_worker import allocation_boundary_available, initialize_worker, PromptRenderLimitError, render_in_worker, RenderLimits, validate_inputs
from mcpgateway.utils.sandbox_pool import SandboxBusy, SandboxPool, SandboxUnavailable

_LOCK = threading.Lock()
_POOL: SandboxPool | None = None
_POOL_KEY: tuple[int, int] | None = None
_ADMISSION: threading.BoundedSemaphore | None = None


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


def _reserve() -> tuple[SandboxPool, threading.BoundedSemaphore]:
    """Reserve capacity before dispatching work to a thread.

    Returns:
        The dedicated worker pool and its admission permit.

    Raises:
        SandboxUnavailable: If the allocation boundary is unavailable.
        SandboxBusy: If every rendering slot is occupied.
    """
    global _POOL, _POOL_KEY, _ADMISSION  # pylint: disable=global-statement
    if not allocation_boundary_available():
        raise SandboxUnavailable("Local prompt rendering requires Linux or a Linux container")
    key = (settings.prompt_render_workers, settings.prompt_render_memory_mb)
    with _LOCK:
        if _POOL is None or _POOL_KEY != key:
            if _POOL is not None:
                _POOL.shutdown()
            _POOL = SandboxPool(
                name="prompt rendering",
                workers_fn=lambda: settings.prompt_render_workers,
                timeout_fn=lambda: settings.prompt_render_timeout,
                initializer=partial(initialize_worker, key[1] * 1024 * 1024),
                start_method="spawn",
            )
            _POOL_KEY = key
            _ADMISSION = threading.BoundedSemaphore(key[0])
        permit = _ADMISSION
        # The child retains this permit after request cancellation.
        if permit is None or not permit.acquire(blocking=False):  # pylint: disable=consider-using-with
            raise SandboxBusy("Prompt rendering has no free worker")
        return _POOL, permit


def _submit(pool: SandboxPool, permit: threading.BoundedSemaphore, template: str, arguments: dict[str, str], limits: RenderLimits) -> str:
    """Submit reserved work and release capacity after the child finishes.

    Args:
        pool: Dedicated rendering pool.
        permit: Reserved admission capacity.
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
        output, error = pool.submit(render_in_worker, template, arguments, limits)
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
    pool, permit = _reserve()
    return _submit(pool, permit, template, arguments, limits)


async def render_prompt_async(template: str, arguments: dict[str, str]) -> str:
    """Render without blocking the event loop or queueing unbounded work.

    Args:
        template: Template source.
        arguments: Caller-supplied arguments.

    Returns:
        Bounded rendered text.
    """
    limits = _limits()
    validate_inputs(template, arguments, limits)
    pool, permit = _reserve()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _submit, pool, permit, template, arguments, limits)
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
