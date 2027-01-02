# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/plugins/plugins/safe_html_sanitizer/test_safe_html_sanitizer.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for SafeHTMLSanitizerPlugin.
"""

# Third-Party
from cpex.framework import (
    GlobalContext,
    PluginConfig,
    PluginContext,
    ResourceHookType,
    ResourcePostFetchPayload,
)
import pytest

# First-Party
from mcpgateway.common.models import ResourceContent
from plugins.safe_html_sanitizer.safe_html_sanitizer import _Sanitizer, SafeHTMLConfig, SafeHTMLSanitizerPlugin


def _make_plugin() -> SafeHTMLSanitizerPlugin:
    return SafeHTMLSanitizerPlugin(
        PluginConfig(
            name="safe_html_sanitizer",
            kind="plugins.safe_html_sanitizer.safe_html_sanitizer.SafeHTMLSanitizerPlugin",
            hooks=[ResourceHookType.RESOURCE_POST_FETCH],
        )
    )


def _make_payload(text: str) -> ResourcePostFetchPayload:
    content = ResourceContent(type="resource", id="1", uri="https://example.com/page.html", mime_type="text/html", text=text)
    return ResourcePostFetchPayload(uri=content.uri, content=content)


@pytest.mark.parametrize(
    ("html_in", "expected"),
    [
        ('<p>before</p><meta charset="utf-8"><p>after</p>', "<p>before</p><p>after</p>"),
        ('<p>before</p><link rel="stylesheet" href="a.css"><p>after</p>', "<p>before</p><p>after</p>"),
        ('<p>before</p><embed src="x"><p>after</p>', "<p>before</p><p>after</p>"),
        ("<p>before</p><iframe /><p>after</p>", "<p>before</p><p>after</p>"),
        ('<p>before</p><embed src="x" /><p>after</p>', "<p>before</p><p>after</p>"),
        ("<p>before</p><script /><p>after</p>", "<p>before</p><p>after</p>"),
        ("<p>before</p><object /><p>after</p>", "<p>before</p><p>after</p>"),
        ("<p>before</p><style /><p>after</p>", "<p>before</p><p>after</p>"),
    ],
)
def test_void_and_self_closing_dangerous_tags_preserve_following_content(html_in: str, expected: str) -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed(html_in)
    sanitizer.close()
    assert sanitizer.get_html() == expected
    assert sanitizer.skip_stack == []


def test_paired_dangerous_tags_still_strip_inner_content() -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed('<p>before</p><script>alert(1)</script><style>body{color:red}</style><iframe src="x">fallback</iframe><p>after</p>')
    sanitizer.close()
    assert sanitizer.get_html() == "<p>before</p><p>after</p>"
    assert sanitizer.skip_stack == []


def test_overlapping_dangerous_end_tag_unwinds_skip_stack() -> None:
    # Drive handlers directly to cover the unwinding logic independently of HTMLParser mode.
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed("<p>before</p>")
    sanitizer.handle_starttag("object", [])
    sanitizer.handle_starttag("iframe", [("src", "y")])
    sanitizer.handle_endtag("object")
    sanitizer.feed("<p>after</p>")
    sanitizer.close()
    assert sanitizer.get_html() == "<p>before</p><p>after</p>"
    assert sanitizer.skip_stack == []


def test_overlapping_dangerous_end_tag_via_feed() -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed('<p>before</p><object><iframe src="y"></object><p>after</p>')
    sanitizer.close()
    assert sanitizer.get_html() == "<p>before</p><p>after</p>"
    assert sanitizer.skip_stack == []


def test_top_level_script_preserves_cdata_mode() -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed('<p>a</p><script>var s = "<!--";</script><p>b</p>')
    sanitizer.close()
    assert sanitizer.get_html() == "<p>a</p><p>b</p>"
    assert sanitizer.skip_stack == []


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (['<p>a</p><object><script>var s = "<!--";</script></object><p>b</p>'], "<p>a</p><p>b</p>"),
        (["<p>a</p><object><style>/* <!-- */</style></object><p>b</p>"], "<p>a</p><p>b</p>"),
        (["<p>a</p><object><script>", 'var s = "<!--";</script></object><p>b</p>'], "<p>a</p><p>b</p>"),
        (['<p>a</p><object><script>var s = "</object><img src=x onerror=alert(1)>";</script></object><p>b</p>'], "<p>a</p><p>b</p>"),
        (['<p>before</p><object><iframe src="y"></object><p>after</p>'], "<p>before</p><p>after</p>"),
    ],
)
def test_nested_dangerous_cdata_elements_through_feed(chunks: list[str], expected: str) -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    for chunk in chunks:
        sanitizer.feed(chunk)
    sanitizer.close()
    assert sanitizer.get_html() == expected
    assert sanitizer.skip_stack == []


def test_self_closing_dangerous_tag_inside_object_does_not_corrupt_stack() -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed("<p>before</p><object><iframe /></object><p>after</p>")
    sanitizer.close()
    assert sanitizer.get_html() == "<p>before</p><p>after</p>"
    assert sanitizer.skip_stack == []


def test_unmatched_closing_dangerous_tag_does_not_unwind_outer_tag() -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed('<meta charset="utf-8"><p>a</p></meta><p>b</p>')
    sanitizer.close()
    assert sanitizer.get_html() == "<p>a</p><p>b</p>"
    assert sanitizer.skip_stack == []


@pytest.mark.parametrize(
    ("html_in", "expected"),
    [
        ("<pre><pr/></pre>", "<pre></pre>"),
        ("<pre><unknown/></pre>", "<pre></pre>"),
        ("<p>a<br/>b</p>", "<p>a<br />b</p>"),
    ],
)
def test_handle_startendtag_rewrites_only_emitted_tag(html_in: str, expected: str) -> None:
    sanitizer = _Sanitizer(SafeHTMLConfig())
    sanitizer.feed(html_in)
    sanitizer.close()
    assert sanitizer.get_html() == expected


@pytest.mark.asyncio
async def test_resource_post_fetch_preserves_content_after_meta_and_flushes_trailing_entity() -> None:
    plugin = _make_plugin()
    ctx = PluginContext(global_context=GlobalContext(request_id="r1"))

    meta_result = await plugin.resource_post_fetch(_make_payload('<html><head><meta charset="utf-8"><link rel="stylesheet" href="s.css"></head><body><p>hello</p></body></html>'), ctx)
    assert meta_result.modified_payload is not None
    assert meta_result.modified_payload.content.text == "<p>hello</p>"

    entity_result = await plugin.resource_post_fetch(_make_payload("<p>abc &am"), ctx)
    assert entity_result.modified_payload is not None
    assert entity_result.modified_payload.content.text == "<p>abc &amp;am"
