"""Pre-task context compression between completed Task A and unrelated Task B."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ag_ui.core import BaseEvent
from agno.models.message import Message

from ..runtime.closure import attach_checkpoint_to_session
from ..runtime.compression import SmartCompressionManager
from ..runtime.compression_guard import count_messages_tokens
from .types import build_compacting_event

logger = logging.getLogger(__name__)

TASK_BOUNDARY_CHECKPOINT_PROMPT = """【System Task-Boundary Archive】
The previous task in this session has completed, and the user is now switching to a new, unrelated task.
Generate a concise archival summary starting with '# CONTEXT CHECKPOINT' capturing only durable facts, file paths, produced deliverables, and user preferences established so far, so they remain available if referenced later.

Rules:
- Start directly with '# CONTEXT CHECKPOINT'.
- Keep it dense and concise (bullet points).
- DO NOT instruct or suggest continuing the previous task — it is finished and archived.
- DO NOT call any tools; summarize strictly from the messages already in context.
- Match the primary language of the conversation.
"""


async def _emit(
    emit_event_fn: Callable[[BaseEvent], Awaitable[None]] | None,
    event: BaseEvent,
) -> None:
    if emit_event_fn is not None:
        await emit_event_fn(event)


async def compress_before_new_task(
    db: Any,
    session_id: str,
    *,
    model: Any,
    task_id: str,
    min_tokens: int = 3500,
    min_tools: int = 2,
    emit_event_fn: Callable[[BaseEvent], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Compress completed prior context when transitioning to an unrelated ``new_task``.

    Skipped transparently when prior context is below both ``min_tokens`` and
    ``min_tools``. Failures are logged and emitted as ``phase="failed"`` without
    blocking the upcoming task.
    """
    if db is None or not session_id or model is None:
        await _emit(
            emit_event_fn,
            build_compacting_event(session_id=session_id, task_id=task_id, phase="skipped"),
        )
        return {"compressed": False, "phase": "skipped"}

    try:
        res = db.get_session(session_id=session_id)
        session = await res if inspect.isawaitable(res) else res
        if session is None or not getattr(session, "runs", None):
            await _emit(
                emit_event_fn,
                build_compacting_event(session_id=session_id, task_id=task_id, phase="skipped"),
            )
            return {"compressed": False, "phase": "skipped"}

        runs = list(session.runs)
        last_run_id = getattr(runs[-1], "run_id", None)
        # Read history through session.get_messages() (checkpoint-aware when hook installed).
        raw_msgs = (
            session.get_messages() if callable(getattr(session, "get_messages", None)) else []
        )
        messages = [m for m in raw_msgs if isinstance(m, Message)]
        if not messages:
            for r in runs:
                for m in getattr(r, "messages", None) or []:
                    if getattr(m, "role", None) in ("user", "assistant", "tool"):
                        messages.append(m)

        orig_tokens = count_messages_tokens(messages)
        tool_count = sum(
            1
            for m in messages
            if getattr(m, "role", None) == "tool" or bool(getattr(m, "tool_calls", None))
        )

        if orig_tokens < min_tokens and tool_count < min_tools:
            await _emit(
                emit_event_fn,
                build_compacting_event(
                    session_id=session_id,
                    task_id=task_id,
                    phase="skipped",
                    original_tokens=orig_tokens,
                ),
            )
            return {"compressed": False, "phase": "skipped", "original_tokens": orig_tokens}

        await _emit(
            emit_event_fn,
            build_compacting_event(
                session_id=session_id,
                task_id=task_id,
                phase="started",
                original_tokens=orig_tokens,
            ),
        )

        mgr = SmartCompressionManager(
            model=model,
            trigger_token_limit=0,
            min_messages=1,
            checkpoint_instructions=TASK_BOUNDARY_CHECKPOINT_PROMPT,
        )
        working_msgs = list(messages)
        await mgr.acompress(working_msgs, model=model)
        cp = mgr.last_checkpoint
        if not cp or not cp.get("content"):
            await _emit(
                emit_event_fn,
                build_compacting_event(
                    session_id=session_id,
                    task_id=task_id,
                    phase="skipped",
                    original_tokens=orig_tokens,
                ),
            )
            return {"compressed": False, "phase": "skipped", "original_tokens": orig_tokens}

        checkpoint_data = {
            **cp,
            "mode": "task_boundary",
            "next_task_id": task_id,
        }
        attached = await attach_checkpoint_to_session(
            db,
            session_id=session_id,
            run_id=last_run_id,
            checkpoint_data=checkpoint_data,
        )
        compacted_tokens = int(cp.get("compacted_tokens") or 0)
        saved_tokens = int(cp.get("saved_tokens") or max(0, orig_tokens - compacted_tokens))
        await _emit(
            emit_event_fn,
            build_compacting_event(
                session_id=session_id,
                task_id=task_id,
                phase="completed",
                original_tokens=orig_tokens,
                compacted_tokens=compacted_tokens,
                saved_tokens=saved_tokens,
            ),
        )
        return {
            "compressed": attached,
            "phase": "completed",
            "original_tokens": orig_tokens,
            "compacted_tokens": compacted_tokens,
            "saved_tokens": saved_tokens,
        }
    except Exception as exc:  # noqa: BLE001 - never block Task B when archival compression fails
        logger.warning("Pre-task compression failed for session %s: %s", session_id, exc)
        await _emit(
            emit_event_fn,
            build_compacting_event(
                session_id=session_id,
                task_id=task_id,
                phase="failed",
                error=str(exc)[:200],
            ),
        )
        return {"compressed": False, "phase": "failed", "error": str(exc)[:200]}


__all__ = ["TASK_BOUNDARY_CHECKPOINT_PROMPT", "compress_before_new_task"]
