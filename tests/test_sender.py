"""Test how chat delivery handles individual attachment failures."""

from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image as PILImage

from astrbot.core.message.components import Image, Nodes, Plain, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["card", "text", "failed-card", "media"])
async def test_comments_appear_once_in_chat_delivery(
    make_parser_config, plugin_dir, monkeypatch, tmp_path, delivery
):
    config = make_parser_config("bilibili")
    config.send.render_card = delivery in {"card", "failed-card"}
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.video_button_path = plugin_dir / "resources" / "media_button.png"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = sender_module.MessageSender(config, ParserService(config))
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    card_paths = []
    media_path = tmp_path / "media.png"
    media_path.write_bytes(b"media")
    avatar_path = tmp_path / "avatar.png"
    avatar_color = (89, 30, 211)
    with PILImage.new("RGB", (60, 60), avatar_color) as avatar:
        avatar.save(avatar_path)
    load_avatar = AsyncMock(return_value=avatar_path)
    unavailable_avatar = AsyncMock(side_effect=OSError("Avatar download failed"))
    result = ParseResult(
        Platform("bilibili", "Bilibili"),
        text="Post body",
        comments=[
            Comment("Bob", "First reply", like_count=3, avatar=MediaSource(load_avatar))
        ],
        contents=[ImageContent(MediaSource.from_path(media_path))]
        if delivery == "media"
        else [],
    )
    baseline = None
    if delivery == "card":
        result.comments.append(
            Comment("Alice", "Second reply", avatar=MediaSource(unavailable_avatar))
        )
        sender.renderer.load_resources()
        baseline = await sender.renderer.render_card(replace(result, comments=[]))
        render = sender.renderer.render_card

        async def record_path(post):
            path = await render(post)
            card_paths.append(path)
            return path

        monkeypatch.setattr(sender.renderer, "render_card", record_path)
    elif delivery == "failed-card":
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.await_args_list]
    if delivery == "card":
        [[card]] = chains
        assert isinstance(card, Image)
        [card_path] = card_paths
        assert baseline is not None
        assert card_path is not None
        with PILImage.open(baseline) as before, PILImage.open(card_path) as after:
            assert after.height > before.height
            x = sender.renderer.PADDING + sender.renderer.COMMENTS_PADDING
            avatar_strip = after.crop(
                (x, 0, x + sender.renderer.COMMENT_AVATAR_SIZE, after.height)
            )
            colors = avatar_strip.getcolors(
                maxcolors=avatar_strip.width * avatar_strip.height
            )
            assert colors is not None
            palette = {color for _, color in colors}
            assert {avatar_color, (200, 200, 200)} <= palette
        load_avatar.assert_awaited_once()
        unavailable_avatar.assert_awaited_once()
    elif delivery == "media":
        # 卡片关闭时正文会补在媒体前，否则只有图片的平台会丢掉正文
        [[body, image], [comments]] = chains
        assert body.text == "Post body"
        assert isinstance(image, Image) and image.file == media_path.as_uri()
        assert comments.text == "评论\nBob（3 赞）：First reply"
    else:
        [[post, comments]] = chains
        assert post.text.endswith("Post body")
        assert comments.text == "\n\n评论\nBob（3 赞）：First reply"
    if delivery != "card":
        load_avatar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("video_available", [True, False])
async def test_xiaoheihe_video_only_does_not_send_comments_or_mutate_preview(
    make_parser_config, monkeypatch, tmp_path, video_available
):
    config = make_parser_config("xiaoheihe", video_only=True)
    config.send.render_card = True
    config.send.show_download_fail_tip = True
    sender = sender_module.MessageSender(config, ParserService(config))
    card = AsyncMock()
    monkeypatch.setattr(sender.renderer, "render_card", card)
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    video_path = tmp_path / "post.mp4"
    if video_available:
        video_path.write_bytes(b"video")
    video = VideoContent(MediaSource.from_path(video_path))
    comment = Comment("Reader", "A comment")
    result = ParseResult(
        Platform("xiaoheihe", "Xiaoheihe"),
        text="Post body",
        contents=[TextContent("Inline body"), video],
        comments=[comment],
        comment_count=1,
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result) is video_available
    if video_available:
        event.send.assert_awaited_once()
        (segment,) = event.send.await_args.args[0]
        assert isinstance(segment, Video)
    else:
        event.send.assert_not_awaited()
    card.assert_not_awaited()
    assert result.text == "Post body"
    assert len(result.contents) == 2
    assert result.comments == [comment]
    assert result.comment_count == 1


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
@pytest.mark.parametrize("also_sent", [False, True], ids=["fallback", "no-duplicate"])
@pytest.mark.parametrize("animation", [False, True], ids=["live-photo", "animation"])
async def test_media_sends_still_once_on_clip_failure(
    make_parser_config, tmp_path, also_sent, animation
):
    config = make_parser_config("douyin")
    config.send.show_download_fail_tip = True
    sender = sender_module.MessageSender(config, ParserService(config))
    still_path = tmp_path / "still.jpg"
    still_path.write_bytes(b"still")
    still = ImageContent(MediaSource.from_path(still_path))
    broken = AsyncMock(side_effect=ParseException("clip unavailable"))
    source = MediaSource(broken)
    clip = (
        VideoContent(source, cover=still, animated=True)
        if animation
        else LivePhotoContent(source, preview=still)
    )
    result = ParseResult(
        Platform("douyin", "Douyin"),
        contents=[clip],
        send_groups=[SendGroup(contents=[still, clip])] if also_sent else [],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    event.send.assert_awaited_once()
    (image,) = event.send.call_args.args[0]
    assert isinstance(image, Image) and image.file == still_path.as_uri()


@pytest.mark.asyncio
@pytest.mark.parametrize("combined_state", ["ready", "failed", "too-large"])
async def test_send_combined_live_photos_with_split_fallback(
    make_parser_config, tmp_path, monkeypatch, combined_state
):
    config = make_parser_config("douyin")
    config.max_size = 10
    config.send.show_download_fail_tip = True
    sender = sender_module.MessageSender(config, ParserService(config))
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    split_paths = [tmp_path / f"clip-{index}.mp4" for index in range(2)]
    for path in split_paths:
        path.write_bytes(b"clip")
    combined_path = tmp_path / "combined.mp4"
    if combined_state == "failed":
        merged = MediaSource(AsyncMock(side_effect=RuntimeError("Encode failed")))
    else:
        combined_path.write_bytes(b"x" * (20 if combined_state == "too-large" else 5))
        merged = MediaSource.from_path(combined_path)
    clips: list = [
        LivePhotoContent(MediaSource.from_path(path)) for path in split_paths
    ]
    result = ParseResult(
        Platform("test", "Test"),
        contents=clips,
        send_groups=[SendGroup(contents=clips, combined_video=VideoContent(merged))],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    segments = [
        segment for call in event.send.call_args_list for segment in call.args[0]
    ]
    expected = [combined_path] if combined_state == "ready" else split_paths
    assert all(isinstance(segment, Video) for segment in segments)
    assert [segment.file for segment in segments] == [
        path.as_uri() for path in expected
    ]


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
            )
        ],
    )

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    # Card is its own message; text and media follow in separate chains.
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Image],
        [Plain, Video],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_render", [False, True])
async def test_group_render_override_controls_result_card(
    make_parser_config, monkeypatch, tmp_path, configured_render
):
    config = make_parser_config("bilibili")
    config.send.render_card = configured_render
    sender = sender_module.MessageSender(config, ParserService(config))
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    render = AsyncMock(return_value=card_path)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent("without card")], render_card=False),
            SendGroup(contents=[TextContent("with card")], render_card=True),
            SendGroup(contents=[TextContent("default after first group")]),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_parse_result(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    assert [[type(segment) for segment in chain] for chain in chains] == [
        [Plain],
        [Image],
        [Plain],
        [Plain],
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

    merged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, node_name="Test"
    )
    at_threshold = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:2], node_name="Test"
    )
    unchanged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, object()), chains, True, node_name="Test"
    )
    forced = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:1], True, node_name="Test"
    )
    skipped = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, False, node_name="Test"
    )

    assert len(merged) == 1 and len(merged[0]) == 1
    assert isinstance(merged[0][0], Nodes)
    assert [node.content for node in merged[0][0].nodes] == chains
    assert len(at_threshold) == 1 and isinstance(at_threshold[0][0], Nodes)
    assert unchanged == chains
    assert isinstance(forced[0][0], Nodes)
    assert skipped == chains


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
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ((None, None), [["0", "1"]]),
        ((None, False, None), ["0", "1", "2"]),
        ((True, None), [["0"], "1"]),
        ((None, None, False, None, None), [["0", "1"], "2", ["3", "4"]]),
    ],
)
async def test_forward_overrides_and_threshold_across_groups(
    make_parser_config, monkeypatch, overrides, expected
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
    config.send.forward_threshold = 2
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()
    result = ParseResult(
        Platform("test", "Test"),
        send_groups=[
            SendGroup(contents=[TextContent(str(index))], forward=forward)
            for index, forward in enumerate(overrides)
        ],
    )

    assert await sender.send_parse_result(cast(AstrMessageEvent, event), result)

    sent = []
    for call in event.send.await_args_list:
        [segment] = call.args[0]
        if isinstance(segment, Nodes):
            texts = []
            for node in segment.nodes:
                component = node.content[0]
                assert isinstance(component, Plain)
                texts.append(component.text)
            sent.append(texts)
        else:
            assert isinstance(segment, Plain)
            sent.append(segment.text)
    assert sent == expected


@pytest.mark.asyncio
async def test_card_stays_outside_forward_nodes(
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

    assert await sender.send_parse_result(cast(AstrMessageEvent, event), result)

    # The card must be sent first as its own message; the single video is below
    # the forward threshold and stays a plain message instead of a Nodes batch.
    assert event.send.await_count == 2
    card_chain, video_chain = [c.args[0] for c in event.send.await_args_list]
    assert [type(segment) for segment in card_chain] == [Image]
    assert [type(segment) for segment in video_chain] == [Video]


@pytest.mark.asyncio
async def test_search_candidate_send_returns_recallable_onebot_message_id(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def __init__(self):
            self.bot = Mock()
            self.bot.api.call_action = AsyncMock(return_value={"message_id": "42"})
            self.bot.delete_msg = AsyncMock()

        def is_private_chat(self):
            return False

        def get_group_id(self):
            return "123"

        def get_sender_id(self):
            return "456"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()

    message_event = cast(AstrMessageEvent, event)
    message_id = await sender.send_search_candidates(message_event, b"image-bytes")
    await sender.recall_search_candidates(message_event, message_id)

    action = event.bot.api.call_action.await_args.args[0]
    payload = event.bot.api.call_action.await_args.kwargs
    assert action == "send_group_msg"
    assert payload["group_id"] == "123"
    assert payload["message"][0]["data"]["file"].startswith("base64://")
    event.bot.delete_msg.assert_awaited_once_with(message_id=42)


@pytest.mark.asyncio
async def test_search_candidate_recall_can_be_disabled(make_parser_config, monkeypatch):
    class AioEvent:
        def __init__(self):
            self.bot = Mock()
            self.bot.delete_msg = AsyncMock()

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.search.recall_results = False
    sender = sender_module.MessageSender(config, ParserService(config))
    event = AioEvent()

    await sender.recall_search_candidates(cast(AstrMessageEvent, event), "42")

    event.bot.delete_msg.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_search_selection_replaces_previous_sender_selection(
    make_parser_config, monkeypatch
):
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    recall = AsyncMock()
    sender.search_selections._recall_candidates = recall
    event = Mock(unified_msg_origin="session", get_sender_id=Mock(return_value="user"))

    first_id, first_filter = await sender.search_selections.begin(event)
    sender.search_selections.set_message(event, first_id, "message-1")
    second_id, _ = await sender.search_selections.begin(event)

    assert not first_filter.active
    assert not sender.search_selections.is_current(event, first_id)
    assert sender.search_selections.is_current(event, second_id)
    recall.assert_awaited_once_with(event, "message-1")


@pytest.mark.asyncio
async def test_search_candidate_send_and_recall_support_qq_official_group(
    make_parser_config, monkeypatch
):
    class GroupMessage:
        group_openid = "group-openid"

    class C2CMessage:
        pass

    class DirectMessage:
        pass

    class Message:
        pass

    class QQEvent:
        def __init__(self):
            self.session = object()
            self.session_id = "group-session"
            self.message_obj = Mock(raw_message=GroupMessage())
            self.bot = Mock()
            self.bot.api._http.request = AsyncMock()

        def chain_result(self, segments):
            return segments

    class Platform:
        def __init__(self):
            self._session_last_message_id = {"group-session": "sent-message-id"}
            self.send_by_session = AsyncMock()

    class Route:
        def __init__(self, method, path, **params):
            self.method = method
            self.path = path
            self.params = params

    monkeypatch.setattr(sender_module, "QQOfficialMessageEvent", QQEvent)
    monkeypatch.setattr(sender_module.botpy.message, "GroupMessage", GroupMessage)
    monkeypatch.setattr(sender_module.botpy.message, "C2CMessage", C2CMessage)
    monkeypatch.setattr(sender_module.botpy.message, "DirectMessage", DirectMessage)
    monkeypatch.setattr(sender_module.botpy.message, "Message", Message)
    monkeypatch.setattr(sender_module, "Route", Route)
    config = make_parser_config("bilibili")
    sender = sender_module.MessageSender(config, ParserService(config))
    event = QQEvent()
    event.bot.platform = Platform()

    message_event = cast(AstrMessageEvent, event)
    message_id = await sender.send_search_candidates(message_event, b"image-bytes")
    await sender.recall_search_candidates(message_event, message_id)

    event.bot.platform.send_by_session.assert_awaited_once()
    route = event.bot.api._http.request.await_args.args[0]
    assert route.method == "DELETE"
    assert route.path == "/v2/groups/{group_openid}/messages/{message_id}"
    assert route.params == {
        "group_openid": "group-openid",
        "message_id": "sent-message-id",
    }


@pytest.mark.asyncio
async def test_audio_send_path_links_instead_of_copying(tmp_path):
    """发歌时只给缓存文件加一个有曲名的硬链接，不复制、不堆临时目录。"""
    sender = object.__new__(sender_module.MessageSender)
    cache = tmp_path / "cache"
    cache.mkdir()
    source = cache / "random123.mp3"
    source.write_bytes(b"audio")

    first = await sender._audio_send_path(source, "歌名")
    second = await sender._audio_send_path(source, "歌名")

    assert first.name == "歌名.mp3"
    assert first.parent.name == "parser_audio"
    assert first.parent.parent == cache
    assert second == first
    assert first.read_bytes() == b"audio"
    assert len(list(first.parent.iterdir())) == 1

    # 另一首歌同名时不覆盖，另起一个带后缀的文件
    other = cache / "other999.mp3"
    other.write_bytes(b"other")
    third = await sender._audio_send_path(other, "歌名")

    assert third != first
    assert third.name == "歌名-other999.mp3"
    assert third.read_bytes() == b"other"
    assert first.read_bytes() == b"audio"
