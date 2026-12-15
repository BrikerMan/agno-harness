"""InterjectionAddon — opt-in coordinator for live mid-run interjections and task queues."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import BaseEvent

from .classifier import InterjectionClassifier, resolve_classifier_model
from .progress import ProgressRegistry, ProgressTrackerModule
from .steering import PostRunFollowupSteering, SteeringAdapter
from .store import InMemoryInterjectionStore, InterjectionStore
from .types import (
    AttachmentRef,
    InterjectionConfig,
    InterjectionDecision,
    InterjectionInput,
    InterjectionIntent,
    InterjectionResult,
    InterruptMode,
    NextTurnPlan,
    PauseReason,
    QueuedTask,
    TaskRelation,
    build_queue_updated_event,
    build_received_event,
    build_reply_event,
    build_steer_applied_event,
    new_interjection_id,
    sanitize_preview,
)

logger = logging.getLogger(__name__)

CancelFn = Callable[[], Awaitable[Any]]
WaitDoneFn = Callable[[], Awaitable[Any]]
EmitEventFn = Callable[[BaseEvent], Awaitable[None]]


@dataclass
class ActiveRun:
    """In-flight run registration tracked per session."""

    session_id: str
    run_id: str
    generation: int
    task_text: str
    task_summary: str
    task_id: str | None = None
    status: str = "running"
    interrupt_action: str | None = None
    cancel_fn: CancelFn | None = None
    wait_done_fn: WaitDoneFn | None = None
    emit_event_fn: EmitEventFn | None = None
    prior_replies: list[str] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)


@dataclass
class _BurstBatch:
    inputs: list[InterjectionInput]
    done: asyncio.Event = field(default_factory=asyncio.Event)
    result: InterjectionResult | None = None
    error: BaseException | None = None


class InterjectionAddon:
    """Reusable, opt-in live interjection & multi-task queue coordinator."""

    def __init__(
        self,
        runtime: Any | None = None,
        *,
        model: Any | Callable[[], Any] | None = None,
        store: InterjectionStore | None = None,
        steering: SteeringAdapter | None = None,
        config: InterjectionConfig | None = None,
        progress_registry: ProgressRegistry | None = None,
    ) -> None:
        cfg = config or InterjectionConfig()
        if model is not None:
            cfg = InterjectionConfig(
                model=model,
                store=cfg.store,
                steering=cfg.steering,
                timeout_seconds=cfg.timeout_seconds,
                burst_window_ms=cfg.burst_window_ms,
                interrupt_confidence_threshold=cfg.interrupt_confidence_threshold,
                record_reply_in_history=cfg.record_reply_in_history,
                classifier_fallback_intent=cfg.classifier_fallback_intent,
                interrupt_wait_timeout_s=cfg.interrupt_wait_timeout_s,
                pre_new_task_compress_min_tokens=cfg.pre_new_task_compress_min_tokens,
                pre_new_task_compress_min_tools=cfg.pre_new_task_compress_min_tools,
                persona_hint=cfg.persona_hint,
                max_queued_per_session=cfg.max_queued_per_session,
            )
        self.config = cfg
        self.runtime = runtime
        self.store: InterjectionStore = store or cfg.store or InMemoryInterjectionStore()
        self.steering: SteeringAdapter = steering or cfg.steering or PostRunFollowupSteering()
        self.progress_registry = progress_registry or ProgressRegistry(store=self.store)
        self.progress_registry.bind_store(self.store)
        self.progress_module = ProgressTrackerModule(registry=self.progress_registry)
        self.classifier = InterjectionClassifier(self.config)

        self._classify_locks: dict[str, asyncio.Lock] = {}
        self._state_locks: dict[str, asyncio.Lock] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._active_runs: dict[str, ActiveRun] = {}
        self._generations: dict[str, int] = {}
        self._burst_batches: dict[str, _BurstBatch] = {}

        if runtime is not None:
            self.attach_runtime(runtime)

    def attach_runtime(self, runtime: Any) -> None:
        """Idempotently attach ``ProgressTrackerModule`` to ``runtime``."""
        if self.runtime is None:
            self.runtime = runtime
        modules = getattr(runtime, "modules", None)
        reg = getattr(runtime, "register_module", None)
        if modules is not None and callable(reg):
            existing = next(
                (m for m in modules if getattr(m, "name", None) == self.progress_module.name),
                None,
            )
            if existing is None:
                reg(self.progress_module)

    def resolve_model(self, runtime: Any | None = None) -> Any:
        return resolve_classifier_model(self.config, runtime=runtime or self.runtime)

    def _classify_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._classify_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._classify_locks[session_id] = lock
        return lock

    def _state_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._state_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._state_locks[session_id] = lock
        return lock

    def send_lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._send_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._send_locks[session_id] = lock
        return lock

    def is_active(self, session_id: str) -> bool:
        return session_id in self._active_runs

    def active_run_for(self, session_id: str) -> ActiveRun | None:
        return self._active_runs.get(session_id)

    async def register_active_run(
        self,
        session_id: str,
        run_id: str,
        task_text: str,
        *,
        task_summary: str | None = None,
        task_id: str | None = None,
        cancel_fn: CancelFn | None = None,
        wait_done_fn: WaitDoneFn | None = None,
        emit_event_fn: EmitEventFn | None = None,
    ) -> ActiveRun:
        """Register an in-flight run for ``session_id``."""
        async with self._state_lock(session_id):
            gen = self._generations.get(session_id, 0) + 1
            self._generations[session_id] = gen
            summary = task_summary or sanitize_preview(task_text, max_chars=80)
            active = ActiveRun(
                session_id=session_id,
                run_id=run_id,
                generation=gen,
                task_text=task_text,
                task_summary=summary,
                task_id=task_id,
                cancel_fn=cancel_fn,
                wait_done_fn=wait_done_fn,
                emit_event_fn=emit_event_fn,
            )
            self._active_runs[session_id] = active
            snap = self.progress_registry.get(session_id)
            if snap is None or snap.run_id != run_id:
                self.progress_registry.start_run(
                    session_id=session_id, run_id=run_id, task_text=task_text
                )
            return active

    async def build_queue_snapshot(
        self,
        session_id: str,
        *,
        transitioning_to: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        active = self._active_runs.get(session_id)
        steers = await self.store.list_pending_steers(session_id)
        queued = await self.store.list_queued_tasks(session_id, include_paused=True)
        paused_reason: PauseReason | None = next(
            (t.pause_reason for t in queued if t.status == "paused" and t.pause_reason), None
        )
        return {
            "sessionId": session_id,
            "activeTask": (
                {
                    "runId": active.run_id,
                    "taskId": active.task_id,
                    "summary": active.task_summary,
                    "status": active.status,
                    "steers": [s.to_wire_dict() for s in steers],
                }
                if active is not None
                else None
            ),
            "transitioningTo": transitioning_to,
            "queued": [t.to_wire_dict() for t in queued],
            "pausedReason": paused_reason,
        }

    async def handle_interjection(
        self,
        session_id: str,
        incoming: InterjectionInput,
        *,
        runtime: Any | None = None,
        recent_turns: list[str] | tuple[str, ...] = (),
        burst_window_ms: int | None = None,
    ) -> InterjectionResult:
        """Handle a new user message arriving while a session may be active."""
        eff_burst = (
            self.config.burst_window_ms if burst_window_ms is None else max(0, burst_window_ms)
        )
        if _is_instant_stop_text(incoming.text):
            eff_burst = 0

        if eff_burst > 0:
            batch = self._burst_batches.get(session_id)
            if batch is not None:
                batch.inputs.append(incoming)
                await batch.done.wait()
                if batch.error is not None:
                    raise batch.error
                assert batch.result is not None
                return InterjectionResult(
                    id=batch.result.id,
                    decision=InterjectionDecision(
                        intent=batch.result.decision.intent,
                        reply="",
                        target_task_id=batch.result.decision.target_task_id,
                        task_kind=batch.result.decision.task_kind,
                        task_summary=batch.result.decision.task_summary,
                        interrupt_mode=batch.result.decision.interrupt_mode,
                        confidence=batch.result.decision.confidence,
                        reason="coalesced_in_burst_batch",
                    ),
                    bypassed_idle=False,
                    needs_kickstart=False,
                    queue_snapshot=batch.result.queue_snapshot,
                )

            batch = _BurstBatch(inputs=[incoming])
            self._burst_batches[session_id] = batch
            try:
                await asyncio.sleep(eff_burst / 1000.0)
                if self._burst_batches.get(session_id) is batch:
                    self._burst_batches.pop(session_id, None)
                merged = _coalesce_inputs(batch.inputs)
                result = await self._classify_and_apply(
                    session_id, merged, runtime=runtime, recent_turns=recent_turns
                )
                batch.result = result
                return result
            except BaseException as exc:
                if self._burst_batches.get(session_id) is batch:
                    self._burst_batches.pop(session_id, None)
                batch.error = exc
                raise
            finally:
                batch.done.set()

        return await self._classify_and_apply(
            session_id, incoming, runtime=runtime, recent_turns=recent_turns
        )

    async def _classify_and_apply(
        self,
        session_id: str,
        incoming: InterjectionInput,
        *,
        runtime: Any | None = None,
        recent_turns: list[str] | tuple[str, ...] = (),
    ) -> InterjectionResult:
        ij_id = new_interjection_id()
        async with self._classify_lock(session_id):
            # Re-check active run AFTER any burst wait and BEFORE calling the classifier LLM.
            active = self._active_runs.get(session_id)
            if active is None:
                return InterjectionResult(
                    id=ij_id,
                    decision=InterjectionDecision(
                        intent=InterjectionIntent.QUEUE_FOLLOWUP,
                        reply="",
                        reason="bypassed_idle",
                    ),
                    bypassed_idle=True,
                    coalesced_input=incoming,
                )

            seen_run_id = active.run_id
            seen_gen = active.generation
            progress = self.progress_registry.get(session_id) or await self.store.get_progress(
                session_id
            )
            steers = await self.store.list_pending_steers(session_id)
            queued = await self.store.list_queued_tasks(session_id, include_paused=True)

            decision = await self.classifier.classify(
                incoming=incoming,
                progress=progress,
                active_steers=steers,
                queued_tasks=queued,
                recent_turns=recent_turns,
                runtime=runtime or self.runtime,
            )

            cancel_fn: CancelFn | None = None
            wait_done_fn: WaitDoneFn | None = None
            emit_fn: EmitEventFn | None = active.emit_event_fn
            needs_kickstart = False
            events_to_emit: list[BaseEvent] = []

            async with self._state_lock(session_id):
                cur_active = self._active_runs.get(session_id)
                emit_fn = cur_active.emit_event_fn if cur_active is not None else emit_fn
                now = time.time()
                active_run_id = cur_active.run_id if cur_active is not None else seen_run_id

                # TOCTOU reconciliation when active run changed during classification
                if cur_active is None:
                    decision, needs_kickstart = await self._apply_when_idle(
                        session_id, decision, incoming
                    )
                elif cur_active.generation != seen_gen:
                    decision, needs_kickstart, cancel_pair = await self._apply_when_gen_changed(
                        session_id, cur_active, decision, incoming
                    )
                    if cancel_pair is not None:
                        cancel_fn, wait_done_fn = cancel_pair
                else:
                    decision, cancel_pair = await self._apply_when_same_active(
                        session_id, cur_active, decision, incoming, runtime=runtime or self.runtime
                    )
                    if cancel_pair is not None:
                        cancel_fn, wait_done_fn = cancel_pair

                if (
                    cur_active is not None
                    and decision.reply
                    and decision.intent is InterjectionIntent.STEER_ACTIVE
                ):
                    cur_active.prior_replies.append(decision.reply)

                snapshot = await self.build_queue_snapshot(session_id)
                if emit_fn is not None:
                    events_to_emit.append(
                        build_received_event(
                            interjection_id=ij_id,
                            session_id=session_id,
                            active_run_id=active_run_id,
                            content=incoming.text,
                            origin=incoming.origin,
                            timestamp=now,
                        )
                    )
                    events_to_emit.append(
                        build_reply_event(
                            interjection_id=ij_id,
                            active_run_id=active_run_id,
                            user_text=incoming.text,
                            attachments=list(incoming.attachments),
                            decision=decision,
                            timestamp=now,
                            client_message_id=incoming.client_message_id,
                        )
                    )
                    events_to_emit.append(build_queue_updated_event(snapshot))

            if emit_fn is not None:
                for ev in events_to_emit:
                    with contextlib.suppress(Exception):
                        await emit_fn(ev)

            # Execute interrupt cancellation strictly OUTSIDE state_lock (anti-deadlock).
            if cancel_fn is not None:
                with contextlib.suppress(Exception):
                    await cancel_fn()
                if wait_done_fn is not None:
                    try:
                        await asyncio.wait_for(
                            wait_done_fn(), timeout=self.config.interrupt_wait_timeout_s
                        )
                    except TimeoutError:
                        logger.warning(
                            "Timed out waiting %.1fs for cancelled run in session %s",
                            self.config.interrupt_wait_timeout_s,
                            session_id,
                        )
                async with self._state_lock(session_id):
                    if (
                        self._active_runs.get(session_id) is None
                        and decision.intent is InterjectionIntent.INTERRUPT
                        and decision.interrupt_mode is InterruptMode.REPLACE
                    ):
                        pending_q = await self.store.list_queued_tasks(
                            session_id, include_paused=False
                        )
                        if pending_q:
                            needs_kickstart = True
                    snapshot = await self.build_queue_snapshot(session_id)

            return InterjectionResult(
                id=ij_id,
                decision=decision,
                bypassed_idle=False,
                needs_kickstart=needs_kickstart,
                queue_snapshot=snapshot,
            )

    async def _apply_when_idle(
        self,
        session_id: str,
        decision: InterjectionDecision,
        incoming: InterjectionInput,
    ) -> tuple[InterjectionDecision, bool]:
        intent = decision.intent
        if intent is InterjectionIntent.REPLY_ONLY:
            return decision, False

        if intent is InterjectionIntent.INTERRUPT:
            if decision.interrupt_mode is InterruptMode.STOP_ONLY:
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.REPLY_ONLY,
                        reply="当前任务刚刚已完成。",
                        confidence=decision.confidence,
                        reason="active_finished_before_stop",
                    ),
                    False,
                )
            task = await self._enqueue_task_bounded(
                session_id,
                TaskRelation.NEW_TASK,
                decision.task_summary or sanitize_preview(incoming.text, max_chars=80),
                incoming.text,
                attachments=incoming.attachments,
                origin=incoming.origin,
                front=True,
                metadata=incoming.metadata,
            )
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.QUEUE_NEW_TASK,
                    reply=decision.reply or "当前任务刚完成，立即为你开始这项新任务。",
                    target_task_id=task.id,
                    task_kind=TaskRelation.NEW_TASK,
                    task_summary=task.summary,
                    confidence=decision.confidence,
                    reason="replace_converted_to_immediate_after_finish",
                ),
                True,
            )

        if intent is InterjectionIntent.STEER_ACTIVE:
            summary = decision.task_summary or sanitize_preview(incoming.text, max_chars=48)
            task = await self._enqueue_task_bounded(
                session_id,
                TaskRelation.FOLLOWUP,
                summary,
                incoming.text,
                attachments=incoming.attachments,
                origin=incoming.origin,
                front=True,
                metadata=incoming.metadata,
            )
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.QUEUE_FOLLOWUP,
                    reply=decision.reply or "刚才的任务已收尾，我马上按你的补充接着处理。",
                    target_task_id=task.id,
                    task_kind=TaskRelation.FOLLOWUP,
                    task_summary=task.summary,
                    confidence=decision.confidence,
                    reason="steer_converted_to_followup_after_finish",
                ),
                True,
            )

        if intent is InterjectionIntent.AMEND_QUEUED and decision.target_task_id:
            amended = await self.store.amend_queued_task(
                session_id,
                decision.target_task_id,
                incoming.text,
                summary=decision.task_summary,
                attachments=incoming.attachments,
            )
            if amended is not None:
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.AMEND_QUEUED,
                        reply=decision.reply,
                        target_task_id=amended.id,
                        task_summary=amended.summary,
                        confidence=decision.confidence,
                        reason=decision.reason,
                        degraded_reason=decision.degraded_reason,
                    ),
                    False,
                )
            task = await self._enqueue_task_bounded(
                session_id,
                TaskRelation.FOLLOWUP,
                decision.task_summary or sanitize_preview(incoming.text, max_chars=48),
                incoming.text,
                attachments=incoming.attachments,
                origin=incoming.origin,
                metadata=incoming.metadata,
            )
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.QUEUE_FOLLOWUP,
                    reply=decision.reply or "原排队任务已执行完，已将这条补充排为后续任务。",
                    target_task_id=task.id,
                    task_kind=TaskRelation.FOLLOWUP,
                    task_summary=task.summary,
                    confidence=decision.confidence,
                    reason="amend_target_missing_after_finish",
                ),
                True,
            )

        if intent is InterjectionIntent.CANCEL_QUEUED and decision.target_task_id:
            cancelled = await self.store.cancel_queued_task(session_id, decision.target_task_id)
            if not cancelled:
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.REPLY_ONLY,
                        reply="该任务已经开始或已结束，无需再取消排队。",
                        confidence=decision.confidence,
                        reason="cancel_target_missing_after_finish",
                    ),
                    False,
                )
            return decision, False

        # QUEUE_FOLLOWUP / QUEUE_NEW_TASK when active just went idle -> enqueue & kickstart
        rel = (
            TaskRelation.NEW_TASK
            if intent is InterjectionIntent.QUEUE_NEW_TASK
            else TaskRelation.FOLLOWUP
        )
        task = await self._enqueue_task_bounded(
            session_id,
            rel,
            decision.task_summary or sanitize_preview(incoming.text, max_chars=80),
            incoming.text,
            attachments=incoming.attachments,
            origin=incoming.origin,
            metadata=incoming.metadata,
        )
        return (
            InterjectionDecision(
                intent=intent,
                reply=decision.reply,
                target_task_id=task.id,
                task_kind=rel,
                task_summary=task.summary,
                confidence=decision.confidence,
                reason=decision.reason,
                degraded_reason=decision.degraded_reason,
            ),
            True,
        )

    async def _apply_when_gen_changed(
        self,
        session_id: str,
        cur_active: ActiveRun,
        decision: InterjectionDecision,
        incoming: InterjectionInput,
    ) -> tuple[InterjectionDecision, bool, tuple[CancelFn | None, WaitDoneFn | None] | None]:
        # If amending a task that was JUST promoted to active, redirect cleanly to steer_active!
        if (
            decision.intent is InterjectionIntent.AMEND_QUEUED
            and decision.target_task_id
            and cur_active.task_id == decision.target_task_id
        ):
            steer_summary = decision.task_summary or sanitize_preview(incoming.text, max_chars=48)
            await self.store.add_steer(
                session_id,
                cur_active.run_id,
                incoming.text,
                summary=steer_summary,
                attachments=list(incoming.attachments),
                origin=incoming.origin,
            )
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.STEER_ACTIVE,
                    reply=decision.reply or "这个任务刚刚开始执行，已将你的补充直接并入当前任务。",
                    target_task_id=cur_active.task_id,
                    task_summary=steer_summary,
                    confidence=decision.confidence,
                    reason="amend_redirected_to_promoted_active",
                ),
                False,
                None,
            )

        # Never blindly cancel a newly-started task on an old stop_only classification
        if (
            decision.intent is InterjectionIntent.INTERRUPT
            and decision.interrupt_mode is InterruptMode.STOP_ONLY
        ):
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.REPLY_ONLY,
                    reply="上一项任务已结束，目前已切换到下一项任务；如需停止当前任务请再次确认。",
                    confidence=decision.confidence,
                    reason="generation_changed_skip_stale_stop",
                ),
                False,
                None,
            )

        new_decision, cancel_pair = await self._apply_when_same_active(
            session_id, cur_active, decision, incoming, runtime=self.runtime
        )
        return new_decision, False, cancel_pair

    async def _apply_when_same_active(
        self,
        session_id: str,
        cur_active: ActiveRun,
        decision: InterjectionDecision,
        incoming: InterjectionInput,
        *,
        runtime: Any | None = None,
    ) -> tuple[InterjectionDecision, tuple[CancelFn | None, WaitDoneFn | None] | None]:
        intent = decision.intent

        if intent is InterjectionIntent.REPLY_ONLY:
            return decision, None

        if intent is InterjectionIntent.STEER_ACTIVE:
            steer_summary = decision.task_summary or sanitize_preview(incoming.text, max_chars=48)
            steer = await self.store.add_steer(
                session_id,
                cur_active.run_id,
                incoming.text,
                summary=steer_summary,
                attachments=list(incoming.attachments),
                origin=incoming.origin,
            )
            agent = getattr(runtime, "agent", None) if runtime is not None else None
            injected = await self.steering.try_inject_live(
                session_id, cur_active.run_id, steer, agent=agent
            )
            if injected:
                await self.store.consume_steers(session_id, [steer.id])
            return decision, None

        if intent in (InterjectionIntent.QUEUE_FOLLOWUP, InterjectionIntent.QUEUE_NEW_TASK):
            rel = (
                TaskRelation.NEW_TASK
                if intent is InterjectionIntent.QUEUE_NEW_TASK
                else TaskRelation.FOLLOWUP
            )
            task = await self._enqueue_task_bounded(
                session_id,
                rel,
                decision.task_summary or sanitize_preview(incoming.text, max_chars=80),
                incoming.text,
                attachments=incoming.attachments,
                origin=incoming.origin,
                metadata=incoming.metadata,
            )
            return (
                InterjectionDecision(
                    intent=intent,
                    reply=decision.reply,
                    target_task_id=task.id,
                    task_kind=rel,
                    task_summary=task.summary,
                    confidence=decision.confidence,
                    reason=decision.reason,
                    degraded_reason=decision.degraded_reason,
                ),
                None,
            )

        if intent is InterjectionIntent.AMEND_QUEUED and decision.target_task_id:
            if cur_active.task_id == decision.target_task_id:
                steer_summary = decision.task_summary or sanitize_preview(
                    incoming.text, max_chars=48
                )
                await self.store.add_steer(
                    session_id,
                    cur_active.run_id,
                    incoming.text,
                    summary=steer_summary,
                    attachments=list(incoming.attachments),
                    origin=incoming.origin,
                )
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.STEER_ACTIVE,
                        reply=decision.reply or "该任务正在执行中，已并入当前任务。",
                        target_task_id=cur_active.task_id,
                        task_summary=steer_summary,
                        confidence=decision.confidence,
                        reason="amend_target_is_active",
                    ),
                    None,
                )
            amended = await self.store.amend_queued_task(
                session_id,
                decision.target_task_id,
                incoming.text,
                summary=decision.task_summary,
                attachments=incoming.attachments,
            )
            if amended is None:
                task = await self._enqueue_task_bounded(
                    session_id,
                    TaskRelation.FOLLOWUP,
                    decision.task_summary or sanitize_preview(incoming.text, max_chars=48),
                    incoming.text,
                    attachments=incoming.attachments,
                    origin=incoming.origin,
                    metadata=incoming.metadata,
                )
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.QUEUE_FOLLOWUP,
                        reply=decision.reply or "原排队任务已不在队列中，已将这条消息排入待办。",
                        target_task_id=task.id,
                        task_kind=TaskRelation.FOLLOWUP,
                        task_summary=task.summary,
                        confidence=decision.confidence,
                        reason="amend_target_not_found",
                    ),
                    None,
                )
            return (
                InterjectionDecision(
                    intent=InterjectionIntent.AMEND_QUEUED,
                    reply=decision.reply,
                    target_task_id=amended.id,
                    task_summary=amended.summary,
                    confidence=decision.confidence,
                    reason=decision.reason,
                    degraded_reason=decision.degraded_reason,
                ),
                None,
            )

        if intent is InterjectionIntent.CANCEL_QUEUED and decision.target_task_id:
            cancelled = await self.store.cancel_queued_task(session_id, decision.target_task_id)
            if not cancelled:
                return (
                    InterjectionDecision(
                        intent=InterjectionIntent.REPLY_ONLY,
                        reply="该排队任务已开始或已被取消。",
                        confidence=decision.confidence,
                        reason="cancel_target_not_found",
                    ),
                    None,
                )
            return decision, None

        if intent is InterjectionIntent.INTERRUPT:
            cur_active.status = "cancelling"
            mode = decision.interrupt_mode or InterruptMode.STOP_ONLY
            cur_active.interrupt_action = mode.value
            if mode is InterruptMode.STOP_ONLY:
                await self.store.pause_pending(session_id, reason="stopped_active")
            else:
                task = await self._enqueue_task_bounded(
                    session_id,
                    TaskRelation.NEW_TASK,
                    decision.task_summary or sanitize_preview(incoming.text, max_chars=80),
                    incoming.text,
                    attachments=incoming.attachments,
                    origin=incoming.origin,
                    front=True,
                    metadata=incoming.metadata,
                )
                decision = InterjectionDecision(
                    intent=InterjectionIntent.INTERRUPT,
                    reply=decision.reply,
                    target_task_id=task.id,
                    task_kind=TaskRelation.NEW_TASK,
                    task_summary=task.summary,
                    interrupt_mode=InterruptMode.REPLACE,
                    confidence=decision.confidence,
                    reason=decision.reason,
                )
            return decision, (cur_active.cancel_fn, cur_active.wait_done_fn)

        return decision, None

    async def _enqueue_task_bounded(
        self,
        session_id: str,
        kind: TaskRelation,
        summary: str,
        text: str,
        *,
        attachments: list[AttachmentRef] | tuple[AttachmentRef, ...] = (),
        origin: str = "web",
        front: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> QueuedTask:
        existing = await self.store.list_queued_tasks(session_id, include_paused=True)
        if len(existing) >= self.config.max_queued_per_session:
            oldest = existing[-1]
            await self.store.cancel_queued_task(session_id, oldest.id)
        return await self.store.add_queued_task(
            session_id,
            kind,
            summary,
            text,
            attachments=list(attachments),
            origin=origin,
            front=front,
            metadata=metadata,
        )

    async def finish_active_run_and_pop_next(
        self,
        session_id: str,
        run_id: str,
        *,
        error: bool = False,
        paused: bool = False,
        emit_event_fn: EmitEventFn | None = None,
    ) -> NextTurnPlan | None:
        """Unregister the finished run and return the next steer or queued turn, if any."""
        plan: NextTurnPlan | None = None
        events: list[BaseEvent] = []
        active_emit = emit_event_fn

        async with self._state_lock(session_id):
            active = self._active_runs.get(session_id)
            if active is None or active.run_id != run_id:
                return None
            self._active_runs.pop(session_id, None)
            if active_emit is None:
                active_emit = active.emit_event_fn
            if paused:
                snapshot = await self.build_queue_snapshot(session_id)
                events.append(build_queue_updated_event(snapshot))
            else:
                if active.task_id:
                    await self.store.mark_task_done(session_id, active.task_id)

                if active.interrupt_action == InterruptMode.STOP_ONLY.value:
                    snapshot = await self.build_queue_snapshot(session_id)
                    events.append(build_queue_updated_event(snapshot))
                elif error and active.interrupt_action != InterruptMode.REPLACE.value:
                    await self.store.drop_steers(session_id, target_run_id=run_id)
                    await self.store.pause_pending(session_id, reason="stopped_active")
                    snapshot = await self.build_queue_snapshot(session_id)
                    events.append(build_queue_updated_event(snapshot))
                else:
                    steers = (
                        []
                        if active.interrupt_action == InterruptMode.REPLACE.value
                        else await self.store.list_pending_steers(session_id)
                    )
                    if steers:
                        ids = [s.id for s in steers]
                        await self.store.consume_steers(session_id, ids)
                        prompt, atts = self.steering.build_followup_prompt(
                            steers, prior_replies=active.prior_replies
                        )
                        summary = sanitize_preview("; ".join(s.text for s in steers), max_chars=80)
                        events.append(
                            build_steer_applied_event(
                                session_id=session_id,
                                run_id=run_id,
                                steer_ids=ids,
                                summary=summary,
                            )
                        )
                        plan = NextTurnPlan(
                            kind="steer_followup",
                            prompt=prompt,
                            attachments=atts,
                            source_ids=ids,
                            summary=summary,
                        )
                    else:
                        if active.interrupt_action == InterruptMode.REPLACE.value:
                            await self.store.drop_steers(session_id, target_run_id=run_id)
                        nxt = await self.store.pop_next_queued_task(session_id)
                        if nxt is not None:
                            transitioning = {
                                "taskId": nxt.id,
                                "summary": nxt.summary,
                                "kind": nxt.kind.value,
                                "phase": (
                                    "compacting"
                                    if nxt.kind is TaskRelation.NEW_TASK
                                    else "starting"
                                ),
                            }
                            snapshot = await self.build_queue_snapshot(
                                session_id, transitioning_to=transitioning
                            )
                            events.append(build_queue_updated_event(snapshot))
                            plan = NextTurnPlan(
                                kind="queued_task",
                                prompt=nxt.composed_prompt(),
                                attachments=nxt.all_attachments(),
                                source_ids=[nxt.id],
                                task_id=nxt.id,
                                task_relation=nxt.kind,
                                requires_compression=(nxt.kind is TaskRelation.NEW_TASK),
                                summary=nxt.summary,
                                metadata=nxt.metadata,
                            )
                        else:
                            snapshot = await self.build_queue_snapshot(session_id)
                            events.append(build_queue_updated_event(snapshot))

        if active_emit is not None:
            for ev in events:
                with contextlib.suppress(Exception):
                    await active_emit(ev)
        return plan

    async def promote_queued_task(self, session_id: str, task_id: str) -> dict[str, Any]:
        async with self._state_lock(session_id):
            await self.store.promote_queued_task(session_id, task_id)
            snap = await self.build_queue_snapshot(session_id)
        await self._emit_snapshot(session_id, snap)
        return snap

    async def cancel_queued_task(
        self, session_id: str, task_id: str
    ) -> tuple[bool, dict[str, Any]]:
        async with self._state_lock(session_id):
            ok = await self.store.cancel_queued_task(session_id, task_id)
            snap = await self.build_queue_snapshot(session_id)
        if ok:
            await self._emit_snapshot(session_id, snap)
        return ok, snap

    async def resume_paused_queue(self, session_id: str) -> dict[str, Any]:
        async with self._state_lock(session_id):
            await self.store.resume_paused(session_id)
            snap = await self.build_queue_snapshot(session_id)
        await self._emit_snapshot(session_id, snap)
        return snap

    async def clear_session_queue(self, session_id: str) -> None:
        async with self._state_lock(session_id):
            await self.store.clear_session(session_id)
            self.progress_registry.clear(session_id)
            snap = await self.build_queue_snapshot(session_id)
        await self._emit_snapshot(session_id, snap)

    async def _emit_snapshot(self, session_id: str, snap: dict[str, Any]) -> None:
        active = self._active_runs.get(session_id)
        if active is not None and active.emit_event_fn is not None:
            with contextlib.suppress(Exception):
                await active.emit_event_fn(build_queue_updated_event(snap))


def enable_interjection(
    runtime: Any,
    *,
    relay: Any | None = None,
    long_runs: Any | None = None,
    model: Any | Callable[[], Any] | None = None,
    store: InterjectionStore | None = None,
    config: InterjectionConfig | None = None,
) -> InterjectionAddon:
    """Attach :class:`InterjectionAddon` in 1-2 lines across runtime, relay, and long-runs."""
    addon = InterjectionAddon(runtime, model=model, store=store, config=config)
    if relay is not None:
        relay.interjection = addon
    if long_runs is not None:
        long_runs.interjection = addon
    return addon


def _is_instant_stop_text(text: str) -> bool:
    norm = (text or "").strip().lower()
    return norm in {"/stop", "stop", "停止", "别跑了", "暂停"}


def _coalesce_inputs(inputs: list[InterjectionInput]) -> InterjectionInput:
    if len(inputs) == 1:
        return inputs[0]
    texts = [inp.text.strip() for inp in inputs if inp.text and inp.text.strip()]
    atts: list[AttachmentRef] = []
    for inp in inputs:
        atts.extend(inp.attachments)
    last = inputs[-1]
    return InterjectionInput(
        text="\n".join(texts),
        attachments=atts,
        origin=last.origin,
        client_message_id=last.client_message_id or inputs[0].client_message_id,
        user_id=last.user_id or inputs[0].user_id,
        metadata=dict(last.metadata),
    )


__all__ = ["ActiveRun", "InterjectionAddon", "enable_interjection"]
