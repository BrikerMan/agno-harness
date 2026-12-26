"""Tool closure and session sealing for interrupted / cancelled / errored runs.

When an agent run is interrupted mid-execution (user cancelled or step failed),
unclosed tool calls left dangling cause LLM providers to reject the next turn
with 400 Bad Request. Moreover, Agno's default ``get_messages()`` drops any run
whose status is CANCELLED or ERROR, losing valuable intermediate progress.

This module provides:
1. ``close_dangling_tool_calls``: synthesizes closing tool messages for unclosed
   tool calls with clean, sanitized status payloads.
2. ``seal_session_run``: seals an interrupted run in the session database,
   closing any dangling tool calls and tagging ``metadata["sealed"] = True``
   while preserving the real status (CANCELLED / ERROR) for auditing.
3. ``install_sealed_history_hook``: enables ``AgentSession.get_messages()`` to
   include sealed runs in conversation history for the next turn.

Usage:
    from agno_harness.runtime.closure import (
        close_dangling_tool_calls,
        seal_session_run,
        install_sealed_history_hook,
    )
    install_sealed_history_hook()
    await seal_session_run(db, session_id, run_id, reason="User cancelled")
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib
import inspect
import json
import logging
import re
from typing import Any

from agno.models.message import Message
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from agno.session.agent import AgentSession

logger = logging.getLogger(__name__)

_HOOK_INSTALLED = False


def sanitize_reason(reason: str | None, max_len: int = 300) -> str:
    """Sanitize and truncate error/cancellation reason to avoid context bloat."""
    if not reason:
        return "Interrupted"
    clean = reason.strip()
    if "Traceback (most recent call last):" in clean:
        lines = [line.strip() for line in clean.splitlines() if line.strip()]
        if lines:
            clean = lines[-1]
    if len(clean) > max_len:
        clean = clean[:max_len] + "..."
    return clean


def close_dangling_tool_calls(
    messages: list[Message] | None,
    *,
    reason: str = "Interrupted by user",
    is_error: bool = False,
) -> list[Message]:
    """Ensure all assistant tool calls have matching tool messages.

    Scans the conversation messages for any ``tool_calls`` emitted by an
    assistant that were not followed by a matching ``role="tool"`` message.
    For each dangling tool call, a synthetic tool response is appended so that
    subsequent LLM requests strictly satisfy provider protocol constraints.
    """
    if not messages:
        return []

    sealed = list(messages)
    pending_tool_calls: dict[str, dict[str, Any]] = {}

    for msg in sealed:
        if msg.role == "assistant" and msg.tool_calls:
            for tc in msg.tool_calls:
                call_id = tc.get("id") if isinstance(tc, dict) else getattr(tc, "id", None)
                fn = tc.get("function", {}) if isinstance(tc, dict) else getattr(tc, "function", {})
                fn_name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "tool")
                if call_id:
                    pending_tool_calls[call_id] = {"name": fn_name, "id": call_id}
        elif msg.role == "tool" and msg.tool_call_id:
            pending_tool_calls.pop(msg.tool_call_id, None)

    if not pending_tool_calls:
        return sealed

    clean_reason = sanitize_reason(reason)

    for call_id, info in pending_tool_calls.items():
        fn_name = info.get("name") or "tool"
        if fn_name in ("ask_user", "ask_user_theme"):
            payload = {
                "status": "skipped",
                "note": clean_reason or "User skipped this question and provided a new instruction",
            }
        else:
            payload = {
                "status": "error" if is_error else "interrupted",
                "note": clean_reason,
            }

        synth_msg = Message(
            role="tool",
            tool_call_id=call_id,
            tool_name=fn_name,
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_error=is_error,
        )
        sealed.append(synth_msg)

    return sealed


async def await_pending_agno_persists(timeout: float = 1.5) -> None:
    """Wait briefly for Agno's detached cancellation-persist tasks to finish.

    On ``CancelledError`` / ``GeneratorExit``, Agno schedules background writes
    in ``agno.agent._run._background_tasks``. Waiting for them before reading
    or sealing prevents a late Agno write from overwriting a sealed run with
    ``metadata=None``.
    """
    tasks_set: Any = None
    with contextlib.suppress(Exception):
        run_mod = importlib.import_module("agno.agent._run")
        tasks_set = getattr(run_mod, "_background_tasks", None)
    if not tasks_set:
        return
    current = asyncio.current_task()
    pending = [
        t
        for t in list(tasks_set)
        if isinstance(t, asyncio.Task) and not t.done() and t is not current
    ]
    if not pending:
        return
    with contextlib.suppress(Exception):
        await asyncio.wait(pending, timeout=timeout)


def _invalidate_run_cache(db: Any, session_id: str) -> None:
    """Drop cached ``RunOutput`` objects for ``session_id`` when present."""
    cache = getattr(db, "_run_object_cache", None)
    drop_session = getattr(cache, "drop_session", None)
    if callable(drop_session):
        with contextlib.suppress(Exception):
            drop_session(session_id)


def _extract_run_user_text(messages: list[Any] | None) -> str:
    """Return the first real (non-history, non-checkpoint) user message text in a run."""
    for msg in messages or []:
        if (
            getattr(msg, "role", None) == "user"
            and not getattr(msg, "from_history", False)
            and getattr(msg, "name", None) != "context_checkpoint"
        ):
            text = str(getattr(msg, "content", "") or "").strip()
            if text and not text.startswith("[Context Checkpoint]"):
                return text
    return ""


async def _get_db_session(db: Any, session_id: str) -> AgentSession | None:
    """Read a session from db, handling both sync and async DB instances."""
    if db is None:
        return None
    res = db.get_session(session_id=session_id)
    if inspect.isawaitable(res):
        return await res
    return res


async def _upsert_db_session(db: Any, session: AgentSession) -> Any:
    """Upsert a session to db, handling both sync and async DB instances."""
    if db is None:
        return None
    res = db.upsert_session(session)
    if inspect.isawaitable(res):
        return await res
    return res


#: Pauses between reads while waiting for Agno to flush an interrupted run.
_RUN_FLUSH_BACKOFF = (0.05, 0.15, 0.3)


async def _find_run_with_grace(
    db: Any,
    session_id: str,
    run_id: str | None,
    *,
    allow_fallback_latest: bool = True,
) -> tuple[AgentSession | None, Any]:
    """Load the session and the run to seal.

    On cancel or error Agno writes the interrupted run from its own cleanup
    path, which can land after the harness starts sealing. When ``run_id`` is
    known but not stored yet, re-read a few times before optionally falling back
    to the most recent run. Passing ``allow_fallback_latest=False`` refuses to
    corrupt an earlier healthy run when the target ``run_id`` is absent.
    """
    attempts = len(_RUN_FLUSH_BACKOFF) + 1 if run_id else 1
    session: AgentSession | None = None
    for attempt in range(attempts):
        session = await _get_db_session(db, session_id)
        runs = getattr(session, "runs", None) if session else None
        if runs:
            if not run_id:
                return session, runs[-1]
            found = next((r for r in runs if getattr(r, "run_id", None) == run_id), None)
            if found is not None:
                return session, found
        if attempt < attempts - 1:
            await asyncio.sleep(_RUN_FLUSH_BACKOFF[attempt])
    runs = getattr(session, "runs", None) if session else None
    if not runs or not allow_fallback_latest:
        return session, None
    logger.warning(
        "run %s not stored in session %s after waiting; sealing the latest run instead",
        run_id,
        session_id,
    )
    return session, runs[-1]


async def _persist_run_change(
    db: Any,
    session: AgentSession,
    run: Any,
    *,
    session_changed: bool = False,
) -> None:
    """Persist an edited run (and optionally its session)."""
    if session_changed:
        await _upsert_db_session(db, session)
    upsert_run = getattr(db, "upsert_run", None)
    if callable(upsert_run):
        try:
            res = upsert_run(
                run,
                session_id=session.session_id,
                user_id=getattr(session, "user_id", None),
            )
            if inspect.isawaitable(res):
                await res
        except NotImplementedError:
            if not session_changed:
                await _upsert_db_session(db, session)
        _invalidate_run_cache(db, session.session_id)
        return
    if not session_changed:
        await _upsert_db_session(db, session)
    _invalidate_run_cache(db, session.session_id)


def _extract_first_task_prompt(session: AgentSession) -> str | None:
    """Extract the initial user task prompt from the session's earliest run."""
    for run in getattr(session, "runs", None) or []:
        meta = getattr(run, "metadata", None) or {}
        if isinstance(meta, dict) and meta.get("original_task_prompt"):
            return str(meta["original_task_prompt"])
        for msg in getattr(run, "messages", None) or []:
            if getattr(msg, "role", None) == "user" and not getattr(msg, "from_history", False):
                text = str(getattr(msg, "content", "") or "").strip()
                if (
                    text
                    and not text.startswith("[Continuation]")
                    and not text.startswith("[Context Checkpoint]")
                ):
                    return text
        inp = getattr(run, "input", None)
        if inp is not None:
            raw = getattr(inp, "input_content", None) or (
                inp.get("input_content") if isinstance(inp, dict) else str(inp)
            )
            text = str(raw or "").strip()
            if text and not text.startswith("[Continuation]"):
                return text
    return None


async def get_unfinished_task(db: Any, session_id: str) -> dict[str, str] | None:
    """Return unfinished task state ``{'original_prompt': ..., 'written': ...}`` for an interrupted session.

    Returns ``None`` if the session does not exist or its most recent run already completed.
    """
    if db is None or not session_id:
        return None
    session = await _get_db_session(db, session_id)
    if session is None:
        return None
    runs = getattr(session, "runs", None) or []
    if runs and getattr(runs[-1], "status", None) == RunStatus.completed:
        return None

    sdata = getattr(session, "session_data", None) or {}
    saved = sdata.get("unfinished_task") if isinstance(sdata, dict) else None
    original_prompt = ""
    written = ""
    if isinstance(saved, dict):
        original_prompt = str(saved.get("original_prompt") or "")
        written = str(saved.get("written") or "")

    if not original_prompt:
        original_prompt = _extract_first_task_prompt(session) or ""

    if not written and runs:
        for run in reversed(runs):
            meta = getattr(run, "metadata", None) or {}
            if isinstance(meta, dict) and meta.get("partial_written"):
                written = str(meta["partial_written"])
                break
            content = str(getattr(run, "content", "") or "").strip()
            if content and content != "Operation cancelled by user":
                written = content
                break

    if not original_prompt and not written:
        return None
    return {"original_prompt": original_prompt, "written": written}


async def clear_unfinished_task(db: Any, session_id: str) -> None:
    """Clear any stored ``unfinished_task`` bookmark once a session finishes."""
    if db is None or not session_id:
        return
    session = await _get_db_session(db, session_id)
    if session is None:
        return
    sdata = getattr(session, "session_data", None)
    if isinstance(sdata, dict) and "unfinished_task" in sdata:
        sdata.pop("unfinished_task", None)
        await _upsert_db_session(db, session)


def _build_crash_summary(
    *,
    reason: str,
    partial_content: str | None,
    progress_snapshot: dict[str, Any] | None,
) -> str:
    if partial_content and partial_content.strip():
        return partial_content.strip()
    lines: list[str] = [f"[{sanitize_reason(reason)}]"]
    if isinstance(progress_snapshot, dict):
        summary = str(progress_snapshot.get("task_summary") or "").strip()
        if summary:
            lines.append(f"Task: {summary}")
        tools = progress_snapshot.get("recent_tools")
        if isinstance(tools, list) and tools:
            tool_names = [
                f"{t.get('tool_name', 'tool')}({t.get('status', 'done')})"
                for t in tools
                if isinstance(t, dict)
            ]
            if tool_names:
                lines.append("Completed steps: " + ", ".join(tool_names))
        tail = str(progress_snapshot.get("partial_text_tail") or "").strip()
        if tail:
            lines.append(tail)
    return "\n".join(lines)


async def seal_session_run(
    db: Any,
    session_id: str,
    run_id: str | None = None,
    *,
    user_id: str | None = None,
    agent_id: str | None = None,
    reason: str = "Interrupted by user",
    is_error: bool = False,
    extra_metadata: dict[str, Any] | None = None,
    partial_content: str | None = None,
    allow_fallback_latest: bool = False,
    synthesize_if_missing: bool = False,
    fallback_task_text: str | None = None,
    progress_snapshot: dict[str, Any] | None = None,
) -> bool:
    """Seal an interrupted run in the session database.

    Synthesizes closing messages for any dangling tool calls in the run's
    message history, attaches any partial streamed output to the assistant message,
    and marks ``run.metadata["sealed"] = True``. The true run status (CANCELLED / ERROR)
    is preserved for reporting and audit integrity.

    When ``run_id`` is explicitly provided and missing (for example after a hard crash
    or OOM before Agno flushed the run), ``allow_fallback_latest=False`` prevents
    corrupting an earlier healthy run. Pass ``synthesize_if_missing=True`` to record
    a synthetic sealed run from ``fallback_task_text`` and ``progress_snapshot``.
    """
    if db is None or not session_id:
        return False

    await await_pending_agno_persists()

    session, orig_run = await _find_run_with_grace(
        db, session_id, run_id, allow_fallback_latest=allow_fallback_latest
    )
    session_changed = False
    fallback_text = (fallback_task_text or "").strip() or (
        str(progress_snapshot.get("task_text") or "").strip()
        if isinstance(progress_snapshot, dict)
        else ""
    )
    if orig_run is None:
        if not (synthesize_if_missing and run_id):
            return False
        task_text = fallback_text or "[Interrupted task]"
        synth_summary = _build_crash_summary(
            reason=reason,
            partial_content=partial_content,
            progress_snapshot=progress_snapshot,
        )
        resolved_agent_id = agent_id or (
            getattr(session, "agent_id", None) if session is not None else None
        )
        if not resolved_agent_id and not (
            session is not None and getattr(session, "team_id", None)
        ):
            resolved_agent_id = "agent"
        resolved_user_id = (
            user_id
            if user_id is not None
            else (getattr(session, "user_id", None) if session is not None else None)
        )
        target_run = RunOutput(
            run_id=run_id,
            agent_id=resolved_agent_id,
            user_id=resolved_user_id,
            session_id=session_id,
            status=RunStatus.error if is_error else RunStatus.cancelled,
            content=synth_summary,
            messages=[
                Message(role="user", content=task_text, add_to_agent_memory=True),
                Message(role="assistant", content=synth_summary, add_to_agent_memory=True),
            ],
            metadata={"synthesized_from_crash": True},
        )
        if session is None:
            session = AgentSession(
                session_id=session_id,
                agent_id=resolved_agent_id,
                user_id=resolved_user_id,
                runs=[target_run],
            )
        else:
            if session.runs is None:
                session.runs = []
            session.runs = [*session.runs, target_run]
            if getattr(session, "user_id", None) is None and resolved_user_id is not None:
                session.user_id = resolved_user_id
            if (
                getattr(session, "agent_id", None) is None
                and not getattr(session, "team_id", None)
                and resolved_agent_id is not None
            ):
                session.agent_id = resolved_agent_id
        session_changed = True
    elif session is None:
        return False
    else:
        # Deep-copy before mutating so Agno's SessionRunObjectCache shared instances
        # are never mutated in place.
        target_run = copy.deepcopy(orig_run)
        if session.runs is not None:
            session.runs = [
                target_run
                if (r is orig_run or (run_id and getattr(r, "run_id", None) == run_id))
                else r
                for r in session.runs
            ]
        if user_id is not None:
            if getattr(session, "user_id", None) is None:
                session.user_id = user_id
                session_changed = True
            if getattr(target_run, "user_id", None) is None:
                target_run.user_id = user_id
        if agent_id is not None:
            if getattr(session, "agent_id", None) is None and not getattr(session, "team_id", None):
                session.agent_id = agent_id
                session_changed = True
            if getattr(target_run, "agent_id", None) is None:
                target_run.agent_id = agent_id

    if getattr(target_run, "metadata", None) is None:
        target_run.metadata = {}

    # Sync partial content to target_run.content if newer or missing
    current_content = getattr(target_run, "content", None) or ""
    if current_content == "Operation cancelled by user":
        current_content = ""
    if partial_content and (not current_content or len(partial_content) > len(current_content)):
        target_run.content = partial_content
        current_content = partial_content

    effective_content = current_content or partial_content or ""

    if target_run.messages is None:
        target_run.messages = []

    run_user_text = _extract_run_user_text(target_run.messages)
    if not run_user_text and fallback_text:
        msgs_with_user = list(target_run.messages)
        insert_idx = 0
        while insert_idx < len(msgs_with_user) and (
            getattr(msgs_with_user[insert_idx], "role", None) == "system"
            or getattr(msgs_with_user[insert_idx], "from_history", False)
        ):
            insert_idx += 1
        msgs_with_user.insert(
            insert_idx,
            Message(role="user", content=fallback_text, add_to_agent_memory=True),
        )
        target_run.messages = msgs_with_user
        run_user_text = fallback_text

    # Check whether this run is a subsequent empty retry (no tools, no content, no real user turn)
    raw_msgs = list(target_run.messages)
    has_tools = bool(getattr(target_run, "tools", None)) or any(
        getattr(m, "role", None) == "tool" or bool(getattr(m, "tool_calls", None)) for m in raw_msgs
    )
    is_first_run = len(getattr(session, "runs", None) or []) <= 1
    has_real_user_turn = bool(run_user_text) and not run_user_text.startswith("[Continuation]")
    should_seal = is_first_run or has_tools or bool(effective_content) or has_real_user_turn

    if target_run.metadata is not None:
        target_run.metadata["sealed"] = should_seal
        target_run.metadata["interrupted"] = True
        target_run.metadata["interruption_reason"] = sanitize_reason(reason)
        target_run.metadata["is_error"] = is_error
        if extra_metadata:
            target_run.metadata.update(extra_metadata)

    # 1. Close dangling tool calls
    target_run.messages = close_dangling_tool_calls(
        target_run.messages,
        reason=reason,
        is_error=is_error,
    )

    # 2. Ensure the partial output is preserved as an assistant message in run.messages
    # Agno's _handle_run_cancellation skips attaching partial content if run_response.messages
    # was already initialized, leaving the assistant turn completely missing from history.
    msgs = list(target_run.messages)
    has_assistant = any(getattr(m, "role", None) == "assistant" for m in msgs)

    if not has_assistant:
        synth_content = effective_content if effective_content else f"[{sanitize_reason(reason)}]"
        msgs.append(
            Message(
                role="assistant",
                content=synth_content,
                add_to_agent_memory=True,
            )
        )
        target_run.messages = msgs
    else:
        last_asst = next(
            (m for m in reversed(msgs) if getattr(m, "role", None) == "assistant"), None
        )
        if last_asst:
            current_c = getattr(last_asst, "content", None)
            if (not current_c or current_c == "None") and effective_content:
                last_asst.content = effective_content
        # If the last message is a tool, but a subsequent partial text answer was streamed
        if (
            partial_content
            and msgs
            and getattr(msgs[-1], "role", None) == "tool"
            and last_asst
            and partial_content != getattr(last_asst, "content", None)
        ):
            msgs.append(
                Message(
                    role="assistant",
                    content=partial_content,
                    add_to_agent_memory=True,
                )
            )
            target_run.messages = msgs

    tools = getattr(target_run, "tools", None)
    if tools:
        for tool in tools:
            if getattr(tool, "result", None) is None:
                tool.tool_call_error = True
                tool.result = json.dumps(
                    {
                        "status": "error" if is_error else "interrupted",
                        "note": sanitize_reason(reason),
                    },
                    ensure_ascii=False,
                )

    orig_prompt = (extra_metadata or {}).get("original_task_prompt") or _extract_first_task_prompt(
        session
    )
    if orig_prompt or effective_content:
        if getattr(session, "session_data", None) is None:
            session.session_data = {}
        if isinstance(session.session_data, dict):
            prev_unfinished = session.session_data.get("unfinished_task")
            prev_orig = (
                prev_unfinished.get("original_prompt") if isinstance(prev_unfinished, dict) else ""
            )
            prev_written = (
                prev_unfinished.get("written") if isinstance(prev_unfinished, dict) else ""
            )
            session.session_data["unfinished_task"] = {
                "original_prompt": str(orig_prompt or prev_orig or ""),
                "written": str(effective_content or prev_written or ""),
            }
            session_changed = True

    await _persist_run_change(db, session, target_run, session_changed=session_changed)
    logger.info(
        "Successfully sealed run %s in session %s (reason: %s, content_len: %d, sealed: %s)",
        getattr(target_run, "run_id", None),
        session_id,
        reason,
        len(effective_content),
        should_seal,
    )
    return True


def _header_only_card(body: str) -> dict[str, Any] | None:
    """The card's whole body is one JSON header naming a schema (no item rows, no text)."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("schema"), str) and parsed["schema"]:
        return parsed
    return None


def strip_stream_ui(text: str | None, *, keep_header_cards: bool = False) -> str:
    """Strip <stream-ui> tags and component chrome while preserving textual/artifact bodies.

    For document cards (artifacts, presentation decks, code listings, diffs), the inner
    text/markdown content is preserved with a clean descriptive bracket header.
    For structured item widgets (weather, movie lists, etc.), the JSON data rows are stripped
    to keep context compact.
    Unclosed blocks from interrupted runs retain their partial content with an '(interrupted)' note.

    ``keep_header_cards`` is for replaying history to the model: a closed card whose body is
    only its JSON header stays verbatim, because a ``[schema]`` placeholder there teaches the
    model to answer with the placeholder instead of the card.
    """
    if not text:
        return ""

    kept: list[str] = []

    def _format_block(header_raw: str, body_raw: str, closed: bool) -> str:
        stripped_body = body_raw.strip()
        if (
            not stripped_body
            or stripped_body.startswith("<component")
            or stripped_body.startswith("<stream-ui")
        ):
            return ""

        if keep_header_cards and closed and header_raw.startswith("<stream-ui"):
            card = _header_only_card(stripped_body)
            if card is not None:
                kept.append(
                    "<stream-ui>\n" + json.dumps(card, ensure_ascii=False) + "\n</stream-ui>"
                )
                return f"\n\x00kept-card-{len(kept) - 1}\x00\n"

        schema = ""
        title = ""
        path = ""
        schema_m = re.search(r'(?:schema|component)=["\']([^"\']+)["\']', header_raw)
        if schema_m:
            schema = schema_m.group(1)
        title_m = re.search(r'title=["\']([^"\']+)["\']', header_raw)
        if title_m:
            title = title_m.group(1)
        path_m = re.search(r'(?:path|filepath)=["\']([^"\']+)["\']', header_raw)
        if path_m:
            path = path_m.group(1)

        lines = stripped_body.splitlines()
        first_line = lines[0].strip() if lines else ""
        body_text = stripped_body

        if first_line.startswith("{") and first_line.endswith("}"):
            try:
                hdr = json.loads(first_line)
                if isinstance(hdr, dict):
                    schema = schema or hdr.get("schema", "")
                    title = title or hdr.get("title", "")
                    path = path or hdr.get("path", "") or hdr.get("filepath", "")
                    body_text = "\n".join(lines[1:]).strip()
            except Exception:
                pass

        text_schemas = {"artifact", "presentation_deck", "code-card", "diff"}
        is_text_body = schema in text_schemas or (
            body_text and not body_text.startswith("{") and not body_text.startswith("<")
        )

        if is_text_body and body_text:
            status_suffix = " (interrupted)" if not closed else ""
            label_parts = [schema or "Document"]
            if title:
                label_parts.append(f'title="{title}"')
            if path:
                label_parts.append(f'path="{path}"')
            header = "[" + " ".join(label_parts) + status_suffix + "]"
            return f"\n{header}\n{body_text}\n"

        if schema:
            return f"\n[{schema}]\n"
        return ""

    # 1. Closed tags: <stream-ui ...> ... </stream-ui>
    p_closed = re.compile(r"(<stream-ui(?:\s+[^>]*)?>)([\s\S]*?)(</stream-ui>)", re.DOTALL)
    res = p_closed.sub(lambda m: _format_block(m.group(1), m.group(2), closed=True), text)

    # 2. Closed markdown fences: ```stream-ui ... ```
    p_fence_closed = re.compile(r"(```(?:stream-ui)?[^\n]*\n)([\s\S]*?)(```)", re.DOTALL)

    def _fence_repl(m: re.Match) -> str:
        if "stream-ui" in m.group(1):
            return _format_block(m.group(1), m.group(2), closed=True)
        return m.group(0)

    res = p_fence_closed.sub(_fence_repl, res)

    # 3. Unclosed tag at end: <stream-ui ...> ...
    p_unclosed = re.compile(r"(<stream-ui(?:\s+[^>]*)?>)([\s\S]*)$", re.DOTALL)
    res = p_unclosed.sub(lambda m: _format_block(m.group(1), m.group(2), closed=False), res)

    # 4. Unclosed markdown fence at end: ```stream-ui ...
    p_fence_unclosed = re.compile(r"(```stream-ui[^\n]*\n)([\s\S]*)$", re.DOTALL)
    res = p_fence_unclosed.sub(lambda m: _format_block(m.group(1), m.group(2), closed=False), res)

    for i, card in enumerate(kept):
        res = res.replace(f"\x00kept-card-{i}\x00", card)
    return res.strip()


async def attach_checkpoint_to_session(
    db: Any,
    session_id: str,
    run_id: str | None = None,
    checkpoint_data: dict[str, Any] | None = None,
) -> bool:
    """Attach a context checkpoint to a run in session storage.

    Allows subsequent chat turns to skip all runs prior to this checkpoint,
    providing high token savings and KV cache optimization across multi-turn sessions.
    """
    if db is None or not session_id or not checkpoint_data:
        return False

    await await_pending_agno_persists()

    session, orig_run = await _find_run_with_grace(
        db, session_id, run_id, allow_fallback_latest=(run_id is None)
    )
    if not session or not session.runs or orig_run is None:
        return False

    target_run = copy.deepcopy(orig_run)
    session.runs = [
        target_run if (r is orig_run or (run_id and getattr(r, "run_id", None) == run_id)) else r
        for r in session.runs
    ]

    if getattr(target_run, "metadata", None) is None:
        target_run.metadata = {}

    if target_run.metadata is not None:
        target_run.metadata["checkpoint"] = checkpoint_data

    if getattr(session, "session_data", None) is None:
        session.session_data = {}
    if session.session_data is not None:
        session.session_data["latest_checkpoint"] = checkpoint_data
        session.session_data["latest_checkpoint_run_id"] = getattr(target_run, "run_id", None)

    await _persist_run_change(db, session, target_run, session_changed=True)
    logger.info(
        "Attached checkpoint to run %s in session %s (%d chars)",
        getattr(target_run, "run_id", None),
        session_id,
        len(checkpoint_data.get("content", "")),
    )
    return True


def install_sealed_history_hook() -> None:
    """Install the sealed history hook on ``AgentSession.get_messages``.

    Allows runs marked with ``metadata["sealed"] = True`` to be included
    in historical messages without modifying their persisted CANCELLED/ERROR
    status in the database.
    Also handles context checkpoints: if a run contains a checkpoint in its
    metadata, all prior runs are pruned from history, injecting the checkpoint
    as a system message and keeping only the checkpoint run's query/final answer
    plus subsequent runs.
    """
    global _HOOK_INSTALLED
    if _HOOK_INSTALLED:
        return

    original_get_messages = AgentSession.get_messages

    def _sealed_aware_get_messages(self: AgentSession, *args: Any, **kwargs: Any) -> list[Message]:
        runs = self.runs or []
        temp_restores: list[tuple[Any, Any]] = []
        temp_msg_restores: list[tuple[Any, Any]] = []

        for r in runs:
            status = getattr(r, "status", None)
            meta = getattr(r, "metadata", None) or {}
            is_sealed = bool(
                meta.get("sealed") or (meta.get("interrupted") and meta.get("sealed") is not False)
            )
            if status in (RunStatus.cancelled, RunStatus.error) and is_sealed:
                temp_restores.append((r, status))
                r.status = RunStatus.completed

            # In-memory repair for runs where assistant partial output was saved in r.content
            # but omitted from r.messages due to cancellation/stream interruption.
            if is_sealed or status == RunStatus.completed:
                msgs = list(getattr(r, "messages", None) or [])
                content_val = getattr(r, "content", None) or ""
                has_assistant = any(getattr(m, "role", None) == "assistant" for m in msgs)
                if not has_assistant and content_val:
                    temp_msg_restores.append((r, r.messages))
                    msgs.append(
                        Message(role="assistant", content=content_val, add_to_agent_memory=True)
                    )
                    r.messages = msgs
                elif msgs and getattr(msgs[-1], "role", None) == "assistant":
                    last_c = getattr(msgs[-1], "content", None)
                    if (not last_c or last_c == "None") and content_val:
                        temp_msg_restores.append((r, list(r.messages or [])))
                        msgs[-1].content = content_val
                        r.messages = msgs

        try:
            # Check if any run has a checkpoint
            checkpoint_idx = -1
            for i in range(len(runs) - 1, -1, -1):
                meta = getattr(runs[i], "metadata", None) or {}
                if meta.get("checkpoint"):
                    checkpoint_idx = i
                    break

            if checkpoint_idx == -1:
                # No checkpoint: return standard history with stream-ui cleaned
                raw_messages = original_get_messages(self, *args, **kwargs)
                for m in raw_messages:
                    if getattr(m, "role", None) == "assistant" and isinstance(m.content, str):
                        cleaned = strip_stream_ui(m.content, keep_header_cards=True)
                        m.content = cleaned if cleaned else "[Rendered UI Component]"
                return raw_messages

            # Checkpoint exists! Prune all runs prior to checkpoint_idx
            cp_run = runs[checkpoint_idx]
            cp_meta = (getattr(cp_run, "metadata", None) or {}).get("checkpoint")
            cp_content = cp_meta.get("content", "") if isinstance(cp_meta, dict) else str(cp_meta)

            result_messages: list[Message] = []
            # 1. Checkpoint as user message + assistant acknowledgment
            # Keeps history free of system messages so OpenAI-compatible providers (vLLM, Qwen, etc.)
            # requiring system message strictly at prompt start do not throw 400.
            result_messages.append(
                Message(
                    role="user",
                    content=f"[Context Checkpoint]\n{cp_content}",
                    name="context_checkpoint",
                    from_history=True,
                )
            )
            result_messages.append(
                Message(
                    role="assistant",
                    content="Understood. I have recorded the context checkpoint.",
                    name="context_checkpoint_ack",
                    from_history=True,
                )
            )

            # 2. Checkpoint run's user prompt and final assistant response
            # Only include the checkpoint run's own turn when it completed (or was sealed,
            # which flips its status to completed above). Skip synthetic [Context Checkpoint]
            # messages that may sit at the front of cp_run.messages, and skip cp_run's
            # turn altogether when the checkpoint is an archival task-boundary snapshot
            # created after cp_run finished.
            is_task_boundary = isinstance(cp_meta, dict) and cp_meta.get("mode") == "task_boundary"
            if not is_task_boundary and getattr(cp_run, "status", None) == RunStatus.completed:
                cp_run_msgs = getattr(cp_run, "messages", None) or []
                user_msg = next(
                    (
                        m
                        for m in cp_run_msgs
                        if getattr(m, "role", None) == "user"
                        and getattr(m, "name", None) != "context_checkpoint"
                        and not str(getattr(m, "content", "") or "").startswith(
                            "[Context Checkpoint]"
                        )
                    ),
                    None,
                )
                if user_msg:
                    result_messages.append(
                        Message(
                            role="user",
                            content=user_msg.content,
                            from_history=True,
                        )
                    )

                final_asst = next(
                    (
                        m
                        for m in reversed(cp_run_msgs)
                        if getattr(m, "role", None) == "assistant"
                        and getattr(m, "name", None) != "context_checkpoint_ack"
                        and str(getattr(m, "content", "") or "")
                        != "Understood. I have recorded the context checkpoint."
                    ),
                    None,
                )
                if final_asst:
                    cleaned_asst = strip_stream_ui(final_asst.content, keep_header_cards=True)
                    result_messages.append(
                        Message(
                            role="assistant",
                            content=cleaned_asst if cleaned_asst else "[Rendered UI Component]",
                            from_history=True,
                        )
                    )

            # 3. Subsequent runs after the checkpoint run
            subsequent_runs = runs[checkpoint_idx + 1 :]
            if subsequent_runs:
                old_runs = self.runs
                self.runs = subsequent_runs
                try:
                    # After a checkpoint, subsequent runs are all active until next checkpoint;
                    # do not truncate them with last_n_runs.
                    clean_kwargs = dict(kwargs)
                    clean_kwargs["last_n_runs"] = None
                    subsequent_msgs = original_get_messages(self, *args, **clean_kwargs)
                finally:
                    self.runs = old_runs

                for m in subsequent_msgs:
                    if getattr(m, "role", None) == "assistant" and isinstance(m.content, str):
                        cleaned = strip_stream_ui(m.content, keep_header_cards=True)
                        m.content = cleaned if cleaned else "[Rendered UI Component]"
                result_messages.extend(subsequent_msgs)

            return result_messages
        finally:
            for r, old_status in temp_restores:
                r.status = old_status
            for r, old_msgs in temp_msg_restores:
                r.messages = old_msgs

    AgentSession.get_messages = _sealed_aware_get_messages  # type: ignore[assignment]
    _HOOK_INSTALLED = True
    logger.debug("Installed sealed & checkpoint-aware history hook on AgentSession.get_messages")
