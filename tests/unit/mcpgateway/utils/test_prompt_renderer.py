# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/utils/test_prompt_renderer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify parent admission, cancellation, and unavailable worker behavior.
"""

# Standard
import asyncio
import threading
import unittest
from unittest.mock import patch

# First-Party
from mcpgateway.utils import prompt_renderer as renderer
from mcpgateway.utils.prompt_render_worker import PromptRenderLimitError
from mcpgateway.utils.sandbox_pool import SandboxBusy, SandboxUnavailable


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

    def tearDown(self):
        """Release all patched worker state."""
        renderer.shutdown_prompt_pool()
        self.pool_patch.stop()
        self.platform.stop()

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
