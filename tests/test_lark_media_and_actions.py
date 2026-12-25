"""Lark images and clips reach the agent as media; card buttons become action events."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from ag_ui.core import RunAgentInput, UserMessage
from ag_ui.core.types import ImageInputContent, InputContentDataSource, TextInputContent

from agno_harness import AgentRuntime
from agno_harness.app import _user_content
from agno_harness.channels.lark import LarkChannel, _post_image_keys
from agno_harness.core.attachment import InboundAttachment
from agno_harness.runtime.replay import last_user_text
from tests.conftest import FakeAgent, content, run_completed

PNG = b"\x89PNG\r\n\x1a\nfake"


def _im_message(msg_type: str, content: dict) -> SimpleNamespace:
    """A ``P2ImMessageReceiveV1``-shaped payload for ``_handle_im_message``."""
    message = SimpleNamespace(
        chat_id="oc_1",
        message_id="om_1",
        chat_type="p2p",
        message_type=msg_type,
        content=json.dumps(content, ensure_ascii=False),
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="ou_1"))
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def test_post_image_keys_plain_and_localized():
    plain = {
        "title": "",
        "content": [[{"tag": "img", "image_key": "img_a"}, {"tag": "text", "text": "x"}]],
    }
    localized = {"zh_cn": {"title": "", "content": [[{"tag": "img", "image_key": "img_b"}]]}}
    assert _post_image_keys(plain) == ["img_a"]
    assert _post_image_keys(localized) == ["img_b"]
    assert _post_image_keys({"content": [[{"tag": "text", "text": "no image"}]]}) == []


def test_user_content_is_text_without_downloaded_images():
    pending = InboundAttachment(id="img_a", content_type="image/jpeg")
    assert _user_content("hi", [pending]) == "hi"


def test_user_content_adds_image_parts():
    image = InboundAttachment(id="img_a", content_type="image/png", data=PNG)
    parts = _user_content("接口超时", [image])
    assert isinstance(parts, list)
    assert parts[0].text == "接口超时"
    assert parts[1].source.value == base64.b64encode(PNG).decode("ascii")
    assert parts[1].source.mime_type == "image/png"


def test_last_user_text_ignores_media_parts():
    msg = UserMessage(
        id="u1",
        role="user",
        content=[
            TextInputContent(text="看这张"),
            ImageInputContent(source=InputContentDataSource(value="QUJD", mime_type="image/png")),
        ],
    )
    assert last_user_text([msg]) == "看这张"


@pytest.mark.asyncio
async def test_runtime_keeps_images_through_query_envelope():
    agent = FakeAgent([content("ok"), run_completed()])
    runtime = AgentRuntime(agent=agent)
    image = InboundAttachment(id="img_a", content_type="image/png", data=PNG)
    run_input = RunAgentInput(
        thread_id="t-img",
        run_id="r-img",
        state={},
        messages=[UserMessage(id="u1", role="user", content=_user_content("看这张", [image]))],
        tools=[],
        context=[],
        forwarded_props=None,
    )
    async for _ in runtime.stream_events(run_input):
        pass
    assert agent.last_kwargs["input"].startswith("<user-query>\n看这张\n</user-query>")
    images = agent.last_kwargs["images"]
    assert images and len(images) == 1
    assert "QUJD" not in agent.last_kwargs["input"]


@pytest.mark.asyncio
async def test_media_message_becomes_video_attachment():
    channel = LarkChannel(app_id="cli", app_secret="sec", use_websocket=False)
    await channel.start()
    channel._handle_im_message(
        _im_message(
            "media",
            {
                "file_key": "file_v3_1",
                "image_key": "img_v3_1",
                "file_name": "现场.mp4",
                "duration": 14,
            },
        )
    )
    event = await channel._inbound_queue.get()
    assert event.text == "[视频: 现场.mp4]"
    assert event.key.is_direct_message is True
    [att] = event.attachments
    assert att.id == "file_v3_1"
    assert att.name == "现场.mp4"
    assert att.is_video and not att.is_image
    assert att.content_type == "video/mp4"
    assert att.raw["duration"] == 14
    await channel.stop()


@pytest.mark.asyncio
async def test_file_message_is_video_only_by_extension():
    channel = LarkChannel(app_id="cli", app_secret="sec", use_websocket=False)
    await channel.start()
    channel._handle_im_message(
        _im_message("file", {"file_key": "file_v3_2", "file_name": "clip.MOV"})
    )
    clip = (await channel._inbound_queue.get()).attachments[0]
    assert clip.is_video and clip.content_type == "video/quicktime"

    channel._handle_im_message(
        _im_message("file", {"file_key": "file_v3_3", "file_name": "手册.pdf"})
    )
    doc = (await channel._inbound_queue.get()).attachments[0]
    assert not doc.is_video and doc.content_type is None

    channel._handle_im_message(_im_message("media", {"file_key": "file_v3_4"}))
    nameless = (await channel._inbound_queue.get()).attachments[0]
    assert nameless.name == "file_v3_4.mp4" and nameless.is_video
    await channel.stop()


@pytest.mark.asyncio
async def test_card_action_becomes_channel_event():
    channel = LarkChannel(app_id="cli", app_secret="sec", use_websocket=False)
    await channel.start()
    data = SimpleNamespace(
        event=SimpleNamespace(
            token="tok-1",
            action=SimpleNamespace(value={"action_id": "review.accurate", "inspection_id": 7}),
            context=SimpleNamespace(open_message_id="om_1", open_chat_id="oc_1"),
            operator=SimpleNamespace(open_id="ou_1"),
        )
    )
    channel._handle_card_action(data)
    event = await channel._inbound_queue.get()
    assert event.action_id == "review.accurate"
    assert event.action_value == {"action_id": "review.accurate", "inspection_id": 7}
    assert event.key.reply_to_id == "om_1"
    assert event.key.chat_id == "oc_1"
    assert event.key.sender_id == "ou_1"
    await channel.stop()


@pytest.mark.asyncio
async def test_card_action_without_action_id_is_dropped():
    channel = LarkChannel(app_id="cli", app_secret="sec", use_websocket=False)
    await channel.start()
    data = SimpleNamespace(
        event=SimpleNamespace(
            token="tok-2",
            action=SimpleNamespace(value={"foo": 1}),
            context=SimpleNamespace(open_message_id="om_2", open_chat_id="oc_2"),
            operator=SimpleNamespace(open_id="ou_2"),
        )
    )
    channel._handle_card_action(data)
    assert channel._inbound_queue.empty()
    await channel.stop()
