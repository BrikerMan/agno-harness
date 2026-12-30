"""Tool filters — drop or rewrite tool-call events on their way to the client.

A filter is any callable ``(BaseEvent) -> BaseEvent | None``: return ``None`` to
drop the event, return an event to keep it (possibly rewritten). Filters chain in
registration order and the chain stops at the first drop.

The classes here are just convenient stateful callables; plain functions and
lambdas register the same way.

The reason filters need state at all: only ``TOOL_CALL_START`` carries the tool
name. ``ARGS``/``END``/``RESULT`` carry nothing but ``tool_call_id``, so a filter
that targets a tool by name has to learn the id-to-name mapping as it goes.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

from ag_ui.core import BaseEvent, EventType


class _ToolNameTracker:
    """Learns ``tool_call_id -> tool_name`` from whichever event carries both."""

    def __init__(self) -> None:
        self._by_call_id: dict[str, str] = {}

    def resolve(self, event: BaseEvent) -> str | None:
        name = _attr(event, "tool_call_name", "toolCallName")
        call_id = _attr(event, "tool_call_id", "toolCallId")
        if name and call_id:
            self._by_call_id[call_id] = name
        if name:
            return name
        if call_id:
            return self._by_call_id.get(call_id)
        return None


class HideToolFilter(_ToolNameTracker):
    """Hide every event belonging to the named tools.

    Covers the whole lifecycle — ``START``, ``ARGS``, ``END``, ``RESULT``.

    Use it for tools the user should not see: a ``load_skill`` that injects an
    internal prompt, a bookkeeping call, a retrieval step you would rather
    present as part of the answer.

    The empty parent text message Agno creates to host a tool call is *not* this
    filter's problem — the sequencer discards empty messages on its own.
    """

    def __init__(self, tool_names: Iterable[str]) -> None:
        super().__init__()
        self.tool_names: set[str] = set(tool_names or ())

    def __call__(self, event: BaseEvent) -> BaseEvent | None:
        name = self.resolve(event)
        if name and name in self.tool_names:
            return None
        return event


class TransformResultFilter(_ToolNameTracker):
    """Rewrite the ``TOOL_CALL_RESULT`` content of one tool.

    Use it to redact secrets, trim a verbose payload down to what the UI needs,
    or swap a raw dump for a friendlier summary.
    """

    def __init__(self, tool_name: str, transform: Callable[[str], str]) -> None:
        super().__init__()
        self.tool_name = tool_name
        self.transform = transform

    def __call__(self, event: BaseEvent) -> BaseEvent | None:
        name = self.resolve(event)
        if getattr(event, "type", None) is not EventType.TOOL_CALL_RESULT:
            return event
        if name != self.tool_name:
            return event
        content = getattr(event, "content", "") or ""
        return event.model_copy(update={"content": self.transform(content)})


class RedactFilter(_ToolNameTracker):
    """Replace occurrences of secret strings and optional regex patterns in events.

    By default redacts ``TOOL_CALL_ARGS`` and ``TOOL_CALL_RESULT`` events using
    literal ``secrets``. Pass ``patterns`` for regex matching and opt in to
    ``include_text_events``, ``include_reasoning_events``, and/or
    ``include_custom_events`` to cover additional AG-UI event types.

    Note: ``include_text_events`` and ``include_reasoning_events`` operate per
    streamed delta chunk, so they cannot catch secrets split across chunk
    boundaries and do not replace pre-LLM redaction (such as toolkit-layer
    ``SecretRedactor``).

    Empty and very short literal values are ignored so a stray ``""`` cannot
    blank the stream.
    """

    _MIN_SECRET_LEN = 4

    def __init__(
        self,
        secrets: Iterable[str] = (),
        placeholder: str = "[redacted]",
        patterns: Iterable[str | re.Pattern[str]] = (),
        include_text_events: bool = False,
        include_reasoning_events: bool = False,
        include_custom_events: bool = False,
    ) -> None:
        super().__init__()
        if isinstance(secrets, (str, bytes)):
            raise TypeError("secrets must be an iterable of strings, not a bare str or bytes.")
        if isinstance(patterns, (str, bytes)):
            raise TypeError(
                "patterns must be an iterable of regex patterns, not a bare str or bytes."
            )
        self.secrets = sorted(
            (s for s in (secrets or ()) if s and len(s) >= self._MIN_SECRET_LEN),
            key=len,
            reverse=True,
        )
        self.placeholder = placeholder
        self.patterns: list[re.Pattern[str]] = [
            p if isinstance(p, re.Pattern) else re.compile(p) for p in (patterns or ())
        ]
        self.include_text_events = bool(include_text_events)
        self.include_reasoning_events = bool(include_reasoning_events)
        self.include_custom_events = bool(include_custom_events)

    def _redact_str(self, text: str) -> str:
        redacted = text
        placeholder = self.placeholder
        for secret in self.secrets:
            redacted = redacted.replace(secret, placeholder)
        for pattern in self.patterns:
            redacted = pattern.sub(lambda _m: placeholder, redacted)
        return redacted

    def _redact_value(self, obj: Any, _seen: set[int] | None = None) -> tuple[Any, bool]:
        if isinstance(obj, str):
            redacted = self._redact_str(obj)
            return redacted, redacted != obj
        if not isinstance(obj, (dict, list, tuple)):
            return obj, False
        seen = set() if _seen is None else _seen
        obj_id = id(obj)
        if obj_id in seen:
            return obj, False
        seen.add(obj_id)
        try:
            if isinstance(obj, dict):
                changed = False
                new_dict: dict[Any, Any] = {}
                for k, v in obj.items():
                    new_k, k_changed = self._redact_value(k, seen)
                    new_v, v_changed = self._redact_value(v, seen)
                    if k_changed or v_changed:
                        changed = True
                    new_dict[new_k] = new_v
                return (new_dict, True) if changed else (obj, False)
            if isinstance(obj, list):
                changed = False
                new_list: list[Any] = []
                for item in obj:
                    new_item, item_changed = self._redact_value(item, seen)
                    if item_changed:
                        changed = True
                    new_list.append(new_item)
                return (new_list, True) if changed else (obj, False)
            changed = False
            new_items: list[Any] = []
            for item in obj:
                new_item, item_changed = self._redact_value(item, seen)
                if item_changed:
                    changed = True
                new_items.append(new_item)
            return (tuple(new_items), True) if changed else (obj, False)
        finally:
            seen.discard(obj_id)

    def __call__(self, event: BaseEvent) -> BaseEvent | None:
        if not self.secrets and not self.patterns:
            return event
        etype = getattr(event, "type", None)

        if etype is EventType.CUSTOM:
            if not self.include_custom_events:
                return event
            value = getattr(event, "value", None)
            redacted_value, changed = self._redact_value(value)
            if not changed:
                return event
            return event.model_copy(update={"value": redacted_value})

        field: str | None = None
        if (
            etype is EventType.TOOL_CALL_ARGS
            or (etype is EventType.TEXT_MESSAGE_CONTENT and self.include_text_events)
            or (etype is EventType.REASONING_MESSAGE_CONTENT and self.include_reasoning_events)
        ):
            field = "delta"
        elif etype is EventType.TOOL_CALL_RESULT:
            field = "content"

        if field is None:
            return event
        value = getattr(event, field, "") or ""
        redacted = self._redact_str(value)
        if redacted == value:
            return event
        return event.model_copy(update={field: redacted})


def _attr(event: Any, *names: str) -> str | None:
    for name in names:
        value = getattr(event, name, None)
        if value:
            return str(value)
    return None


def collect_hidden_tool_names(filters: Iterable[Any]) -> set[str]:
    """Union of the tool names every :class:`HideToolFilter` in a chain hides.

    Replay uses this so a tool hidden while streaming stays hidden in history.
    """
    names: set[str] = set()
    for f in filters:
        if isinstance(f, HideToolFilter):
            names |= set(f.tool_names)
    return names


__all__ = [
    "HideToolFilter",
    "RedactFilter",
    "TransformResultFilter",
    "collect_hidden_tool_names",
]
