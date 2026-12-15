"""Tests for SmartCompressionManager overflow guard, dynamic model limits, and 20K checkpoint cap."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
from agno.models.message import Message
from agno.models.openai.like import OpenAILike
from agno.models.response import ModelResponse

from agno_harness import SmartCompressionManager
from agno_harness.runtime.compression import (
    DEFAULT_IN_CONTEXT_CHECKPOINT_PROMPT,
    count_messages_tokens,
    count_tools_tokens,
)


@dataclass
class _StubModel:
    id: str = "qwen4-35b"
    context_window: int | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    request_params: dict[str, Any] | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)
    reply_content: str = "# CONTEXT CHECKPOINT\nSummary."

    async def aresponse(
        self,
        messages: list[Message],
        response_format: Any = None,
        tools: Any = None,
        tool_choice: Any = None,
        tool_call_limit: Any = None,
        run_response: Any = None,
        send_media_to_model: bool = True,
        compression_manager: Any = None,
        result_store: Any = None,
        after_tool_results: Any = None,
    ) -> ModelResponse:
        self.calls.append(
            {
                "messages": [Message(role=m.role, content=m.content) for m in messages],
                "tokens": count_messages_tokens(messages),
                "max_tokens": self.max_tokens,
                "max_completion_tokens": self.max_completion_tokens,
            }
        )
        return ModelResponse(content=self.reply_content)


def _make_numbered_blob(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}_{i}" for i in range(count))


@pytest.mark.asyncio
async def test_normal_large_tool_result_untouched() -> None:
    """Tool outputs that stay within hard context budget must never be truncated."""
    model = _StubModel(context_window=32000, max_tokens=4096)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=20000,
        min_messages=4,
    )
    tool_text = _make_numbered_blob("item", 2000)
    messages = [
        Message(role="system", content="system instructions"),
        Message(role="user", content="check records"),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"function": {"name": "read", "arguments": "{}"}}],
        ),
        Message(role="tool", content=tool_text, tool_name="read"),
    ]

    should = await mgr.ashould_compress(messages, model=model)  # type: ignore[arg-type]
    assert should is False
    assert messages[3].content == tool_text
    assert mgr.stats.get("overflow_truncations", 0) == 0


@pytest.mark.asyncio
async def test_turn1_min_messages_overflow_guard() -> None:
    """Below min_messages (<4), a giant single tool result exceeding budget is trimmed in-place."""
    model = _StubModel(context_window=12000, max_tokens=4096)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=8000,
        min_messages=4,
        overflow_safety_margin_tokens=512,
    )
    giant = "HEAD_MARKER " + _make_numbered_blob("row", 6000) + " TAIL_MARKER"
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="read huge log"),
        Message(role="tool", content=giant, tool_name="read_file"),
    ]

    should = await mgr.ashould_compress(messages, model=model)  # type: ignore[arg-type]
    assert should is False

    hard_limit = 12000 - 4096 - 512
    assert count_messages_tokens(messages) <= hard_limit
    content = str(messages[2].content)
    assert "HEAD_MARKER" in content
    assert "TAIL_MARKER" in content
    assert "Tool output truncated due to context window limit" in content
    assert mgr.stats["overflow_truncations"] == 1


@pytest.mark.asyncio
async def test_near_threshold_giant_tool_pre_checkpoint_guard_preserves_kv_prefix() -> None:
    """Overflowing tail tool return is truncated before checkpointing; older KV prefix stays byte-identical."""
    model = _StubModel(context_window=60000, max_tokens=40960)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=10000,
        checkpoint_max_tokens=20480,
        overflow_safety_margin_tokens=2048,
        min_messages=4,
    )
    older_tool = "OLD_KV_PREFIX_OK " + _make_numbered_blob("hist", 1500)
    tail_giant = "TAIL_START " + _make_numbered_blob("huge", 30000) + " TAIL_END"
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="turn 1"),
        Message(role="assistant", content="call old"),
        Message(role="tool", content=older_tool, tool_name="old_tool"),
        Message(role="user", content="turn 2"),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"function": {"name": "big_tool", "arguments": "{}"}}],
        ),
        Message(role="tool", content=tail_giant, tool_name="big_tool"),
    ]

    assert await mgr.ashould_compress(messages, model=model) is True  # type: ignore[arg-type]
    await mgr.acompress(messages)

    assert len(model.calls) == 1
    call = model.calls[0]
    # Checkpoint call must use 20480 (20K), not 40960 and not 8K
    assert call["max_tokens"] == 20480
    # Shared model's max_tokens must remain untouched at 40960
    assert model.max_tokens == 40960

    # Prompt + trimmed conversation fit within checkpoint budget
    prompt_tokens = count_messages_tokens(
        [Message(role="user", content=DEFAULT_IN_CONTEXT_CHECKPOINT_PROMPT)]
    )
    assert call["tokens"] <= 60000 - 20480 - 2048

    # Older tool output sent to checkpoint LLM is byte-for-byte identical (KV cache preserved)
    sent_older_tool = call["messages"][3].content
    assert sent_older_tool == older_tool
    sent_tail_tool = str(call["messages"][6].content)
    assert len(sent_tail_tool) < len(tail_giant)
    assert "TAIL_START" in sent_tail_tool
    assert "TAIL_END" in sent_tail_tool
    assert prompt_tokens > 0


@pytest.mark.asyncio
async def test_checkpoint_max_tokens_respects_smaller_model_max_tokens() -> None:
    """When model.max_tokens (8192) < checkpoint_max_tokens (20480), keep 8192."""
    model = _StubModel(context_window=60000, max_tokens=8192)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=500,
        checkpoint_max_tokens=20480,
        min_messages=4,
    )
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="u1"),
        Message(role="assistant", content="a1"),
        Message(role="tool", content=_make_numbered_blob("w", 400), tool_name="t"),
    ]

    assert await mgr.ashould_compress(messages, model=model) is True  # type: ignore[arg-type]
    await mgr.acompress(messages)

    assert len(model.calls) == 1
    assert model.calls[0]["max_tokens"] == 8192
    assert model.max_tokens == 8192


@pytest.mark.asyncio
async def test_auto_reads_context_window_and_max_tokens_from_model() -> None:
    """SmartCompressionManager reads context_window and max_tokens/max_completion_tokens directly from OpenAILike copy safely."""

    @dataclass
    class _OpenAILikeWithCtx(OpenAILike):
        context_window: int | None = None
        seen_caps: list[tuple[int | None, int | None]] = field(default_factory=list)

        async def aresponse(self, messages: list[Message], **kwargs: Any) -> ModelResponse:
            self.seen_caps.append((self.max_tokens, self.max_completion_tokens))
            return ModelResponse(content="# CONTEXT CHECKPOINT\nDone.")

    seen: list[tuple[int | None, int | None]] = []
    real_model = _OpenAILikeWithCtx(
        id="qwen4-35b",
        api_key="sk-test",
        base_url="https://example.test/v1",
        max_tokens=40960,
        max_completion_tokens=40960,
        context_window=50000,
        seen_caps=seen,
    )
    mgr = SmartCompressionManager(
        model=None,  # Not wired on manager directly; read from model passed to ashould_compress
        trigger_token_limit=10000,
        overflow_safety_margin_tokens=1024,
        min_messages=4,
    )
    giant = _make_numbered_blob("tok", 26000)
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="u1"),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"function": {"name": "t", "arguments": "{}"}}],
        ),
        Message(role="tool", content=giant, tool_name="t"),
    ]

    assert await mgr.ashould_compress(messages, model=real_model) is True
    await mgr.acompress(messages)

    assert seen == [(20480, 20480)]
    # Original OpenAILike model instance was shallow-copied, so its limits stay untouched
    assert real_model.max_tokens == 40960
    assert real_model.max_completion_tokens == 40960
    assert count_messages_tokens(messages) <= 50000 - 40960 - 1024


@pytest.mark.asyncio
async def test_post_checkpoint_kept_tool_result_guarded() -> None:
    """Active turn's kept tool result + checkpoint + tools_tokens is trimmed if it exceeds main budget."""
    long_checkpoint = "# CONTEXT CHECKPOINT\n" + _make_numbered_blob("summary", 4000)
    model = _StubModel(
        context_window=40000,
        max_tokens=20000,
        reply_content=long_checkpoint,
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "huge_schema_tool",
                "description": "tool desc " * 200,
                "parameters": {"type": "object", "properties": {"a": {"type": "string"}}},
            },
        }
    ]
    tools_tokens = count_tools_tokens(tools)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=8000,
        checkpoint_max_tokens=10000,  # smaller reserved output during checkpoint than main 20K!
        overflow_safety_margin_tokens=1000,
        min_messages=4,
    )
    kept_tool = "KEPT_HEAD " + _make_numbered_blob("data", 8500) + " KEPT_TAIL"
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="current task"),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"function": {"name": "read", "arguments": "{}"}}],
        ),
        Message(role="tool", content=kept_tool, tool_name="read"),
    ]

    assert await mgr.ashould_compress(messages, tools=tools, model=model) is True  # type: ignore[arg-type]
    await mgr.acompress(messages)

    main_hard_limit = 40000 - 20000 - 1000 - tools_tokens
    assert count_messages_tokens(messages) <= main_hard_limit
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert len(tool_msgs) == 1
    assert "KEPT_HEAD" in str(tool_msgs[0].content)
    assert "KEPT_TAIL" in str(tool_msgs[0].content)


@pytest.mark.asyncio
async def test_no_context_window_is_clean_noop() -> None:
    """Without context_window on manager or model, overflow guard does not alter messages."""
    model = _StubModel(context_window=None, max_tokens=4096)
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=50000,
        min_messages=4,
    )
    giant = _make_numbered_blob("x", 5000)
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="ask"),
        Message(role="tool", content=giant, tool_name="t"),
    ]

    assert await mgr.ashould_compress(messages, model=model) is False  # type: ignore[arg-type]
    assert messages[2].content == giant
    assert mgr.stats.get("overflow_truncations", 0) == 0


@pytest.mark.asyncio
async def test_empty_checkpoint_fallback_still_guards_main_call() -> None:
    """If checkpoint generation returns empty text, messages are still trimmed for main call."""
    model = _StubModel(context_window=30000, max_tokens=20000, reply_content="")
    mgr = SmartCompressionManager(
        model=model,  # type: ignore[arg-type]
        trigger_token_limit=5000,
        checkpoint_max_tokens=10000,
        overflow_safety_margin_tokens=1000,
        min_messages=4,
    )
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="ask"),
        Message(role="assistant", content="thinking"),
        Message(role="tool", content=_make_numbered_blob("huge", 9000), tool_name="t"),
    ]

    assert await mgr.ashould_compress(messages, model=model) is True  # type: ignore[arg-type]
    await mgr.acompress(messages)

    assert count_messages_tokens(messages) <= 30000 - 20000 - 1000
    assert mgr.stats["overflow_truncations"] >= 1
