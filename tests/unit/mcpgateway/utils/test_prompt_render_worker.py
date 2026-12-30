# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/utils/test_prompt_render_worker.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify allocation guards and isolated prompt worker recovery.
"""

# Standard
from dataclasses import replace
from functools import partial
import sys
import unittest
from unittest.mock import patch

# Third-Party
from jinja2.exceptions import SecurityError

# First-Party
from mcpgateway.utils import prompt_render_worker as worker
from mcpgateway.utils.sandbox_pool import SandboxPool, SandboxTimeout


class TestPromptRenderWorker(unittest.TestCase):
    """Exercise small limits without allocating the reported large output."""

    def setUp(self):
        """Reset the worker cache and use small allocation budgets."""
        worker._CACHE.clear()
        self.limits = worker.RenderLimits(output=1024, intermediate=2048, source=10240, arguments=1024, cache_entries=2)

    def test_allowed_templates(self):
        """Preserve interpolation, filters, loops, macros, and message roles."""
        cases = [
            ("Hello {{ who }}", {"who": "World"}, "Hello World"),
            ("{{ 'A'|center(5)|replace(' ', 'B') }}", {}, "BBABB"),
            ("{{ 'a\nb'|indent(2) }}", {}, "a\n  b"),
            ("{{ range(3)|join(',') }}", {}, "0,1,2"),
            ("{% macro hello(x) %}Hello {{ x }}{% endmacro %}{{ hello(who) }}", {"who": "World"}, "Hello World"),
            ("# User:\n{{ who }}\n# Assistant:\nReady", {"who": "World"}, "# User:\nWorld\n# Assistant:\nReady"),
            ("{{ '%5s'|format(who) }}", {"who": "A"}, "    A"),
            ("{{ '{:>5}'.format(who) }}", {"who": "A"}, "    A"),
            ("{{ 'A'|safe|replace('A', '&') }}", {}, "&amp;"),
            ("{{ '{x}'.format_map({'x': name}) }}", {"name": "A"}, "A"),
            ("{{ text|truncate(5, end='..', leeway=0) }}", {"text": "abcdefghij"}, "abc.."),
        ]
        for template, arguments, expected in cases:
            with self.subTest(template=template):
                self.assertEqual(worker.render_in_worker(template, arguments, self.limits), (expected, None))

    def test_filter_amplification(self):
        """Reject literal and argument-controlled amplification."""
        cases = [
            ("{{ 'A'|center(20000000) }}", {}),
            ("{{ 'A'|center(x|int)|replace(' ', 'B') }}", {"x": "20000000"}),
            ("{{ 'A\nB'|indent(x|int, true) }}", {"x": "20000000"}),
            ("{{ range(100)|join(separator) }}", {"separator": "A" * 100}),
            ("{{ range(1000)|join('AAA') }}", {}),
            ("{{ text|replace('', padding) }}", {"text": "A" * 100, "padding": "B" * 100}),
            ("{{ text|wordwrap(1, wrapstring=padding) }}", {"text": "A" * 100, "padding": "B" * 100}),
            ("{{ '%20000000s'|format('A') }}", {}),
            ("{{ '%.20000000f'|format(1) }}", {}),
            ("{{ '{:20000000}'.format('A') }}", {}),
            ("{{ 'A' * 20000000 }}", {}),
            ("{{ 2 ** 20000000 }}", {}),
            ("{{ 'A'|center(20000000)|trim }}", {}),
            ("{{ 'A'|safe|replace('A', padding) }}", {"padding": "&" * 500}),
            ("{{ '{:😀>1024}'.format('A') }}", {}),
            ("{{ '{x:20000000}'.format_map({'x': name}) }}", {"name": "A"}),
            ("{{ '{x.__class__}'.format_map({'x': name}) }}", {"name": "A"}),
        ]
        for template, arguments in cases:
            with self.subTest(template=template):
                output, error = worker.render_in_worker(template, arguments, self.limits)
                self.assertIsNone(output)
                self.assertIn("resource limit", error)
                self.assertFalse(worker._CACHE)

    def test_guard_runs_before_original_filter(self):
        """Prevent constant folding and reject before the allocating filter."""
        calls = []

        def center(value, width=80):
            """Record any invocation of the allocating operation."""
            calls.append(width)
            return str(value).center(width)

        env = worker.GuardedEnvironment(64)
        env.filters["center"] = env._guard_filter("center", center)
        compiled = env.from_string("{{ 'A'|center(20000000) }}")
        self.assertFalse(calls)
        with self.assertRaises(SecurityError):
            compiled.render()
        self.assertFalse(calls)

    def test_byte_boundaries(self):
        """Count multibyte and escaped output bytes exactly."""
        for count in (255, 256, 257):
            with self.subTest(count=count):
                output, error = worker.render_in_worker("{{ text }}", {"text": "😀" * count}, replace(self.limits, arguments=2048))
                self.assertEqual(error is None, count <= 256)
                if output is not None:
                    self.assertLessEqual(len(output.encode()), 1024)
        output, error = worker.render_in_worker("{{ text }}", {"text": "&" * 205}, self.limits)
        self.assertIsNone(output)
        self.assertIsNotNone(error)

    def test_intermediate_boundaries(self):
        """Reject excessive intermediates even when the final output is short."""
        for width in (2047, 2048, 2049):
            with self.subTest(width=width):
                output, error = worker.render_in_worker("{{ 'A'|center(x|int)|trim }}", {"x": str(width)}, self.limits)
                self.assertEqual(error is None, width <= 2048)
                if width <= 2048:
                    self.assertEqual(output, "A")

    def test_nonpositive_limits(self):
        """Reject every zero or negative worker limit before rendering."""
        for field in ("output", "intermediate", "source", "arguments", "cache_entries"):
            for value in (0, -1):
                with self.subTest(field=field, value=value):
                    limits = replace(self.limits, **{field: value})
                    with self.assertRaises(worker.PromptRenderLimitError):
                        worker.validate_inputs("Hello", {}, limits)
                    self.assertIsNotNone(worker.render_in_worker("Hello", {}, limits)[1])

    def test_truncate_end_guard_precedes_filter(self):
        """Reject an oversized truncation suffix before invoking its filter."""
        calls = []

        def truncate(value, length=255, killwords=False, end="...", leeway=None):
            """Record any invocation of the allocating filter."""
            calls.append(end)
            return value

        env = worker.GuardedEnvironment(64)
        env.filters["truncate"] = env._guard_filter("truncate", truncate)
        compiled = env.from_string("{{ 'A'|truncate(end=suffix) }}")
        with self.assertRaises(SecurityError):
            compiled.render(suffix="A" * 65)
        self.assertFalse(calls)

    def test_cumulative_output(self):
        """Reject many individually small output chunks."""
        output, error = worker.render_in_worker("{% for i in range(1000) %}AB{% endfor %}", {}, self.limits)
        self.assertIsNone(output)
        self.assertIsNotNone(error)

    def test_cache_hit_and_eviction(self):
        """Reuse bounded templates and evict old entries."""
        template = "Hello {{ name }}"
        self.assertEqual(worker.render_in_worker(template, {"name": "A"}, self.limits), ("Hello A", None))
        compiled = next(iter(worker._CACHE.values()))
        self.assertEqual(worker.render_in_worker(template, {"name": "B"}, self.limits), ("Hello B", None))
        self.assertIs(next(iter(worker._CACHE.values())), compiled)
        worker.render_in_worker("Two", {}, self.limits)
        worker.render_in_worker("Three", {}, self.limits)
        self.assertEqual(len(worker._CACHE), 2)
        self.assertNotIn((template, self.limits), worker._CACHE)

    def test_resource_rejection_never_uses_fallback(self):
        """Keep resource failures outside the legacy formatting fallback."""
        with patch.object(worker, "_format_braces", side_effect=AssertionError("fallback reached")):
            output, error = worker.render_in_worker("{{ 'A'|center(20000000) }}", {}, self.limits)
            self.assertIsNone(output)
            self.assertIsNotNone(error)

    def test_legacy_fallback(self):
        """Preserve bounded formatting after ordinary Jinja failures."""
        with patch.object(worker.GuardedEnvironment, "from_string", side_effect=ValueError("bad Jinja")):
            self.assertEqual(worker.render_in_worker("Hello {name}", {"name": "World"}, self.limits), ("Hello World", None))
            self.assertIsNotNone(worker.render_in_worker("{name:20000000}", {"name": "A"}, self.limits)[1])

    def test_aggregate_arguments(self):
        """Reject excessive aggregate input and non-string arguments."""
        for arguments in ({"a": "A" * 600, "b": "B" * 600}, {"a": 1}):
            with self.subTest(arguments=list(arguments)):
                self.assertIsNotNone(worker.render_in_worker("Hello", arguments, self.limits)[1])

    def test_sandbox_restrictions(self):
        """Preserve rejection of unsafe Python attribute chains."""
        output, error = worker.render_in_worker("{{ x.__class__.__mro__ }}", {"x": "A"}, self.limits)
        self.assertIsNone(output)
        self.assertIsNotNone(error)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires the Linux allocation boundary")
    def test_linux_allocation_boundary_and_recovery(self):
        """Reject an unguarded allocation and render successfully afterward."""
        pool = SandboxPool("prompt test", lambda: 1, lambda: 5, partial(worker.initialize_worker, 32 * 1024 * 1024), start_method="spawn")
        try:
            output, error = pool.submit(worker.render_in_worker, "{{ 'A'.ljust(1073741824) }}", {}, self.limits)
            self.assertIsNone(output)
            self.assertIsNotNone(error)
            self.assertEqual(pool.submit(worker.render_in_worker, "Hello", {}, self.limits), ("Hello", None))
        finally:
            pool.shutdown()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Requires the Linux allocation boundary")
    def test_linux_timeout_and_replacement(self):
        """Kill excessive execution and recover with a replacement worker."""
        pool = SandboxPool("prompt test", lambda: 1, lambda: 0.1, partial(worker.initialize_worker, 32 * 1024 * 1024), start_method="spawn")
        try:
            with self.assertRaises(SandboxTimeout):
                pool.submit(worker.render_in_worker, "{% for a in range(100000) %}{% for b in range(100000) %}{% endfor %}{% endfor %}", {}, self.limits)
            self.assertEqual(pool.submit(worker.render_in_worker, "Hello", {}, self.limits), ("Hello", None))
        finally:
            pool.shutdown()
