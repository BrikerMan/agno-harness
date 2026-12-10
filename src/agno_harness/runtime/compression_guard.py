"""Token counting, model limit inspection, and overflow truncation helpers for compression."""

from __future__ import annotations

import contextlib
import copy
import json
import logging
from collections.abc import Iterator
from typing import Any

from agno.models.base import Model
from agno.models.message import Message

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_MAX_TOKENS = 20480
_MODEL_OUTPUT_LIMIT_ATTRS = ("max_completion_tokens", "max_tokens", "max_output_tokens")
_MODEL_CONTEXT_WINDOW_ATTRS = ("context_window", "max_context_tokens", "max_input_tokens")

# Lazy cache for tiktoken encoding
_ENCODINGS: dict[str, Any] = {}


def get_tiktoken_encoding(encoding_name: str = "cl100k_base") -> Any:
    """Retrieve or lazily initialize a tiktoken encoding instance."""
    if encoding_name in _ENCODINGS:
        return _ENCODINGS[encoding_name]
    try:
        import tiktoken

        enc = tiktoken.get_encoding(encoding_name)
        _ENCODINGS[encoding_name] = enc
        return enc
    except Exception as exc:
        logger.debug("Failed to initialize tiktoken encoding %s: %s", encoding_name, exc)
        return None


def count_string_tokens(text: str | None, encoding: Any = None) -> int:
    """Count tokens in text with tiktoken, falling back to 4 chars per token."""
    if not text:
        return 0
    if encoding is not None:
        try:
            return len(encoding.encode(str(text)))
        except Exception:
            pass
    return max(1, len(str(text)) // 4)


def count_messages_tokens(
    messages: list[Message] | None,
    encoding_name: str = "cl100k_base",
) -> int:
    """Accurately count total tokens across a list of Messages."""
    if not messages:
        return 0
    encoding = get_tiktoken_encoding(encoding_name)
    total_tokens = 3  # every reply is primed with <|im_start|>assistant<|im_sep|>
    for msg in messages:
        total_tokens += 4  # message overhead: <|im_start|>{role}\n{content}<|im_end|>\n
        if msg.role:
            total_tokens += count_string_tokens(msg.role, encoding)
        if msg.content:
            total_tokens += count_string_tokens(str(msg.content), encoding)
        if msg.name:
            total_tokens += count_string_tokens(msg.name, encoding)
        if msg.tool_call_id:
            total_tokens += count_string_tokens(msg.tool_call_id, encoding)
        if msg.tool_calls:
            for tc in msg.tool_calls:
                fn = tc.get("function", {}) if isinstance(tc, dict) else getattr(tc, "function", {})
                fn_name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")
                fn_args = (
                    fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", "")
                )
                total_tokens += count_string_tokens(str(fn_name), encoding)
                total_tokens += count_string_tokens(str(fn_args), encoding)
    return total_tokens


def count_tools_tokens(
    tools: list[Any] | None,
    encoding_name: str = "cl100k_base",
) -> int:
    """Count token overhead of tool schema definitions sent to the model."""
    if not tools:
        return 0
    encoding = get_tiktoken_encoding(encoding_name)
    total_tokens = 0
    for t in tools:
        if isinstance(t, dict):
            total_tokens += count_string_tokens(json.dumps(t, ensure_ascii=False), encoding)
        elif hasattr(t, "to_dict") and callable(t.to_dict):
            try:
                total_tokens += count_string_tokens(
                    json.dumps(t.to_dict(), ensure_ascii=False), encoding
                )
            except Exception:
                total_tokens += count_string_tokens(str(t), encoding)
        elif hasattr(t, "__dict__"):
            total_tokens += count_string_tokens(str(t.__dict__), encoding)
        else:
            total_tokens += count_string_tokens(str(t), encoding)
    return total_tokens


def _positive_int(value: Any) -> int | None:
    """Return ``value`` when it is a strictly positive int (excluding bool), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _read_model_max_output_tokens(model: Any) -> int | None:
    """Read configured max output tokens directly from an Agno Model or stub."""
    if model is None:
        return None
    for attr in _MODEL_OUTPUT_LIMIT_ATTRS:
        val = _positive_int(getattr(model, attr, None))
        if val is not None:
            return val
    req_params = getattr(model, "request_params", None)
    if isinstance(req_params, dict):
        for attr in _MODEL_OUTPUT_LIMIT_ATTRS:
            val = _positive_int(req_params.get(attr))
            if val is not None:
                return val
    return None


def _read_model_context_window(model: Any) -> int | None:
    """Read advertised context window directly from an Agno Model or stub."""
    if model is None:
        return None
    for attr in _MODEL_CONTEXT_WINDOW_ATTRS:
        val = _positive_int(getattr(model, attr, None))
        if val is not None:
            return val
    return None


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


def _apply_output_cap(target: Any, target_max_tokens: int) -> None:
    capped_any = False
    for attr in _MODEL_OUTPUT_LIMIT_ATTRS:
        if not hasattr(target, attr):
            continue
        cur = _positive_int(getattr(target, attr, None))
        if cur is not None:
            capped_any = True
            if cur > target_max_tokens:
                setattr(target, attr, target_max_tokens)
    if not capped_any and hasattr(target, "max_tokens"):
        target.max_tokens = target_max_tokens
    req_params = getattr(target, "request_params", None)
    if isinstance(req_params, dict):
        req_copy = dict(req_params)
        req_changed = False
        for attr in _MODEL_OUTPUT_LIMIT_ATTRS:
            cur = _positive_int(req_copy.get(attr))
            if cur is not None and cur > target_max_tokens:
                req_copy[attr] = target_max_tokens
                req_changed = True
        if req_changed:
            target.request_params = req_copy


@contextlib.contextmanager
def _scoped_checkpoint_model(model_instance: Any, target_max_tokens: int | None) -> Iterator[Any]:
    """Yield a model view capped at ``target_max_tokens`` without mutating the shared model."""
    cap = _positive_int(target_max_tokens)
    if model_instance is None or cap is None:
        yield model_instance
        return
    model_cap = _read_model_max_output_tokens(model_instance)
    if model_cap is not None and model_cap <= cap:
        yield model_instance
        return

    if isinstance(model_instance, Model):
        copied = copy.copy(model_instance)
        _apply_output_cap(copied, cap)
        yield copied
        return

    # Duck-typed stub (non-Model): cap existing attributes temporarily and restore in finally.
    saved_attrs: dict[str, Any] = {}
    has_req_params = isinstance(getattr(model_instance, "request_params", None), dict)
    saved_req_params = dict(model_instance.request_params) if has_req_params else None
    for attr in _MODEL_OUTPUT_LIMIT_ATTRS:
        if hasattr(model_instance, attr):
            saved_attrs[attr] = getattr(model_instance, attr)
    try:
        _apply_output_cap(model_instance, cap)
        yield model_instance
    finally:
        for attr, old_val in saved_attrs.items():
            setattr(model_instance, attr, old_val)
        if has_req_params:
            model_instance.request_params = saved_req_params


def truncate_text_to_tokens(
    text: str,
    max_tokens: int,
    encoding_name: str = "cl100k_base",
) -> str:
    """Truncate text to fit within ``max_tokens`` using head+tail preservation."""
    if not text or max_tokens <= 0:
        return ""

    encoding = get_tiktoken_encoding(encoding_name)
    if encoding is None:
        max_chars = max_tokens * 4
        if len(text) <= max_chars:
            return text
        notice = (
            f"\n\n... [Tool output truncated due to context window limit: "
            f"{len(text):,} chars -> ~{max_chars:,} chars. "
            f"Read specific sections or filter output if more detail is needed.] ...\n\n"
        )
        if max_chars <= len(notice) + 8:
            return text[:max_chars]
        available = max_chars - len(notice)
        head_len = int(available * 0.7)
        tail_len = available - head_len
        return text[:head_len] + notice + (text[-tail_len:] if tail_len > 0 else "")

    tokens = encoding.encode(text)
    orig_tokens = len(tokens)
    if orig_tokens <= max_tokens:
        return text

    notice = (
        f"\n\n... [Tool output truncated due to context window limit: "
        f"{orig_tokens:,} -> ~{max_tokens:,} tokens ({len(text):,} chars). "
        f"Read specific sections or filter output if more detail is needed.] ...\n\n"
    )
    notice_tokens = encoding.encode(notice)
    if max_tokens <= len(notice_tokens) + 4:
        return encoding.decode(tokens[:max_tokens])

    available = max_tokens - len(notice_tokens)
    head_budget = int(available * 0.7)
    tail_budget = available - head_budget
    head_str = ""
    tail_str = ""

    for _ in range(3):
        head_str = encoding.decode(tokens[:head_budget]) if head_budget > 0 else ""
        tail_str = encoding.decode(tokens[-tail_budget:]) if tail_budget > 0 else ""
        result = head_str + notice + tail_str
        actual_len = len(encoding.encode(result))
        if actual_len <= max_tokens:
            return result
        overshoot = actual_len - max_tokens
        if head_budget >= overshoot:
            head_budget -= overshoot
        elif tail_budget >= overshoot:
            tail_budget -= overshoot
        else:
            break

    result_tokens = encoding.encode(head_str + notice + tail_str)
    return encoding.decode(result_tokens[:max_tokens])


def guard_overflow_tool_results(
    messages: list[Message],
    max_messages_tokens: int,
    encoding_name: str = "cl100k_base",
    min_retained_tool_tokens: int = 256,
) -> dict[str, int]:
    """Truncate overflowing ``role='tool'`` messages in-place tail-first to fit ``max_messages_tokens``.

    Only mutates messages when total message tokens already exceed ``max_messages_tokens``.
    Truncates newest/tail tool outputs first so older KV-cache prefix stays untouched.
    """
    before = count_messages_tokens(messages, encoding_name)
    if before <= max_messages_tokens:
        return {
            "truncated_count": 0,
            "tokens_before": before,
            "tokens_after": before,
            "tokens_trimmed": 0,
        }

    excess = before - max_messages_tokens
    encoding = get_tiktoken_encoding(encoding_name)
    truncated_indices: set[int] = set()
    first_floor = min(min_retained_tool_tokens, max(32, max_messages_tokens // 8))
    floors = [first_floor] if first_floor <= 32 else [first_floor, 32]

    for floor in floors:
        if excess <= 0:
            break
        for idx in range(len(messages) - 1, -1, -1):
            if excess <= 0:
                break
            msg = messages[idx]
            if msg.role != "tool" or not msg.content:
                continue
            text = _content_to_text(msg.content)
            cur_tokens = count_string_tokens(text, encoding)
            if cur_tokens <= floor:
                continue
            target = max(floor, cur_tokens - excess)
            truncated = truncate_text_to_tokens(text, target, encoding_name)
            new_tokens = count_string_tokens(truncated, encoding)
            if new_tokens < cur_tokens:
                msg.content = truncated
                excess -= cur_tokens - new_tokens
                truncated_indices.add(idx)

    after = count_messages_tokens(messages, encoding_name)
    return {
        "truncated_count": len(truncated_indices),
        "tokens_before": before,
        "tokens_after": after,
        "tokens_trimmed": max(0, before - after),
    }


__all__ = [
    "DEFAULT_CHECKPOINT_MAX_TOKENS",
    "_positive_int",
    "_read_model_context_window",
    "_read_model_max_output_tokens",
    "_scoped_checkpoint_model",
    "count_messages_tokens",
    "count_string_tokens",
    "count_tools_tokens",
    "get_tiktoken_encoding",
    "guard_overflow_tool_results",
    "truncate_text_to_tokens",
]
