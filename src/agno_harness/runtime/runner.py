"""AgentRunner — start an Agno run and yield what comes out of it.

The other half of the old bridge. Where the translator turns chunks into events,
this produces the chunks: it builds Agno's ``RunContext`` from the scope, decides
between a fresh run and a HITL resume, and merges any sub-agent's chunks into the
parent's stream.

Splitting it out is what makes the two interesting non-default paths possible. A
caller who wants a different execution strategy — a queue, a retry, a replay of
recorded chunks — keeps the translator and replaces this. A caller who wants a
different event pipeline keeps this and replaces the translator.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Any

from ag_ui.core import RunAgentInput
from ag_ui.core.types import TextInputContent
from agno.os.interfaces.agui.input import extract_context, extract_media, extract_user_input
from agno.run.base import RunContext

from ..core.prompt import (
    QueryTurn,
    UserQueryBuilder,
    default_builder,
    is_user_query_envelope,
    parse_sent_at,
)
from .hitl import client_tool_functions, detect_resume, resume_paused_run
from .replay import last_user_text
from .scope import RunScope, bind_scope
from .sidechannel import SideChannel, bind_channel, merge_side_channel


class AgentRunner:
    """Drives ``agent.arun()`` (or a resume) for one scope at a time.

    Parameters
    ----------
    agent:
        Any Agno ``Agent`` or ``Team``.
    enable_subagent_streaming:
        Let tools forward a sub-agent's chunks into this run via ``substream``.
        With it off, no side channel is bound and ``substream`` is a no-op.
    user_query_builder:
        Override the default :class:`UserQueryBuilder`. Wrapping the latest
        user turn as ``<user-query>`` plus ``<context>`` is always on.
    """

    def __init__(
        self,
        agent: Any,
        *,
        enable_subagent_streaming: bool = True,
        user_query_builder: UserQueryBuilder | None = None,
        read_timeout: float | None = 300.0,
    ) -> None:
        self.agent = agent
        self.enable_subagent_streaming = enable_subagent_streaming
        self.user_query_builder = user_query_builder or default_builder()
        self.read_timeout = read_timeout

    def build_run_context(self, run_input: RunAgentInput, scope: RunScope) -> RunContext:
        """Assemble Agno's run context from the scope.

        Called before the run so pre-run hooks have already had their say: the
        ``user_id``, the session state and the extra ``arun`` keyword arguments
        all come off the scope rather than from the request.
        """
        run_context = RunContext(
            run_id=scope.run_id,
            session_id=scope.thread_id,
            user_id=scope.user_id,
            metadata=dict(scope.metadata) if scope.metadata else None,
            client_tools=client_tool_functions(run_input),
            dependencies=extract_context(run_input.context),
            session_state=scope.session_state,
        )
        if run_context.dependencies:
            scope.run_kwargs.setdefault("add_dependencies_to_context", True)
        return run_context

    async def run(self, run_input: RunAgentInput, scope: RunScope) -> AsyncIterator[Any]:
        """Yield the run's chunks, with sub-agent signals merged in.

        Items are Agno chunks, ``ParentChunk`` wrappers, or ``SubAgentItem``
        signals — all of which :meth:`EventTranslator.feed` understands.
        """
        run_context = self.build_run_context(run_input, scope)
        scope.run_context = run_context

        with scope.enter_step():
            response_stream = await self._open(run_input, scope, run_context)

        channel = SideChannel(enabled=self.enable_subagent_streaming)
        bound = channel if self.enable_subagent_streaming else None
        merged = merge_side_channel(response_stream, channel).__aiter__()
        try:
            while True:
                # Bind the side channel and scope only while waiting on the agent/tools — never
                # across ``yield`` to the HTTP consumer. Holding a ContextVar across
                # an async-gen yield breaks on client disconnect (Token created in a
                # different Context). ``enter_step`` is *not* here: the agent runs
                # in the parent task ``merge_side_channel`` spawns, and that task
                # enters the step around ``__anext__`` so LLM / tool / sub-agent
                # spans nest under ``Agent.arun``.
                with bind_channel(bound), bind_scope(scope):
                    try:
                        if self.read_timeout is not None:
                            item = await asyncio.wait_for(
                                merged.__anext__(), timeout=self.read_timeout
                            )
                        else:
                            item = await merged.__anext__()
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        raise TimeoutError(
                            f"Upstream model stream timed out after {self.read_timeout}s of inactivity"
                        ) from exc
                yield item
        finally:
            aclose = getattr(merged, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(BaseException):
                    await asyncio.shield(aclose())

    async def _open(
        self,
        run_input: RunAgentInput,
        scope: RunScope,
        run_context: RunContext,
    ) -> Any:
        resume = detect_resume(run_input)
        if resume is not None:
            run_kwargs = dict(scope.run_kwargs)
            for key in _MEDIA_KWARGS:
                run_kwargs.pop(key, None)
            _reject_reserved_kwargs(run_kwargs, _RESERVED_RESUME_KWARGS)
            return await resume_paused_run(
                entity=self.agent,
                session_id=scope.thread_id,
                tool_messages=resume.tool_messages,
                run_context=run_context,
                run_kwargs=run_kwargs,
            )

        messages = run_input.messages or []
        await self._wrap_user_query(messages, scope)
        images, audio, videos, files = extract_media(messages)
        run_kwargs = dict(scope.run_kwargs)
        merged_images = _merge_media(images, run_kwargs.pop("images", None))
        merged_audio = _merge_media(audio, run_kwargs.pop("audio", None))
        merged_videos = _merge_media(videos, run_kwargs.pop("videos", None))
        merged_files = _merge_media(files, run_kwargs.pop("files", None))
        _reject_reserved_kwargs(run_kwargs, _RESERVED_ARUN_KWARGS)
        return self.agent.arun(
            input=extract_user_input(messages),
            stream=True,
            stream_events=True,
            session_id=scope.thread_id,
            user_id=scope.user_id,
            run_id=scope.run_id,
            images=merged_images,
            audio=merged_audio,
            videos=merged_videos,
            files=merged_files,
            run_context=run_context,
            **run_kwargs,
        )

    async def _wrap_user_query(self, messages: Any, scope: RunScope) -> None:
        raw = last_user_text(messages)
        if not raw or is_user_query_envelope(raw):
            return
        meta = scope.metadata
        sent_at = parse_sent_at(meta.get("sent_at")) or datetime.now(UTC)
        extras: dict[str, Any] = {}
        attachments = meta.get("attachments_text")
        if attachments:
            extras["attachments_text"] = attachments
        for key in (
            "chat_id",
            "thread_id",
            "sender_id",
            "sender_name",
            "tenant_id",
            "is_direct_message",
        ):
            if key in meta and meta[key] is not None:
                extras[key] = meta[key]
        if scope.thread_id:
            extras["session_id"] = scope.thread_id
        if scope.user_id is not None:
            extras["user_id"] = scope.user_id
        envelope = await self.user_query_builder.build(
            QueryTurn(
                text=raw,
                sent_at=sent_at,
                sender=meta.get("sender_name") or meta.get("sender_id") or scope.user_id,
                platform=meta.get("platform"),
                is_direct_message=meta.get("is_direct_message"),
                extras=extras,
            )
        )
        _set_last_user_content(messages, envelope.agent_input)
        scope.metadata["agent_input"] = envelope.agent_input


def _set_last_user_content(messages: Any, content: str) -> None:
    for item in reversed(list(messages or [])):
        role = getattr(item, "role", None)
        if role is None and isinstance(item, dict):
            role = item.get("role")
        if str(role) != "user":
            continue
        current = item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
        new_content: str | list[Any] = (
            _replace_text_parts(current, content) if isinstance(current, list) else content
        )
        if isinstance(item, dict):
            item["content"] = new_content
        else:
            item.content = new_content
        return


def _replace_text_parts(parts: list[Any], text: str) -> list[Any]:
    """Swap the text of a multimodal message for ``text``, keeping media parts in place."""

    def is_text(part: Any) -> bool:
        kind = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
        return kind == "text"

    media = [part for part in parts if not is_text(part)]
    return [TextInputContent(text=text), *media]


_MEDIA_KWARGS: tuple[str, ...] = ("images", "audio", "videos", "files")
_RESERVED_ARUN_KWARGS: frozenset[str] = frozenset(
    {"input", "stream", "stream_events", "session_id", "user_id", "run_id", "run_context"}
)
_RESERVED_RESUME_KWARGS: frozenset[str] = _RESERVED_ARUN_KWARGS | frozenset(
    {"requirements", "run_response"}
)


def _merge_media(extracted: Sequence[Any], extra: Any) -> list[Any] | None:
    """Merge extracted AG-UI media with optional hook-provided ``scope.run_kwargs`` media.

    Preserves order (extracted items first, then hook-provided items), filters
    ``None`` elements from sequences/sets/iterators, and returns ``None`` when
    empty. Treats ``str``/``bytes``/``bytearray``/``memoryview``, mappings, and
    single media objects (including Pydantic ``BaseModel`` instances, which
    iterate over their fields) as single items rather than iterating them.
    """
    merged: list[Any] = list(extracted)
    if extra is not None:
        if isinstance(extra, (str, bytes, bytearray, memoryview)):
            merged.append(extra)
        elif isinstance(extra, (Sequence, AbstractSet, Iterator)):
            merged.extend(item for item in extra if item is not None)
        else:
            merged.append(extra)
    return merged or None


def _reject_reserved_kwargs(run_kwargs: Mapping[str, Any], reserved: frozenset[str]) -> None:
    """Fail fast when ``scope.run_kwargs`` overrides runner-managed keyword arguments."""
    collisions = reserved.intersection(run_kwargs)
    if collisions:
        names = ", ".join(sorted(collisions))
        raise TypeError(f"scope.run_kwargs cannot override runner-managed argument(s): {names}")


__all__ = ["AgentRunner"]
