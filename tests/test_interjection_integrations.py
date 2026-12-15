"""Integration tests for RelayApp, LongRunManager, and FastAPI router interjection."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from ag_ui.core import EventType
from agno.db.in_memory import InMemoryDb
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agno_harness import (
    AgentRuntime,
    ChannelEvent,
    ConversationKey,
    InMemoryCustomEventStore,
    InterjectionConfig,
    LongRunManager,
    OutboundMessage,
    RelayApp,
    TaskRelation,
    enable_interjection,
    make_agui_router,
)
from agno_harness.channels.base import BaseChannel
from agno_harness.stores import InMemoryRunEventLog, Stores

from .conftest import FakeAgent, content, make_input, run_completed


class _StubChannel(BaseChannel):
    def __init__(self, name: str = "teams") -> None:
        super().__init__(name)
        self.sent: list[OutboundMessage] = []
        self.acks: list[str] = []
        self.settled: list[tuple[Any, str]] = []
        self.typing_events: list[bool] = []

    async def ack(self, event: ChannelEvent, emoji: str = "👀") -> Any:
        token = f"ack-{event.event_id}"
        self.acks.append(token)
        return token

    async def settle(self, destination: ConversationKey, ack_token: Any, emoji: str = "✅") -> None:
        self.settled.append((ack_token, emoji))

    async def typing(self, destination: ConversationKey, active: bool) -> None:
        self.typing_events.append(active)

    async def send(self, destination: ConversationKey, message: OutboundMessage) -> None:
        self.sent.append(message)


class _GatedFakeAgent:
    def __init__(self, gates: list[asyncio.Event], replies: list[str]) -> None:
        self.gates = list(gates)
        self.replies = list(replies)
        self.calls: list[str] = []
        self.db = None

    def arun(self, **kwargs: Any):
        self.calls.append(str(kwargs.get("input") or ""))
        gate = self.gates.pop(0) if self.gates else None
        reply = self.replies.pop(0) if self.replies else "done"
        return self._stream(gate, reply)

    async def _stream(self, gate: asyncio.Event | None, reply: str):
        if gate is not None:
            await gate.wait()
        yield content(reply)
        yield run_completed(reply)


class _ClassifierModel:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.id = "fast-clf"
        self._responses = list(responses)

    async def aresponse(self, messages: list[Any], **kwargs: Any) -> Any:
        item = self._responses.pop(0)
        return SimpleNamespace(content=json.dumps(item, ensure_ascii=False))


async def test_relay_app_interjection_reply_only_and_steer() -> None:
    gate1 = asyncio.Event()
    agent = _GatedFakeAgent([gate1, None], ["Task A finished", "Adjusted Task A"])  # type: ignore[list-item]
    runtime = AgentRuntime(agent=agent)
    clf_model = _ClassifierModel(
        [
            {"intent": "reply_only", "reply": "Task A is running.", "confidence": 0.95},
            {"intent": "steer_active", "reply": "Got it, will adjust!", "confidence": 0.95},
        ]
    )
    relay = RelayApp(runtime=runtime)
    enable_interjection(
        runtime,
        relay=relay,
        model=clf_model,
        config=InterjectionConfig(burst_window_ms=0),
    )
    ch = _StubChannel("teams")
    relay.add_channel(ch)
    key = ConversationKey(platform="teams", chat_id="c1", sender_id="u1", is_direct_message=True)

    # Start Task A in background
    t_main = asyncio.create_task(
        relay.handle_event(ch, ChannelEvent(event_id="e1", key=key, text="Run long Task A"))
    )
    await asyncio.sleep(0.05)

    # Interject 1: reply_only -> immediate reply, settles its own ack, NEVER clears typing
    await relay.handle_event(ch, ChannelEvent(event_id="e2", key=key, text="How is it going?"))
    assert any(m.text == "Task A is running." for m in ch.sent)
    assert ("ack-e2", "✅") in ch.settled
    assert False not in ch.typing_events

    # Interject 2: steer_active
    await relay.handle_event(ch, ChannelEvent(event_id="e3", key=key, text="Use table format"))
    assert any(m.text == "Got it, will adjust!" for m in ch.sent)

    # Release Task A -> automatically runs steer follow-up
    gate1.set()
    await t_main
    assert len(agent.calls) == 2
    assert "Use table format" in agent.calls[1]
    assert any(m.text == "Adjusted Task A" for m in ch.sent)


async def test_longrun_manager_intercepts_concurrent_start_and_chains_next_run() -> None:
    gate1 = asyncio.Event()
    agent = _GatedFakeAgent([gate1, None], ["Answer A", "Answer B"])  # type: ignore[list-item]
    db = InMemoryDb()
    log = InMemoryRunEventLog()
    custom_store = InMemoryCustomEventStore()
    runtime = AgentRuntime(
        agent=agent,
        db=db,
        stores=Stores(event_log=log, custom_events=custom_store),
    )
    clf_model = _ClassifierModel(
        [
            {
                "intent": "queue_followup",
                "reply": "Queued after A!",
                "task_summary": "Run B",
                "confidence": 0.95,
            }
        ]
    )
    long_runs = LongRunManager(runtime, log=log)
    enable_interjection(
        runtime,
        long_runs=long_runs,
        model=clf_model,
        config=InterjectionConfig(burst_window_ms=0),
    )

    rec1 = await long_runs.start(make_input("Run A", thread_id="t-1", run_id="run-a"), user_id="u1")
    await asyncio.sleep(0.05)

    # Second concurrent start on same thread_id is intercepted into interjection (returns rec1)
    rec2 = await long_runs.start(
        make_input("Now do B", thread_id="t-1", run_id="run-b"), user_id="u1"
    )
    assert rec2.run_id == rec1.run_id
    assert len(agent.calls) == 1

    # Release Run A -> drains Run B and emits interjection.next_run before closing Run A
    gate1.set()
    await asyncio.sleep(0.15)

    assert len(agent.calls) == 2
    assert "Now do B" in agent.calls[1]

    frames_a = [f.event async for f in long_runs.attach("run-a", user_id="u1")]
    custom_names = [f["name"] for f in frames_a if f.get("type") == EventType.CUSTOM.value]
    assert "interjection.reply" in custom_names
    assert "interjection.next_run" in custom_names
    next_ev = next(f for f in frames_a if f.get("name") == "interjection.next_run")
    next_run_id = next_ev["value"]["runId"]
    frames_b = [f.event async for f in long_runs.attach(next_run_id, user_id="u1")]
    assert any(f.get("delta") == "Answer B" for f in frames_b)

    # Also persisted to custom_events store for /messages fallback
    saved_customs = await custom_store.list_by_thread("t-1")
    assert any(c["name"] == "interjection.reply" for c in saved_customs)


def test_router_opt_in_routes_ownership_and_validation() -> None:
    # 1. Without interjection, routes do NOT exist
    rt_plain = AgentRuntime(agent=FakeAgent([content("hi"), run_completed()]))
    app_plain = FastAPI()
    app_plain.include_router(make_agui_router(rt_plain, allow_anonymous=True))
    c_plain = TestClient(app_plain)
    assert c_plain.get("/api/v1/threads/t1/queue").status_code == 404

    # 2. With interjection enabled + user resolver, ownership & task_id validation enforced
    log = InMemoryRunEventLog()
    rt = AgentRuntime(
        agent=FakeAgent([content("hi"), run_completed()]),
        stores=Stores(event_log=log),
    )
    long_runs = LongRunManager(rt, log=log)
    clf_model = _ClassifierModel([])
    addon = enable_interjection(rt, long_runs=long_runs, model=clf_model)

    def resolve_user(req) -> str | None:
        return req.headers.get("x-user")

    app = FastAPI()
    app.include_router(
        make_agui_router(
            rt, resolve_user_id=resolve_user, allow_anonymous=False, long_runs=long_runs
        )
    )
    client = TestClient(app)

    import asyncio as _aio

    _aio.run(rt.stores.threads.start_turn("t-owned", user_id="alice", run_id="r1", title="Alice"))
    qt = _aio.run(addon.store.add_queued_task("t-owned", TaskRelation.FOLLOWUP, "Task 2", "Do 2"))

    # Bob cannot inspect or mutate Alice's thread -> indistinguishable 404
    assert client.get("/api/v1/threads/t-owned/queue", headers={"x-user": "bob"}).status_code == 404
    assert (
        client.post(
            "/api/v1/threads/t-owned/interject",
            headers={"x-user": "bob"},
            json={"text": "hijack"},
        ).status_code
        == 404
    )

    # Alice sees queue, validates malformed task_id (400), prioritizes & cancels valid task_id
    q_resp = client.get("/api/v1/threads/t-owned/queue", headers={"x-user": "alice"})
    assert q_resp.status_code == 200
    assert q_resp.json()["queued"][0]["id"] == qt.id

    bad_id = client.delete("/api/v1/threads/t-owned/queue/invalid-id", headers={"x-user": "alice"})
    assert bad_id.status_code == 400

    prio = client.post(
        f"/api/v1/threads/t-owned/queue/{qt.id}/prioritize", headers={"x-user": "alice"}
    )
    assert prio.status_code == 200

    del_resp = client.delete(f"/api/v1/threads/t-owned/queue/{qt.id}", headers={"x-user": "alice"})
    assert del_resp.status_code == 200
    assert del_resp.json()["queue"]["queued"] == []


async def test_hitl_pause_preserves_queue_and_steers_until_resume() -> None:
    """When a run pauses for HITL (paused=True), queued tasks & steers wait until resumed run finishes."""
    rt = AgentRuntime(agent=FakeAgent([content("ok"), run_completed()]))
    addon = enable_interjection(rt, model=_ClassifierModel([]))

    await addon.register_active_run("t-hitl", "run-1", "Task 1", task_id="qt_active")
    await addon.store.add_steer("t-hitl", "run-1", "Keep formatting concise")
    queued = await addon.store.add_queued_task(
        "t-hitl", TaskRelation.FOLLOWUP, "Task 2", "Run Task 2 afterwards"
    )

    # HITL pause: unregisters active run WITHOUT consuming steers or popping Task 2
    plan_paused = await addon.finish_active_run_and_pop_next("t-hitl", "run-1", paused=True)
    assert plan_paused is None
    assert not addon.is_active("t-hitl")
    assert len(await addon.store.list_pending_steers("t-hitl")) == 1
    remaining = await addon.store.list_queued_tasks("t-hitl")
    assert [t.id for t in remaining] == [queued.id]

    # Resumed run finishes normally -> consumes steer first, then Task 2 remains ready
    await addon.register_active_run("t-hitl", "run-1-resume", "Task 1 (resumed)")
    plan_steer = await addon.finish_active_run_and_pop_next("t-hitl", "run-1-resume")
    assert plan_steer is not None
    assert plan_steer.kind == "steer_followup"
    assert "Keep formatting concise" in plan_steer.prompt

    # After steer follow-up finishes -> Task 2 is popped
    await addon.register_active_run("t-hitl", "run-1-steer", plan_steer.prompt)
    plan_next = await addon.finish_active_run_and_pop_next("t-hitl", "run-1-steer")
    assert plan_next is not None
    assert plan_next.kind == "queued_task"
    assert plan_next.task_id == queued.id
