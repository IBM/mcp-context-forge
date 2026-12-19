# -*- coding: utf-8 -*-
"""Location: ./mcpgateway/utils/prompt_render_worker.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Render untrusted prompt templates inside an allocation-limited worker.
"""

# Standard
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import wraps
import inspect
from operator import index
import re
from string import Formatter
import sys
from typing import Any, Callable

# Third-Party
from jinja2 import pass_context, select_autoescape, Template
from jinja2.exceptions import SecurityError
from jinja2.filters import make_attrgetter
from jinja2.runtime import Context
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import escape


class PromptRenderLimitError(SecurityError):
    """Reject a template operation that exceeds a resource limit."""


@dataclass(frozen=True)
class RenderLimits:
    """Carry trusted byte and cache limits into the worker."""

    output: int
    intermediate: int
    source: int
    arguments: int
    cache_entries: int


_CACHE: OrderedDict[tuple[str, RenderLimits], Template] = OrderedDict()
_PERCENT_FIELD = re.compile(r"%(?:\((?P<key>[^)]+)\))?[-+#0 ]*(?P<width>\*|\d+)?(?:\.(?P<precision>\*|\d+))?(?P<kind>[diouxXeEfFgGcrsa%])")


def allocation_boundary_available() -> bool:
    """Report whether the Linux allocation boundary is supported.

    Returns:
        True on Linux, including Linux containers.
    """
    return sys.platform.startswith("linux")


def initialize_worker(headroom_bytes: int) -> None:
    """Install the Linux allocation ceiling before accepting templates.

    Args:
        headroom_bytes: Additional address space above the startup mappings.

    Raises:
        RuntimeError: If the allocation boundary cannot be installed.
    """
    if not allocation_boundary_available() or headroom_bytes <= 0:
        raise RuntimeError("Prompt rendering requires a Linux allocation boundary")
    # Standard
    import os
    import resource

    with open("/proc/self/statm", encoding="ascii") as statm:
        baseline = int(statm.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
    ceiling = baseline + headroom_bytes
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        ceiling = min(ceiling, hard)
    if ceiling <= baseline:
        raise RuntimeError("Prompt worker has no allocation headroom")
    resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
    if resource.getrlimit(resource.RLIMIT_AS) != (ceiling, ceiling):
        raise RuntimeError("Prompt worker allocation limit is unavailable")


def _check_size(size: int, limit: int) -> None:
    """Reject a predicted allocation above the byte limit.

    Args:
        size: Predicted allocation size.
        limit: Maximum permitted byte count.
    """
    if size > limit:
        raise PromptRenderLimitError("Prompt rendering exceeds the byte limit")


def _text_size(value: Any, limit: int) -> int:
    """Measure bounded text in UTF-8 bytes.

    Args:
        value: Text or a value with a text representation.
        limit: Maximum permitted byte count.

    Returns:
        UTF-8 byte count.
    """
    value = str(value)
    _check_size(len(value), limit)
    size = len(value.encode("utf-8"))
    _check_size(size, limit)
    return size


def _escaped_size(value: Any, limit: int) -> int:
    """Predict HTML escaping bytes before creating the escaped text.

    Args:
        value: A value that Jinja will escape.
        limit: Maximum permitted byte count.

    Returns:
        Predicted UTF-8 bytes after escaping.
    """
    size = _text_size(value, limit)
    if not hasattr(value, "__html__"):
        text = str(value)
        for character, extra in (("&", 4), ("<", 3), (">", 3), ("'", 4), ('"', 4)):
            size += text.count(character) * extra
        _check_size(size, limit)
    return size


def validate_inputs(template: str, arguments: dict[str, str], limits: RenderLimits) -> None:
    """Check source and aggregate arguments before compilation or IPC.

    Args:
        template: Template source.
        arguments: Caller-supplied string arguments.
        limits: Trusted rendering limits.

    Raises:
        PromptRenderLimitError: If a limit or argument type is invalid.
    """
    if min(limits.output, limits.intermediate, limits.source, limits.arguments, limits.cache_entries) <= 0:
        raise PromptRenderLimitError("Prompt rendering limits must be positive")
    _text_size(template, limits.source)
    size = 0
    for key, value in arguments.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise PromptRenderLimitError("Prompt arguments must contain strings")
        size += _text_size(key, limits.arguments) + _text_size(value, limits.arguments)
        _check_size(size, limits.arguments)


def _collect(chunks: Any, limit: int) -> str:
    """Collect output after checking each chunk and cumulative bytes.

    Args:
        chunks: An iterable of text chunks.
        limit: Maximum permitted UTF-8 bytes.

    Returns:
        Bounded text.
    """
    parts: list[str] = []
    size = 0
    for chunk in chunks:
        size += _text_size(chunk, limit)
        _check_size(size, limit)
        _check_size((len(parts) + 1) * 8, max(limit, 1024))
        parts.append(str(chunk))
    return "".join(parts)


def _format_percent(value: str, arguments: Any, limit: int) -> str:
    """Check printf widths and precision before formatting each field.

    Args:
        value: A printf format string.
        arguments: Positional or mapping arguments.
        limit: Maximum intermediate bytes.

    Returns:
        Bounded formatted text.
    """
    positional = iter(arguments if isinstance(arguments, tuple) else (arguments,))

    def chunks() -> Iterator[str]:
        """Produce one checked printf field at a time."""
        offset = 0
        for match in _PERCENT_FIELD.finditer(value):
            literal = value[offset : match.start()]
            if "%" in literal:
                raise ValueError("Invalid prompt format")
            yield literal
            field_args = []
            dimensions = {}
            for name in ("width", "precision"):
                number = match.group(name)
                if number is not None:
                    number = index(next(positional)) if number == "*" else int(number)
                    _check_size(abs(number), limit)
                    dimensions[name] = number
                    if match.group(name) == "*":
                        field_args.append(number)
            if match.group("kind") == "%":
                yield match.group() % ()
            elif match.group("key") is not None:
                item = arguments[match.group("key")]
                _text_size(item, limit)
                _check_size(max(abs(dimensions.get("width", 0)), max(dimensions.get("precision", 6), 0) + _text_size(item, limit) + 32), limit)
                yield match.group() % {match.group("key"): item}
            else:
                item = next(positional)
                _text_size(item, limit)
                _check_size(max(abs(dimensions.get("width", 0)), max(dimensions.get("precision", 6), 0) + _text_size(item, limit) + 32), limit)
                field_args.append(item)
                yield match.group() % tuple(field_args)
            offset = match.end()
        if "%" in value[offset:]:
            raise ValueError("Invalid prompt format")
        yield value[offset:]

    return _collect(chunks(), limit)


def _format_braces(value: str, args: tuple[Any, ...], kwargs: dict[str, Any], limit: int, depth: int = 0) -> str:
    """Format bounded fields without attribute traversal.

    Args:
        value: A brace format string.
        args: Positional values.
        kwargs: Named values.
        limit: Maximum intermediate bytes.
        depth: Current nested specification depth.

    Returns:
        Bounded formatted text.
    """
    if depth > 2:
        raise PromptRenderLimitError("Prompt format nesting exceeds the limit")
    formatter = Formatter()

    def chunks() -> Iterator[str]:
        """Produce one checked brace field at a time."""
        automatic = 0
        for literal, field, spec, conversion in formatter.parse(value):
            yield literal
            if field is None:
                continue
            if "." in field or "[" in field:
                raise SecurityError("Prompt formatting rejects attribute access")
            if field == "":
                field = str(automatic)
                automatic += 1
            item = args[int(field)] if field.isdecimal() else kwargs[field]
            if conversion:
                item = formatter.convert_field(item, conversion)
            spec = spec or ""
            spec = _format_braces(spec, args, kwargs, limit, depth + 1) if "{" in spec else spec
            _check_size(len(spec), 128)
            for number in re.findall(r"\d+", spec):
                _check_size(int(number), limit)
            item_size = _text_size(item, limit)
            widths = [int(number) for number in re.findall(r"\d+", spec)]
            fill_size = len(spec[0].encode("utf-8")) if len(spec) > 1 and spec[1] in "<>=^" else 1
            if widths:
                _check_size(max(widths) * fill_size + item_size, limit)
            yield formatter.format_field(item, spec)

    return _collect(chunks(), limit)


class GuardedEnvironment(SandboxedEnvironment):
    """Check amplifying operations before Jinja evaluates them."""

    intercepted_binops = frozenset({"*", "+", "%", "**"})

    def __init__(self, limit: int, output_limit: int | None = None) -> None:
        """Install guards before compiling any template.

        Args:
            limit: Maximum intermediate bytes.
            output_limit: Maximum expression output bytes, or the intermediate limit.
        """
        super().__init__(autoescape=select_autoescape(["html", "xml"]), trim_blocks=True, lstrip_blocks=True, finalize=self._finalize)
        self.limit = limit
        self.output_limit = limit if output_limit is None else min(limit, output_limit)
        for name in ("center", "indent", "join", "replace", "wordwrap", "truncate", "format"):
            self.filters[name] = self._guard_filter(name, self.filters[name])

    @pass_context
    def _finalize(self, context: Context, value: Any) -> Any:
        """Check expression text before Jinja creates escaped output.

        Args:
            context: Current Jinja context.
            value: Final expression value.

        Returns:
            The unchanged expression value.
        """
        if context.eval_ctx.autoescape:
            _escaped_size(value, self.output_limit)
        else:
            _text_size(value, self.output_limit)
        return value

    def _guard_filter(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap an amplifying filter with allocation checks.

        Args:
            name: Filter name.
            original: Original Jinja filter.

        Returns:
            A context-dependent filter that cannot be constant-folded.
        """
        signature = inspect.signature(original)
        pass_arg = getattr(getattr(original, "jinja_pass_arg", None), "name", None)

        @pass_context
        @wraps(original)
        def guarded(context: Context, value: Any, *args: Any, **kwargs: Any) -> Any:
            """Check filter arguments before invoking the original filter."""
            prefix = {"eval_context": context.eval_ctx, "environment": self, "context": context}.get(pass_arg or "")
            actual = (value, *args) if prefix is None else (prefix, value, *args)
            bound = signature.bind(*actual, **kwargs)
            bound.apply_defaults()
            values = bound.arguments
            if name == "format":
                if args and kwargs:
                    raise ValueError("Prompt format rejects mixed arguments")
                return _format_percent(str(value), kwargs or args, self.limit)
            if name == "join":
                items = value
                attribute = values["attribute"]
                if attribute is not None:
                    items = map(make_attrgetter(self, attribute), items)
                separator = values["d"]
                separator_size = _escaped_size(separator, self.limit) if context.eval_ctx.autoescape else _text_size(separator, self.limit)
                checked: list[Any] = []
                size = 0
                for item in items:
                    size += _escaped_size(item, self.limit) if context.eval_ctx.autoescape else _text_size(item, self.limit)
                    if checked:
                        size += separator_size
                    _check_size(max(size, (len(checked) + 1) * 8), self.limit)
                    checked.append(item)
                return original(context.eval_ctx, checked, separator)
            text = str(value)
            size = _text_size(text, self.limit)
            if name == "center":
                _check_size(size + max(index(values["width"]) - len(text), 0), self.limit)
            elif name == "indent":
                width = values["width"]
                padding = _text_size(width, self.limit) if isinstance(width, str) else max(index(width), 0)
                _check_size(padding, self.limit)
                _check_size(size + padding * (len(text.splitlines()) + 1), self.limit)
            elif name == "replace":
                old, new = values["old"], values["new"]
                if context.eval_ctx.autoescape and (hasattr(old, "__html__") or hasattr(new, "__html__") and not hasattr(value, "__html__")):
                    _escaped_size(value, self.limit)
                    text = escape(value)
                else:
                    text = value
                if hasattr(text, "__html__"):
                    _escaped_size(new, self.limit)
                    new = escape(new)
                text, old, new = str(text), str(old), str(new)
                size = _text_size(text, self.limit)
                old_size, new_size = _text_size(old, self.limit), _text_size(new, self.limit)
                count = values["count"]
                count = text.count(old) if count is None or count < 0 else min(text.count(old), count)
                _check_size(size + count * max(new_size - old_size, 0), self.limit)
            elif name == "wordwrap":
                _check_size(abs(index(values["width"])), self.limit)
                separator = values["wrapstring"] if values["wrapstring"] is not None else self.newline_sequence
                _check_size(size + (len(text) + 1) * _text_size(separator, self.limit), self.limit)
            elif name == "truncate":
                _check_size(size + _text_size(values["end"], self.limit), self.limit)
            result = original(*actual, **kwargs)
            _text_size(result, self.limit)
            return result

        return guarded

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        """Check sequence expansion and numeric growth before evaluation.

        Args:
            context: Current Jinja context.
            operator: Binary operator.
            left: Left operand.
            right: Right operand.

        Returns:
            The bounded operation result.
        """
        if operator == "*":
            for sequence, count in ((left, right), (right, left)):
                if isinstance(sequence, (str, list, tuple)) and isinstance(count, int):
                    size = _text_size(sequence, self.limit) if isinstance(sequence, str) else len(sequence) * 8
                    _check_size(size * max(count, 0), self.limit)
            if isinstance(left, int) and isinstance(right, int):
                _check_size((left.bit_length() + right.bit_length()) // 8 + 1, self.limit)
        elif operator == "+" and isinstance(left, (str, list, tuple)):
            size = _text_size(left, self.limit) + _text_size(right, self.limit) if isinstance(left, str) else (len(left) + len(right)) * 8
            _check_size(size, self.limit)
        elif operator == "%" and isinstance(left, str):
            return _format_percent(left, right, self.limit)
        elif operator == "**" and isinstance(left, int) and isinstance(right, int):
            _check_size(max(left.bit_length(), 1) * max(right, 0) // 8 + 1, self.limit)
        return super().call_binop(context, operator, left, right)

    def getattr(self, obj: Any, attribute: str) -> Any:
        """Keep string formatting inside the allocation guards.

        Args:
            obj: Object whose attribute is requested.
            attribute: Requested attribute.

        Returns:
            The sandbox-approved attribute or bounded formatter.
        """
        value = super().getattr(obj, attribute)
        if isinstance(obj, str) and attribute == "format":
            return lambda *args, **kwargs: _format_braces(obj, args, kwargs, self.limit)
        if isinstance(obj, str) and attribute == "format_map":
            return lambda mapping: _format_braces(obj, (), mapping, self.limit)
        return value


def render_in_worker(template: str, arguments: dict[str, str], limits: RenderLimits) -> tuple[str | None, str | None]:
    """Compile and render a prompt within the installed worker boundary.

    Args:
        template: Prompt template source.
        arguments: Validated string arguments.
        limits: Trusted rendering limits.

    Returns:
        Bounded output or a small error description.
    """
    try:
        validate_inputs(template, arguments, limits)
        key = (template, limits)
        try:
            compiled = _CACHE.get(key)
            if compiled is None:
                compiled = GuardedEnvironment(limits.intermediate, limits.output).from_string(template)
                _CACHE[key] = compiled
            _CACHE.move_to_end(key)
            while len(_CACHE) > limits.cache_entries:
                _CACHE.popitem(last=False)
            return _collect(compiled.generate(**arguments), limits.output), None
        except (SecurityError, MemoryError, RecursionError, OverflowError):
            raise
        except Exception:
            return _format_braces(template, (), arguments, limits.output), None
    except (SecurityError, MemoryError, RecursionError, OverflowError):
        _CACHE.clear()
        return None, "Prompt rendering rejected a resource limit or unsafe operation"
    except Exception:
        return None, "Prompt template rendering failed"
