"""Test chat delivery: attachment-failure robustness and the hybrid card strategy.

Card strategy (user decision 2026-12-07): the unified switch ``send.render_card``
is the master gate. Off -> no card at all (upstream style). On -> fork logic:
card only for a single heavy media with no light content, preview card sent as a
separate message, explicit send_groups may override per group.
"""

from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import Image, Nodes, Plain, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
@pytest.mark.parametrize("show_tip", [True, False])
async def test_send_keeps_remaining_attachments_after_failures(
    make_parser_config, monkeypatch, tmp_path, show_tip
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    config.send.show_download_fail_tip = show_tip
    sender = sender_module.MessageSender(config, ParserService(config))

    bad_image, good_image, bad_video, good_video = (
        tmp_path / name for name in ("bad.jpg", "good.jpg", "bad.mp4", "good.mp4")
    )
    for path in (bad_image, good_image, bad_video, good_video):
        path.write_bytes(b"media")

    def build_image(path):
        if path == bad_image:
            raise OSError("image conversion failed")
        return Image.fromFileSystem(str(path))

    async def transcode(path):
        if path == bad_video:
            raise OSError("video conversion failed")
        return path

    monkeypatch.setattr(sender, "_image_from_path", build_image)
    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", transcode)
    load = AsyncMock(side_effect=ParseException("download failed"))
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            ImageContent(MediaSource(load)),
            ImageContent(MediaSource.from_path(bad_image)),
            ImageContent(MediaSource.from_path(good_image)),
            VideoContent(MediaSource.from_path(bad_video)),
            VideoContent(MediaSource.from_path(good_video)),
        ],
    )

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    segments = event.send.call_args.args[0]
    expected = [Plain, Plain, Image, Plain, Video] if show_tip else [Image, Video]
    assert [type(segment) for segment in segments] == expected
    assert [
        segment.file for segment in segments if isinstance(segment, (Image, Video))
    ] == [good_image.as_uri(), good_video.as_uri()]


@pytest.mark.asyncio
async def test_single_heavy_media_sends_preview_card_separately(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    video_path = tmp_path / "v.mp4"
    video_path.write_bytes(b"video")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)

    async def transcode(path):
        return path

    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", transcode)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("test", "Test"),
        contents=[VideoContent(MediaSource.from_path(video_path))],
    )

    assert await sender.send_parse_result(event, result)

    # 预览卡片独立一条消息，媒体另一条
    assert event.send.await_count == 2
    first = event.send.call_args_list[0].args[0]
    second = event.send.call_args_list[1].args[0]
    assert [type(seg) for seg in first] == [Image]
    assert [type(seg) for seg in second] == [Video]
    render.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_only_has_no_card_even_when_enabled(make_parser_config, monkeypatch):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    render = AsyncMock()
    monkeypatch.setattr(sender.renderer, "render_card", render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(Platform("test", "Test"), contents=[TextContent("post text")])

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    assert [type(seg) for seg in event.send.call_args.args[0]] == [Plain]
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_switch_suppresses_card_including_group_override(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.render_card = False
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    video_path = tmp_path / "v.mp4"
    video_path.write_bytes(b"video")
    render = AsyncMock()
    monkeypatch.setattr(sender.renderer, "render_card", render)

    async def transcode(path):
        return path

    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", transcode)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    # 组标志 render_card=True 也不能在总闸关闭时强制出卡片
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(
                contents=[VideoContent(MediaSource.from_path(video_path))],
                render_card=True,
            )
        ],
    )

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    assert [type(seg) for seg in event.send.call_args.args[0]] == [Video]
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_group_suppresses_card_when_enabled(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    video_path = tmp_path / "v.mp4"
    video_path.write_bytes(b"video")
    render = AsyncMock()
    monkeypatch.setattr(sender.renderer, "render_card", render)

    async def transcode(path):
        return path

    monkeypatch.setattr(sender_module, "transcode_video_audio_to_lc", transcode)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(
                contents=[VideoContent(MediaSource.from_path(video_path))],
                render_card=False,
            )
        ],
    )

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    assert [type(seg) for seg in event.send.call_args.args[0]] == [Video]
    render.assert_not_awaited()


def test_merge_requires_force_merge_and_aiocqhttp(make_parser_config, monkeypatch):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    segments: list = [Plain("one"), Plain("two"), Plain("three")]

    merged = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, AioEvent()), segments, True
    )
    no_force = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, AioEvent()), segments, False
    )
    non_aio = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, object()), segments, True
    )

    assert len(merged) == 1 and isinstance(merged[0], Nodes)
    assert len(merged[0].nodes) == 3
    assert no_force == segments
    assert non_aio == segments


def test_force_merge_plan_triggers_at_threshold(make_parser_config, tmp_path):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 3
    config.send.render_card = False
    sender = sender_module.MessageSender(config, ParserService(config))
    contents = [
        ImageContent(MediaSource.from_path(tmp_path / f"{i}.jpg")) for i in range(3)
    ]

    at_threshold = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents)
    )
    below = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents[:2])
    )

    assert at_threshold["force_merge"] is True
    assert below["force_merge"] is False