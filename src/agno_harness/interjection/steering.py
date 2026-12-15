"""Pluggable steering adapters for live mid-run or post-run steer application."""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from .types import AttachmentRef, PendingSteer


@runtime_checkable
class SteeringAdapter(Protocol):
    """Strategy for delivering ``PendingSteer`` items to an active or follow-up run."""

    async def try_inject_live(
        self,
        session_id: str,
        run_id: str,
        steer: PendingSteer,
        *,
        agent: Any | None = None,
    ) -> bool:
        """Attempt live mid-run injection. Return True only if consumed live."""
        ...

    def build_followup_prompt(
        self,
        steers: Sequence[PendingSteer],
        *,
        prior_replies: Sequence[str] = (),
    ) -> tuple[str, list[AttachmentRef]]:
        """Coalesce unapplied steers + attachments into one follow-up turn prompt."""
        ...


class PostRunFollowupSteering:
    """Safe Phase-1 default: queues steers to run immediately after the active turn."""

    async def try_inject_live(
        self,
        session_id: str,
        run_id: str,
        steer: PendingSteer,
        *,
        agent: Any | None = None,
    ) -> bool:
        del session_id, run_id, steer, agent
        return False

    def build_followup_prompt(
        self,
        steers: Sequence[PendingSteer],
        *,
        prior_replies: Sequence[str] = (),
    ) -> tuple[str, list[AttachmentRef]]:
        lines = ["用户在刚才任务执行期间补充了以下新要求，请基于刚才的工作结果立即调整并完成："]
        attachments: list[AttachmentRef] = []
        for idx, s in enumerate(steers, start=1):
            text = (s.text or "").strip()
            if text:
                lines.append(f"{idx}. {text}")
            for att in s.attachments:
                attachments.append(att)
                loc = att.uri or att.id
                lines.append(f"   - 补充材料：{att.name} ({loc})")
        if prior_replies:
            lines.append("（你此前已在旁路向用户口头确认过：" + " / ".join(prior_replies) + "）")
        return "\n".join(lines), attachments


class AgnoNativeSteering:
    """Forward-compatible seam for Agno's upcoming ``agent.steer_run`` API."""

    def __init__(self, fallback: SteeringAdapter | None = None) -> None:
        self._fallback = fallback or PostRunFollowupSteering()

    async def try_inject_live(
        self,
        session_id: str,
        run_id: str,
        steer: PendingSteer,
        *,
        agent: Any | None = None,
    ) -> bool:
        steer_fn = getattr(agent, "steer_run", None) if agent is not None else None
        if not callable(steer_fn):
            return False
        try:
            res = steer_fn(session_id=session_id, run_id=run_id, message=steer.text)
            if inspect.isawaitable(res):
                await res
            return True
        except Exception:  # noqa: BLE001 - fall back to post-run followup safely
            return False

    def build_followup_prompt(
        self,
        steers: Sequence[PendingSteer],
        *,
        prior_replies: Sequence[str] = (),
    ) -> tuple[str, list[AttachmentRef]]:
        return self._fallback.build_followup_prompt(steers, prior_replies=prior_replies)


__all__ = [
    "AgnoNativeSteering",
    "PostRunFollowupSteering",
    "SteeringAdapter",
]
