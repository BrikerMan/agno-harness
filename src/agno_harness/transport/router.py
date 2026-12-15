"""FastAPI transport — mount a runtime as HTTP routes.

``make_agui_router(runtime)`` gives you the AG-UI endpoint, thread history, and
the debug endpoints the frontend inspector reads::

    app.include_router(make_agui_router(runtime))

Routes
------
``POST   /api/v1/channels/web/agui``          run the agent, stream AG-UI SSE
``GET    /api/v1/health``                     ``{status, resumeMode}`` when ``include_health=True``
``GET    /api/v1/threads``                    list threads, newest first
``GET    /api/v1/threads/{id}``               get thread metadata and status
``GET    /api/v1/threads/{id}/messages``      replay a thread
``GET    /api/v1/threads/{id}/frames?after=`` replay a thread as stored frames
``DELETE /api/v1/threads/{id}``               delete a thread (soft delete by default, ?hard=true for purge)
``GET    /api/v1/debug/chunks``               recorded raw Agno chunk shapes
``GET    /api/v1/debug/state/{run_id}``       translator state after a run
``GET    /api/v1/debug/violations``           protocol repairs from the last run
``GET    /api/v1/debug/runs/{run_id}``        everything recorded about one run

With a :class:`LongRunManager` passed in, four more, for runs that survive the
connection that started them:

``POST   /api/v1/channels/web/agui?long-run=1``  start detached, then attach from the log
``GET    /api/v1/runs/{id}/attach?after=``       (re)attach to a run (canonical)
``GET    /api/v1/runs/{id}/stream?after=``       **deprecated** alias of ``/attach``
``GET    /api/v1/threads/{id}/active``           runs still going or awaiting a human
``POST   /api/v1/runs/{id}/abort``               stop a run on purpose

Pass ``?debug=1`` to ``/api/v1/channels/web/agui`` to append a ``debug.summary`` frame with timing,
per-type frame counts and any protocol repairs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from enum import Enum
from typing import Any

from ag_ui.core import RunAgentInput, UserMessage
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..api_paths import DEBUG_PATH, HEALTH_PATH, RUNS_PATH, THREADS_PATH
from ..channels.web import WEB_AGUI_PATH
from ..core.debug import DebugTap
from ..core.log import Frame
from ..core.protocol import WIRE_PROTOCOL_VERSION
from ..runtime.inspector import violation_to_dict
from ..runtime.longrun import LongRunManager, RunNotOwned
from ..runtime.runtime import AgentRuntime
from ..runtime.threads import FramesUnavailable
from ..stores.registry import ResumeMode

# Proxies love to buffer SSE. These headers tell nginx and friends not to.
SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

#: Wire-level keepalive. Comment frames are ignored by SSE parsers / AG-UI
#: reducers but reset proxy idle timers (ALB/Nginx default ~60s). Aligned with
#: LangGraph Platform's ~5s heartbeat cadence.
SSE_PING_INTERVAL_S = 5.0
SSE_PING_FRAME = ": ping\n\n"

#: Tells the client what will happen if it comes back: ``none``, ``history`` or
#: ``live``. Stated rather than inferred, so a frontend does not show
#: "reconnecting…" against a server that was never going to let it reconnect.
RESUME_HEADER = "X-Agui-Resume"

#: The wire contract this server speaks. A client that checks it turns a version
#: skew into one clear error instead of a scrambled transcript.
PROTOCOL_HEADER = "X-Agui-Protocol"

logger = logging.getLogger(__name__)

UserIdResolver = Callable[[Request], str | None]


_TASK_ID_RE = re.compile(r"^qt_[a-f0-9]{6,16}$")


class _InterjectBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=16000)
    attachments: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    clientMessageId: str | None = Field(default=None, max_length=128)
    origin: str = Field(default="web", max_length=32)


class ConfigurationError(ValueError):
    """Raised when server, relay app, or router configuration is invalid."""


def make_agui_router(
    runtime: AgentRuntime,
    *,
    prefix: str = "",
    tags: Sequence[str | Enum] | None = None,
    resolve_user_id: UserIdResolver | None = None,
    allow_anonymous: bool | None = None,
    expose_debug_routes: bool = False,
    long_runs: LongRunManager | None = None,
    include_health: bool = False,
    versioned: bool = True,
    interjection: Any | None = None,
) -> APIRouter:
    """Build the router for one runtime.

    ``resolve_user_id`` maps a request to the identity a run is attributed to.
    It is deliberately server-side: taking the user id from the request body
    would let any caller write sessions and memories as somebody else.

    ``allow_anonymous``: Defaults to True for backward compatibility and local
    single-user testing when using make_agui_router directly. When False, missing
    resolve_user_id raises ConfigurationError and unauthenticated requests get HTTP 401.

    ``expose_debug_routes`` defaults to off. The chunk samples behind those
    routes are raw model output, so exposing them has to be something you asked
    for rather than something you forgot to turn off.

    ``long_runs`` adds the detach, attach and abort routes. Without it those
    routes do not exist at all, rather than existing and failing — a 404 on the
    route is a much clearer signal than a 500 halfway through a stream.

    ``include_health`` mounts ``GET /api/v1/health`` with ``resumeMode``. The React kit
    reads that field before the first send; a missing value is treated as
    ``none`` and refresh-and-resume never attaches. Default off so a host that
    already has ``/api/v1/health`` is not doubled. ``make_relay_router`` always
    advertises ``resumeMode`` on its own health route.
    """
    if allow_anonymous is None:
        # If resolve_user_id is omitted on make_agui_router, default to anonymous with warning
        allow_anonymous = True

    if resolve_user_id is None and not allow_anonymous:
        msg = (
            "resolve_user_id is required in production to authenticate callers and attribute "
            "threads to users safely. Pass resolve_user_id=... (e.g. reading from JWT or session), "
            "or explicitly pass allow_anonymous=True only for local single-user testing."
        )
        raise ConfigurationError(msg)

    router = APIRouter(prefix=prefix, tags=list(tags or ["agui"]))
    encoder = EventEncoder()
    resume = _resume_mode(runtime, long_runs)

    web_agui_path = WEB_AGUI_PATH if versioned else "/agui"
    health_path = HEALTH_PATH if versioned else "/health"
    threads_path = THREADS_PATH if versioned else "/threads"
    runs_path = RUNS_PATH if versioned else "/runs"
    debug_path = DEBUG_PATH if versioned else "/debug"

    if include_health:

        @router.get(health_path, name="agui_health", tags=["system"])
        async def agui_health() -> dict[str, Any]:
            return {"status": "healthy", "resumeMode": resume.value}

    def _user(request: Request) -> str | None:
        if resolve_user_id is not None:
            user_id = resolve_user_id(request)
            if user_id is None and not allow_anonymous:
                raise HTTPException(
                    status_code=401,
                    detail="Authentication required: unable to resolve user identity from request",
                )
            return user_id
        if allow_anonymous:
            return None
        raise HTTPException(
            status_code=401,
            detail="Authentication required: resolve_user_id is not configured",
        )

    if resolve_user_id is None and allow_anonymous:
        logger.warning(
            "make_agui_router() has no resolve_user_id and allow_anonymous=True: "
            "running in single-user mode, where every caller can read, replay and delete every thread."
        )

    @router.post(web_agui_path, name="run_agent")
    async def run_agent(
        request: Request,
        run_input: RunAgentInput,
        debug: bool = Query(False, description="append a debug.summary frame"),
        long_run: bool = Query(
            False, alias="long-run", description="keep running if the client disconnects"
        ),
        long_run_underscore: bool = Query(
            False, alias="long_run", description="alias for long-run"
        ),
        detach: bool = Query(False, description="alias for long-run"),
    ) -> StreamingResponse:
        user_id = _user(request)
        headers = {
            **SSE_HEADERS,
            RESUME_HEADER: resume.value,
            PROTOCOL_HEADER: WIRE_PROTOCOL_VERSION,
        }

        after = request.headers.get("last-event-id") or request.query_params.get("after")
        explicit_detach = long_run or long_run_underscore or detach
        # When long_runs is configured on the router, default to detached long-run mode
        # unless explicitly disabled by the caller (e.g. ?long-run=false).
        is_long_run = (
            explicit_detach
            if (
                "long-run" in request.query_params
                or "long_run" in request.query_params
                or "detach" in request.query_params
            )
            else (long_runs is not None)
        )
        if is_long_run and long_runs is not None:
            await long_runs.start(run_input, user_id=user_id)
            return StreamingResponse(
                _attach(long_runs, run_input.run_id, after, user_id),
                media_type="text/event-stream",
                headers=headers,
            )

        return StreamingResponse(
            _encode(runtime, run_input, request, user_id, encoder, debug),
            media_type="text/event-stream",
            headers=headers,
        )

    @router.get(threads_path, name="list_threads")
    async def list_threads(request: Request) -> list[dict[str, Any]]:
        return await runtime.list_threads(user_id=_user(request))

    @router.get(f"{threads_path}/{{thread_id}}", name="get_thread")
    async def get_thread(request: Request, thread_id: str) -> Any:
        thread = await runtime.get_thread(thread_id, user_id=_user(request))
        if thread is None:
            return JSONResponse(status_code=404, content={"error": "thread not found"})
        return thread

    @router.get(f"{threads_path}/{{thread_id}}/messages", name="thread_messages")
    async def thread_messages(request: Request, thread_id: str) -> Any:
        messages = await runtime.replay_messages(thread_id, user_id=_user(request))
        if messages is None:
            return JSONResponse(status_code=404, content={"error": "thread not found"})
        return messages

    @router.get(f"{threads_path}/{{thread_id}}/frames", name="thread_frames")
    async def thread_frames(
        request: Request,
        thread_id: str,
        after: str | None = Query(None, description="last frame id the client holds"),
    ) -> Any:
        # The frames themselves, not messages rebuilt from a session: the client
        # feeds them to the same reducer it uses live, so a reload cannot render
        # differently from the stream it replaces.
        try:
            frames = await runtime.threads.read_frames(
                thread_id, user_id=_user(request), after=after
            )
        except FramesUnavailable as exc:
            return JSONResponse(status_code=501, content={"error": str(exc)})
        return {"frames": frames}

    @router.delete(f"{threads_path}/{{thread_id}}", name="delete_thread")
    async def delete_thread(
        request: Request,
        thread_id: str,
        hard: bool = Query(False, description="Whether to permanently hard-delete the thread"),
    ) -> Any:
        result = await runtime.delete_thread(thread_id, user_id=_user(request), hard=hard)
        if result.get("error") == "thread not found":
            return JSONResponse(status_code=404, content=result)
        return result

    if long_runs is not None:

        def _attach_response(request: Request, run_id: str, after: str | None) -> StreamingResponse:
            # GET, so a browser's native EventSource can be pointed straight at
            # it — including its automatic Last-Event-ID on reconnect, which is
            # exactly the cursor this route wants.
            user_id = _user(request)
            cursor = after or request.headers.get("last-event-id")
            return StreamingResponse(
                _attach(long_runs, run_id, cursor, user_id),
                media_type="text/event-stream",
                headers={
                    **SSE_HEADERS,
                    RESUME_HEADER: resume.value,
                    PROTOCOL_HEADER: WIRE_PROTOCOL_VERSION,
                },
            )

        @router.get(f"{runs_path}/{{run_id}}/attach", name="attach_run")
        async def attach_run(
            request: Request,
            run_id: str,
            after: str | None = Query(None, description="last offset the client holds"),
        ) -> StreamingResponse:
            """(Re)attach to an in-flight or recently finished long-run."""
            return _attach_response(request, run_id, after)

        @router.get(
            f"{runs_path}/{{run_id}}/stream",
            name="attach_run_stream_deprecated",
            deprecated=True,
        )
        async def attach_run_stream_deprecated(
            request: Request,
            run_id: str,
            after: str | None = Query(None, description="last offset the client holds"),
        ) -> StreamingResponse:
            """Deprecated alias of ``GET /api/v1/runs/{run_id}/attach``. Prefer ``/attach``."""
            return _attach_response(request, run_id, after)

        @router.get(f"{threads_path}/{{thread_id}}/active", name="active_runs")
        async def active_runs(request: Request, thread_id: str) -> list[dict[str, Any]]:
            user_id = _user(request)
            records = await long_runs.list_active(thread_id, user_id=user_id)
            return [_run_to_dict(record) for record in records]

        @router.post(f"{runs_path}/{{run_id}}/abort", name="abort_run")
        async def abort_run(request: Request, run_id: str) -> Any:
            user_id = _user(request)
            try:
                aborted = await long_runs.abort(run_id, user_id=user_id)
            except RunNotOwned:
                return _not_found()
            return {"aborted": aborted}

    resolved_interjection = (
        interjection if interjection is not None else getattr(long_runs, "interjection", None)
    )

    if resolved_interjection is not None:

        async def _verify_owned_thread(thread_id: str, user_id: str | None) -> bool:
            thread = await runtime.threads.get_thread(thread_id, user_id=user_id)
            if thread is not None:
                return True
            if long_runs is not None:
                with contextlib.suppress(Exception):
                    active = await long_runs.list_active(thread_id, user_id=user_id)
                    if active:
                        return True
            return False

        def _validate_task_id(task_id: str) -> None:
            if not _TASK_ID_RE.fullmatch(task_id):
                raise HTTPException(status_code=400, detail="Invalid task_id format")

        @router.post(f"{threads_path}/{{thread_id}}/interject", name="interject_thread")
        async def interject_thread(
            request: Request,
            thread_id: str,
            body: _InterjectBody,
        ) -> Any:
            from ..interjection.types import AttachmentRef, InterjectionInput

            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})

            att_refs = [AttachmentRef.from_dict(a) for a in body.attachments if isinstance(a, dict)]
            incoming = InterjectionInput(
                text=body.text,
                attachments=att_refs,
                origin=body.origin,
                client_message_id=body.clientMessageId,
                user_id=user_id,
            )
            res = await resolved_interjection.handle_interjection(
                thread_id,
                incoming,
                runtime=runtime,
                burst_window_ms=0,
            )
            started_run_id: str | None = None
            if res.bypassed_idle and long_runs is not None:
                merged_text = res.coalesced_input.text if res.coalesced_input else body.text
                rec = await long_runs.start(
                    RunAgentInput(
                        thread_id=thread_id,
                        run_id="",
                        state={},
                        messages=[
                            UserMessage(
                                id=body.clientMessageId or f"u-{int(time.time() * 1000)}",
                                role="user",
                                content=merged_text,
                            )
                        ],
                        tools=[],
                        context=[],
                        forwarded_props=None,
                    ),
                    user_id=user_id,
                )
                started_run_id = rec.run_id
            elif res.needs_kickstart and long_runs is not None:
                nxt = await resolved_interjection.store.pop_next_queued_task(thread_id)
                if nxt is not None:
                    rec = await long_runs.start(
                        RunAgentInput(
                            thread_id=thread_id,
                            run_id="",
                            state={},
                            messages=[
                                UserMessage(
                                    id=f"u-{nxt.id}",
                                    role="user",
                                    content=nxt.composed_prompt(),
                                )
                            ],
                            tools=[],
                            context=[],
                            forwarded_props={"interjection_task_id": nxt.id},
                        ),
                        user_id=user_id,
                    )
                    started_run_id = rec.run_id
            return {
                "ok": True,
                "id": res.id,
                "intent": res.decision.intent.value,
                "reply": res.decision.reply,
                "targetTaskId": res.decision.target_task_id,
                "bypassedIdle": res.bypassed_idle,
                "needsKickstart": res.needs_kickstart,
                "startedRunId": started_run_id,
                "queue": res.queue_snapshot,
            }

        @router.get(f"{threads_path}/{{thread_id}}/queue", name="get_thread_queue")
        async def get_thread_queue(request: Request, thread_id: str) -> Any:
            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})
            return await resolved_interjection.build_queue_snapshot(thread_id)

        @router.post(f"{threads_path}/{{thread_id}}/queue/resume", name="resume_thread_queue")
        async def resume_thread_queue(request: Request, thread_id: str) -> Any:
            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})
            snap = await resolved_interjection.resume_paused_queue(thread_id)
            started_run_id: str | None = None
            if long_runs is not None and not resolved_interjection.is_active(thread_id):
                nxt = await resolved_interjection.store.pop_next_queued_task(thread_id)
                if nxt is not None:
                    rec = await long_runs.start(
                        RunAgentInput(
                            thread_id=thread_id,
                            run_id="",
                            state={},
                            messages=[
                                UserMessage(
                                    id=f"u-{nxt.id}",
                                    role="user",
                                    content=nxt.composed_prompt(),
                                )
                            ],
                            tools=[],
                            context=[],
                            forwarded_props={"interjection_task_id": nxt.id},
                        ),
                        user_id=user_id,
                    )
                    started_run_id = rec.run_id
                    snap = await resolved_interjection.build_queue_snapshot(thread_id)
            return {"ok": True, "startedRunId": started_run_id, "queue": snap}

        @router.delete(f"{threads_path}/{{thread_id}}/queue", name="clear_thread_queue")
        async def clear_thread_queue(request: Request, thread_id: str) -> Any:
            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})
            await resolved_interjection.clear_session_queue(thread_id)
            return {"ok": True}

        @router.delete(f"{threads_path}/{{thread_id}}/queue/{{task_id}}", name="cancel_queued_task")
        async def cancel_queued_task(request: Request, thread_id: str, task_id: str) -> Any:
            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})
            _validate_task_id(task_id)
            ok, snap = await resolved_interjection.cancel_queued_task(thread_id, task_id)
            if not ok:
                return JSONResponse(status_code=404, content={"error": "queued task not found"})
            return {"ok": True, "queue": snap}

        @router.post(
            f"{threads_path}/{{thread_id}}/queue/{{task_id}}/prioritize",
            name="prioritize_queued_task",
        )
        async def prioritize_queued_task(request: Request, thread_id: str, task_id: str) -> Any:
            user_id = _user(request)
            if not await _verify_owned_thread(thread_id, user_id):
                return JSONResponse(status_code=404, content={"error": "thread not found"})
            _validate_task_id(task_id)
            snap = await resolved_interjection.promote_queued_task(thread_id, task_id)
            return {"ok": True, "queue": snap}

    if expose_debug_routes:

        @router.get(f"{debug_path}/chunks", name="debug_chunks")
        async def debug_chunks() -> dict[str, Any]:
            return runtime.chunk_samples()

        @router.get(f"{debug_path}/state/{{run_id}}", name="debug_state")
        async def debug_state(run_id: str) -> Any:
            state = runtime.stream_state(run_id)
            if state is None:
                return JSONResponse(status_code=404, content={"error": "unknown run"})
            return state

        @router.get(f"{debug_path}/violations", name="debug_violations")
        async def debug_violations() -> dict[str, Any]:
            return {
                "mode": runtime.sequencer_mode.value,
                "violations": [violation_to_dict(v) for v in runtime.last_violations()],
            }

        @router.get(f"{debug_path}/runs/{{run_id}}", name="debug_run")
        async def debug_run(run_id: str) -> Any:
            # The per-run view is the accurate one: the aggregate routes above
            # answer for whichever run happened to finish last, which under
            # concurrency is not the one the caller is looking at.
            report = runtime.inspect_run(run_id)
            if report is None:
                return JSONResponse(status_code=404, content={"error": "unknown run"})
            return report

    return router


def _resume_mode(runtime: AgentRuntime, long_runs: LongRunManager | None) -> ResumeMode:
    if long_runs is None:
        return ResumeMode.NONE
    return ResumeMode.LIVE if long_runs.can_follow_live else ResumeMode.HISTORY


_LINE_SEP_EXPR = re.compile(r"\r\n|\r|\n")


def _format_sse_frame(*, event_id: str | None = None, data_str: str) -> str:
    """Format an SSE frame strictly adhering to WHATWG Server-Sent Events standard.

    Every line of multi-line data is guaranteed to have a 'data: ' prefix,
    preventing clients from truncating continuation lines or dropping payloads.
    """
    lines = _LINE_SEP_EXPR.split(data_str)
    buffer: list[str] = []
    if event_id is not None:
        buffer.append(f"id: {event_id}")
    for line in lines:
        buffer.append(f"data: {line}")
    return "\n".join(buffer) + "\n\n"


async def _encode(
    runtime: AgentRuntime,
    run_input: RunAgentInput,
    request: Request,
    user_id: str | None,
    encoder: EventEncoder,
    debug: bool,
) -> AsyncIterator[str]:
    async def _frames() -> AsyncIterator[str]:
        tap = DebugTap() if debug else None
        seq = 0
        now_ms = int(time.time() * 1000)
        async for event in runtime.stream_events(run_input, request=request, user_id=user_id):
            if tap is not None:
                tap.observe(event)
            seq += 1
            json_str = (
                event.model_dump_json(by_alias=True)
                if hasattr(event, "model_dump_json")
                else json.dumps(event, ensure_ascii=False)
            )
            yield _format_sse_frame(event_id=f"{now_ms}-{seq}", data_str=json_str)
        if tap is not None:
            # After RUN_FINISHED on purpose: a debug frame must never be mistaken for
            # part of the run, and clients that ignore unknown CUSTOM names see
            # exactly the stream they would have got without ?debug=1.
            seq += 1
            summary_ev = tap.summary_event(runtime.last_violations())
            json_str = (
                summary_ev.model_dump_json(by_alias=True)
                if hasattr(summary_ev, "model_dump_json")
                else json.dumps(summary_ev, ensure_ascii=False)
            )
            yield _format_sse_frame(event_id=f"{now_ms}-{seq}", data_str=json_str)

    async for chunk in _with_sse_ping(_frames()):
        yield chunk


async def _attach(
    long_runs: LongRunManager,
    run_id: str,
    after: str | None,
    user_id: str | None,
) -> AsyncIterator[str]:
    async def _frames() -> AsyncIterator[str]:
        try:
            async for frame in long_runs.attach(run_id, after=after, user_id=user_id):
                yield _sse(frame)
        except RunNotOwned:
            # Mid-stream is a poor place to learn this, but the alternative is
            # checking ownership twice; the frame carries the same information a
            # 404 would.
            yield _format_sse_frame(
                data_str=json.dumps(
                    {"type": "RUN_ERROR", "message": "run not found"}, ensure_ascii=False
                )
            )

    async for chunk in _with_sse_ping(_frames()):
        yield chunk


async def _with_sse_ping(
    source: AsyncIterator[str],
    *,
    interval_s: float = SSE_PING_INTERVAL_S,
) -> AsyncIterator[str]:
    """Yield upstream SSE chunks, emitting a comment ping at second 0 and every interval.

    Proxies and LBs drop silent streams; a ``: ping`` comment resets their idle
    timers without reaching AG-UI reducers. Emitting immediately at second 0
    warms the wire, flushes headers, and arms client watchdogs immediately.
    """
    # 0s 立即发一个 ping 打通链路
    yield SSE_PING_FRAME

    queue: asyncio.Queue[str | Exception | None] = asyncio.Queue()
    stop_event = asyncio.Event()

    async def _pinger() -> None:
        try:
            while not stop_event.is_set():
                await asyncio.sleep(interval_s)
                if stop_event.is_set():
                    break
                await queue.put(SSE_PING_FRAME)
        except asyncio.CancelledError:
            pass

    async def _reader() -> None:
        try:
            async for chunk in source:
                await queue.put(chunk)
        except Exception as exc:
            await queue.put(exc)
        finally:
            stop_event.set()
            await queue.put(None)

    pinger_task = asyncio.create_task(_pinger())
    reader_task = asyncio.create_task(_reader())

    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stop_event.set()
        pinger_task.cancel()
        reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pinger_task
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader_task


def _sse(frame: Frame) -> str:
    """One frame, with its offset as the SSE ``id``.

    The ``id`` is what makes resumption work without any client bookkeeping: a
    browser's EventSource replays the last one it saw as ``Last-Event-ID``.
    Clients that only read ``data:`` lines are unaffected.
    """
    json_str = (
        json.dumps(frame.event, ensure_ascii=False)
        if not isinstance(frame.event, str)
        else frame.event
    )
    return _format_sse_frame(event_id=frame.offset, data_str=json_str)


def _run_to_dict(record: Any) -> dict[str, Any]:
    return {
        "runId": record.run_id,
        "threadId": record.thread_id,
        "status": record.status.value,
        "startedAt": record.started_at,
        "updatedAt": record.updated_at,
        "unrecordable": record.unrecordable,
        "input": (getattr(record, "meta", None) or {}).get("input") or "",
    }


def make_relay_router(
    relay_or_runtime: Any,
    *,
    prefix: str = "",
    tags: Sequence[str | Enum] | None = None,
    resolve_user_id: UserIdResolver | None = None,
    allow_anonymous: bool = False,
    expose_debug_routes: bool = False,
    long_runs: LongRunManager | None = None,
    include_health: bool = True,
    versioned: bool = True,
    interjection: Any | None = None,
) -> APIRouter:
    """Build a unified FastAPI APIRouter for an existing enterprise FastAPI host.

    This is the primary enterprise integration point: downstream applications
    mount this router into their existing FastAPI application via:

    ```python
    app.include_router(make_relay_router(relay, resolve_user_id=my_auth))
    ```

    Mounts:
    - Standard health check probe at ``GET /api/v1/health`` (if ``include_health=True``)
    - Full AG-UI wire protocol (``POST /api/v1/channels/web/agui``, ``GET /api/v1/threads``, SSE streaming, long runs)
    - Channel webhooks (e.g. Teams ``POST /api/v1/channels/teams/messages``) if registered.

    Fail-fast & fail-loud:
    - Missing ``resolve_user_id`` raises ``ConfigurationError`` unless ``allow_anonymous=True``.
    - Unauthenticated requests where ``resolve_user_id(request)`` is ``None`` return HTTP 401.
    """
    router = APIRouter(prefix=prefix, tags=list(tags or ["relay"]))

    is_relay_app = hasattr(relay_or_runtime, "runtime") and hasattr(relay_or_runtime, "channels")
    runtime = relay_or_runtime.runtime if is_relay_app else relay_or_runtime

    health_path = HEALTH_PATH if versioned else "/health"

    if include_health:

        @router.get(health_path, tags=["system"])
        async def health_check() -> dict[str, Any]:
            channels = list(relay_or_runtime.channels.keys()) if is_relay_app else []
            return {
                "status": "healthy",
                "channels": channels,
                "resumeMode": _resume_mode(runtime, long_runs).value,
            }

    resolved_ij = (
        interjection
        or getattr(relay_or_runtime, "interjection", None)
        or getattr(long_runs, "interjection", None)
    )
    agui_router = make_agui_router(
        runtime=runtime,
        resolve_user_id=resolve_user_id,
        allow_anonymous=allow_anonymous,
        expose_debug_routes=expose_debug_routes,
        long_runs=long_runs,
        versioned=versioned,
        interjection=resolved_ij,
    )
    router.include_router(agui_router)

    if is_relay_app:
        for channel_name, (channel, _) in relay_or_runtime.channels.items():
            if channel_name == "web":
                # WebChannel routes are already mounted via make_agui_router above
                continue
            if hasattr(channel, "get_router"):
                channel_router = channel.get_router()
                router.include_router(channel_router)
                logger.info(f"Mounted channel router for '{channel_name}'")

    return router


def _not_found() -> JSONResponse:
    # 404 and not 403: a run id is guessable, and confirming that one exists
    # tells an attacker something they did not already know.
    return JSONResponse(status_code=404, content={"error": "run not found"})


__all__ = [
    "PROTOCOL_HEADER",
    "RESUME_HEADER",
    "SSE_HEADERS",
    "SSE_PING_FRAME",
    "SSE_PING_INTERVAL_S",
    "_with_sse_ping",
    "ConfigurationError",
    "UserIdResolver",
    "make_agui_router",
    "make_relay_router",
]
