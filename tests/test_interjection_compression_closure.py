"""Tests for closure.py crash synthesis and pre-task boundary compression."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agno.db.in_memory import InMemoryDb
from agno.db.sqlite import SqliteDb
from agno.models.message import Message
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from agno.session.agent import AgentSession

from agno_harness.interjection.compression import compress_before_new_task
from agno_harness.runtime.closure import (
    attach_checkpoint_to_session,
    install_sealed_history_hook,
    seal_session_run,
)
from agno_harness.runtime.compression import SmartCompressionManager


class _FakeCompressModel:
    def __init__(self, reply: str = "# CONTEXT CHECKPOINT\n- Task A archived.") -> None:
        self.id = "fake-compress"
        self.reply = reply
        self.seen_messages: list[list[Any]] = []

    async def aresponse(self, messages: list[Any], **kwargs: Any) -> Any:
        self.seen_messages.append(messages)
        return SimpleNamespace(content=self.reply)


async def test_seal_does_not_corrupt_prior_run_and_synthesizes_crashed_run(tmp_path: Path) -> None:
    install_sealed_history_hook()
    db = SqliteDb(db_file=str(tmp_path / "crash.db"))
    sid = "sess-crash"

    healthy_run = RunOutput(
        run_id="run-healthy",
        agent_id="agent",
        session_id=sid,
        status=RunStatus.completed,
        content="All good",
        messages=[
            Message(role="user", content="Hi"),
            Message(role="assistant", content="All good"),
        ],
    )
    db.upsert_session(AgentSession(session_id=sid, agent_id="agent", runs=[healthy_run]))
    db.upsert_run(healthy_run, session_id=sid)

    # Without synthesize_if_missing, missing run_id MUST NOT touch run-healthy
    ok_missing = await seal_session_run(db, sid, "run-crashed", reason="OOM")
    assert ok_missing is False
    loaded = db.get_session(session_id=sid)
    assert loaded is not None
    assert not (loaded.runs[0].metadata or {}).get("sealed")

    # With synthesize_if_missing=True, creates a synthetic sealed RunOutput from progress_snapshot
    ok_synth = await seal_session_run(
        db,
        sid,
        "run-crashed",
        reason="App restarted mid-task",
        synthesize_if_missing=True,
        fallback_task_text="Analyze 2026 sales",
        progress_snapshot={
            "task_summary": "Analyze 2026 sales",
            "recent_tools": [{"tool_name": "read_csv", "status": "done"}],
            "partial_text_tail": "Loaded 1200 rows.",
        },
    )
    assert ok_synth is True

    reloaded = SqliteDb(db_file=str(tmp_path / "crash.db")).get_session(session_id=sid)
    assert reloaded is not None
    crashed_run = next((r for r in reloaded.runs if r.run_id == "run-crashed"), None)
    assert crashed_run is not None
    assert crashed_run.metadata["sealed"] is True
    assert crashed_run.metadata["synthesized_from_crash"] is True
    assert not (reloaded.runs[0].metadata or {}).get("sealed")

    hist = reloaded.get_messages()
    contents = [m.content for m in hist]
    assert any("Analyze 2026 sales" in str(c) for c in contents)
    assert any("Loaded 1200 rows." in str(c) for c in contents)


async def test_task_boundary_checkpoint_skips_reemitting_cp_run_and_compress_thresholds() -> None:
    install_sealed_history_hook()
    db = InMemoryDb()
    sid = "sess-boundary"

    run_a = RunOutput(
        run_id="run-a",
        agent_id="agent",
        session_id=sid,
        status=RunStatus.completed,
        messages=[
            Message(role="user", content="Task A: big analysis " + ("x" * 200)),
            Message(
                role="assistant",
                content="Calling tool",
                tool_calls=[{"id": "t1", "function": {"name": "calc"}}],
            ),
            Message(role="tool", tool_call_id="t1", content="result " + ("y" * 200)),
            Message(role="assistant", content="Task A full verbose final output"),
        ],
    )
    db.upsert_session(AgentSession(session_id=sid, runs=[run_a]))

    model = _FakeCompressModel()
    events: list[Any] = []

    async def emit(ev: Any) -> None:
        events.append(ev)

    # Below high thresholds -> skipped
    res_skip = await compress_before_new_task(
        db, sid, model=model, task_id="qt_b", min_tokens=999999, min_tools=99, emit_event_fn=emit
    )
    assert res_skip["phase"] == "skipped"
    assert len(model.seen_messages) == 0

    # Above tool threshold -> compresses and attaches mode="task_boundary"
    res_ok = await compress_before_new_task(
        db, sid, model=model, task_id="qt_b", min_tokens=999999, min_tools=1, emit_event_fn=emit
    )
    assert res_ok["phase"] == "completed"
    assert res_ok["compressed"] is True

    loaded = db.get_session(session_id=sid)
    assert loaded is not None
    msgs = loaded.get_messages()
    # Must contain ONLY [Context Checkpoint] + ack, NOT Task A's duplicate verbose output!
    assert len(msgs) == 2
    assert msgs[0].name == "context_checkpoint"
    assert "Task A archived." in msgs[0].content
    assert not any("Task A full verbose final output" in str(m.content) for m in msgs)


async def test_smart_compression_guards_consecutive_user_messages() -> None:
    model = _FakeCompressModel()
    mgr = SmartCompressionManager(model=None, trigger_token_limit=0, min_messages=1)
    msgs = [
        Message(role="system", content="Sys"),
        Message(role="user", content="Steer message ending with user role"),
    ]
    await mgr.acompress(msgs, model=model)  # type: ignore[arg-type]
    sent = model.seen_messages[0]
    roles = [m.role for m in sent]
    # Must NOT have consecutive user -> user
    assert all(not (roles[i] == "user" and roles[i + 1] == "user") for i in range(len(roles) - 1))


async def test_attach_checkpoint_still_works_normally() -> None:
    db = InMemoryDb()
    run1 = RunOutput(
        run_id="r1",
        agent_id="agent",
        session_id="s1",
        status=RunStatus.completed,
        messages=[Message(role="user", content="Q1"), Message(role="assistant", content="A1")],
    )
    db.upsert_session(AgentSession(session_id="s1", agent_id="agent", runs=[run1]))
    ok = await attach_checkpoint_to_session(db, "s1", "r1", {"content": "# CP"})
    assert ok is True
