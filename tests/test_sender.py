"""Test chat delivery: attachment-failure robustness and the card strategy.

Card strategy (user decision 2026-12-07): the unified switch ``send.render_card``
is the master gate. Off -> no card at all (upstream style). On -> fork behaviour:
any text or picture produces a card, plus a single heavy media; the preview card
is sent as a separate message and only once (first send group).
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
async def test_text_only_gets_card_when_enabled(make_parser_config, monkeypatch, tmp_path):
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(Platform("test", "Test"), contents=[TextContent("post text")])

    assert await sender.send_parse_result(event, result)

    # 卡片一条、正文一条
    assert event.send.await_count == 2
    assert [type(seg) for seg in event.send.call_args_list[0].args[0]] == [Image]
    assert [type(seg) for seg in event.send.call_args_list[1].args[0]] == [Plain]
    render.assert_awaited_once()


@pytest.mark.asyncio
async def test_card_only_sent_once_for_multiple_groups(
    make_parser_config, monkeypatch, tmp_path
):
    """分页/正文分离的多组结果只在首组出卡，后续组不重复渲染。"""
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    first_image = tmp_path / "1.jpg"
    second_image = tmp_path / "2.jpg"
    for path in (first_image, second_image):
        path.write_bytes(b"img")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("test", "Test"),
        title="三张图的笔记",
        send_groups=[
            SendGroup(contents=[ImageContent(MediaSource.from_path(first_image))]),
            SendGroup(contents=[ImageContent(MediaSource.from_path(second_image))]),
        ],
    )

    assert await sender.send_parse_result(event, result)

    render.assert_awaited_once()
    # 卡片一条 + 两组媒体各一条
    assert event.send.await_count == 3


@pytest.mark.asyncio
async def test_image_only_card_uses_placeholder(
    make_parser_config, monkeypatch, tmp_path
):
    """纯图无文案时，卡片标题补一句占位说明。"""
    config = make_parser_config("xiaohongshu")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    image_paths = [tmp_path / f"{i}.jpg" for i in range(2)]
    for path in image_paths:
        path.write_bytes(b"img")
    rendered: list[ParseResult] = []

    async def fake_render(result):
        rendered.append(result)
        return card_path

    monkeypatch.setattr(sender.renderer, "render_card", fake_render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("xiaohongshu", "小红书"),
        contents=[ImageContent(MediaSource.from_path(path)) for path in image_paths],
    )

    assert await sender.send_parse_result(event, result)

    assert rendered[0].title == "（本条笔记没有文字，共 2 张图片）"
    # 占位只改卡片副本，原结果不受影响
    assert result.title == ""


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


@pytest.mark.asyncio
async def test_each_group_renders_its_own_card(
    make_parser_config, monkeypatch, tmp_path
):
    """组内 card 覆盖外层结果：原文卡与译文卡各发一次。"""
    config = make_parser_config("pixiv")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    rendered: list[str] = []

    async def fake_render(result):
        rendered.append(result.title)
        return card_path

    monkeypatch.setattr(sender.renderer, "render_card", fake_render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    platform = Platform("pixiv", "Pixiv")
    result = ParseResult(
        platform,
        title="作品",
        send_groups=[
            SendGroup(
                contents=[],
                render_card=True,
                card=ParseResult(platform, title="[原文] 作品", text="原文简介"),
            ),
            SendGroup(
                contents=[],
                render_card=True,
                card=ParseResult(platform, title="[译文] 作品", text="译文简介"),
            ),
        ],
    )

    assert await sender.send_parse_result(event, result)

    assert rendered == ["[原文] 作品", "[译文] 作品"]
    assert event.send.await_count == 2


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