"""Zero-LLM progress tracker BridgeModule + shared ProgressRegistry."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from ag_ui.core import BaseEvent, EventType

from ..runtime.module import Module
from ..runtime.scope import RunScope
from .types import RunProgressSnapshot, ToolProgressEntry, sanitize_preview

_MAX_RECENT_TOOLS = 8
_MAX_TEXT_TAIL = 400


class ProgressRegistry:
    """In-memory registry of active run progress, with optional durable store flushing."""

    def __init__(self, store: Any | None = None) -> None:
        self._snapshots: dict[str, RunProgressSnapshot] = {}
        self._store = store

    def bind_store(self, store: Any | None) -> None:
        self._store = store

    def get(self, session_id: str) -> RunProgressSnapshot | None:
        return self._snapshots.get(session_id)

    def start_run(
        self,
        *,
        session_id: str,
        run_id: str,
        task_text: str,
    ) -> RunProgressSnapshot:
        now = time.time()
        snap = RunProgressSnapshot(
            session_id=session_id,
            run_id=run_id,
            task_text=task_text[:500],
            task_summary=sanitize_preview(task_text, max_chars=120),
            phase="starting",
            started_at=now,
            updated_at=now,
        )
        self._snapshots[session_id] = snap
        return snap

    def finish_run(self, session_id: str, run_id: str, *, error: bool) -> None:
        snap = self._snapshots.get(session_id)
        if snap is None or snap.run_id != run_id:
            return
        snap.phase = "error" if error else "finished"
        snap.active_tool = None
        snap.waiting_hitl = False
        snap.updated_at = time.time()

    def set_waiting_hitl(self, session_id: str, waiting: bool, *, summary: str = "") -> None:
        snap = self._snapshots.get(session_id)
        if snap is None:
            return
        snap.waiting_hitl = bool(waiting)
        snap.hitl_summary = sanitize_preview(summary, max_chars=160) if waiting else ""
        snap.phase = "waiting_hitl" if waiting else "thinking"
        snap.updated_at = time.time()

    def clear(self, session_id: str) -> None:
        self._snapshots.pop(session_id, None)

    async def flush(self, session_id: str) -> None:
        snap = self._snapshots.get(session_id)
        if snap is None or self._store is None:
            return
        save_fn = getattr(self._store, "save_progress", None)
        if callable(save_fn):
            await save_fn(session_id, snap)


class ProgressTrackerModule(Module):
    """BridgeModule observing AG-UI frames to maintain :class:`RunProgressSnapshot`."""

    name: str = "interjection_progress"
    namespace: str | None = None

    def __init__(self, registry: ProgressRegistry | None = None) -> None:
        self.registry = registry or ProgressRegistry()

    async def on_run_start(self, run: RunScope) -> AsyncIterator[BaseEvent]:
        self.registry.start_run(
            session_id=run.thread_id,
            run_id=run.run_id,
            task_text=run.user_text or "",
        )
        data = self.data(run)
        data["args_by_id"] = {}
        data["tool_by_id"] = {}
        with contextlib.suppress(Exception):
            await self.registry.flush(run.thread_id)
        return
        yield  # pragma: no cover

    async def observe(self, event: BaseEvent, run: RunScope) -> None:
        snap = self.registry.get(run.thread_id)
        if snap is None or snap.run_id != run.run_id:
            return
        ev_type = getattr(event, "type", None)
        now = time.time()
        data = self.data(run)
        args_by_id: dict[str, str] = data.setdefault("args_by_id", {})
        tool_by_id: dict[str, ToolProgressEntry] = data.setdefault("tool_by_id", {})

        if ev_type is EventType.TOOL_CALL_START:
            tc_id = str(getattr(event, "tool_call_id", "") or "")
            tc_name = str(
                getattr(event, "tool_call_name", None)
                or getattr(event, "tool_name", None)
                or "tool"
            )
            entry = ToolProgressEntry(
                tool_call_id=tc_id,
                tool_name=tc_name,
                status="running",
                started_at=now,
            )
            if tc_id:
                args_by_id[tc_id] = ""
                tool_by_id[tc_id] = entry
            snap.active_tool = entry
            snap.phase = "tool_running"
            snap.waiting_hitl = False
            snap.updated_at = now
            return

        if ev_type is EventType.TOOL_CALL_ARGS:
            tc_id = str(getattr(event, "tool_call_id", "") or "")
            delta = str(getattr(event, "delta", "") or "")
            if tc_id and delta:
                buf = args_by_id.get(tc_id, "")
                if len(buf) < 256:
                    buf = (buf + delta)[:256]
                    args_by_id[tc_id] = buf
                found_entry = tool_by_id.get(tc_id)
                if found_entry is not None:
                    found_entry.args_preview = sanitize_preview(_compact_args(buf), max_chars=80)
                    snap.updated_at = now
            return

        if ev_type in (EventType.TOOL_CALL_END, EventType.TOOL_CALL_RESULT):
            tc_id = str(getattr(event, "tool_call_id", "") or "")
            done_entry = tool_by_id.get(tc_id)
            if done_entry is not None and done_entry.status == "running":
                done_entry.status = "done"
                done_entry.finished_at = now
                if tc_id in args_by_id:
                    done_entry.args_preview = sanitize_preview(
                        _compact_args(args_by_id[tc_id]), max_chars=80
                    )
                snap.recent_tools.append(done_entry)
                if len(snap.recent_tools) > _MAX_RECENT_TOOLS:
                    snap.recent_tools = snap.recent_tools[-_MAX_RECENT_TOOLS:]
                if snap.active_tool is done_entry:
                    snap.active_tool = None
                snap.phase = "thinking"
                snap.updated_at = now
                await self.registry.flush(run.thread_id)
            return

        if ev_type in (EventType.REASONING_START, EventType.REASONING_MESSAGE_START):
            if snap.active_tool is None and not snap.waiting_hitl:
                snap.phase = "thinking"
                snap.updated_at = now
            return

        if ev_type is EventType.TEXT_MESSAGE_CONTENT:
            text_delta = getattr(event, "delta", None)
            if isinstance(text_delta, str) and text_delta:
                combined = snap.partial_text_tail + text_delta
                snap.partial_text_tail = combined[-_MAX_TEXT_TAIL:]
                if snap.active_tool is None and not snap.waiting_hitl:
                    snap.phase = "responding"
                snap.updated_at = now
            return

        if ev_type is EventType.CUSTOM:
            name = str(getattr(event, "name", "") or "")
            val = getattr(event, "value", None)
            if name in ("run.paused", "action.required", "BOT_HITL_REQUEST"):
                snap.waiting_hitl = True
                snap.phase = "waiting_hitl"
                if isinstance(val, dict):
                    snap.hitl_summary = sanitize_preview(
                        str(val.get("title") or val.get("summary") or val.get("tool") or ""),
                        max_chars=160,
                    )
                snap.updated_at = now
                await self.registry.flush(run.thread_id)
            elif name in ("action.resolved", "BOT_HITL_RESOLVED"):
                snap.waiting_hitl = False
                snap.hitl_summary = ""
                if snap.phase == "waiting_hitl":
                    snap.phase = "thinking"
                snap.updated_at = now

    async def on_run_finish(self, run: RunScope, *, error: bool) -> AsyncIterator[BaseEvent]:
        self.registry.finish_run(run.thread_id, run.run_id, error=error)
        with contextlib.suppress(Exception):
            await self.registry.flush(run.thread_id)
        return
        yield  # pragma: no cover


def _compact_args(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            pairs = [f"{k}={str(v)[:30]}" for k, v in list(parsed.items())[:3]]
            return ", ".join(pairs)
    except ValueError:
        pass
    return stripped


__all__ = ["ProgressRegistry", "ProgressTrackerModule"]
