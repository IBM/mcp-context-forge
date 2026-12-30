# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/utils/test_prompt_renderer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify parent admission, cancellation, and unavailable worker behavior.
"""

# Standard
import asyncio
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
import unittest
from unittest.mock import patch

# First-Party
from mcpgateway.utils import prompt_renderer as renderer
from mcpgateway.utils.prompt_render_worker import PromptRenderLimitError
from mcpgateway.utils.sandbox_pool import SandboxBusy, SandboxTimeout, SandboxUnavailable


class TestPromptRenderer(unittest.IsolatedAsyncioTestCase):
    """Keep admission capacity until the child finishes after cancellation."""

    def setUp(self):
        """Use a controlled worker boundary for parent-only tests."""
        renderer.shutdown_prompt_pool()
        self.platform = patch.object(renderer, "allocation_boundary_available", return_value=True)
        self.platform.start()
        self.pool_patch = patch.object(renderer, "SandboxPool")
        self.pool = self.pool_patch.start().return_value
        self.pool.submit.return_value = ("Hello", None)
        self.queue_size = patch.object(renderer.settings, "prompt_render_queue_size", 0)
        self.queue_size.start()

    def tearDown(self):
        """Release all patched worker state."""
        renderer.shutdown_prompt_pool()
        self.pool_patch.stop()
        self.platform.stop()
        self.queue_size.stop()

    def test_unavailable_platform(self):
        """Reject rendering when allocation enforcement is unavailable."""
        with patch.object(renderer, "allocation_boundary_available", return_value=False):
            with self.assertRaises(SandboxUnavailable):
                renderer.render_prompt("Hello", {})
        self.pool.submit.assert_not_called()

    def test_inputs_rejected_before_submission(self):
        """Reject oversized arguments before pool submission."""
        with self.assertRaises(PromptRenderLimitError):
            renderer.render_prompt("Hello", {"x": "A" * (renderer.settings.prompt_render_max_argument_bytes + 1)})
        self.pool.submit.assert_not_called()

    def test_worker_error_releases_capacity(self):
        """Release admission after a worker rejection."""
        self.pool.submit.return_value = (None, "resource limit")
        with self.assertRaises(PromptRenderLimitError):
            renderer.render_prompt("Hello", {})
        self.pool.submit.return_value = ("Hello", None)
        self.assertEqual(renderer.render_prompt("Hello", {}), "Hello")

    def test_failure_status_codes(self):
        """Distinguish retryable capacity, timeout, and availability errors."""
        for error, status in ((SandboxBusy(), 503), (SandboxTimeout(), 504), (SandboxUnavailable(), 503)):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(renderer.render_failure_details(error)[0], status)

    def test_explicit_development_fallback(self):
        """Allow guarded fallback only after explicit development configuration."""
        with (
            patch.object(renderer, "allocation_boundary_available", return_value=False),
            patch.object(renderer.settings, "environment", "development"),
            patch.object(renderer.settings, "prompt_render_allow_inprocess_dev", True),
        ):
            self.assertEqual(renderer.render_prompt("Hello {{ who }}", {"who": "World"}), "Hello World")
        self.pool.submit.assert_not_called()

    def test_production_and_staging_reject_fallback(self):
        """Keep the explicit development override outside shared environments."""
        for environment in ("production", "staging"):
            with self.subTest(environment=environment), patch.object(renderer.settings, "environment", environment), patch.object(renderer.settings, "prompt_render_allow_inprocess_dev", True):
                with self.assertRaises(SandboxUnavailable):
                    renderer.render_prompt("Hello", {})
        self.pool.submit.assert_not_called()

    def test_startup_warms_and_shutdown_stops_workers(self):
        """Warm the configured slots and stop them through lifecycle hooks."""
        renderer.start_prompt_pool()
        self.pool.start.assert_called_once()
        renderer.shutdown_prompt_pool()
        self.pool.shutdown.assert_called_once()

    def test_timeout_restarts_only_the_selected_slot(self):
        """Recover a timed-out slot without shutting down another slot."""
        first, second = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        first.submit.side_effect = [SandboxTimeout(), ("Recovered", None)]
        second.submit.return_value = ("Peer", None)
        self.pool_patch.stop()
        self.pool_patch = patch.object(renderer, "SandboxPool", side_effect=[first, second])
        self.pool_patch.start()
        with patch.object(renderer.settings, "prompt_render_workers", 2), patch.object(renderer, "_record_restart") as restarts:
            with self.assertRaises(SandboxTimeout):
                renderer.render_prompt("Hello", {})
            self.assertEqual(renderer.render_prompt("Hello", {}), "Peer")
            self.assertEqual(renderer.render_prompt("Hello", {}), "Recovered")
            first.start.assert_called_once()
            second.shutdown.assert_not_called()
            restarts.assert_called_once_with("timeout")

    async def test_concurrent_requests_wait_for_capacity(self):
        """Complete a second request after the first releases its slot."""
        started, finish = threading.Event(), threading.Event()

        def blocked(*args):
            """Block only the first simulated render."""
            if args[1] == "Hold":
                started.set()
                finish.wait(timeout=5)
            return "Hello", None

        self.pool.submit.side_effect = blocked
        with patch.object(renderer.settings, "prompt_render_queue_size", 1):
            first = asyncio.create_task(renderer.render_prompt_async("Hold", {}))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            second = asyncio.create_task(renderer.render_prompt_async("Next", {}))
            try:
                await asyncio.sleep(0)
                self.assertFalse(second.done())
                with self.assertRaises(SandboxBusy):
                    await renderer.render_prompt_async("Excess", {})
            finally:
                finish.set()
            self.assertEqual(await asyncio.gather(first, second), ["Hello", "Hello"])

    async def test_queue_wait_timeout_is_retryable(self):
        """Bound waiting time while the active child retains its slot."""
        started, finish = threading.Event(), threading.Event()

        def blocked(*args):
            """Hold the simulated active rendering slot."""
            started.set()
            finish.wait(timeout=5)
            return "Hello", None

        self.pool.submit.side_effect = blocked
        with patch.object(renderer.settings, "prompt_render_queue_size", 1), patch.object(renderer.settings, "prompt_render_queue_timeout", 0.02):
            first = asyncio.create_task(renderer.render_prompt_async("Hold", {}))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                with self.assertRaises(SandboxBusy):
                    await renderer.render_prompt_async("Waiting", {})
            finally:
                finish.set()
                await first

    def test_expired_admission_deadline_does_not_execute(self):
        """Reject work whose queue deadline expired before thread dispatch."""
        pool = renderer.PromptRenderPool(1, 32, False)
        try:
            with self.assertRaises(SandboxBusy):
                pool.submit(lambda: "unreachable", deadline=time.monotonic() - 1)
            self.pool.submit.assert_not_called()
        finally:
            pool.shutdown()

    def test_closed_pool_does_not_restart_workers(self):
        """Reject queued submissions after the rendering pool closes."""
        pool = renderer.PromptRenderPool(1, 32, False)
        pool.shutdown()
        with self.assertRaises(SandboxUnavailable):
            pool.submit(lambda: "unreachable", deadline=time.monotonic() + 1)
        self.pool.submit.assert_not_called()

    def test_startup_failure_fails_closed(self):
        """Reject startup when the required worker boundary cannot initialize."""
        self.pool.start.side_effect = SandboxUnavailable("initialization failed")
        with self.assertRaises(SandboxUnavailable):
            renderer.start_prompt_pool()
        self.pool.shutdown.assert_called_once()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires real Linux worker slots")
    def test_real_timeout_preserves_an_active_peer(self):
        """Keep a healthy slot running when a different slot times out."""
        self.pool_patch.stop()
        pool = renderer.PromptRenderPool(2, 32, False)
        try:
            with patch.object(renderer.settings, "prompt_render_timeout", 0.3):
                pool.start()
                with ThreadPoolExecutor(max_workers=2) as executor:
                    slow = executor.submit(pool.submit, time.sleep, 1, deadline=time.monotonic() + 2)
                    time.sleep(0.15)
                    peer = executor.submit(pool.submit, time.sleep, 0.2, deadline=time.monotonic() + 2)
                    with self.assertRaises(SandboxTimeout):
                        slow.result(timeout=5)
                    self.assertIsNone(peer.result(timeout=5))
        finally:
            pool.shutdown()

    async def test_cancelled_request_keeps_admission(self):
        """Reject excess work while a cancelled request still owns a worker."""
        started = threading.Event()
        finish = threading.Event()
        completed = threading.Event()

        def blocked(*args):
            """Hold the simulated child until the test releases it."""
            started.set()
            finish.wait(timeout=5)
            completed.set()
            return "Hello", None

        self.pool.submit.side_effect = blocked
        task = asyncio.create_task(renderer.render_prompt_async("Hello", {}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(SandboxBusy):
                await renderer.render_prompt_async("Hello", {})
        finally:
            finish.set()
            self.assertTrue(await asyncio.to_thread(completed.wait, 2))
        self.pool.submit.side_effect = None
        self.assertEqual(await renderer.render_prompt_async("Hello", {}), "Hello")
