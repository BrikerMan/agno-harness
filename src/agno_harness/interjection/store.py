"""Pluggable persistence for interjection steers, queued tasks, and progress snapshots.

Provides :class:`InMemoryInterjectionStore` (default, zero DB schema impact) and
opt-in :class:`SQLAlchemyInterjectionStore` plus column mixins.
"""

from __future__ import annotations

import time
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy import Float, Integer, String, Text, delete, select
from sqlalchemy.orm import Mapped, mapped_column

from ..stores.mixins import JSONVariant, load_json, store_json
from ..stores.prefix import table_name as prefixed_table
from ..stores.sql_models import DefaultRelayBase
from .types import (
    AttachmentRef,
    PauseReason,
    PendingSteer,
    QueuedAmendment,
    QueuedTask,
    RunProgressSnapshot,
    TaskRelation,
    new_amendment_id,
    new_steer_id,
    new_task_id,
)


@runtime_checkable
class InterjectionStore(Protocol):
    """Async persistence contract for per-session steers, queued tasks, and progress."""

    # ── Steers ────────────────────────────────────────────────────────────
    async def add_steer(
        self,
        session_id: str,
        target_run_id: str,
        text: str,
        *,
        summary: str = "",
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        steer_id: str | None = None,
    ) -> PendingSteer: ...

    async def list_pending_steers(self, session_id: str) -> list[PendingSteer]: ...

    async def consume_steers(self, session_id: str, steer_ids: list[str]) -> list[PendingSteer]: ...

    async def drop_steers(self, session_id: str, *, target_run_id: str | None = None) -> int: ...

    # ── Queued Tasks ──────────────────────────────────────────────────────
    async def add_queued_task(
        self,
        session_id: str,
        kind: TaskRelation,
        summary: str,
        text: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        front: bool = False,
        metadata: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> QueuedTask: ...

    async def get_queued_task(self, session_id: str, task_id: str) -> QueuedTask | None: ...

    async def list_queued_tasks(
        self, session_id: str, *, include_paused: bool = True
    ) -> list[QueuedTask]: ...

    async def amend_queued_task(
        self,
        session_id: str,
        task_id: str,
        text: str,
        *,
        summary: str | None = None,
        attachments: list[AttachmentRef] | None = None,
    ) -> QueuedTask | None: ...

    async def cancel_queued_task(self, session_id: str, task_id: str) -> bool: ...

    async def promote_queued_task(self, session_id: str, task_id: str) -> list[QueuedTask]: ...

    async def pop_next_queued_task(self, session_id: str) -> QueuedTask | None: ...

    async def mark_task_done(self, session_id: str, task_id: str) -> None: ...

    # ── Pause / Resume / Clear ────────────────────────────────────────────
    async def pause_pending(self, session_id: str, *, reason: PauseReason) -> list[QueuedTask]: ...

    async def resume_paused(self, session_id: str) -> list[QueuedTask]: ...

    async def clear_session(self, session_id: str) -> None: ...

    # ── Progress Snapshots ────────────────────────────────────────────────
    async def save_progress(self, session_id: str, snapshot: RunProgressSnapshot) -> None: ...

    async def get_progress(self, session_id: str) -> RunProgressSnapshot | None: ...

    async def clear_progress(self, session_id: str) -> None: ...


class InMemoryInterjectionStore:
    """Default zero-DB in-memory :class:`InterjectionStore`."""

    def __init__(self) -> None:
        self._steers: dict[str, list[PendingSteer]] = {}
        self._tasks: dict[str, list[QueuedTask]] = {}
        self._progress: dict[str, RunProgressSnapshot] = {}

    async def add_steer(
        self,
        session_id: str,
        target_run_id: str,
        text: str,
        *,
        summary: str = "",
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        steer_id: str | None = None,
    ) -> PendingSteer:
        steer = PendingSteer(
            id=steer_id or new_steer_id(),
            session_id=session_id,
            target_run_id=target_run_id,
            text=text,
            summary=summary[:255],
            attachments=list(attachments or []),
            status="pending",
            origin=origin,
            created_at=time.time(),
        )
        self._steers.setdefault(session_id, []).append(steer)
        return steer

    async def list_pending_steers(self, session_id: str) -> list[PendingSteer]:
        return [s for s in self._steers.get(session_id, []) if s.status == "pending"]

    async def consume_steers(self, session_id: str, steer_ids: list[str]) -> list[PendingSteer]:
        wanted = set(steer_ids)
        consumed: list[PendingSteer] = []
        for s in self._steers.get(session_id, []):
            if s.id in wanted and s.status == "pending":
                s.status = "consumed"
                consumed.append(s)
        return consumed

    async def drop_steers(self, session_id: str, *, target_run_id: str | None = None) -> int:
        count = 0
        for s in self._steers.get(session_id, []):
            if s.status == "pending" and (
                target_run_id is None or s.target_run_id == target_run_id
            ):
                s.status = "dropped"
                count += 1
        return count

    async def add_queued_task(
        self,
        session_id: str,
        kind: TaskRelation,
        summary: str,
        text: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        front: bool = False,
        metadata: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> QueuedTask:
        bucket = self._tasks.setdefault(session_id, [])
        active_items = [t for t in bucket if t.status in ("queued", "paused")]
        if front:
            pos = min((t.position for t in active_items), default=1) - 1
        else:
            pos = max((t.position for t in active_items), default=0) + 1
        now = time.time()
        task = QueuedTask(
            id=task_id or new_task_id(),
            session_id=session_id,
            kind=kind,
            summary=summary,
            text=text,
            status="queued",
            pause_reason=None,
            attachments=list(attachments or []),
            amendments=[],
            position=pos,
            origin=origin,
            metadata=dict(metadata or {}),
            created_at=now,
            updated_at=now,
        )
        bucket.append(task)
        return task

    async def get_queued_task(self, session_id: str, task_id: str) -> QueuedTask | None:
        for t in self._tasks.get(session_id, []):
            if t.id == task_id:
                return t
        return None

    async def list_queued_tasks(
        self, session_id: str, *, include_paused: bool = True
    ) -> list[QueuedTask]:
        allowed = {"queued", "paused"} if include_paused else {"queued"}
        items = [t for t in self._tasks.get(session_id, []) if t.status in allowed]
        items.sort(key=lambda t: (t.position, t.created_at))
        return items

    async def amend_queued_task(
        self,
        session_id: str,
        task_id: str,
        text: str,
        *,
        summary: str | None = None,
        attachments: list[AttachmentRef] | None = None,
    ) -> QueuedTask | None:
        task = await self.get_queued_task(session_id, task_id)
        if task is None or task.status not in ("queued", "paused"):
            return None
        if summary and summary.strip():
            task.summary = summary.strip()[:255]
        task.amendments.append(
            QueuedAmendment(
                id=new_amendment_id(),
                text=text,
                attachments=list(attachments or []),
                created_at=time.time(),
            )
        )
        task.updated_at = time.time()
        return task

    async def cancel_queued_task(self, session_id: str, task_id: str) -> bool:
        task = await self.get_queued_task(session_id, task_id)
        if task is None or task.status not in ("queued", "paused"):
            return False
        task.status = "cancelled"
        task.pause_reason = None
        task.updated_at = time.time()
        return True

    async def promote_queued_task(self, session_id: str, task_id: str) -> list[QueuedTask]:
        items = await self.list_queued_tasks(session_id, include_paused=True)
        target = next((t for t in items if t.id == task_id), None)
        if target is None:
            return items
        min_pos = min((t.position for t in items), default=0)
        target.position = min_pos - 1
        target.updated_at = time.time()
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def pop_next_queued_task(self, session_id: str) -> QueuedTask | None:
        items = await self.list_queued_tasks(session_id, include_paused=False)
        if not items:
            return None
        nxt = items[0]
        nxt.status = "running"
        nxt.updated_at = time.time()
        return nxt

    async def mark_task_done(self, session_id: str, task_id: str) -> None:
        task = await self.get_queued_task(session_id, task_id)
        if task is not None and task.status in ("running", "queued", "paused"):
            task.status = "done"
            task.updated_at = time.time()

    async def pause_pending(self, session_id: str, *, reason: PauseReason) -> list[QueuedTask]:
        await self.drop_steers(session_id)
        now = time.time()
        for t in self._tasks.get(session_id, []):
            if t.status == "queued":
                t.status = "paused"
                t.pause_reason = reason
                t.updated_at = now
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def resume_paused(self, session_id: str) -> list[QueuedTask]:
        now = time.time()
        for t in self._tasks.get(session_id, []):
            if t.status == "paused":
                t.status = "queued"
                t.pause_reason = None
                t.updated_at = now
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def clear_session(self, session_id: str) -> None:
        self._steers.pop(session_id, None)
        self._tasks.pop(session_id, None)
        self._progress.pop(session_id, None)

    async def save_progress(self, session_id: str, snapshot: RunProgressSnapshot) -> None:
        self._progress[session_id] = RunProgressSnapshot.from_dict(snapshot.to_dict())

    async def get_progress(self, session_id: str) -> RunProgressSnapshot | None:
        snap = self._progress.get(session_id)
        return RunProgressSnapshot.from_dict(snap.to_dict()) if snap is not None else None

    async def clear_progress(self, session_id: str) -> None:
        self._progress.pop(session_id, None)


class InterjectionItemMixin:
    """SQLAlchemy mixin for durable ``PendingSteer`` and ``QueuedTask`` rows."""

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(160), index=True, nullable=False)
    item_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    target_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    summary: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(24), index=True, nullable=False)
    pause_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attachments_json: Mapped[Any] = mapped_column(JSONVariant, default=list, nullable=False)
    amendments_json: Mapped[Any] = mapped_column(JSONVariant, default=list, nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    origin: Mapped[str] = mapped_column(String(32), default="web", nullable=False)
    metadata_json: Mapped[Any] = mapped_column(JSONVariant, default=dict, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class RunProgressMixin:
    """SQLAlchemy mixin for durable tool-boundary :class:`RunProgressSnapshot` rows."""

    session_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(128), nullable=False)
    progress_json: Mapped[Any] = mapped_column(JSONVariant, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


_INTERJECTION_MODELS: dict[tuple[str, str, int], type[Any]] = {}


def register_interjection_models(
    prefix: str | None = None,
    base: Any | None = None,
) -> dict[str, type[Any]]:
    """Opt-in ORM declaration for interjection persistence (not part of ``_HARNESS_MODELS``)."""
    actual_base = base or DefaultRelayBase
    items_name = prefixed_table("interjection-items", prefix=prefix)
    prog_name = prefixed_table("interjection-progress", prefix=prefix)

    def _mk(kind: str, mixin: type[Any], tbl: str) -> type[Any]:
        key = (kind, tbl, id(actual_base))
        if key in _INTERJECTION_MODELS:
            return _INTERJECTION_MODELS[key]
        label = tbl.replace("-", "_").replace(".", "_")
        cls = type(
            f"{kind}_{label}",
            (actual_base, mixin),
            {"__tablename__": tbl, "__table_args__": {"extend_existing": True}},
        )
        _INTERJECTION_MODELS[key] = cls
        return cls

    return {
        "items": _mk("ij_items", InterjectionItemMixin, items_name),
        "progress": _mk("ij_progress", RunProgressMixin, prog_name),
    }


class SQLAlchemyInterjectionStore:
    """Driver-agnostic async SQLAlchemy implementation of :class:`InterjectionStore`."""

    def __init__(
        self,
        session_factory: Any,
        *,
        item_model: type[Any] | None = None,
        progress_model: type[Any] | None = None,
        prefix: str | None = None,
        auto_create: bool = False,
    ) -> None:
        self._session_factory = session_factory
        if item_model is None or progress_model is None:
            models = register_interjection_models(prefix=prefix)
            item_model = item_model or models["items"]
            progress_model = progress_model or models["progress"]
        self._item_model = item_model
        self._progress_model = progress_model
        self._auto_create = auto_create
        self._ensured = False

    async def _ensure_tables(self) -> None:
        if not self._auto_create or self._ensured:
            return
        bind = getattr(self._session_factory, "kw", {}).get("bind")
        if bind is None:
            async with self._session_factory() as s:
                bind = s.bind
        if bind is not None:
            async with bind.begin() as conn:
                await conn.run_sync(
                    lambda sync_conn: (
                        self._item_model.__table__.create(sync_conn, checkfirst=True),
                        self._progress_model.__table__.create(sync_conn, checkfirst=True),
                    )
                )
        self._ensured = True

    def _row_to_steer(self, row: Any) -> PendingSteer:
        atts = [
            AttachmentRef.from_dict(a)
            for a in (load_json(row.attachments_json) or [])
            if isinstance(a, dict)
        ]
        status: Literal["pending", "consumed", "dropped"] = (
            row.status if row.status in ("pending", "consumed", "dropped") else "pending"
        )
        return PendingSteer(
            id=row.id,
            session_id=row.session_id,
            target_run_id=row.target_run_id or "",
            text=row.text,
            summary=row.summary or "",
            attachments=atts,
            status=status,
            origin=row.origin,
            created_at=float(row.created_at),
        )

    def _row_to_task(self, row: Any) -> QueuedTask:
        atts = [
            AttachmentRef.from_dict(a)
            for a in (load_json(row.attachments_json) or [])
            if isinstance(a, dict)
        ]
        amends = [
            QueuedAmendment.from_dict(a)
            for a in (load_json(row.amendments_json) or [])
            if isinstance(a, dict)
        ]
        kind = (
            TaskRelation.NEW_TASK
            if row.kind == TaskRelation.NEW_TASK.value
            else TaskRelation.FOLLOWUP
        )
        pause_reason: PauseReason | None = (
            row.pause_reason if row.pause_reason in ("app_restarted", "stopped_active") else None
        )
        return QueuedTask(
            id=row.id,
            session_id=row.session_id,
            kind=kind,
            summary=row.summary,
            text=row.text,
            status=row.status,
            pause_reason=pause_reason,
            attachments=atts,
            amendments=amends,
            position=int(row.position or 0),
            origin=row.origin,
            metadata=dict(load_json(row.metadata_json) or {}),
            created_at=float(row.created_at),
            updated_at=float(row.updated_at),
        )

    async def add_steer(
        self,
        session_id: str,
        target_run_id: str,
        text: str,
        *,
        summary: str = "",
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        steer_id: str | None = None,
    ) -> PendingSteer:
        await self._ensure_tables()
        now = time.time()
        sid = steer_id or new_steer_id()
        atts = list(attachments or [])
        clean_summary = summary.strip()[:255] if summary else ""
        async with self._session_factory() as s, s.begin():
            s.add(
                self._item_model(
                    id=sid,
                    session_id=session_id,
                    item_type="steer",
                    target_run_id=target_run_id,
                    kind=None,
                    summary=clean_summary,
                    text=text,
                    status="pending",
                    pause_reason=None,
                    attachments_json=store_json([a.to_dict() for a in atts]),
                    amendments_json=store_json([]),
                    position=0,
                    origin=origin,
                    metadata_json=store_json({}),
                    created_at=now,
                    updated_at=now,
                )
            )
        return PendingSteer(
            id=sid,
            session_id=session_id,
            target_run_id=target_run_id,
            text=text,
            summary=clean_summary,
            attachments=atts,
            status="pending",
            origin=origin,
            created_at=now,
        )

    async def list_pending_steers(self, session_id: str) -> list[PendingSteer]:
        await self._ensure_tables()
        async with self._session_factory() as s:
            rows = (
                await s.scalars(
                    select(self._item_model)
                    .where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "steer",
                        self._item_model.status == "pending",
                    )
                    .order_by(self._item_model.created_at.asc())
                )
            ).all()
        return [self._row_to_steer(r) for r in rows]

    async def consume_steers(self, session_id: str, steer_ids: list[str]) -> list[PendingSteer]:
        await self._ensure_tables()
        if not steer_ids:
            return []
        now = time.time()
        consumed: list[PendingSteer] = []
        async with self._session_factory() as s, s.begin():
            rows = (
                await s.scalars(
                    select(self._item_model).where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "steer",
                        self._item_model.id.in_(steer_ids),
                        self._item_model.status == "pending",
                    )
                )
            ).all()
            for r in rows:
                r.status = "consumed"
                r.updated_at = now
                consumed.append(self._row_to_steer(r))
        return consumed

    async def drop_steers(self, session_id: str, *, target_run_id: str | None = None) -> int:
        await self._ensure_tables()
        now = time.time()
        count = 0
        async with self._session_factory() as s, s.begin():
            stmt = select(self._item_model).where(
                self._item_model.session_id == session_id,
                self._item_model.item_type == "steer",
                self._item_model.status == "pending",
            )
            if target_run_id is not None:
                stmt = stmt.where(self._item_model.target_run_id == target_run_id)
            rows = (await s.scalars(stmt)).all()
            for r in rows:
                r.status = "dropped"
                r.updated_at = now
                count += 1
        return count

    async def add_queued_task(
        self,
        session_id: str,
        kind: TaskRelation,
        summary: str,
        text: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        origin: str = "web",
        front: bool = False,
        metadata: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> QueuedTask:
        await self._ensure_tables()
        now = time.time()
        tid = task_id or new_task_id()
        atts = list(attachments or [])
        meta = dict(metadata or {})
        async with self._session_factory() as s, s.begin():
            existing = (
                await s.scalars(
                    select(self._item_model).where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "queued_task",
                        self._item_model.status.in_(("queued", "paused")),
                    )
                )
            ).all()
            if front:
                pos = min((int(r.position) for r in existing), default=1) - 1
            else:
                pos = max((int(r.position) for r in existing), default=0) + 1
            s.add(
                self._item_model(
                    id=tid,
                    session_id=session_id,
                    item_type="queued_task",
                    target_run_id=None,
                    kind=kind.value,
                    summary=summary[:255],
                    text=text,
                    status="queued",
                    pause_reason=None,
                    attachments_json=store_json([a.to_dict() for a in atts]),
                    amendments_json=store_json([]),
                    position=pos,
                    origin=origin,
                    metadata_json=store_json(meta),
                    created_at=now,
                    updated_at=now,
                )
            )
        return QueuedTask(
            id=tid,
            session_id=session_id,
            kind=kind,
            summary=summary[:255],
            text=text,
            status="queued",
            pause_reason=None,
            attachments=atts,
            amendments=[],
            position=pos,
            origin=origin,
            metadata=meta,
            created_at=now,
            updated_at=now,
        )

    async def get_queued_task(self, session_id: str, task_id: str) -> QueuedTask | None:
        await self._ensure_tables()
        async with self._session_factory() as s:
            row = await s.scalar(
                select(self._item_model).where(
                    self._item_model.id == task_id,
                    self._item_model.session_id == session_id,
                    self._item_model.item_type == "queued_task",
                )
            )
        return self._row_to_task(row) if row is not None else None

    async def list_queued_tasks(
        self, session_id: str, *, include_paused: bool = True
    ) -> list[QueuedTask]:
        await self._ensure_tables()
        allowed = ("queued", "paused") if include_paused else ("queued",)
        async with self._session_factory() as s:
            rows = (
                await s.scalars(
                    select(self._item_model)
                    .where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "queued_task",
                        self._item_model.status.in_(allowed),
                    )
                    .order_by(self._item_model.position.asc(), self._item_model.created_at.asc())
                )
            ).all()
        return [self._row_to_task(r) for r in rows]

    async def amend_queued_task(
        self,
        session_id: str,
        task_id: str,
        text: str,
        *,
        summary: str | None = None,
        attachments: list[AttachmentRef] | None = None,
    ) -> QueuedTask | None:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            row = await s.scalar(
                select(self._item_model).where(
                    self._item_model.id == task_id,
                    self._item_model.session_id == session_id,
                    self._item_model.item_type == "queued_task",
                )
            )
            if row is None or row.status not in ("queued", "paused"):
                return None
            if summary and summary.strip():
                row.summary = summary.strip()[:255]
            existing_am = list(load_json(row.amendments_json) or [])
            am = QueuedAmendment(
                id=new_amendment_id(),
                text=text,
                attachments=list(attachments or []),
                created_at=now,
            )
            existing_am.append(am.to_dict())
            row.amendments_json = store_json(existing_am)
            row.updated_at = now
            return self._row_to_task(row)

    async def cancel_queued_task(self, session_id: str, task_id: str) -> bool:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            row = await s.scalar(
                select(self._item_model).where(
                    self._item_model.id == task_id,
                    self._item_model.session_id == session_id,
                    self._item_model.item_type == "queued_task",
                )
            )
            if row is None or row.status not in ("queued", "paused"):
                return False
            row.status = "cancelled"
            row.pause_reason = None
            row.updated_at = now
            return True

    async def promote_queued_task(self, session_id: str, task_id: str) -> list[QueuedTask]:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            rows = (
                await s.scalars(
                    select(self._item_model).where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "queued_task",
                        self._item_model.status.in_(("queued", "paused")),
                    )
                )
            ).all()
            target = next((r for r in rows if r.id == task_id), None)
            if target is not None:
                min_pos = min((int(r.position) for r in rows), default=0)
                target.position = min_pos - 1
                target.updated_at = now
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def pop_next_queued_task(self, session_id: str) -> QueuedTask | None:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            row = await s.scalar(
                select(self._item_model)
                .where(
                    self._item_model.session_id == session_id,
                    self._item_model.item_type == "queued_task",
                    self._item_model.status == "queued",
                )
                .order_by(self._item_model.position.asc(), self._item_model.created_at.asc())
                .limit(1)
            )
            if row is None:
                return None
            row.status = "running"
            row.updated_at = now
            return self._row_to_task(row)

    async def mark_task_done(self, session_id: str, task_id: str) -> None:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            row = await s.scalar(
                select(self._item_model).where(
                    self._item_model.id == task_id,
                    self._item_model.session_id == session_id,
                    self._item_model.item_type == "queued_task",
                )
            )
            if row is not None and row.status in ("running", "queued", "paused"):
                row.status = "done"
                row.updated_at = now

    async def pause_pending(self, session_id: str, *, reason: PauseReason) -> list[QueuedTask]:
        await self._ensure_tables()
        await self.drop_steers(session_id)
        now = time.time()
        async with self._session_factory() as s, s.begin():
            rows = (
                await s.scalars(
                    select(self._item_model).where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "queued_task",
                        self._item_model.status == "queued",
                    )
                )
            ).all()
            for r in rows:
                r.status = "paused"
                r.pause_reason = reason
                r.updated_at = now
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def resume_paused(self, session_id: str) -> list[QueuedTask]:
        await self._ensure_tables()
        now = time.time()
        async with self._session_factory() as s, s.begin():
            rows = (
                await s.scalars(
                    select(self._item_model).where(
                        self._item_model.session_id == session_id,
                        self._item_model.item_type == "queued_task",
                        self._item_model.status == "paused",
                    )
                )
            ).all()
            for r in rows:
                r.status = "queued"
                r.pause_reason = None
                r.updated_at = now
        return await self.list_queued_tasks(session_id, include_paused=True)

    async def clear_session(self, session_id: str) -> None:
        await self._ensure_tables()
        async with self._session_factory() as s, s.begin():
            await s.execute(
                delete(self._item_model).where(self._item_model.session_id == session_id)
            )
            await s.execute(
                delete(self._progress_model).where(self._progress_model.session_id == session_id)
            )

    async def save_progress(self, session_id: str, snapshot: RunProgressSnapshot) -> None:
        await self._ensure_tables()
        now = time.time()
        payload = store_json(snapshot.to_dict())
        async with self._session_factory() as s, s.begin():
            row = await s.get(self._progress_model, session_id)
            if row is None:
                s.add(
                    self._progress_model(
                        session_id=session_id,
                        run_id=snapshot.run_id,
                        progress_json=payload,
                        updated_at=now,
                    )
                )
            else:
                row.run_id = snapshot.run_id
                row.progress_json = payload
                row.updated_at = now

    async def get_progress(self, session_id: str) -> RunProgressSnapshot | None:
        await self._ensure_tables()
        async with self._session_factory() as s:
            row = await s.get(self._progress_model, session_id)
        if row is None:
            return None
        loaded = load_json(row.progress_json)
        return RunProgressSnapshot.from_dict(loaded) if isinstance(loaded, dict) else None

    async def clear_progress(self, session_id: str) -> None:
        await self._ensure_tables()
        async with self._session_factory() as s, s.begin():
            await s.execute(
                delete(self._progress_model).where(self._progress_model.session_id == session_id)
            )


__all__ = [
    "InMemoryInterjectionStore",
    "InterjectionItemMixin",
    "InterjectionStore",
    "RunProgressMixin",
    "SQLAlchemyInterjectionStore",
    "register_interjection_models",
]
