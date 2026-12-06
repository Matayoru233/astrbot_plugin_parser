"""Test how chat delivery handles individual attachment failures."""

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
async def test_send_prepends_configured_card(make_parser_config, monkeypatch, tmp_path):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(Platform("test", "Test"), contents=[TextContent("post text")])

    assert await sender.send_parse_result(event, result)

    segments = event.send.call_args.args[0]
    assert [type(segment) for segment in segments] == [Image, Plain]


def test_merge_threshold_applies_only_to_aiocqhttp(make_parser_config, monkeypatch):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    segments: list = [Plain("one"), Plain("two"), Plain("three")]

    merged = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, AioEvent()), segments
    )
    at_threshold = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, AioEvent()), segments[:2]
    )
    unchanged = sender._merge_segments_if_needed(
        cast(AstrMessageEvent, object()), segments
    )

    assert len(merged) == 1 and isinstance(merged[0], Nodes)
    assert len(merged[0].nodes) == 3
    assert at_threshold == segments[:2]
    assert unchanged == segments
