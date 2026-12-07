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

    assert event.send.await_count == 2
    chains = [call.args[0] for call in event.send.call_args_list]
    expected = (
        [[Plain, Plain, Image, Plain], [Video]] if show_tip else [[Image], [Video]]
    )
    assert [[type(segment) for segment in chain] for chain in chains] == expected
    assert all(
        sum(isinstance(segment, (Image, Video)) for segment in chain) <= 1
        for chain in chains
    )
    assert [
        segment.file
        for chain in chains
        for segment in chain
        if isinstance(segment, (Image, Video))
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
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            TextContent("post text"),
            VideoContent(MediaSource.from_path(video_path)),
        ],
        send_groups=[
            SendGroup(
                contents=[
                    TextContent("post text"),
                    VideoContent(MediaSource.from_path(video_path)),
                ],
                render=False,
            )
        ],
    )

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Image, Plain],
        [Video],
    ]


@pytest.mark.asyncio
async def test_group_render_override_controls_result_card(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.render_card = False
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent("without card")], render=False),
            SendGroup(contents=[TextContent("with card")], render=True),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Plain],
        [Image, Plain],
    ]
    render.assert_awaited_once_with(result)


def test_merge_threshold_applies_only_to_aiocqhttp(make_parser_config, monkeypatch):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    chains: list = [[Plain("one")], [Video(file="video")], [Plain("three")]]

    merged = sender._merge_chains_if_needed(cast(AstrMessageEvent, AioEvent()), chains)
    at_threshold = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:2]
    )
    unchanged = sender._merge_chains_if_needed(cast(AstrMessageEvent, object()), chains)
    forced = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:1], True
    )
    threshold_forward = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, False
    )

    assert len(merged) == 1 and len(merged[0]) == 1
    assert isinstance(merged[0][0], Nodes)
    assert [node.content for node in merged[0][0].nodes] == chains
    assert len(at_threshold) == 1 and isinstance(at_threshold[0][0], Nodes)
    assert unchanged == chains
    assert isinstance(forced[0][0], Nodes)
    assert isinstance(threshold_forward[0][0], Nodes)


@pytest.mark.asyncio
async def test_send_preserves_explicit_message_groups(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    video_path = tmp_path / "video.mp4"
    image_path = tmp_path / "image.jpg"
    video_path.write_bytes(b"video")
    image_path.write_bytes(b"image")
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    result = ParseResult(
        Platform("test", "Test"),
        contents=[
            TextContent("text group"),
            VideoContent(MediaSource.from_path(video_path)),
            TextContent("between media"),
            ImageContent(MediaSource.from_path(image_path)),
        ],
        send_groups=[
            SendGroup(contents=[TextContent("text group")]),
            SendGroup(
                contents=[
                    VideoContent(MediaSource.from_path(video_path)),
                    TextContent("between media"),
                    ImageContent(MediaSource.from_path(image_path)),
                ]
            ),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Plain],
        [Video, Plain],
        [Image],
    ]


@pytest.mark.asyncio
async def test_forward_threshold_counts_messages_across_groups(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 1
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent("first")]),
            SendGroup(contents=[TextContent("second")]),
        ],
    )

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    [nodes] = event.send.call_args.args[0]
    assert isinstance(nodes, Nodes)
    assert [node.content for node in nodes.nodes] == [
        [Plain("first")],
        [Plain("second")],
    ]


@pytest.mark.asyncio
async def test_card_and_video_at_forward_threshold_use_nodes(
    make_parser_config, monkeypatch, tmp_path
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    video_path = tmp_path / "video.mp4"
    card_path.write_bytes(b"card")
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(return_value=card_path),
    )
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    event = AioEvent()
    result = ParseResult(
        Platform("test", "Test"),
        contents=[VideoContent(MediaSource.from_path(video_path))],
    )

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    [nodes] = event.send.call_args.args[0]
    assert isinstance(nodes, Nodes)
    assert [node.content[0].__class__ for node in nodes.nodes] == [Image, Video]
