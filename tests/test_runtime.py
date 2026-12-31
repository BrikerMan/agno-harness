"""End-to-end runtime behaviour, driven by scripted chunks."""

from __future__ import annotations

import asyncio
import json

import pytest
from ag_ui.core import CustomEvent, EventType
from agno.run.agent import RunPausedEvent
from agno.utils.response import get_paused_content

from agno_harness import (
    AgentRuntime,
    HideToolFilter,
    RedactFilter,
    SequencerMode,
    TransformResultFilter,
)
from agno_harness.runtime import (
    EVENT_RUN_PAUSED,
    EVENT_SUBAGENT_END,
    EVENT_SUBAGENT_START,
)
from agno_harness.runtime.parsers import subagent_steps_parser
from agno_harness.runtime.runner import _RESERVED_ARUN_KWARGS, _RESERVED_RESUME_KWARGS

from .conformance import assert_valid_agui_sequence, messages_from_events
from .conftest import (
    FakeAgent,
    collect,
    content,
    customs,
    make_input,
    run_completed,
    run_paused,
    text_of,
    tool_completed,
    tool_execution,
    tool_started,
    types_of,
)


def runtime_for(chunks, **kwargs):
    kwargs.setdefault("sequencer_mode", SequencerMode.AUDIT)
    return AgentRuntime(agent=FakeAgent(chunks), **kwargs)


async def stream(runtime, run_input=None):
    events = await collect(runtime.stream_events(run_input or make_input()))
    assert_valid_agui_sequence(events)
    return events


class TestPlainStreaming:
    async def test_text_deltas_become_one_message(self):
        events = await stream(runtime_for([content("Hello, "), content("world."), run_completed()]))
        assert types_of(events) == [
            "RUN_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]
        assert text_of(events) == "Hello, world."

    async def test_a_run_with_no_content_emits_no_empty_message(self):
        events = await stream(runtime_for([run_completed()]))
        assert types_of(events) == ["RUN_STARTED", "RUN_FINISHED"]

    async def test_run_ids_are_carried_through(self):
        events = await stream(runtime_for([run_completed()]))
        assert events[0].thread_id == "thread-1"
        assert events[0].run_id == "run-1"
        assert events[-1].run_id == "run-1"

    async def test_missing_ids_are_generated(self):
        run_input = make_input(thread_id="", run_id="")
        events = await stream(runtime_for([run_completed()]), run_input)
        assert events[0].thread_id
        assert events[0].run_id


class TestErrors:
    async def test_an_exception_becomes_run_error(self):
        runtime = AgentRuntime(
            agent=FakeAgent([content("partial")], raise_at=1),
            sequencer_mode=SequencerMode.AUDIT,
        )
        events = await collect(runtime.stream_events(make_input()))
        assert_valid_agui_sequence(events)
        assert types_of(events)[-1] == "RUN_ERROR"
        assert "model exploded" in events[-1].message
        assert events[-1].raw_event == {"threadId": "thread-1", "runId": "run-1"}

    async def test_an_open_message_is_closed_before_run_error(self):
        runtime = AgentRuntime(
            agent=FakeAgent([content("partial")], raise_at=1),
            sequencer_mode=SequencerMode.AUDIT,
        )
        events = await collect(runtime.stream_events(make_input()))
        assert types_of(events) == [
            "RUN_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_ERROR",
        ]

    async def test_an_agno_run_error_chunk_becomes_run_error(self):
        # Agno reports a failed run as a chunk and then ends the stream
        # normally; without this the client would be told the run succeeded.
        from agno.run.agent import RunErrorEvent as AgnoRunError

        events = await stream(
            runtime_for([content("Working"), AgnoRunError(content="upstream 503")])
        )
        assert types_of(events)[-1] == "RUN_ERROR"
        assert events[-1].message == "upstream 503"
        assert events[-1].code == "RunError"

    async def test_a_cancelled_run_becomes_run_error(self):
        from agno.run.agent import RunCancelledEvent

        from agno_harness.runtime import EVENT_RUN_CANCELLED

        events = await stream(runtime_for([RunCancelledEvent(reason="user aborted")]))
        cancelled_events = [e for e in events if getattr(e, "name", None) == EVENT_RUN_CANCELLED]
        assert len(cancelled_events) == 1
        assert cancelled_events[0].value.get("reason") == "agent_cancelled"
        assert types_of(events)[-1] == "RUN_ERROR"
        assert events[-1].code == "RunCancelled"
        assert "user aborted" in events[-1].message

    async def test_client_disconnect_stops_quietly(self):
        class Disconnected:
            async def is_disconnected(self):
                return True

        runtime = runtime_for([content("never sent"), run_completed()])
        events = await collect(runtime.stream_events(make_input(), request=Disconnected()))
        assert types_of(events) == ["RUN_STARTED"]


class TestPreRunHooks:
    async def test_hook_events_land_after_run_started(self):
        async def billing(scope):
            yield CustomEvent(
                type=EventType.CUSTOM, name="billing", value={"threadId": scope.thread_id}
            )

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(billing)
        events = await stream(runtime)
        assert types_of(events) == ["RUN_STARTED", "CUSTOM", "RUN_FINISHED"]
        assert events[1].value == {"threadId": "thread-1"}

    async def test_a_hook_does_not_look_like_a_protocol_violation(self):
        """The runtime opens the run before the hooks, so nothing needs repairing.

        The sequencer would buffer them anyway, but a repair the runtime provokes
        itself would appear in every run's audit trail and bury the real ones.
        """

        async def billing(scope):
            yield CustomEvent(type=EventType.CUSTOM, name="billing", value={})

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(billing)
        await stream(runtime)
        assert runtime.last_violations() == []

    async def test_hooks_run_in_registration_order(self):
        def make(name):
            async def hook(scope):
                yield CustomEvent(type=EventType.CUSTOM, name=name, value={})

            return hook

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(make("first")).on_pre_run(make("second"))
        events = await stream(runtime)
        assert [e.name for e in customs(events)] == ["first", "second"]

    async def test_a_hook_can_set_the_user_the_run_is_attributed_to(self):
        """The point of handing hooks the scope: they can change the run."""

        async def entitlement(scope):
            scope.user_id = "resolved-user"
            scope.run_kwargs["retries"] = 2
            if False:  # pragma: no cover - a hook need not yield anything
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(entitlement)
        await stream(runtime)
        assert runtime.agent.last_kwargs["user_id"] == "resolved-user"
        assert runtime.agent.last_kwargs["retries"] == 2

    async def test_a_hook_can_turn_on_shared_state_the_client_did_not_ask_for(self):
        async def seed(scope):
            scope.enable_session_state({"plan": "pro"})
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(seed)
        events = await stream(runtime)
        snapshots = [e for e in events if e.type is EventType.STATE_SNAPSHOT]
        assert snapshots[0].snapshot == {"plan": "pro"}


class TestRunKwargsMediaMerging:
    async def test_hook_images_alone_without_agui_media_and_without_mutating_scope(self):
        from agno.media import Image

        hook_img = Image(url="https://example.com/hook.png", mime_type="image/png")
        hook_list = [hook_img]
        captured_scope: dict[str, object] = {}

        async def attach(scope):
            scope.run_kwargs["images"] = hook_list
            captured_scope["scope"] = scope
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] == [hook_img]
        assert runtime.agent.last_kwargs["audio"] is None
        assert runtime.agent.last_kwargs["videos"] is None
        assert runtime.agent.last_kwargs["files"] is None
        scope = captured_scope["scope"]
        assert scope.run_kwargs["images"] is hook_list
        assert hook_list == [hook_img]

    async def test_hook_images_merged_with_agui_image_preserving_order(self):
        from ag_ui.core.types import (
            ImageInputContent,
            InputContentUrlSource,
            TextInputContent,
            UserMessage,
        )
        from agno.media import Image

        hook_img_1 = Image(url="https://example.com/hook-1.png", mime_type="image/png")
        hook_img_2 = Image(url="https://example.com/hook-2.png", mime_type="image/png")
        hook_list = [hook_img_1, hook_img_2]
        captured_scope: dict[str, object] = {}

        async def attach(scope):
            scope.run_kwargs["images"] = hook_list
            captured_scope["scope"] = scope
            if False:  # pragma: no cover
                yield

        msg = UserMessage(
            id="m-img",
            role="user",
            content=[
                TextInputContent(text="describe these"),
                ImageInputContent(
                    source=InputContentUrlSource(
                        value="https://example.com/agui.png",
                        mime_type="image/png",
                    )
                ),
            ],
        )
        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime, make_input(messages=[msg]))

        delivered = runtime.agent.last_kwargs["images"]
        assert [img.url for img in delivered] == [
            "https://example.com/agui.png",
            "https://example.com/hook-1.png",
            "https://example.com/hook-2.png",
        ]
        assert captured_scope["scope"].run_kwargs["images"] is hook_list
        assert hook_list == [hook_img_1, hook_img_2]

    async def test_hook_merges_audio_videos_and_files_with_agui_media(self):
        from ag_ui.core.types import (
            AudioInputContent,
            DocumentInputContent,
            InputContentUrlSource,
            TextInputContent,
            UserMessage,
            VideoInputContent,
        )
        from agno.media import Audio, File, Video

        hook_audio = Audio(url="https://example.com/hook.mp3", mime_type="audio/mpeg")
        hook_video = Video(url="https://example.com/hook.mp4", mime_type="video/mp4")
        hook_file = File(url="https://example.com/hook.pdf", mime_type="application/pdf")
        captured_scope: dict[str, object] = {}

        async def attach(scope):
            scope.run_kwargs["audio"] = [hook_audio]
            scope.run_kwargs["videos"] = [hook_video]
            scope.run_kwargs["files"] = [hook_file]
            captured_scope["scope"] = scope
            if False:  # pragma: no cover
                yield

        msg = UserMessage(
            id="m-media",
            role="user",
            content=[
                TextInputContent(text="inspect attachments"),
                AudioInputContent(
                    source=InputContentUrlSource(
                        value="https://example.com/agui.mp3",
                        mime_type="audio/mpeg",
                    )
                ),
                VideoInputContent(
                    source=InputContentUrlSource(
                        value="https://example.com/agui.mp4",
                        mime_type="video/mp4",
                    )
                ),
                DocumentInputContent(
                    source=InputContentUrlSource(
                        value="https://example.com/agui.pdf",
                        mime_type="application/pdf",
                    )
                ),
            ],
        )
        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime, make_input(messages=[msg]))

        assert [a.url for a in runtime.agent.last_kwargs["audio"]] == [
            "https://example.com/agui.mp3",
            "https://example.com/hook.mp3",
        ]
        assert [v.url for v in runtime.agent.last_kwargs["videos"]] == [
            "https://example.com/agui.mp4",
            "https://example.com/hook.mp4",
        ]
        assert [f.url for f in runtime.agent.last_kwargs["files"]] == [
            "https://example.com/agui.pdf",
            "https://example.com/hook.pdf",
        ]
        scope = captured_scope["scope"]
        assert scope.run_kwargs["audio"] == [hook_audio]
        assert scope.run_kwargs["videos"] == [hook_video]
        assert scope.run_kwargs["files"] == [hook_file]

    @pytest.mark.parametrize("empty_value", [None, [], ()])
    async def test_hook_empty_or_none_media_kwargs_never_raise_type_error(self, empty_value):
        captured_scope: dict[str, object] = {}

        async def attach(scope):
            scope.run_kwargs["images"] = empty_value
            scope.run_kwargs["audio"] = empty_value
            scope.run_kwargs["videos"] = empty_value
            scope.run_kwargs["files"] = empty_value
            captured_scope["scope"] = scope
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] is None
        assert runtime.agent.last_kwargs["audio"] is None
        assert runtime.agent.last_kwargs["videos"] is None
        assert runtime.agent.last_kwargs["files"] is None
        scope = captured_scope["scope"]
        for key in ("images", "audio", "videos", "files"):
            assert key in scope.run_kwargs
            assert scope.run_kwargs[key] == empty_value

    async def test_hook_empty_media_kwargs_preserve_agui_extracted_media(self):
        from ag_ui.core.types import (
            ImageInputContent,
            InputContentUrlSource,
            TextInputContent,
            UserMessage,
        )

        async def attach(scope):
            scope.run_kwargs["images"] = []
            scope.run_kwargs["audio"] = None
            if False:  # pragma: no cover
                yield

        msg = UserMessage(
            id="m-img-only",
            role="user",
            content=[
                TextInputContent(text="look"),
                ImageInputContent(
                    source=InputContentUrlSource(
                        value="https://example.com/agui.png",
                        mime_type="image/png",
                    )
                ),
            ],
        )
        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime, make_input(messages=[msg]))

        assert [img.url for img in runtime.agent.last_kwargs["images"]] == [
            "https://example.com/agui.png"
        ]
        assert runtime.agent.last_kwargs["audio"] is None

    async def test_hook_media_handles_single_item_tuple_iterator_and_scalars(self):
        from agno.media import Audio, File, Image, Video

        single_img = Image(url="https://example.com/single.png", mime_type="image/png")
        audio_tuple = (
            Audio(url="https://example.com/a1.mp3", mime_type="audio/mpeg"),
            Audio(url="https://example.com/a2.mp3", mime_type="audio/mpeg"),
        )
        video_item = Video(url="https://example.com/v1.mp4", mime_type="video/mp4")
        raw_file = File(url="https://example.com/f1.pdf", mime_type="application/pdf")

        async def attach(scope):
            # Single Pydantic BaseModel (iterable over fields, must NOT be unpacked)
            scope.run_kwargs["images"] = single_img
            # Tuple sequence
            scope.run_kwargs["audio"] = audio_tuple
            # Generator / iterator
            scope.run_kwargs["videos"] = (v for v in [video_item])
            # Single BaseModel file
            scope.run_kwargs["files"] = raw_file
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] == [single_img]
        assert runtime.agent.last_kwargs["audio"] == list(audio_tuple)
        assert runtime.agent.last_kwargs["videos"] == [video_item]
        assert runtime.agent.last_kwargs["files"] == [raw_file]

    async def test_hook_media_does_not_iterate_str_bytes_or_mapping(self):
        mapping_item = {"url": "https://example.com/ref.pdf"}
        mem_item = memoryview(b"raw-audio-view")

        async def attach(scope):
            scope.run_kwargs["images"] = "https://example.com/raw.png"
            scope.run_kwargs["audio"] = mem_item
            scope.run_kwargs["videos"] = bytearray(b"raw-video")
            scope.run_kwargs["files"] = mapping_item
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] == ["https://example.com/raw.png"]
        assert runtime.agent.last_kwargs["audio"] == [mem_item]
        assert runtime.agent.last_kwargs["videos"] == [bytearray(b"raw-video")]
        assert runtime.agent.last_kwargs["files"] == [mapping_item]

    async def test_hook_media_handles_sets_frozensets_empty_iterables_and_bytes(self):
        from collections.abc import Set as AbstractSet

        class CustomMediaSet(AbstractSet):
            def __init__(self, items):
                self._items = tuple(items)

            def __contains__(self, value):
                return value in self._items

            def __iter__(self):
                return iter(self._items)

            def __len__(self):
                return len(self._items)

        async def attach(scope):
            scope.run_kwargs["images"] = {"https://example.com/set-img.png"}
            scope.run_kwargs["audio"] = frozenset({"https://example.com/fs-audio.mp3"})
            scope.run_kwargs["videos"] = CustomMediaSet(["https://example.com/custom-set.mp4"])
            scope.run_kwargs["files"] = b"raw-file-bytes"
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] == ["https://example.com/set-img.png"]
        assert runtime.agent.last_kwargs["audio"] == ["https://example.com/fs-audio.mp3"]
        assert runtime.agent.last_kwargs["videos"] == ["https://example.com/custom-set.mp4"]
        assert runtime.agent.last_kwargs["files"] == [b"raw-file-bytes"]

    async def test_hook_media_empty_set_and_empty_generator_yield_none(self):
        async def attach(scope):
            scope.run_kwargs["images"] = set()
            scope.run_kwargs["audio"] = frozenset()
            scope.run_kwargs["videos"] = (x for x in ())
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] is None
        assert runtime.agent.last_kwargs["audio"] is None
        assert runtime.agent.last_kwargs["videos"] is None

    async def test_hook_media_filters_none_items_from_sequences_and_iterators(self):
        from agno.media import Image, Video

        hook_img = Image(url="https://example.com/valid.png", mime_type="image/png")
        hook_video = Video(url="https://example.com/valid.mp4", mime_type="video/mp4")

        async def attach(scope):
            scope.run_kwargs["images"] = [hook_img, None]
            scope.run_kwargs["audio"] = [None]
            scope.run_kwargs["videos"] = (item for item in [None, hook_video, None])
            scope.run_kwargs["files"] = (None, None)
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        await stream(runtime)

        assert runtime.agent.last_kwargs["images"] == [hook_img]
        assert runtime.agent.last_kwargs["audio"] is None
        assert runtime.agent.last_kwargs["videos"] == [hook_video]
        assert runtime.agent.last_kwargs["files"] is None

    @pytest.mark.parametrize("reserved_key", sorted(_RESERVED_ARUN_KWARGS))
    async def test_reserved_arun_kwargs_fail_fast(self, reserved_key):
        async def bad_hook(scope):
            scope.run_kwargs[reserved_key] = "override"
            if False:  # pragma: no cover
                yield

        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(bad_hook)
        events = await collect(runtime.stream_events(make_input()))
        assert_valid_agui_sequence(events)
        assert types_of(events)[-1] == "RUN_ERROR"
        assert reserved_key in events[-1].message
        assert "runner-managed" in events[-1].message

    async def test_resume_copies_run_kwargs_and_strips_media_without_mutating_scope(
        self, monkeypatch
    ):
        from ag_ui.core.types import ToolMessage
        from agno.media import Audio, File, Image, Video

        received_kwargs: dict[str, object] = {}

        async def fake_resume(entity, session_id, tool_messages, run_context=None, run_kwargs=None):
            assert run_kwargs is not None
            received_kwargs.update(run_kwargs)
            run_kwargs["mutated_by_resume"] = True

            async def _stream():
                yield content("resumed")
                yield run_completed()

            return _stream()

        monkeypatch.setattr("agno_harness.runtime.runner.resume_paused_run", fake_resume)

        hook_img = Image(url="https://example.com/hook.png", mime_type="image/png")
        hook_audio = Audio(url="https://example.com/hook.mp3", mime_type="audio/mpeg")
        hook_video = Video(url="https://example.com/hook.mp4", mime_type="video/mp4")
        hook_file = File(url="https://example.com/hook.pdf", mime_type="application/pdf")
        video_gen = (v for v in [hook_video])
        captured_scope: dict[str, object] = {}

        async def attach(scope):
            scope.run_kwargs["retries"] = 3
            scope.run_kwargs["images"] = [hook_img]
            scope.run_kwargs["audio"] = [hook_audio]
            scope.run_kwargs["videos"] = video_gen
            scope.run_kwargs["files"] = [hook_file]
            captured_scope["scope"] = scope
            if False:  # pragma: no cover
                yield

        resume_input = make_input(
            messages=[
                ToolMessage(id="t1", role="tool", tool_call_id="c1", content='{"accepted": true}')
            ]
        )
        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(attach)
        events = await stream(runtime, resume_input)
        assert text_of(events) == "resumed"
        assert received_kwargs == {"retries": 3}
        scope = captured_scope["scope"]
        assert "mutated_by_resume" not in scope.run_kwargs
        assert scope.run_kwargs["images"] == [hook_img]
        assert scope.run_kwargs["audio"] == [hook_audio]
        assert scope.run_kwargs["videos"] is video_gen
        assert list(video_gen) == [hook_video]
        assert scope.run_kwargs["files"] == [hook_file]

    @pytest.mark.parametrize("reserved_key", sorted(_RESERVED_RESUME_KWARGS))
    async def test_resume_rejects_all_reserved_kwargs(self, monkeypatch, reserved_key):
        from ag_ui.core.types import ToolMessage

        expected_reserved = {
            "input",
            "requirements",
            "run_context",
            "run_id",
            "run_response",
            "session_id",
            "stream",
            "stream_events",
            "user_id",
        }
        assert set(_RESERVED_RESUME_KWARGS) == expected_reserved

        async def fake_resume(entity, session_id, tool_messages, run_context=None, run_kwargs=None):
            raise AssertionError("resume_paused_run must not be called for reserved kwargs")

        monkeypatch.setattr("agno_harness.runtime.runner.resume_paused_run", fake_resume)

        async def bad_resume_hook(scope):
            scope.run_kwargs[reserved_key] = "override"
            if False:  # pragma: no cover
                yield

        resume_input = make_input(
            messages=[
                ToolMessage(id="t1", role="tool", tool_call_id="c1", content='{"accepted": true}')
            ]
        )
        runtime = runtime_for([run_completed()])
        runtime.on_pre_run(bad_resume_hook)
        events = await collect(runtime.stream_events(resume_input))
        assert_valid_agui_sequence(events)
        assert types_of(events)[-1] == "RUN_ERROR"
        assert reserved_key in events[-1].message
        assert "runner-managed" in events[-1].message


class TestPostRunHooks:
    async def test_a_post_run_hook_sees_the_terminal_chunk(self):
        seen = {}

        async def summarize(scope, *, completion, error):
            seen["completion"] = type(completion).__name__
            seen["error"] = error
            yield CustomEvent(type=EventType.CUSTOM, name="receipt", value={})

        runtime = runtime_for([content("hi"), run_completed()])
        runtime.on_post_run(summarize)
        events = await stream(runtime)
        assert seen == {"completion": "RunCompletedEvent", "error": None}
        # Inside the run, so the receipt is part of the transcript rather than
        # an orphan frame after the terminal event a client has stopped reading.
        types = types_of(events)
        assert types.index("CUSTOM") < types.index("RUN_FINISHED")
        assert types[-1] == "RUN_FINISHED"

    async def test_a_post_run_hook_sees_the_failure(self):
        from agno.run.agent import RunErrorEvent as AgnoRunError

        async def watcher(scope, *, completion, error):
            yield CustomEvent(
                type=EventType.CUSTOM, name="alert", value={"code": type(error).__name__}
            )

        runtime = runtime_for([AgnoRunError(content="upstream 503")])
        runtime.on_post_run(watcher)
        events = await stream(runtime)
        assert customs(events)[0].value == {"code": "AgentRunFailed"}
        assert types_of(events)[-1] == "RUN_ERROR"


class TestTools:
    async def test_a_tool_call_produces_the_full_lifecycle(self):
        events = await stream(
            runtime_for(
                [
                    tool_started("c1", "get_weather", {"city": "Tokyo"}),
                    tool_completed("c1", "get_weather", {"tempC": 22}),
                    content("It is 22 degrees."),
                    run_completed(),
                ]
            )
        )
        assert types_of(events) == [
            "RUN_STARTED",
            "TOOL_CALL_START",
            "TOOL_CALL_ARGS",
            "TOOL_CALL_END",
            "TOOL_CALL_RESULT",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]

    async def test_hidden_tools_leave_no_trace_at_all(self):
        runtime = runtime_for(
            [
                tool_started("c1", "load_skill", {"name": "internal"}),
                tool_completed("c1", "load_skill", "loaded"),
                content("Done."),
                run_completed(),
            ]
        )
        runtime.register_tool_filter(HideToolFilter(["load_skill"]))
        events = await stream(runtime)
        assert types_of(events) == [
            "RUN_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]

    async def test_a_visible_tool_survives_alongside_a_hidden_one(self):
        runtime = runtime_for(
            [
                tool_started("c1", "load_skill"),
                tool_completed("c1", "load_skill", "ok"),
                tool_started("c2", "search", {"q": "agno"}),
                tool_completed("c2", "search", "results"),
                run_completed(),
            ]
        )
        runtime.register_tool_filter(HideToolFilter(["load_skill"]))
        events = await stream(runtime)
        starts = [e for e in events if e.type is EventType.TOOL_CALL_START]
        assert [e.tool_call_name for e in starts] == ["search"]

    async def test_results_can_be_transformed(self):
        runtime = runtime_for(
            [
                tool_started("c1", "search"),
                tool_completed("c1", "search", {"huge": "payload"}),
                run_completed(),
            ]
        )
        runtime.register_tool_filter(TransformResultFilter("search", lambda _: "summarized"))
        events = await stream(runtime)
        results = [e for e in events if e.type is EventType.TOOL_CALL_RESULT]
        assert [e.content for e in results] == ["summarized"]

    async def test_secrets_are_redacted_from_args_and_results(self):
        runtime = runtime_for(
            [
                tool_started("c1", "call_api", {"token": "sk-supersecret"}),
                tool_completed("c1", "call_api", "used sk-supersecret"),
                run_completed(),
            ]
        )
        runtime.register_tool_filter(RedactFilter(["sk-supersecret"]))
        events = await stream(runtime)
        blob = json.dumps([e.model_dump(mode="json") for e in events])
        assert "sk-supersecret" not in blob
        assert "[redacted]" in blob

    async def test_redact_filter_backward_compat_leaves_text_reasoning_custom_alone_by_default(
        self,
    ):
        from ag_ui.core import CustomEvent, ReasoningMessageContentEvent, TextMessageContentEvent

        f = RedactFilter(["top-secret-val"])
        text_ev = TextMessageContentEvent(
            type=EventType.TEXT_MESSAGE_CONTENT, message_id="m1", delta="leak top-secret-val"
        )
        reason_ev = ReasoningMessageContentEvent(
            type=EventType.REASONING_MESSAGE_CONTENT, message_id="r1", delta="think top-secret-val"
        )
        custom_ev = CustomEvent(
            type=EventType.CUSTOM, name="my.event", value={"nested": ["top-secret-val"]}
        )
        assert f(text_ev) is text_ev
        assert f(reason_ev) is reason_ev
        assert f(custom_ev) is custom_ev

    async def test_redact_filter_patterns_and_text_reasoning_custom_options(self):
        import re

        from ag_ui.core import CustomEvent, ReasoningMessageContentEvent, TextMessageContentEvent

        # Regex-only (empty secrets) with text, reasoning, and custom events enabled
        f = RedactFilter(
            secrets=[],
            placeholder="[MASKED]",
            patterns=[r"AKIA[0-9A-Z]{16}", re.compile(r"sk-[a-zA-Z0-9]{12,}")],
            include_text_events=True,
            include_reasoning_events=True,
            include_custom_events=True,
        )

        text_ev = TextMessageContentEvent(
            type=EventType.TEXT_MESSAGE_CONTENT,
            message_id="m1",
            delta="key=AKIAIOSFODNN7EXAMPLE",
        )
        out_text = f(text_ev)
        assert out_text is not None and out_text.delta == "key=[MASKED]"
        assert text_ev.delta == "key=AKIAIOSFODNN7EXAMPLE"

        reason_ev = ReasoningMessageContentEvent(
            type=EventType.REASONING_MESSAGE_CONTENT,
            message_id="r1",
            delta="saw sk-abcdefghijkl99",
        )
        out_reason = f(reason_ev)
        assert out_reason is not None and out_reason.delta == "saw [MASKED]"

        original_payload = {
            "err": "failed with AKIAIOSFODNN7EXAMPLE",
            "items": [{"token": "sk-abcdefghijkl99"}, ("safe", "AKIAIOSFODNN7EXAMPLE"), 42],
            "plain": "clean",
        }
        custom_ev = CustomEvent(
            type=EventType.CUSTOM, name="sandbox.custom", value=original_payload
        )
        out_custom = f(custom_ev)
        assert out_custom is not None and out_custom is not custom_ev
        assert out_custom.value["err"] == "failed with [MASKED]"
        assert out_custom.value["items"][0]["token"] == "[MASKED]"
        assert out_custom.value["items"][1] == ("safe", "[MASKED]")
        assert out_custom.value["items"][2] == 42
        assert out_custom.value["plain"] == "clean"
        # Original event and nested structures must NOT be mutated
        assert original_payload["err"] == "failed with AKIAIOSFODNN7EXAMPLE"
        assert original_payload["items"][0]["token"] == "sk-abcdefghijkl99"

        # Clean custom event returns the exact same instance without copying
        clean_custom = CustomEvent(type=EventType.CUSTOM, name="ok", value={"a": "safe"})
        assert f(clean_custom) is clean_custom

    async def test_redact_filter_hardening_bare_str_cycles_dict_keys_and_backslash_placeholder(
        self,
    ):
        from ag_ui.core import CustomEvent

        # Bare str/bytes rejected for both secrets and patterns
        with pytest.raises(TypeError, match="secrets"):
            RedactFilter("sk-supersecret")
        with pytest.raises(TypeError, match="secrets"):
            RedactFilter(b"sk-supersecret")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="patterns"):
            RedactFilter([], patterns=r"AKIA[0-9A-Z]{16}")
        with pytest.raises(TypeError, match="patterns"):
            RedactFilter([], patterns=b"AKIA[0-9A-Z]{16}")  # type: ignore[arg-type]

        # Secret dict keys redacted without mutating original dict
        f = RedactFilter(
            ["SecretKey_1234"],
            placeholder=r"\1[MASKED]",
            patterns=[r"AKIA[0-9A-Z]{16}"],
            include_custom_events=True,
        )
        orig_dict: dict[str, object] = {
            "SecretKey_1234": "val AKIAIOSFODNN7EXAMPLE",
            "safe": "ok",
        }
        ev_keys = CustomEvent(type=EventType.CUSTOM, name="keys", value=orig_dict)
        out_keys = f(ev_keys)
        assert out_keys is not None and out_keys is not ev_keys
        assert out_keys.value == {r"\1[MASKED]": r"val \1[MASKED]", "safe": "ok"}
        assert "SecretKey_1234" in orig_dict

        # Cyclic dicts and lists never raise RecursionError
        cyclic_dict: dict[str, object] = {"secret": "SecretKey_1234"}
        cyclic_dict["self"] = cyclic_dict
        cyclic_list: list[object] = ["AKIAIOSFODNN7EXAMPLE"]
        cyclic_list.append(cyclic_list)
        cyclic_dict["loop"] = cyclic_list

        ev_cyclic = CustomEvent(type=EventType.CUSTOM, name="cyclic", value=cyclic_dict)
        out_cyclic = f(ev_cyclic)
        assert out_cyclic is not None
        assert out_cyclic.value["secret"] == r"\1[MASKED]"
        assert out_cyclic.value["loop"][0] == r"\1[MASKED]"

    async def test_redact_filter_integrated_with_runtime_for_text_and_reasoning(self):
        runtime = runtime_for(
            [
                content("", reasoning="checking token sk-live9988776655"),
                content("answer uses AKIAIOSFODNN7EXAMPLE"),
                run_completed(),
            ]
        )
        runtime.register_tool_filter(
            RedactFilter(
                ["sk-live9988776655"],
                patterns=[r"AKIA[0-9A-Z]{16}"],
                include_text_events=True,
                include_reasoning_events=True,
            )
        )
        events = await stream(runtime)
        blob = json.dumps([e.model_dump(mode="json") for e in events])
        assert "sk-live9988776655" not in blob
        assert "AKIAIOSFODNN7EXAMPLE" not in blob
        assert "[redacted]" in blob

    async def test_parallel_tool_calls_stay_distinct(self):
        events = await stream(
            runtime_for(
                [
                    tool_started("c1", "a"),
                    tool_started("c2", "b"),
                    tool_completed("c1", "a", 1),
                    tool_completed("c2", "b", 2),
                    run_completed(),
                ]
            )
        )
        starts = [e for e in events if e.type is EventType.TOOL_CALL_START]
        assert [e.tool_call_id for e in starts] == ["c1", "c2"]


class TestReasoning:
    async def test_reasoning_content_on_a_run_content_chunk_is_surfaced(self):
        events = await stream(
            runtime_for(
                [content("", reasoning="Let me think."), content("Answer."), run_completed()]
            )
        )
        assert "REASONING_MESSAGE_CONTENT" in types_of(events)
        reasoning = [e for e in events if e.type is EventType.REASONING_MESSAGE_CONTENT]
        assert reasoning[0].delta == "Let me think."
        assert text_of(events) == "Answer."

    async def test_pure_reasoning_does_not_open_an_empty_text_message(self):
        events = await stream(runtime_for([content("", reasoning="thinking"), run_completed()]))
        assert "TEXT_MESSAGE_START" not in types_of(events)

    async def test_the_patch_can_be_disabled(self):
        runtime = runtime_for(
            [content("", reasoning="hidden"), run_completed()],
            enable_reasoning_patch=False,
        )
        events = await stream(runtime)
        assert "REASONING_MESSAGE_CONTENT" not in types_of(events)

    async def test_reasoning_is_closed_before_the_answer_opens(self):
        """A thinking model streams reasoning, then the answer. Agno closes
        neither until the run ends, which strands REASONING_END past the text."""
        events = await stream(
            runtime_for(
                [
                    content("", reasoning="The user said hi."),
                    content("", reasoning=" I should greet them."),
                    content("Hi"),
                    content("! How can I help?"),
                    run_completed(),
                ]
            )
        )
        assert types_of(events) == [
            "RUN_STARTED",
            "REASONING_START",
            "REASONING_MESSAGE_START",
            "REASONING_MESSAGE_CONTENT",
            "REASONING_MESSAGE_CONTENT",
            "REASONING_MESSAGE_END",
            "REASONING_END",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]

    async def test_reasoning_either_side_of_a_tool_call_stays_separate(self):
        events = await stream(
            runtime_for(
                [
                    content("", reasoning="I need to search."),
                    tool_started("c1", "search", {"q": "hi"}),
                    tool_completed("c1", "search", "found it"),
                    content("", reasoning="Now I know."),
                    content("Here you go."),
                    run_completed(),
                ]
            )
        )
        assert types_of(events) == [
            "RUN_STARTED",
            "REASONING_START",
            "REASONING_MESSAGE_START",
            "REASONING_MESSAGE_CONTENT",
            "REASONING_MESSAGE_END",
            "REASONING_END",
            "TOOL_CALL_START",
            "TOOL_CALL_ARGS",
            "TOOL_CALL_END",
            "TOOL_CALL_RESULT",
            "REASONING_START",
            "REASONING_MESSAGE_START",
            "REASONING_MESSAGE_CONTENT",
            "REASONING_MESSAGE_END",
            "REASONING_END",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "RUN_FINISHED",
        ]

    async def test_a_stray_newline_of_reasoning_does_not_cut_the_answer_in_two(self):
        """Qwen sprinkles a lone ``"\\n"`` of reasoning between content chunks.

        Acting on it costs an answer: Agno closes the open text message before
        starting a reasoning session, and the rest of the answer arrives as a
        second message. Anything spanning the seam — a StreamUI fence above all
        — is broken by it, and the thinking block it buys is empty.
        """
        events = await stream(
            runtime_for(
                [
                    content("Here is "),
                    content("", reasoning="\n"),
                    content("the answer."),
                    run_completed(),
                ]
            )
        )
        assert "REASONING_START" not in types_of(events)
        assert types_of(events).count("TEXT_MESSAGE_START") == 1
        assert text_of(events) == "Here is the answer."

    async def test_a_newline_inside_thinking_is_kept(self):
        """The blank only goes when it would open a session; paragraph breaks in
        the middle of a thought are how the thought is meant to read."""
        events = await stream(
            runtime_for(
                [
                    content("", reasoning="First."),
                    content("", reasoning="\n\n"),
                    content("", reasoning="Second."),
                    content("Done."),
                    run_completed(),
                ]
            )
        )
        deltas = [e.delta for e in events if e.type is EventType.REASONING_MESSAGE_CONTENT]
        assert "".join(deltas) == "First.\n\nSecond."

    async def test_the_two_sessions_do_not_share_a_message_id(self):
        """Agno keeps one reasoning id per run, so both sessions arrive as the
        same id and a client keying blocks by it would merge them."""
        runtime = runtime_for(
            [
                content("", reasoning="I need to search."),
                tool_started("c1", "search", {"q": "hi"}),
                tool_completed("c1", "search", "found it"),
                content("", reasoning="Now I know."),
                content("Here you go."),
                run_completed(),
            ]
        )
        events = await stream(runtime)
        ids = [e.message_id for e in events if e.type is EventType.REASONING_MESSAGE_CONTENT]
        assert len(ids) == 2
        assert ids[0] != ids[1]
        assert "reasoning_id_reused" in [v.rule for v in runtime.last_violations()]


class TestSharedState:
    async def test_client_state_is_bracketed_by_snapshots(self):
        # Opening snapshot so the client knows the agent's starting view, and a
        # closing one so it can reconcile after the deltas.
        run_input = make_input(state={"cart": []})
        events = await stream(runtime_for([run_completed()]), run_input)
        assert types_of(events) == [
            "RUN_STARTED",
            "STATE_SNAPSHOT",
            "STATE_SNAPSHOT",
            "RUN_FINISHED",
        ]
        assert events[1].snapshot == {"cart": []}

    async def test_no_state_events_when_the_client_sent_none(self):
        events = await stream(runtime_for([run_completed()]))
        assert "STATE_SNAPSHOT" not in types_of(events)

    async def test_a_tool_mutation_emits_a_json_patch_delta(self):
        runtime = runtime_for([], sequencer_mode=SequencerMode.AUDIT)

        # The agent mutates the very dict the tracker handed to RunContext,
        # which is what makes the diff visible.
        async def mutating_stream(**kwargs):
            state = kwargs["run_context"].session_state
            yield tool_started("c1", "add_item")
            state["cart"] = ["apple"]
            yield tool_completed("c1", "add_item", "added")
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: mutating_stream(**kwargs)
        events = await stream(runtime, make_input(state={"cart": []}))
        deltas = [e for e in events if e.type is EventType.STATE_DELTA]
        assert deltas, types_of(events)
        assert deltas[0].delta == [{"op": "add", "path": "/cart/0", "value": "apple"}]


class TestStreamUI:
    FENCED = 'Look:\n```stream-ui {"schema": "demo-card"}\n{"type":"stat","value":1}\n```\nDone.\n'

    async def test_the_fence_is_stripped_and_emitted_as_custom_events(self):
        chunks = [content(piece) for piece in _split(self.FENCED, 7)]
        events = await stream(runtime_for([*chunks, run_completed()]))
        assert text_of(events) == "Look:\nDone.\n"
        names = [e.name for e in customs(events)]
        assert names == ["ui.block.start", "ui.item", "ui.block.end"]

    async def test_block_events_carry_the_message_id(self):
        events = await stream(runtime_for([content(self.FENCED), run_completed()]))
        message_ids = {e.value["messageId"] for e in customs(events)}
        starts = [e for e in events if e.type is EventType.TEXT_MESSAGE_START]
        assert message_ids == {starts[0].message_id}

    async def test_a_fence_only_answer_produces_no_text_message(self):
        text = '```stream-ui {"schema": "demo-card"}\n{"only":"ui"}\n```\n'
        events = await stream(runtime_for([content(text), run_completed()]))
        assert "TEXT_MESSAGE_START" not in types_of(events)
        assert len(customs(events)) == 3

    async def test_a2ui_can_be_disabled(self):
        runtime = runtime_for([content(self.FENCED), run_completed()], enable_streamui=False)
        events = await stream(runtime)
        assert customs(events) == []
        assert "stream-ui" in text_of(events)


class TestHITL:
    def _paused(self):
        return run_paused(
            [
                tool_execution(
                    "c1",
                    "delete_file",
                    {"path": "/tmp/x"},
                    requires_confirmation=True,
                )
            ]
        )

    async def test_a_paused_run_renders_the_waiting_tool(self):
        events = await stream(runtime_for([content("May I?"), self._paused()]))
        assert "TOOL_CALL_START" in types_of(events)
        assert types_of(events)[-1] == "RUN_FINISHED"

    async def test_a_pause_descriptor_tells_the_client_what_is_needed(self):
        events = await stream(runtime_for([self._paused()]))
        paused = customs(events, EVENT_RUN_PAUSED)
        assert len(paused) == 1
        assert paused[0].value["pauseType"] == "confirmation"
        assert paused[0].value["toolName"] == "delete_file"
        assert paused[0].value["toolArgs"] == {"path": "/tmp/x"}

    @pytest.mark.parametrize(
        "flags",
        [
            {"requires_confirmation": True},
            {"requires_user_input": True},
            {"external_execution_required": True},
            {"requires_confirmation": True, "requires_user_input": True},
            {"requires_confirmation": True, "external_execution_required": True},
            {"requires_user_input": True, "external_execution_required": True},
            {
                "requires_confirmation": True,
                "requires_user_input": True,
                "external_execution_required": True,
            },
        ],
    )
    async def test_pause_filler_is_not_framed_as_text(self, flags: dict[str, bool]):
        tool = tool_execution("c1", "ask_user", {"questions": []}, **flags)
        filler = get_paused_content(RunPausedEvent(tools=[tool]))
        assert filler
        paused = RunPausedEvent(content=filler, tools=[tool])
        events = await stream(runtime_for([paused]))
        assert text_of(events) == ""
        assert "TOOL_CALL_START" in types_of(events)
        descriptors = customs(events, EVENT_RUN_PAUSED)
        assert len(descriptors) == 1
        assert descriptors[0].value["toolName"] == "ask_user"
        assert paused.content == filler

    async def test_real_pause_text_is_kept(self):
        paused = RunPausedEvent(
            content="Which database should we use?",
            tools=[tool_execution("c1", "ask_user", {}, requires_user_input=True)],
        )
        events = await stream(runtime_for([paused]))
        assert text_of(events) == "Which database should we use?"
        assert "TOOL_CALL_START" in types_of(events)

    async def test_pause_text_longer_than_the_filler_is_kept(self):
        tool = tool_execution("c1", "ask_user", {}, requires_user_input=True)
        phrase = get_paused_content(RunPausedEvent(tools=[tool])) + " Which database?"
        paused = RunPausedEvent(content=phrase, tools=[tool])
        events = await stream(runtime_for([paused]))
        assert text_of(events) == phrase

    async def test_a_filler_sentence_for_different_tools_is_kept(self):
        external = tool_execution("c1", "ask_user", {}, external_execution_required=True)
        other = get_paused_content(RunPausedEvent(tools=[external]))
        confirm = tool_execution("c1", "ask_user", {}, requires_confirmation=True)
        paused = RunPausedEvent(content=other, tools=[confirm])
        events = await stream(runtime_for([paused]))
        assert text_of(events) == other

    async def test_streamed_answer_survives_a_pause_filler_tail(self):
        tool = tool_execution("c1", "ask_user", {}, external_execution_required=True)
        filler = get_paused_content(RunPausedEvent(tools=[tool]))
        paused = RunPausedEvent(content=filler, tools=[tool])
        events = await stream(runtime_for([content("Asking now. "), paused]))
        assert text_of(events) == "Asking now. "

    async def test_streamed_content_is_not_duplicated_on_pause(self):
        tool = tool_execution("c1", "ask_user", {"choice": "1"}, requires_user_input=True)
        paused = RunPausedEvent(content="Hello world! Here is the question.", tools=[tool])
        events = await stream(
            runtime_for([content("Hello world! "), content("Here is the question."), paused])
        )
        assert text_of(events) == "Hello world! Here is the question."
        tool_starts = [e for e in events if getattr(e, "type", None) == EventType.TOOL_CALL_START]
        assert len(tool_starts) == 1

    async def test_run_paused_is_emitted_before_the_waiting_tool_frames(self):
        events = await stream(runtime_for([self._paused()]))
        names = [
            getattr(event, "name", None) if event.type == EventType.CUSTOM else event.type.value
            for event in events
        ]
        assert names.index(EVENT_RUN_PAUSED) < names.index("TOOL_CALL_START")

    async def test_a_user_feedback_pause_carries_the_questions(self):
        from agno.tools.function import UserFeedbackQuestion

        events = await stream(
            runtime_for(
                [
                    run_paused(
                        [
                            tool_execution(
                                "c1",
                                "rate",
                                {},
                                user_feedback_schema=[
                                    UserFeedbackQuestion(
                                        question="Was this useful?", header="useful"
                                    )
                                ],
                            )
                        ]
                    )
                ]
            )
        )
        paused = customs(events, EVENT_RUN_PAUSED)
        assert paused[0].value["pauseType"] == "user_feedback"
        assert paused[0].value["userInputSchema"][0]["name"] == "Was this useful?"
        assert paused[0].value["userInputSchema"][0]["description"] == "useful"
        assert paused[0].value["userInputSchema"][0]["fieldType"] == "choice"

    async def test_trailing_tool_messages_route_to_resume(self, monkeypatch):
        from ag_ui.core.types import ToolMessage

        seen = {}

        async def fake_resume(**kwargs):
            seen.update(kwargs)

            async def gen():
                yield content("Resumed.")
                yield run_completed()

            return gen()

        monkeypatch.setattr("agno_harness.runtime.runner.resume_paused_run", fake_resume)

        run_input = make_input(
            messages=[ToolMessage(id="t1", role="tool", tool_call_id="c1", content="true")]
        )
        events = await stream(runtime_for([]), run_input)
        assert text_of(events) == "Resumed."
        assert [m.tool_call_id for m in seen["tool_messages"]] == ["c1"]
        assert seen["session_id"] == "thread-1"
        results = [event for event in events if event.type == EventType.TOOL_CALL_RESULT]
        assert len(results) == 1
        assert results[0].tool_call_id == "c1"
        assert results[0].content == "true"


class TestSubAgents:
    async def test_a_sub_agents_output_arrives_inside_the_bracket(self):
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            yield content("Delegating. ")
            async with substream("reviewer") as emit:
                await emit(content("Reviewing your code."))
            yield content("Done.")
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)
        names = _names(events)
        assert names.index(EVENT_SUBAGENT_START) < names.index(EVENT_SUBAGENT_END)
        assert "Reviewing your code." in text_of(events)

    async def test_the_bracket_carries_no_step_events(self):
        """STEP_* said the same thing the boundaries say, and nothing read it.

        The runtime's own comment told clients to group on the CUSTOM bracket,
        and replay never restored the steps, so they were noise on the wire.
        """
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            async with substream("code_reviewer") as emit:
                await emit(content("hi"))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)
        assert "STEP_STARTED" not in types_of(events)
        assert "STEP_FINISHED" not in types_of(events)

    async def test_the_bracket_closes_even_if_the_sub_agent_raises(self):
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            try:
                async with substream("flaky") as emit:
                    await emit(content("starting"))
                    raise RuntimeError("sub-agent died")
            except RuntimeError:
                pass
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)
        assert len(customs(events, EVENT_SUBAGENT_END)) == 1

    async def test_disabling_the_feature_hides_the_inner_run(self):
        from agno_harness import substream

        runtime = runtime_for([], enable_subagent_streaming=False)

        async def parent_stream(**kwargs):
            async with substream("reviewer") as emit:
                await emit(content("invisible"))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)
        assert customs(events, EVENT_SUBAGENT_START) == []
        assert "invisible" not in text_of(events)

    async def test_boundaries_enclose_every_forwarded_frame(self):
        """The frames stay ordinary AG-UI events; the boundaries say whose they are."""
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            yield content("Delegating. ")
            async with substream("reviewer") as emit:
                await emit(content("", reasoning="Reading the code."))
                await emit(content("Looks fine."))
            yield content("Done.")
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        names = [
            getattr(e, "name", None) if e.type is EventType.CUSTOM else e.type.value for e in events
        ]
        start = names.index(EVENT_SUBAGENT_START)
        end = names.index(EVENT_SUBAGENT_END)
        inner = names[start:end]
        assert "REASONING_MESSAGE_CONTENT" in inner
        # The sub-agent's own text opens and closes between the boundaries, so a
        # client routing on them keeps it out of the parent's answer.
        assert inner.count("TEXT_MESSAGE_START") == 1
        assert "TEXT_MESSAGE_START" in names[end:]

    async def test_the_task_description_rides_on_the_start_boundary(self):
        """A header wants six words and a delegated task wants everything, so the
        tool sends both and the client picks per view."""
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            async with substream(
                "reviewer",
                description="Reviewing the add helper",
                prompt="def add(a, b): return a - b",
            ) as emit:
                await emit(content("The sign is wrong."))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        value = customs(events, EVENT_SUBAGENT_START)[0].value
        assert value["description"] == "Reviewing the add helper"
        assert value["prompt"] == "def add(a, b): return a - b"

    async def test_an_undescribed_delegation_omits_the_fields(self):
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            async with substream("reviewer") as emit:
                await emit(content("hi"))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        value = customs(events, EVENT_SUBAGENT_START)[0].value
        assert set(value) == {"name", "subRunId"}

    async def test_each_delegation_gets_its_own_sub_run_id(self):
        """Two calls to one reviewer is two runs, not one panel with both inside."""
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            for take in ("first", "second"):
                async with substream("reviewer") as emit:
                    await emit(content(take))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        started = [e.value["subRunId"] for e in customs(events, EVENT_SUBAGENT_START)]
        ended = [e.value["subRunId"] for e in customs(events, EVENT_SUBAGENT_END)]
        assert len(set(started)) == 2
        assert started == ended
        assert all(value.startswith("reviewer-") for value in started)

    async def test_the_tool_can_read_the_id_it_was_given(self):
        """The tool result is the only part of a delegation Agno persists, so a
        tool that wants the link recorded needs the id while it runs."""
        from agno_harness import substream

        seen: list[str] = []

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            async with substream("reviewer") as emit:
                seen.append(emit.sub_run_id)
                await emit(content("hi"))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        assert seen == [customs(events, EVENT_SUBAGENT_START)[0].value["subRunId"]]

    async def test_the_boundary_names_the_tool_call_that_delegated(self):
        """The delegating card is usually hidden, so the id is how a client
        relates the panel back to the call that opened it."""
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            yield tool_started("call-7", "delegate", {"agent_name": "reviewer"})
            async with substream("reviewer") as emit:
                await emit(content("Looks fine."))
            yield tool_completed("call-7", "delegate", "reviewed")
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        assert customs(events, EVENT_SUBAGENT_START)[0].value["toolCallId"] == "call-7"

    async def test_parallel_tool_calls_leave_the_link_out(self):
        """Two calls in flight makes the delegator a guess, and a wrong link is
        worse than none."""
        from agno_harness import substream

        runtime = runtime_for([])

        async def parent_stream(**kwargs):
            yield tool_started("call-1", "delegate", {"agent_name": "reviewer"})
            yield tool_started("call-2", "get_weather", {"city": "Tokyo"})
            async with substream("reviewer") as emit:
                await emit(content("Looks fine."))
            yield tool_completed("call-1", "delegate", "reviewed")
            yield tool_completed("call-2", "get_weather", "sunny")
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        assert "toolCallId" not in customs(events, EVENT_SUBAGENT_START)[0].value

    async def test_two_delegations_to_one_agent_do_not_share_state(self):
        """Delegating twice to the same agent used to key state by agent name.

        The second delegation overwrote the first's StreamState, so both panels
        minted message ids from one counter and their text ran together into a
        single message.
        """
        from agno_harness import substream

        runtime = runtime_for([])
        second_done = asyncio.Event()
        first_open = asyncio.Event()

        async def parent_stream(**kwargs):
            # Genuinely overlapping. Sequential delegations happen to work even
            # with the old keying, because the second one's state replaces a
            # slot nobody needs any more; nesting is what exposed it.
            async def first() -> None:
                async with substream("reviewer", description="first") as emit:
                    first_open.set()
                    await second_done.wait()
                    await emit(content("one"))

            async def second() -> None:
                await first_open.wait()
                async with substream("reviewer", description="second") as emit:
                    await emit(content("two"))
                second_done.set()

            await asyncio.gather(first(), second())
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)

        started = [e.value["subRunId"] for e in customs(events, EVENT_SUBAGENT_START)]
        ended = [e.value["subRunId"] for e in customs(events, EVENT_SUBAGENT_END)]
        assert len(set(started)) == 2
        assert sorted(ended) == sorted(started)
        # Both sub-agents' text survives. Under the old keying the second
        # delegation took over the first's slot, and the first's remaining
        # output was dropped for want of a state to convert it against.
        assert set(text_of(events)) >= set("onetwo")

    async def test_no_boundaries_when_the_feature_is_disabled(self):
        from agno_harness import substream

        runtime = runtime_for([], enable_subagent_streaming=False)

        async def parent_stream(**kwargs):
            async with substream("reviewer") as emit:
                await emit(content("invisible"))
            yield run_completed()

        runtime.agent.arun = lambda **kwargs: parent_stream(**kwargs)
        events = await stream(runtime)
        assert customs(events, EVENT_SUBAGENT_START) == []

    async def test_the_steps_parser_marks_delegation_without_streaming(self):
        runtime = runtime_for(
            [
                tool_started("c1", "delegate", {"agent_name": "reviewer"}),
                tool_completed("c1", "delegate", "reviewed", {"agent_name": "reviewer"}),
                run_completed(),
            ]
        )
        runtime.register_parser("ToolCallStarted", subagent_steps_parser(["delegate"]))
        runtime.register_parser("ToolCallCompleted", subagent_steps_parser(["delegate"]))
        events = await stream(runtime)
        steps = [e for e in events if e.type is EventType.STEP_STARTED]
        assert steps[0].step_name == "→ reviewer"


def _names(events):
    """Event types, with CUSTOM replaced by the custom name."""
    return [
        getattr(e, "name", None) if e.type is EventType.CUSTOM else e.type.value for e in events
    ]


class TestIntrospection:
    async def test_chunk_samples_record_raw_shapes_per_type(self):
        runtime = runtime_for(
            [content("a"), content("b"), content("c"), content("d"), run_completed()],
            record_chunks=2,
        )
        await stream(runtime)
        samples = runtime.chunk_samples()
        by_type = {t["eventType"]: t for t in samples["types"]}
        assert by_type["RunContent"]["count"] == 4
        assert len(by_type["RunContent"]["samples"]) == 2
        assert by_type["RunContent"]["samples"][0]["payload"]["content"] == "a"

    async def test_samples_capture_the_stream_state_at_that_moment(self):
        runtime = runtime_for([tool_started("c1", "f"), run_completed()])
        await stream(runtime)
        by_type = {t["eventType"]: t for t in runtime.chunk_samples()["types"]}
        state = by_type["ToolCallStarted"]["samples"][0]["streamState"]
        assert state["runId"] == "run-1"

    async def test_recording_can_be_disabled(self):
        runtime = runtime_for([content("a"), run_completed()], record_chunks=0)
        await stream(runtime)
        assert runtime.chunk_samples()["types"] == []

    async def test_audit_mode_reports_the_repairs_it_made(self):
        # Agno opens a parent text message to host a tool call. When the tool is
        # the whole turn that message never gets content, and the sequencer
        # discards it -- the repair that makes hidden tools clean.
        runtime = runtime_for(
            [tool_started("c1", "f"), tool_completed("c1", "f", "ok"), run_completed()],
            sequencer_mode=SequencerMode.AUDIT,
        )
        await stream(runtime)
        assert "empty_text_message" in [v.rule for v in runtime.last_violations()]

    async def test_repair_mode_records_nothing(self):
        runtime = runtime_for(
            [tool_started("c1", "f"), tool_completed("c1", "f", "ok"), run_completed()],
            sequencer_mode=SequencerMode.REPAIR,
        )
        await stream(runtime)
        assert runtime.last_violations() == []

    async def test_the_stream_state_is_retrievable_after_a_run(self):
        runtime = runtime_for([content("hi"), run_completed()])
        await stream(runtime)
        assert runtime.stream_state("run-1")["runId"] == "run-1"


class TestClientReducer:
    async def test_a_trace_reduces_to_the_expected_message(self):
        events = await stream(
            runtime_for(
                [
                    content("The answer is "),
                    tool_started("c1", "calc", {"x": 1}),
                    tool_completed("c1", "calc", 42),
                    content("42."),
                    run_completed(),
                ]
            )
        )
        messages = messages_from_events(events)
        assert len(messages) == 1
        assert messages[0]["content"] == "The answer is 42."
        assert [t["name"] for t in messages[0]["toolCalls"]] == ["calc"]


def _split(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


@pytest.mark.parametrize("chunk_size", [1, 3, 11, 1000])
async def test_output_is_identical_however_the_text_is_chunked(chunk_size):
    """Delta boundaries must not change what the user sees."""
    answer = 'Intro.\n```stream-ui {"schema": "demo-card"}\n{"a":1}\n{"b":2}\n```\nOutro.'
    chunks = [content(piece) for piece in _split(answer, chunk_size)]
    events = await stream(runtime_for([*chunks, run_completed()]))
    assert text_of(events) == "Intro.\nOutro."
    lines = [e for e in customs(events) if e.name == "ui.item"]
    assert [e.value["data"] for e in lines] == [{"a": 1}, {"b": 2}]


async def test_upstream_stream_read_timeout():
    class StallingAgent:
        def __init__(self):
            self.db = None

        def arun(self, *args, **kwargs):
            return self._stream()

        async def _stream(self):
            yield content("starting...")
            await asyncio.sleep(1.0)
            yield content("never reached")
            yield run_completed()

    runtime = AgentRuntime(agent=StallingAgent(), read_timeout=0.1)
    events = [event async for event in runtime.stream_events(make_input())]
    types = [e.type.value if hasattr(e.type, "value") else str(e.type) for e in events]
    assert "RUN_ERROR" in types
    error_event = next(e for e in events if getattr(e, "type", None) == EventType.RUN_ERROR)
    assert "timed out after 0.1s" in error_event.message


class TestAgentScope:
    async def test_threads_are_stamped_and_scoped_to_the_runtime_agent(self):
        a = runtime_for([run_completed()], agent_id="admin-agent")
        await stream(a)
        thread = await a.get_thread("thread-1")
        assert thread is not None and thread["agentId"] == "admin-agent"

        # Same stores, different agent: the thread is invisible.
        b = runtime_for([run_completed()], agent_id="ipv-agent", stores=a.stores)
        assert await b.list_threads() == []
        assert await b.get_thread("thread-1") is None
        assert [t["threadId"] for t in await a.list_threads()] == ["thread-1"]

    async def test_agent_id_defaults_to_the_agent_id_and_is_optional(self):
        agent = FakeAgent([run_completed()])
        agent.id = "from-agent"
        assert AgentRuntime(agent=agent).agent_id == "from-agent"
        assert runtime_for([run_completed()]).agent_id is None

    async def test_runtime_list_threads_takes_a_per_call_agent_filter(self):
        a = runtime_for([run_completed()])
        await stream(a)
        assert a.agent_id is None  # unscoped runtime: stamps nothing
        b = runtime_for([run_completed()], agent_id="ipv-agent", stores=a.stores)
        await stream(b, make_input(thread_id="thread-2", run_id="run-2"))
        assert len(await a.list_threads()) == 2
        assert [t["threadId"] for t in await a.list_threads(agent_id="ipv-agent")] == ["thread-2"]


async def test_stream_events_cancellation_seals_run_and_clears_stale_checkpoint(tmp_path):
    from agno.db.sqlite import AsyncSqliteDb

    from agno_harness.runtime.compression import SmartCompressionManager
    from agno_harness.stores import InMemoryThreadStore, Stores

    class SlowCheckpointingAgent:
        def __init__(self, db):
            self.id = "butler"
            self.db = db
            self.compression_manager = SmartCompressionManager()
            self.started = asyncio.Event()
            self.gate = asyncio.Event()
            self.first_turn = True

        def arun(self, *args, **kwargs):
            return self._stream()

        async def _stream(self):
            if self.first_turn:
                self.first_turn = False
                self.compression_manager.last_checkpoint = {"content": "stale"}
                yield content("Working on turn 1...")
                self.started.set()
                await self.gate.wait()
            else:
                self.started.set()
                await self.gate.wait()

    db = AsyncSqliteDb(db_file=str(tmp_path / "cancel.db"))
    agent = SlowCheckpointingAgent(db)
    threads = InMemoryThreadStore()
    runtime = AgentRuntime(
        agent=agent,
        db=db,
        stores=Stores(threads=threads),
        allow_ephemeral_agno_db=True,
    )
    sid = "sess-cancel"

    # Turn 1: cancel mid-stream
    async def consume_turn1():
        async for _ in runtime.stream_events(
            make_input("Turn 1 task", thread_id=sid, run_id="r1"),
            user_id="u-1",
        ):
            pass

    t1 = asyncio.create_task(consume_turn1())
    await agent.started.wait()
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    assert agent.compression_manager.last_checkpoint is None
    t_rec = await threads.get_thread(sid)
    assert t_rec is not None and t_rec.get("status") == "cancelled"

    session1 = await db.get_session(session_id=sid, user_id="u-1")
    assert session1 is not None
    assert session1.user_id == "u-1"
    assert session1.runs[0].metadata["sealed"] is True
    assert any("Turn 1 task" in str(m.content) for m in session1.get_messages() if m.role == "user")

    # Turn 2: cancel immediately before first token
    agent.started = asyncio.Event()

    async def consume_turn2():
        async for _ in runtime.stream_events(
            make_input("Turn 2 task", thread_id=sid, run_id="r2"),
            user_id="u-1",
        ):
            pass

    t2 = asyncio.create_task(consume_turn2())
    await agent.started.wait()
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2

    session2 = await db.get_session(session_id=sid, user_id="u-1")
    assert session2 is not None
    runs_by_id = {r.run_id: r for r in session2.runs}
    assert runs_by_id["r2"].metadata["sealed"] is True
    user_contents = [str(m.content) for m in session2.get_messages() if m.role == "user"]
    assert any("Turn 1 task" in c for c in user_contents)
    assert any("Turn 2 task" in c for c in user_contents)
