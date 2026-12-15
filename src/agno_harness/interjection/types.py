"""Canonical data contracts, configs, and AG-UI event builders for interjection."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from ag_ui.core import CustomEvent, EventType

EVENT_INTERJECTION_RECEIVED = "interjection.received"
EVENT_INTERJECTION_REPLY = "interjection.reply"
EVENT_INTERJECTION_QUEUE_UPDATED = "interjection.queue_updated"
EVENT_INTERJECTION_COMPACTING = "interjection.compacting"
EVENT_INTERJECTION_STEER_APPLIED = "interjection.steer_applied"
EVENT_INTERJECTION_NEXT_RUN = "interjection.next_run"


class InterjectionIntent(StrEnum):
    """Seven mutually exclusive intents for mid-run user interjections."""

    REPLY_ONLY = "reply_only"
    STEER_ACTIVE = "steer_active"
    QUEUE_FOLLOWUP = "queue_followup"
    QUEUE_NEW_TASK = "queue_new_task"
    AMEND_QUEUED = "amend_queued"
    CANCEL_QUEUED = "cancel_queued"
    INTERRUPT = "interrupt"


class InterruptMode(StrEnum):
    """Sub-mode when ``intent == InterjectionIntent.INTERRUPT``."""

    STOP_ONLY = "stop_only"
    REPLACE = "replace"


class TaskRelation(StrEnum):
    """Relation between a queued task and the active task."""

    FOLLOWUP = "followup"
    NEW_TASK = "new_task"


QueuedTaskStatus = Literal["queued", "paused", "running", "done", "cancelled"]
PauseReason = Literal["app_restarted", "stopped_active"]
SteerStatus = Literal["pending", "consumed", "dropped"]


class InterjectionConfigError(ValueError):
    """Raised loudly when interjection is misconfigured (e.g. missing model)."""


def new_task_id() -> str:
    return f"qt_{uuid.uuid4().hex[:8]}"


def new_steer_id() -> str:
    return f"st_{uuid.uuid4().hex[:8]}"


def new_amendment_id() -> str:
    return f"am_{uuid.uuid4().hex[:8]}"


def new_interjection_id() -> str:
    return f"ij_{uuid.uuid4().hex[:8]}"


def sanitize_preview(text: str | None, *, max_chars: int = 80) -> str:
    """Strip newlines/tags and truncate to a safe single-line snippet."""
    cleaned = " ".join((text or "").replace("<", " ").replace(">", " ").split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(1, max_chars - 1)].rstrip() + "…"


@dataclass(frozen=True)
class AttachmentRef:
    """Metadata reference for an attachment supplied on an interjection or task."""

    id: str
    name: str
    content_type: str | None = None
    size: int | None = None
    uri: str | None = None
    summary: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "contentType": self.content_type,
            "size": self.size,
            "uri": self.uri,
            "summary": self.summary,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttachmentRef:
        return cls(
            id=str(data.get("id") or ""),
            name=str(data.get("name") or "file"),
            content_type=data.get("contentType") or data.get("content_type"),
            size=data.get("size"),
            uri=data.get("uri"),
            summary=data.get("summary"),
            extra=dict(data.get("extra") or {}),
        )


@dataclass
class ToolProgressEntry:
    """Safe tool execution progress item (never carries raw tool result bodies)."""

    tool_call_id: str
    tool_name: str
    args_preview: str = ""
    status: Literal["running", "done", "error", "paused"] = "running"
    started_at: float = 0.0
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "args_preview": sanitize_preview(self.args_preview, max_chars=80),
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolProgressEntry:
        raw_status = str(data.get("status") or "done")
        status: Literal["running", "done", "error", "paused"] = (
            raw_status if raw_status in ("running", "done", "error", "paused") else "done"  # type: ignore[assignment]
        )
        return cls(
            tool_call_id=str(data.get("tool_call_id") or ""),
            tool_name=str(data.get("tool_name") or "tool"),
            args_preview=sanitize_preview(str(data.get("args_preview") or ""), max_chars=80),
            status=status,
            started_at=float(data.get("started_at") or 0.0),
            finished_at=data.get("finished_at"),
        )


@dataclass
class RunProgressSnapshot:
    """In-memory and tool-boundary checkpointed progress of one active run."""

    session_id: str
    run_id: str
    task_text: str = ""
    task_summary: str = ""
    phase: Literal[
        "starting",
        "thinking",
        "tool_running",
        "responding",
        "waiting_hitl",
        "finished",
        "error",
    ] = "starting"
    active_tool: ToolProgressEntry | None = None
    recent_tools: list[ToolProgressEntry] = field(default_factory=list)
    partial_text_tail: str = ""
    waiting_hitl: bool = False
    hitl_summary: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "task_text": self.task_text[:500],
            "task_summary": self.task_summary[:160],
            "phase": self.phase,
            "active_tool": self.active_tool.to_dict() if self.active_tool else None,
            "recent_tools": [t.to_dict() for t in self.recent_tools[-8:]],
            "partial_text_tail": self.partial_text_tail[-400:],
            "waiting_hitl": self.waiting_hitl,
            "hitl_summary": self.hitl_summary[:200],
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunProgressSnapshot:
        active_raw = data.get("active_tool")
        recent_raw = data.get("recent_tools") or []
        return cls(
            session_id=str(data.get("session_id") or ""),
            run_id=str(data.get("run_id") or ""),
            task_text=str(data.get("task_text") or ""),
            task_summary=str(data.get("task_summary") or ""),
            phase=str(data.get("phase") or "starting"),  # type: ignore[arg-type]
            active_tool=(
                ToolProgressEntry.from_dict(active_raw) if isinstance(active_raw, Mapping) else None
            ),
            recent_tools=[
                ToolProgressEntry.from_dict(t) for t in recent_raw if isinstance(t, Mapping)
            ],
            partial_text_tail=str(data.get("partial_text_tail") or ""),
            waiting_hitl=bool(data.get("waiting_hitl", False)),
            hitl_summary=str(data.get("hitl_summary") or ""),
            started_at=float(data.get("started_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
        )


@dataclass
class QueuedAmendment:
    """A follow-up refinement sentence/attachment merged onto a queued task."""

    id: str
    text: str
    attachments: list[AttachmentRef] = field(default_factory=list)
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "attachments": [a.to_dict() for a in self.attachments],
            "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QueuedAmendment:
        return cls(
            id=str(data.get("id") or new_amendment_id()),
            text=str(data.get("text") or ""),
            attachments=[
                AttachmentRef.from_dict(a)
                for a in (data.get("attachments") or [])
                if isinstance(a, Mapping)
            ],
            created_at=float(data.get("createdAt") or data.get("created_at") or 0.0),
        )


@dataclass
class QueuedTask:
    """A pending or paused queued task in a session's execution lane."""

    id: str
    session_id: str
    kind: TaskRelation
    summary: str
    text: str
    status: QueuedTaskStatus = "queued"
    pause_reason: PauseReason | None = None
    attachments: list[AttachmentRef] = field(default_factory=list)
    amendments: list[QueuedAmendment] = field(default_factory=list)
    position: int = 0
    origin: str = "web"
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0

    def composed_prompt(self) -> str:
        """Combine initial task text and all subsequent amendments in order."""
        parts = [self.text.strip()] if self.text.strip() else []
        for am in self.amendments:
            if am.text.strip():
                parts.append(f"[补充要求] {am.text.strip()}")
        return "\n".join(parts)

    def all_attachments(self) -> list[AttachmentRef]:
        out = list(self.attachments)
        for am in self.amendments:
            out.extend(am.attachments)
        return out

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "summary": self.summary,
            "text": self.text,
            "status": self.status,
            "pauseReason": self.pause_reason,
            "attachments": [a.to_dict() for a in self.attachments],
            "amendments": [a.to_dict() for a in self.amendments],
            "position": self.position,
            "origin": self.origin,
            "createdAt": self.created_at,
        }


@dataclass
class PendingSteer:
    """A steer note amending the currently active run."""

    id: str
    session_id: str
    target_run_id: str
    text: str
    summary: str = ""
    attachments: list[AttachmentRef] = field(default_factory=list)
    status: SteerStatus = "pending"
    origin: str = "web"
    created_at: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "summary": self.summary or sanitize_preview(self.text, max_chars=48),
            "text": self.text,
            "attachments": [a.to_dict() for a in self.attachments],
            "status": self.status,
            "origin": self.origin,
            "createdAt": self.created_at,
        }


@dataclass
class InterjectionInput:
    """Incoming user message while a session run may be active."""

    text: str
    attachments: list[AttachmentRef] = field(default_factory=list)
    origin: str = "web"
    client_message_id: str | None = None
    user_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class InterjectionDecision:
    """Validated routing decision produced by the classifier + guardrails."""

    intent: InterjectionIntent
    reply: str
    target_task_id: str | None = None
    task_kind: TaskRelation | None = None
    task_summary: str | None = None
    interrupt_mode: InterruptMode | None = None
    confidence: float = 1.0
    reason: str = ""
    guardrail: Literal["hitl_requires_explicit_action"] | None = None
    degraded_reason: str | None = None


@dataclass
class InterjectionResult:
    """Outcome of handling an interjection in a session."""

    id: str
    decision: InterjectionDecision
    bypassed_idle: bool = False
    coalesced_input: InterjectionInput | None = None
    needs_kickstart: bool = False
    queue_snapshot: dict[str, Any] | None = None


@dataclass
class NextTurnPlan:
    """Next turn scheduled by ``finish_active_run_and_pop_next``."""

    kind: Literal["steer_followup", "queued_task"]
    prompt: str
    attachments: list[AttachmentRef] = field(default_factory=list)
    source_ids: list[str] = field(default_factory=list)
    task_id: str | None = None
    task_relation: TaskRelation | None = None
    requires_compression: bool = False
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class InterjectionConfig:
    """Configuration for :class:`InterjectionAddon`."""

    model: Any | Callable[[], Any] | None = None
    store: Any | None = None
    steering: Any | None = None
    timeout_seconds: float = 4.0
    burst_window_ms: int = 400
    interrupt_confidence_threshold: float = 0.85
    record_reply_in_history: bool = False
    classifier_fallback_intent: Literal["reply_only", "queue_followup"] = "queue_followup"
    interrupt_wait_timeout_s: float = 5.0
    pre_new_task_compress_min_tokens: int = 3500
    pre_new_task_compress_min_tools: int = 2
    persona_hint: str = ""
    max_queued_per_session: int = 20


def build_received_event(
    *,
    interjection_id: str,
    session_id: str,
    active_run_id: str,
    content: str,
    origin: str,
    timestamp: float,
) -> CustomEvent:
    return CustomEvent(
        type=EventType.CUSTOM,
        name=EVENT_INTERJECTION_RECEIVED,
        value={
            "id": interjection_id,
            "sessionId": session_id,
            "activeRunId": active_run_id,
            "content": content,
            "origin": origin,
            "timestamp": timestamp,
        },
    )


def build_reply_event(
    *,
    interjection_id: str,
    active_run_id: str,
    user_text: str,
    attachments: list[AttachmentRef],
    decision: InterjectionDecision,
    timestamp: float,
    client_message_id: str | None = None,
) -> CustomEvent:
    payload: dict[str, Any] = {
        "id": interjection_id,
        "activeRunId": active_run_id,
        "userText": user_text,
        "attachments": [a.to_dict() for a in attachments],
        "intent": decision.intent.value,
        "reply": decision.reply,
        "timestamp": timestamp,
    }
    if decision.target_task_id is not None:
        payload["targetTaskId"] = decision.target_task_id
    if decision.task_kind is not None:
        payload["taskKind"] = decision.task_kind.value
    if decision.interrupt_mode is not None:
        payload["interruptMode"] = decision.interrupt_mode.value
    if decision.guardrail is not None:
        payload["guardrail"] = decision.guardrail
    if decision.degraded_reason is not None:
        payload["degradedReason"] = decision.degraded_reason
    if client_message_id is not None:
        payload["clientMessageId"] = client_message_id
    return CustomEvent(type=EventType.CUSTOM, name=EVENT_INTERJECTION_REPLY, value=payload)


def build_queue_updated_event(snapshot: Mapping[str, Any]) -> CustomEvent:
    return CustomEvent(
        type=EventType.CUSTOM,
        name=EVENT_INTERJECTION_QUEUE_UPDATED,
        value=dict(snapshot),
    )


def build_compacting_event(
    *,
    session_id: str,
    task_id: str,
    phase: Literal["started", "completed", "skipped", "failed"],
    original_tokens: int | None = None,
    compacted_tokens: int | None = None,
    saved_tokens: int | None = None,
    error: str | None = None,
) -> CustomEvent:
    payload: dict[str, Any] = {
        "sessionId": session_id,
        "taskId": task_id,
        "phase": phase,
    }
    if original_tokens is not None:
        payload["originalTokens"] = original_tokens
    if compacted_tokens is not None:
        payload["compactedTokens"] = compacted_tokens
    if saved_tokens is not None:
        payload["savedTokens"] = saved_tokens
    if error is not None:
        payload["error"] = error
    return CustomEvent(type=EventType.CUSTOM, name=EVENT_INTERJECTION_COMPACTING, value=payload)


def build_steer_applied_event(
    *,
    session_id: str,
    run_id: str,
    steer_ids: list[str],
    summary: str,
) -> CustomEvent:
    return CustomEvent(
        type=EventType.CUSTOM,
        name=EVENT_INTERJECTION_STEER_APPLIED,
        value={
            "sessionId": session_id,
            "runId": run_id,
            "steerIds": list(steer_ids),
            "summary": summary,
        },
    )


def build_next_run_event(
    *,
    session_id: str,
    previous_run_id: str,
    next_run_id: str,
    task_id: str | None = None,
    summary: str = "",
) -> CustomEvent:
    return CustomEvent(
        type=EventType.CUSTOM,
        name=EVENT_INTERJECTION_NEXT_RUN,
        value={
            "sessionId": session_id,
            "previousRunId": previous_run_id,
            "runId": next_run_id,
            "taskId": task_id,
            "summary": summary,
        },
    )


__all__ = [
    "EVENT_INTERJECTION_COMPACTING",
    "EVENT_INTERJECTION_NEXT_RUN",
    "EVENT_INTERJECTION_QUEUE_UPDATED",
    "EVENT_INTERJECTION_RECEIVED",
    "EVENT_INTERJECTION_REPLY",
    "EVENT_INTERJECTION_STEER_APPLIED",
    "AttachmentRef",
    "InterjectionConfig",
    "InterjectionConfigError",
    "InterjectionDecision",
    "InterjectionInput",
    "InterjectionIntent",
    "InterjectionResult",
    "InterruptMode",
    "NextTurnPlan",
    "PauseReason",
    "PendingSteer",
    "QueuedAmendment",
    "QueuedTask",
    "QueuedTaskStatus",
    "RunProgressSnapshot",
    "SteerStatus",
    "TaskRelation",
    "ToolProgressEntry",
    "build_compacting_event",
    "build_next_run_event",
    "build_queue_updated_event",
    "build_received_event",
    "build_reply_event",
    "build_steer_applied_event",
    "new_amendment_id",
    "new_interjection_id",
    "new_steer_id",
    "new_task_id",
    "sanitize_preview",
]
