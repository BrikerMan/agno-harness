"""Runtime bridge module translating sandbox side-channel signals into AG-UI CustomEvents."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import BaseEvent, CustomEvent, EventType

from ..runtime.module import ChunkConverter, Module
from ..runtime.scope import RunScope

EVENT_SANDBOX_EXEC_STARTED = "sandbox.exec.started"
EVENT_SANDBOX_EXEC_HEARTBEAT = "sandbox.exec.heartbeat"
EVENT_SANDBOX_EXEC_FINISHED = "sandbox.exec.finished"
EVENT_SANDBOX_ARTIFACT_EXPORTED = "sandbox.artifact.exported"
EVENT_SANDBOX_EGRESS_UPDATED = "sandbox.egress.updated"

_KNOWN_EVENTS: frozenset[str] = frozenset(
    {
        EVENT_SANDBOX_EXEC_STARTED,
        EVENT_SANDBOX_EXEC_HEARTBEAT,
        EVENT_SANDBOX_EXEC_FINISHED,
        EVENT_SANDBOX_ARTIFACT_EXPORTED,
        EVENT_SANDBOX_EGRESS_UPDATED,
    }
)


@dataclass(frozen=True)
class SandboxProgressEvent:
    """Out-of-band sandbox event pushed onto ``SideChannel`` during tool execution."""

    event_name: str
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def bracket(self) -> int:
        return 0


class SandboxBridgeModule(Module):
    """Claims ``SandboxProgressEvent`` items from ``SideChannel`` and emits ``sandbox.*`` events."""

    name: str = "sandbox"
    namespace: str | None = "sandbox."

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled

    def _state(self, run: RunScope) -> dict[str, Any]:
        data = self.data(run)
        if "counts" not in data:
            data["counts"] = {
                "exec_started": 0,
                "exec_heartbeats": 0,
                "exec_finished": 0,
                "artifacts_exported": 0,
                "egress_updates": 0,
            }
            data["active_execs"] = {}
        return data

    def claims_item(self, item: Any) -> bool:
        return isinstance(item, SandboxProgressEvent)

    async def stage_item(
        self,
        item: Any,
        run: RunScope,
        *,
        convert: ChunkConverter,
    ) -> AsyncIterator[BaseEvent]:
        if not self.enabled or not isinstance(item, SandboxProgressEvent):
            return

        state = self._state(run)
        counts: dict[str, int] = state["counts"]
        active_execs: dict[str, dict[str, Any]] = state["active_execs"]
        payload = dict(item.payload)

        if item.event_name == EVENT_SANDBOX_EXEC_STARTED:
            counts["exec_started"] += 1
            exec_id = payload.get("execId")
            if isinstance(exec_id, str) and exec_id:
                active_execs[exec_id] = dict(payload)
        elif item.event_name == EVENT_SANDBOX_EXEC_HEARTBEAT:
            counts["exec_heartbeats"] += 1
        elif item.event_name == EVENT_SANDBOX_EXEC_FINISHED:
            counts["exec_finished"] += 1
            exec_id = payload.get("execId")
            if isinstance(exec_id, str) and exec_id:
                active_execs.pop(exec_id, None)
        elif item.event_name == EVENT_SANDBOX_ARTIFACT_EXPORTED:
            counts["artifacts_exported"] += 1
        elif item.event_name == EVENT_SANDBOX_EGRESS_UPDATED:
            counts["egress_updates"] += 1

        event_name = (
            item.event_name
            if item.event_name.startswith("sandbox.")
            else f"sandbox.{item.event_name}"
        )
        yield CustomEvent(type=EventType.CUSTOM, name=event_name, value=payload)

    async def on_run_finish(self, run: RunScope, *, error: bool) -> AsyncIterator[BaseEvent]:
        if not self.enabled:
            return
        state = self.data(run)
        active_execs: dict[str, dict[str, Any]] = state.get("active_execs") or {}
        counts: dict[str, int] | None = state.get("counts")
        for exec_id, started_payload in list(active_execs.items()):
            active_execs.pop(exec_id, None)
            if counts is not None:
                counts["exec_finished"] = counts.get("exec_finished", 0) + 1
            close_payload = {
                "execId": exec_id,
                "sandbox": started_payload.get("sandbox"),
                "purpose": started_payload.get("purpose"),
                "interrupted": True,
                "error": error,
            }
            yield CustomEvent(
                type=EventType.CUSTOM,
                name=EVENT_SANDBOX_EXEC_FINISHED,
                value=close_payload,
            )


__all__ = [
    "EVENT_SANDBOX_ARTIFACT_EXPORTED",
    "EVENT_SANDBOX_EGRESS_UPDATED",
    "EVENT_SANDBOX_EXEC_FINISHED",
    "EVENT_SANDBOX_EXEC_HEARTBEAT",
    "EVENT_SANDBOX_EXEC_STARTED",
    "SandboxBridgeModule",
    "SandboxProgressEvent",
]
