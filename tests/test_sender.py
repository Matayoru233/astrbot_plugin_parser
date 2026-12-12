"""Test chat delivery: attachment-failure robustness and the card strategy.

Card strategy (user decision 2026-12-07): the unified switch ``send.render_card``
is the master gate. Off -> no card at all (upstream style). On -> fork behaviour:
any text or picture produces a card, plus a single heavy media; the preview card
is sent as a separate message and only once (first send group).
"""

from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import File, Image, Nodes, Plain, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    GraphicsContent,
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

    # 每媒体一链：图片与视频各自单独成链发送
    assert event.send.await_count == 2
    segments = [seg for call in event.send.call_args_list for seg in call.args[0]]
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

    assert len(merged) == 1 and len(merged[0]) == 1 and isinstance(merged[0][0], Nodes)
    assert len(merged[0][0].nodes) == 3
    assert no_force == [segments]
    assert non_aio == [segments]


@pytest.mark.asyncio
async def test_audio_send_path_copies_without_moving_cache(
    make_parser_config, tmp_path
):
    config = make_parser_config("ncm")
    sender = sender_module.MessageSender(config, ParserService(config))
    cached = tmp_path / "cached-audio.mp3"
    cached.write_bytes(b"audio-data")

    first = await sender._audio_send_path(cached, "同名歌曲")
    second = await sender._audio_send_path(cached, "同名歌曲")

    assert cached.read_bytes() == b"audio-data"
    assert first != cached and second != cached and first != second
    assert first.name == second.name == "同名歌曲.mp3"
    assert first.read_bytes() == b"audio-data"
    assert second.read_bytes() == b"audio-data"

    flac = tmp_path / "cached-audio.flac"
    flac.write_bytes(b"flac-data")
    third = await sender._audio_send_path(flac, "无后缀标题")
    assert third.name == "无后缀标题.flac"


def test_non_qq_long_text_is_split_into_multiple_chains(make_parser_config):
    """Telegram / QQ 官方等没有合并转发的平台不能收到一条超长正文。"""
    config = make_parser_config("zhihu")
    sender = sender_module.MessageSender(config, ParserService(config))
    text = "甲" * 7000
    event = Mock()

    chains = sender._merge_segments_if_needed(event, [Plain(text)], False)

    assert len(chains) >= 3
    assert all(
        len(seg.text) <= sender._text_limit_for(event)
        for chain in chains
        for seg in chain
        if isinstance(seg, Plain)
    )
    assert "".join(
        seg.text
        for chain in chains
        for seg in chain
        if isinstance(seg, Plain)
    ) == text


def test_split_media_chains_separates_each_media(make_parser_config, tmp_path):
    """连续媒体应拆成多条链，文字与紧随其后的媒体留在同一条链中。"""
    from astrbot.core.message.components import Image

    config = make_parser_config("weibo")
    sender = sender_module.MessageSender(config, ParserService(config))
    img1 = tmp_path / "1.jpg"
    img2 = tmp_path / "2.jpg"
    img1.write_bytes(b"1")
    img2.write_bytes(b"2")
    segs = [Plain("caption"), Image.fromFileSystem(str(img1)), Image.fromFileSystem(str(img2))]

    chains = sender._split_media_chains(segs)

    assert len(chains) == 2
    assert len(chains[0]) == 2
    assert isinstance(chains[0][0], Plain)
    assert isinstance(chains[0][1], Image)
    assert len(chains[1]) == 1
    assert isinstance(chains[1][0], Image)


def test_force_merge_plan_triggers_at_or_above_threshold(make_parser_config, tmp_path):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 3
    config.send.render_card = False
    sender = sender_module.MessageSender(config, ParserService(config))
    contents = [
        ImageContent(MediaSource.from_path(tmp_path / f"{i}.jpg")) for i in range(4)
    ]

    above = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents)
    )
    at_threshold = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents[:3])
    )
    below = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents[:2])
    )

    assert above["force_merge"] is True
    assert at_threshold["force_merge"] is True
    assert below["force_merge"] is False


def test_card_plus_two_images_is_merged_at_threshold(make_parser_config, tmp_path):
    """卡片算一条消息：1 张卡 + 2 张图 = 3 条，阈值 3 时触发合并转发。"""
    config = make_parser_config("weibo")
    config.send.forward_threshold = 3
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    contents = [
        ImageContent(MediaSource.from_path(tmp_path / f"{i}.jpg")) for i in range(2)
    ]

    plan = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents)
    )

    assert plan["render_card"] is True
    assert plan["force_merge"] is True


def test_card_stays_outside_merged_forward(make_parser_config, tmp_path):
    """媒体超阈值时只合并媒体，卡片仍单独发送。"""
    config = make_parser_config("weibo")
    config.send.forward_threshold = 2
    config.send.render_card = True
    sender = sender_module.MessageSender(config, ParserService(config))
    contents = [
        ImageContent(MediaSource.from_path(tmp_path / f"{i}.jpg")) for i in range(3)
    ]

    plan = sender._build_send_plan(
        ParseResult(Platform("test", "Test"), contents=contents)
    )

    assert plan["force_merge"] is True
    assert plan["preview_card"] is True

@pytest.mark.asyncio
async def test_card_disabled_sends_title_and_text_before_media(
    make_parser_config, monkeypatch, tmp_path
):
    """关闭卡片后，只写在 result.title/text 里的正文也必须发出去。"""
    config = make_parser_config("weibo")
    config.send.render_card = False
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    image_path = tmp_path / "post.jpg"
    image_path.write_bytes(b"img")
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("weibo", "微博"),
        title="微博标题",
        text="微博正文",
        contents=[ImageContent(MediaSource.from_path(image_path))],
    )

    assert await sender.send_parse_result(event, result)

    segments = event.send.call_args.args[0]
    assert [type(seg) for seg in segments] == [Plain, Plain, Image]
    assert [seg.text for seg in segments if isinstance(seg, Plain)] == [
        "微博标题",
        "微博正文",
    ]


@pytest.mark.asyncio
async def test_long_text_preview_is_not_sent_before_full_forward(
    make_parser_config, monkeypatch, tmp_path
):
    """长文卡预览不能当成正文补发，否则完整正文前会多一段预告。"""
    config = make_parser_config("zhihu")
    config.send.render_card = False
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    full = "完整正文"
    result = ParseResult(
        Platform("zhihu", "知乎"),
        text="预览…完整内容见下方合并转发",
        contents=[TextContent(full)],
        send_groups=[SendGroup(contents=[TextContent(full)], forward=True)],
        card_truncated=True,
    )

    assert await sender.send_parse_result(event, result)

    texts = [
        seg.text
        for seg in event.send.call_args.args[0]
        if isinstance(seg, Plain)
    ]
    assert texts == [full]


@pytest.mark.asyncio
async def test_graphics_caption_is_resent_when_card_image_failed(
    make_parser_config, monkeypatch, tmp_path
):
    """卡片内配图失败时，配文不能因为“卡片已发”而丢失。"""
    config = make_parser_config("weibo")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    image_path = tmp_path / "only.jpg"
    image_path.write_bytes(b"img")

    async def render(_result):
        sender.renderer.card_media_failed = True
        return card_path

    monkeypatch.setattr(sender.renderer, "render_card", render)
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )
    result = ParseResult(
        Platform("weibo", "微博"),
        contents=[GraphicsContent(MediaSource.from_path(image_path), text="配文正文")],
    )

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    sent = [
        seg for call in event.send.call_args_list for seg in call.args[0]
    ]
    assert "配文正文" in [seg.text for seg in sent if isinstance(seg, Plain)]


@pytest.mark.asyncio
async def test_graphics_text_is_not_repeated_after_card(
    make_parser_config, monkeypatch, tmp_path
):
    """微博文章把正文挂在每张图上，卡片已完整渲染，卡外不应再发一遍文字。"""
    config = make_parser_config("weibo")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )
    images = []
    for index in range(2):
        path = tmp_path / f"p{index}.jpg"
        path.write_bytes(b"img")
        images.append(
            GraphicsContent(
                MediaSource.from_path(path),
                text=f"第{index}段正文",
                alt=f"图注{index}",
            )
        )

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(Platform("weibo", "微博"), contents=images)

    assert await sender.send_parse_result(event, result)

    assert event.send.await_count == 3
    card_segments = event.send.call_args_list[0].args[0]
    media_segments = [
        seg for call in event.send.call_args_list[1:] for seg in call.args[0]
    ]
    assert [type(item) for item in card_segments] == [Image]
    # 只剩图片，没有重复的 Plain 文本，且每张图片独立成链
    assert [type(item) for item in media_segments] == [Image, Image]


@pytest.mark.asyncio
async def test_graphics_text_kept_when_card_fails(
    make_parser_config, monkeypatch, tmp_path
):
    """卡片没发出去时，配文必须照常发送，不能丢内容。"""
    config = make_parser_config("weibo")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    monkeypatch.setattr(sender.renderer, "render_card", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )
    path = tmp_path / "only.jpg"
    path.write_bytes(b"img")
    result = ParseResult(
        Platform("weibo", "微博"),
        contents=[GraphicsContent(MediaSource.from_path(path), text="唯一一段正文")],
    )

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    segments = event.send.call_args.args[0]
    assert [type(item) for item in segments] == [Plain, Image]
    assert segments[0].text == "唯一一段正文"


@pytest.mark.asyncio
async def test_text_content_matching_card_body_is_not_repeated(
    make_parser_config, monkeypatch, tmp_path
):
    """allcpp 把同一段正文既写进 text 又塞进 contents，卡外不应再发一遍。"""
    config = make_parser_config("allcpp")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )

    body = "标题\n作者：某人\n详情正文"
    result = ParseResult(
        Platform("allcpp", "CPP"),
        title="标题",
        text=body,
        contents=[TextContent(body)],
    )

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    # 只有卡片一条：正文与卡片完全一致，媒体也没有
    assert event.send.await_count == 1
    assert [type(item) for item in event.send.call_args.args[0]] == [Image]


@pytest.mark.asyncio
async def test_forward_chunk_identical_to_card_preview_is_kept(
    make_parser_config, monkeypatch, tmp_path
):
    """卡片截断后转发的第一段，内容等于卡片预览，必须照常发出。"""
    config = make_parser_config("zhihu")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )

    preview = "这是卡片上显示的预览正文"
    rest = "这是合并转发里的后续正文"
    result = ParseResult(
        Platform("zhihu", "知乎"),
        text=preview,
        contents=[TextContent(preview), TextContent(rest)],
        send_groups=[
            SendGroup(contents=[TextContent(preview), TextContent(rest)], forward=True)
        ],
        # 知乎在卡片放不下时会把 card_truncated 置位，卡片只是预览
        card_truncated=True,
    )

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    body_segments = event.send.call_args.args[0]
    texts = [item.text for item in body_segments if isinstance(item, Plain)]
    assert texts == [preview, rest]


@pytest.mark.asyncio
async def test_bilibili_favlist_descriptions_are_not_repeated(
    make_parser_config, monkeypatch, tmp_path
):
    """B 站收藏夹把每个视频简介挂在封面上，卡片已渲染就不该卡外再发。"""
    config = make_parser_config("bilibili")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer, "render_card", AsyncMock(return_value=card_path)
    )
    monkeypatch.setattr(
        sender, "_image_from_path", lambda path: Image.fromFileSystem(str(path))
    )

    contents = []
    for index in range(2):
        path = tmp_path / f"fav{index}.jpg"
        path.write_bytes(b"img")
        contents.append(
            GraphicsContent(MediaSource.from_path(path), text=f"第{index}个视频简介")
        )
    result = ParseResult(Platform("bilibili", "B站"), title="我的收藏夹", contents=contents)

    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    assert event.send.await_count == 3
    media_segments = [
        seg for call in event.send.call_args_list[1:] for seg in call.args[0]
    ]
    assert [type(item) for item in media_segments] == [Image, Image]


@pytest.mark.asyncio
async def test_music_song_sends_audio_file_only(make_parser_config, tmp_path):
    """网易云 / QQ 音乐单曲只发音频文件，歌名与专辑信息不再单独补发。

    2026-12-13 用户实测反馈：群里先出现歌名、再出现「专辑 / 音质」两行，
    最后才是 mp3 文件，而要求是「只发音频文件」。
    """
    config = make_parser_config("ncm")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    audio_path = tmp_path / "song.mp3"
    audio_path.write_bytes(b"audio")
    audio = AudioContent(
        MediaSource.from_path(audio_path), title="ハゼ馳せる果てるまで"
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("ncm", "网易云"),
        title="ハゼ馳せる果てるまで",
        text="专辑：潜潜话\n音质：高品质 320k",
        contents=[audio],
        send_groups=[
            SendGroup(contents=[audio], render_card=False, send_text=False)
        ],
    )

    assert await sender.send_parse_result(event, result)

    # 只应有一条消息，且只有文件本身
    event.send.assert_awaited_once()
    assert [type(seg) for seg in event.send.call_args.args[0]] == [File]


@pytest.mark.asyncio
async def test_send_notice_is_sent_before_media(make_parser_config, tmp_path):
    """解析器要求提示时（音质降级），先发一句提示，再发音频文件。"""
    config = make_parser_config("ncm")
    config.send.render_card = True
    config.send.forward_threshold = 10
    sender = sender_module.MessageSender(config, ParserService(config))
    audio_path = tmp_path / "song.mp3"
    audio_path.write_bytes(b"audio")
    audio = AudioContent(MediaSource.from_path(audio_path), title="歌名")
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = ParseResult(
        Platform("ncm", "网易云"),
        title="歌名",
        contents=[audio],
        send_groups=[
            SendGroup(contents=[audio], render_card=False, send_text=False)
        ],
        extra={"send_notice": "音质「无损 FLAC」不可用，已按可用的最高档「标准 128k」发送"},
    )

    assert await sender.send_parse_result(event, result)

    assert event.send.await_count == 2
    assert [type(seg) for seg in event.send.call_args_list[0].args[0]] == [Plain]
    assert [type(seg) for seg in event.send.call_args_list[1].args[0]] == [File]
