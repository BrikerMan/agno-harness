"""Persistence tests for SQLAlchemyInterjectionStore and ProgressTrackerModule."""

from __future__ import annotations

from pathlib import Path

from ag_ui.core import ToolCallArgsEvent, ToolCallResultEvent, ToolCallStartEvent
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agno_harness.db import AlembicMigrator
from agno_harness.interjection import (
    AttachmentRef,
    ProgressRegistry,
    ProgressTrackerModule,
    SQLAlchemyInterjectionStore,
    TaskRelation,
    register_interjection_models,
)
from agno_harness.runtime.translator import make_run_scope
from agno_harness.stores.sql_models import DefaultRelayBase


async def test_sqlalchemy_interjection_store_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "interjection.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    sf = async_sessionmaker(engine, expire_on_commit=False)
    try:
        store = SQLAlchemyInterjectionStore(sf, auto_create=True)

        # Steers
        st1 = await store.add_steer(
            "sess-1",
            "run-1",
            "woxiangrangni jiayige zhexiantu",
            summary="添加折线图",
            attachments=[AttachmentRef(id="a1", name="data.csv", uri="/tmp/data.csv")],
        )
        pending = await store.list_pending_steers("sess-1")
        assert len(pending) == 1
        assert pending[0].id == st1.id
        assert pending[0].summary == "添加折线图"
        assert pending[0].text == "woxiangrangni jiayige zhexiantu"
        assert pending[0].to_wire_dict()["summary"] == "添加折线图"
        assert pending[0].attachments[0].name == "data.csv"

        # Queued tasks + amendments + promote + pause/resume
        qt1 = await store.add_queued_task(
            "sess-1", TaskRelation.NEW_TASK, "Book flight", "Book flight to Shenzhen"
        )
        qt2 = await store.add_queued_task(
            "sess-1", TaskRelation.FOLLOWUP, "Send summary", "Email summary"
        )
        amended = await store.amend_queued_task(
            "sess-1",
            qt1.id,
            "Window seat please",
            summary="飞往深圳航班（靠窗座）",
            attachments=[AttachmentRef(id="a2", name="id.pdf")],
        )
        assert amended is not None
        assert amended.summary == "飞往深圳航班（靠窗座）"
        assert len(amended.amendments) == 1
        assert "Window seat please" in amended.composed_prompt()

        promoted = await store.promote_queued_task("sess-1", qt2.id)
        assert [t.id for t in promoted] == [qt2.id, qt1.id]

        # pause_pending drops pending steers for crashed/stopped run and pauses queued tasks
        paused = await store.pause_pending("sess-1", reason="app_restarted")
        assert await store.list_pending_steers("sess-1") == []
        assert all(t.status == "paused" and t.pause_reason == "app_restarted" for t in paused)

        resumed = await store.resume_paused("sess-1")
        assert all(t.status == "queued" and t.pause_reason is None for t in resumed)

        popped = await store.pop_next_queued_task("sess-1")
        assert popped is not None and popped.id == qt2.id
        await store.mark_task_done("sess-1", qt2.id)
        remaining = await store.list_queued_tasks("sess-1")
        assert [t.id for t in remaining] == [qt1.id]

        # ProgressTrackerModule flushes snapshot immediately on_run_start before any tool runs
        registry = ProgressRegistry(store=store)
        mod = ProgressTrackerModule(registry=registry)
        scope = make_run_scope(thread_id="sess-1", run_id="run-2")
        scope.user_text = "Generate report"
        async for _ in mod.on_run_start(scope):
            pass
        started_prog = await store.get_progress("sess-1")
        assert started_prog is not None
        assert started_prog.run_id == "run-2"
        assert started_prog.task_text == "Generate report"
        assert started_prog.phase == "starting"

        # And also flushes updated snapshot on tool completion
        await mod.observe(ToolCallStartEvent(tool_call_id="tc1", tool_call_name="read_file"), scope)
        await mod.observe(
            ToolCallArgsEvent(tool_call_id="tc1", delta='{"path": "sales.csv"}'), scope
        )
        await mod.observe(
            ToolCallResultEvent(message_id="m1", tool_call_id="tc1", content="huge raw body"),
            scope,
        )

        persisted_prog = await store.get_progress("sess-1")
        assert persisted_prog is not None
        assert persisted_prog.run_id == "run-2"
        assert len(persisted_prog.recent_tools) == 1
        assert persisted_prog.recent_tools[0].tool_name == "read_file"
        assert "sales.csv" in persisted_prog.recent_tools[0].args_preview
    finally:
        await engine.dispose()


def test_interjection_models_not_in_default_harness_models() -> None:
    declared = AlembicMigrator.declare_models(DefaultRelayBase, prefix="test_optin")
    assert all("interjection" not in k for k in declared)
    ij_models = register_interjection_models(prefix="test_optin")
    assert set(ij_models) == {"items", "progress"}
