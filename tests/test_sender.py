"""Test how chat delivery handles individual attachment failures."""

from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from aiocqhttp.exceptions import ActionFailed
from markdown_it import MarkdownIt
from PIL import Image as PILImage

from astrbot.core.message.components import File, Image, Nodes, Plain, Video
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    Comment,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    MarkdownContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    Translation,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.renderer import (
    PostCardRenderer,
    RenderedCard,
    card_renderer,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils import live_photo as live_photo_utils
from data.plugins.astrbot_plugin_parser.core.utils import transcode as transcode_utils
from data.plugins.astrbot_plugin_parser.core.utils.chat import format_post_markdown


def _make_sender(config: PluginConfig) -> sender_module.MessageSender:
    service = ParserService(config)
    return sender_module.MessageSender(
        config, service, PostCardRenderer(config, service)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("card_available", [False, True])
async def test_pixiv_novel_uses_the_normal_text_delivery(
    make_parser_config, monkeypatch, tmp_path, card_available
):
    config = make_parser_config("pixiv")
    sender = _make_sender(config)
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    chapter = TextContent("第一章[newpage]\n本文")
    render = AsyncMock(
        return_value=RenderedCard((card,), frozenset(), frozenset({id(chapter)}))
        if card_available
        else None
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = Post(
        Platform("pixiv", "Pixiv"),
        contents=[chapter],
    )

    assert await sender.send_post(event, result)

    event.send.assert_awaited_once()
    (segment,) = event.send.await_args.args[0]
    render.assert_awaited_once()
    if card_available:
        assert isinstance(segment, Image)
        (card_post,) = render.await_args.args
        assert card_post.contents == [chapter]
        event.track_temporary_local_file.assert_called_once_with(str(card))
    else:
        assert isinstance(segment, Plain) and segment.text == chapter.text
        event.track_temporary_local_file.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("card_available", [True, False])
@pytest.mark.parametrize(
    ("component", "suffix", "data"),
    [(FileContent, ".pdf", b"%PDF-1.7"), (AudioContent, ".mp3", b"ID3sample")],
)
async def test_chat_attachment_keeps_its_filename_and_description(
    make_parser_config,
    tmp_path,
    plugin_dir,
    monkeypatch,
    card_available,
    component,
    suffix,
    data,
):
    config = make_parser_config("pixiv")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
    if not card_available:
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )
    path = tmp_path / f"cached{suffix}"
    path.write_bytes(data)
    source = MediaSource.from_path(path, filename="附件")
    result = Post(
        Platform("pixiv", "Pixiv"),
        contents=[component(source, description="Volume 1")],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    documents = []
    render_png = card_renderer.blitz_py.render_png

    def capture(html, **options):
        documents.append(html)
        return render_png(html, **options)

    monkeypatch.setattr(card_renderer.blitz_py, "render_png", capture)

    assert await sender.send_post(event, result)

    chains = [sent.args[0] for sent in event.send.await_args_list]
    assert [len(chain) for chain in chains] == [1, 1]
    segments = [chain[0] for chain in chains]
    if card_available:
        preview, attachment = segments
        assert isinstance(preview, Image)
        (html,) = documents
        assert html.count("Volume 1") == 1
    else:
        attachment, description = segments
        assert isinstance(description, Plain) and description.text.strip() == "Volume 1"
    assert isinstance(attachment, File)
    assert attachment.name == f"附件{suffix}"
    assert Path(await attachment.get_file()) == path


@pytest.mark.asyncio
@pytest.mark.parametrize("card_available", [True, False])
async def test_video_details_are_sent_once_and_keep_the_attachment(
    make_parser_config, plugin_dir, monkeypatch, tmp_path, card_available
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
    video_path = tmp_path / "post.mp4"
    video_path.write_bytes(b"video")
    video = VideoContent(
        MediaSource.from_path(video_path),
        description="Author description",
        ai_summary="Raw summary",
    )
    result = Post(
        Platform("bilibili", "Bilibili"), contents=[TextContent("Before"), video]
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=video_path)
    )
    if not card_available:
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )

    assert await sender.send_post(event, result)

    preview_chain, (attachment,) = [sent.args[0] for sent in event.send.await_args_list]
    assert isinstance(attachment, Video)
    if card_available:
        (preview,) = preview_chain
        assert isinstance(preview, Image)
    else:
        assert [item.text for item in preview_chain] == [
            "Before",
            "\n\nAuthor description\n\nAI 总结\nRaw summary",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("conversion_succeeds", [True, False])
async def test_chat_transcode_preserves_the_source_and_tracks_only_the_copy(
    make_parser_config, monkeypatch, tmp_path, conversion_succeeds
):
    sender = _make_sender(make_parser_config("bilibili"))
    original = tmp_path / "original.mp4"
    original.write_bytes(b"source video")
    source = MediaSource.from_path(original)
    probe = Mock(communicate=AsyncMock(return_value=(b"HE-AAC", b"")))
    monkeypatch.setattr(
        transcode_utils.asyncio, "create_subprocess_exec", AsyncMock(return_value=probe)
    )

    async def convert(path: Path, output: Path) -> None:
        assert path == original
        assert output != original
        output.write_bytes(b"converted")
        if not conversion_succeeds:
            raise RuntimeError("Transcode failed")

    monkeypatch.setattr(transcode_utils, "write_mp4_with_aac_lc", convert)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    post = Post(Platform("bilibili", "Bilibili"), contents=[VideoContent(source)])

    assert await sender.send_post(event, post)
    assert await source.get_path() == original
    assert original.read_bytes() == b"source video"
    (video,) = event.send.await_args.args[0]
    assert isinstance(video, Video)
    if conversion_succeeds:
        (copy,) = [path for path in tmp_path.glob("*.mp4") if path != original]
        assert video.file == copy.as_uri()
        event.track_temporary_local_file.assert_called_once_with(str(copy))
    else:
        assert video.file == original.as_uri()
        assert list(tmp_path.glob("*.mp4")) == [original]
        event.track_temporary_local_file.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("card_available", "image_available"),
    [(True, True), (True, False), (False, True), (False, False)],
)
async def test_image_description_survives_missing_media_and_is_sent_once(
    make_parser_config,
    plugin_dir,
    monkeypatch,
    tmp_path,
    card_available,
    image_available,
):
    config = make_parser_config("bilibili")
    config.send.show_download_fail_tip = False
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
    if not card_available:
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )
    image_path = tmp_path / "post.png"
    if image_available:
        with PILImage.new("RGB", (30, 30)) as picture:
            picture.save(image_path)
    result = Post(
        Platform("bilibili", "Bilibili"),
        contents=[
            TextContent("Before"),
            ImageContent(
                MediaSource.from_path(image_path),
                description="Image caption",
                alt="Alternative text",
            ),
            TextContent("After"),
        ],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    markup = []
    original = card_renderer.blitz_py.render_png

    def capture(html, **options):
        markup.append(html)
        return original(html, **options)

    monkeypatch.setattr(card_renderer.blitz_py, "render_png", capture)

    assert await sender.send_post(event, result)

    segments = [item for sent in event.send.await_args_list for item in sent.args[0]]
    if card_available:
        (card,) = segments
        assert isinstance(card, Image)
        (html,) = markup
        assert html.count("Image caption") == 1
        assert html.index("Before") < html.index("Image caption") < html.index("After")
        if image_available:
            assert html.index('class="media"') < html.index("Image caption")
        assert "Alternative text" not in html
    else:
        assert [item.text for item in segments if isinstance(item, Plain)] == [
            "Before",
            "\nImage caption\n",
            "After",
        ]
        assert sum(isinstance(item, Image) for item in segments) == int(image_available)


@pytest.mark.asyncio
async def test_article_markdown_is_sent_verbatim_without_a_card(make_parser_config):
    config = make_parser_config("cnblogs")
    sender = _make_sender(config)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    article = MarkdownContent(
        r"Before `\(z_i\)`."
        "\n\n~~~python\nif a < b:\n    print(a)\n~~~"
        "\n\n| Option | Notes |\n| --- | --- |\n| A | B |"
    )
    result = Post(
        Platform("cnblogs", "CNBlogs"),
        contents=[article],
    )

    assert await sender.send_post(event, result)
    [[segment]] = [call.args[0] for call in event.send.await_args_list]
    assert isinstance(segment, Plain) and segment.text == article.text


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["card", "failed-card", "media-fallback"])
async def test_chat_comment_limit_preserves_source_total_and_selected_replies(
    make_parser_config, plugin_dir, monkeypatch, tmp_path, delivery
):
    config = make_parser_config("bilibili")
    config.collection.max_comments = 1
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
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
    skipped_avatar = AsyncMock(return_value=avatar_path)
    result = Post(
        Platform("bilibili", "Bilibili"),
        comment_count=1234,
        comments=[
            Comment(
                "Bob",
                source_id="root",
                contents=(TextContent("First reply"),),
                replies=(
                    Comment(
                        "Carol",
                        contents=(TextContent("To Bob"),),
                        reply_id="root",
                        reply_name="Bob",
                        avatar=MediaSource(unavailable_avatar),
                    ),
                    Comment(
                        "Dan", contents=(TextContent("To Carol"),), reply_name="Carol"
                    ),
                ),
                like_count=3,
                avatar=MediaSource(load_avatar),
                device="OnePlus PLU110",
                author_liked=True,
                author_replied=True,
            ),
            Comment(
                "Alice",
                contents=(TextContent("Second reply"),),
                avatar=MediaSource(skipped_avatar),
            ),
        ],
        contents=[ImageContent(MediaSource.from_path(media_path))]
        if delivery == "media-fallback"
        else [TextContent("Post body")],
    )
    baseline = None
    if delivery == "card":
        sender.renderer.load_resources()
        baseline = await sender.renderer.render_card(replace(result, comments=[]))
        render = sender.renderer.render_card

        async def record_path(post):
            assert post.comment_count == 1234
            assert post.comments == result.comments[:1]
            rendered = await render(post)
            assert rendered is not None
            card_paths.extend(rendered.paths)
            return rendered

        monkeypatch.setattr(sender.renderer, "render_card", record_path)
    else:
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )

    assert await sender.send_post(event, result)
    assert [comment.author for comment in result.comments] == ["Bob", "Alice"]
    assert len(result.comments[0].replies) == 2
    assert result.comment_count == 1234
    skipped_avatar.assert_not_awaited()

    chains = [call.args[0] for call in event.send.await_args_list]
    if delivery == "card":
        [[card]] = chains
        assert isinstance(card, Image)
        [card_path] = card_paths
        assert baseline is not None
        assert card_path is not None
        with (
            PILImage.open(baseline.paths[0]) as before,
            PILImage.open(card_path) as after,
        ):
            assert after.height > before.height
            avatar_strip = after.convert("RGB").crop((0, 0, 85, after.height))
            colors = avatar_strip.getcolors(
                maxcolors=avatar_strip.width * avatar_strip.height
            )
            assert colors is not None
            palette = {color for _, color in colors}
            assert {avatar_color, (200, 200, 200)} <= palette
        load_avatar.assert_awaited_once()
        unavailable_avatar.assert_awaited_once()
    else:
        expected = (
            "评论 1234\nBob（3 赞 · OnePlus PLU110 · 作者赞过 · 作者回复过）：First reply"
            "\n  Carol：To Bob\n  Dan 回复 Carol：To Carol"
        )
        if delivery == "media-fallback":
            [[image], [comments]] = chains
            assert isinstance(image, Image) and image.file == media_path.as_uri()
            assert comments.text == expected
        else:
            [[post, comments]] = chains
            assert post.text == "Post body"
            assert comments.text == f"\n\n{expected}"
    if delivery != "card":
        load_avatar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["title", "caption", "missing-photo"])
async def test_single_image_with_title_or_caption_skips_card(
    make_parser_config, monkeypatch, tmp_path, case
):
    config = make_parser_config("github")
    config.send.show_download_fail_tip = False
    sender = _make_sender(config)
    render = AsyncMock(return_value=None)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    source_path = tmp_path / "preview.png"
    if case != "missing-photo":
        source_path.write_bytes(b"image")
    contents = [ImageContent(MediaSource.from_path(source_path))]
    if case == "caption":
        contents.append(TextContent("A short caption"))
    post = Post(
        Platform("github", "GitHub"),
        title="owner/project",
        contents=contents,
        comment_count=0,
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    render.assert_not_awaited()
    event.send.assert_awaited_once()
    chain = event.send.await_args.args[0]
    if case == "missing-photo":
        (title,) = chain
        assert isinstance(title, Plain) and title.text.strip() == "owner/project"
    else:
        original, *caption = chain
        assert isinstance(original, Image) and original.file == source_path.as_uri()
        assert [part.text for part in caption] == (
            ["A short caption"] if case == "caption" else []
        )


@pytest.mark.asyncio
async def test_single_photo_is_rendered_in_card_and_sent_as_original(
    make_parser_config, plugin_dir, monkeypatch, tmp_path
):
    config = make_parser_config("kuaishou")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
    source_path = tmp_path / "portrait.png"
    with PILImage.new("RGB", (108, 144), "green") as portrait:
        portrait.save(source_path)
    photo = ImageContent(MediaSource.from_path(source_path))
    load_soundtrack = AsyncMock(
        side_effect=AssertionError("Unexpected soundtrack load")
    )
    gallery = GalleryContent((photo,), background_audio=MediaSource(load_soundtrack))
    post = Post(
        Platform("kuaishou", "Kuaishou"),
        title="Single photo",
        contents=[gallery],
        comments=[Comment("Hidden", contents=(TextContent("Not displayed"),))],
        comment_count=15,
        like_count=12,
    )
    documents = []
    render_png = card_renderer.blitz_py.render_png

    def capture(html, **options):
        documents.append(html)
        return render_png(html, **options)

    monkeypatch.setattr(card_renderer.blitz_py, "render_png", capture)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    [document] = documents
    assert 'class="media" src="media-0.png" width="108" height="144"' in document
    assert 'class="comment-title"' not in document
    assert "Not displayed" not in document
    [(card,), (original,)] = [call.args[0] for call in event.send.await_args_list]
    assert isinstance(card, Image) and card.file != source_path.as_uri()
    assert isinstance(original, Image) and original.file == source_path.as_uri()
    load_soundtrack.assert_not_awaited()
    assert post.contents == [gallery]
    assert post.comments[0].text == "Not displayed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_options",
    [{"show_body_text": False}, {"mixed_layout": False}, {"video_only": True}],
    ids=["hide-body", "reorder-body", "video-only"],
)
async def test_xiaoheihe_legacy_options_leave_the_original_content_order(
    make_parser_config, tmp_path, legacy_options
):
    config = make_parser_config("xiaoheihe", **legacy_options)
    sender = _make_sender(config)
    photo_path = tmp_path / "image.jpg"
    photo_path.write_bytes(b"image")
    body = MarkdownContent("Post body")
    image = ImageContent(MediaSource.from_path(photo_path))
    result = Post(Platform("xiaoheihe", "Xiaoheihe"), contents=[body, image])
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    (text, photo) = event.send.await_args.args[0]
    assert isinstance(text, Plain) and text.text == body.text
    assert isinstance(photo, Image) and photo.file == photo_path.as_uri()
    assert result.contents == [body, image]


@pytest.mark.asyncio
async def test_send_sticker_as_text_without_loading_its_media(make_parser_config):
    config = make_parser_config("bilibili")
    sender = _make_sender(config)
    load = AsyncMock(side_effect=ParseException("Unexpected sticker download"))
    source = MediaSource(load)
    result = Post(
        Platform("bilibili", "Bilibili"),
        contents=[StickerContent(source, "[wave]")],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    event.send.assert_awaited_once()
    (segment,) = event.send.await_args.args[0]
    assert isinstance(segment, Plain) and segment.text == "[wave]"
    load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("show_tip", [True, False])
async def test_send_keeps_remaining_attachments_after_failures(
    make_parser_config, monkeypatch, tmp_path, show_tip
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    config.send.show_download_fail_tip = show_tip
    sender = _make_sender(config)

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
    result = Post(
        Platform("test", "Test"),
        contents=[
            ImageContent(MediaSource(load)),
            ImageContent(MediaSource.from_path(bad_image)),
            ImageContent(MediaSource.from_path(good_image)),
            VideoContent(MediaSource.from_path(bad_video)),
            VideoContent(MediaSource.from_path(good_video)),
        ],
    )

    assert await sender.send_post(event, result)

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
    sender = _make_sender(config)
    still_path = tmp_path / "still.jpg"
    still_path.write_bytes(b"still")
    still = ImageContent(MediaSource.from_path(still_path))
    broken = AsyncMock(side_effect=ParseException("clip unavailable"))
    source = MediaSource(broken)
    clip = (
        VideoContent(source, cover=still.source, animated=True)
        if animation
        else LivePhotoContent(source, preview=still)
    )
    result = Post(
        Platform("douyin", "Douyin"),
        contents=[still, clip] if also_sent else [clip],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    event.send.assert_awaited_once()
    (image,) = event.send.call_args.args[0]
    assert isinstance(image, Image) and image.file == still_path.as_uri()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "combined_state",
    ["ready", "failed", "too-large", "single", "no-soundtrack", "mixed"],
)
async def test_sender_prepares_live_photo_video_from_original_gallery(
    make_parser_config, tmp_path, monkeypatch, combined_state
):
    config = make_parser_config("douyin")
    config.max_size = 10
    config.send.show_download_fail_tip = True
    sender = _make_sender(config)
    monkeypatch.setattr(sender.renderer, "render_card", AsyncMock(return_value=None))
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    split_paths = [tmp_path / f"clip-{index}.mp4" for index in range(2)]
    for path in split_paths:
        path.write_bytes(b"clip")
    music_path = tmp_path / "music.mp3"
    music_path.write_bytes(b"music")
    soundtrack = MediaSource.from_path(music_path)

    async def join_clips(sources, output):
        assert sources == split_paths
        output.write_bytes(b"joined")

    async def mix_soundtrack(source, output, *, background_audio, background_start):
        assert source.name == (
            "clip-0.mp4" if combined_state == "single" else "joined.mp4"
        )
        assert background_audio == music_path
        assert background_start == 1.25
        assert output.parent != tmp_path
        if combined_state == "failed":
            raise RuntimeError("Encode failed")
        output.write_bytes(b"x" * (20 if combined_state == "too-large" else 5))

    join = AsyncMock(side_effect=join_clips)
    mix = AsyncMock(side_effect=mix_soundtrack)
    monkeypatch.setattr(live_photo_utils, "concatenate_clips", join)
    monkeypatch.setattr(live_photo_utils, "write_mp4_with_aac_lc", mix)
    first, second = (
        LivePhotoContent(MediaSource.from_path(path)) for path in split_paths
    )
    still_path = tmp_path / "photo.jpg"
    still_path.write_bytes(b"photo")
    still = ImageContent(MediaSource.from_path(still_path))
    outside_path = tmp_path / "outside.mp4"
    outside_path.write_bytes(b"clip")
    outside = LivePhotoContent(MediaSource.from_path(outside_path))
    if combined_state == "single":
        original_items = (first,)
    elif combined_state == "mixed":
        original_items = (first, still, second)
    else:
        original_items = (first, second)
    gallery = GalleryContent(
        original_items,
        background_audio=None if combined_state == "no-soundtrack" else soundtrack,
        background_start=1.25,
    )
    result = Post(Platform("test", "Test"), contents=[gallery, outside])
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    segments = [
        segment for call in event.send.call_args_list for segment in call.args[0]
    ]
    if combined_state in {"ready", "single"}:
        (combined_path,) = tmp_path.glob("live-*.mp4")
        expected = [combined_path, outside_path]
    elif combined_state == "mixed":
        expected = [
            split_paths[0],
            still_path,
            split_paths[1],
            outside_path,
        ]
    else:
        expected = [*split_paths, outside_path]
    if combined_state in {"single", "no-soundtrack", "mixed"}:
        join.assert_not_called()
    else:
        join.assert_awaited_once()
    if combined_state in {"no-soundtrack", "mixed"}:
        mix.assert_not_called()
    else:
        mix.assert_awaited_once()
    assert gallery.items == original_items
    if combined_state == "mixed":
        assert isinstance(segments[1], Image)
    assert all(isinstance(segment, (Image, Video)) for segment in segments)
    assert [segment.file for segment in segments] == [
        path.as_uri() for path in expected
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("card_state", ["rendered", "failed"])
async def test_card_contains_body_and_photo_and_sends_video_after(
    make_parser_config, monkeypatch, tmp_path, plugin_dir, card_state
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    sender = _make_sender(config)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    photo_path = tmp_path / "photo.png"
    with PILImage.new("RGB", (80, 60), "green") as photo:
        photo.save(photo_path)
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    if card_state == "failed":
        monkeypatch.setattr(
            sender.renderer, "render_card", AsyncMock(return_value=None)
        )
    before = TextContent("Before the photo")
    photo = ImageContent(MediaSource.from_path(photo_path))
    after = TextContent("After the photo")
    video = VideoContent(MediaSource.from_path(video_path), cover=photo.source)
    link = LinkContent("https://example.invalid/source")
    result = Post(
        Platform("test", "Test"),
        contents=[before, photo, after, link, video],
    )

    assert await sender.send_post(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    if card_state == "rendered":
        (card,), (note,), (video_segment,) = chains
        assert isinstance(card, Image)
        assert isinstance(note, Plain) and note.text == link.url
        assert (
            isinstance(video_segment, Video)
            and video_segment.file == video_path.as_uri()
        )
        assert event.track_temporary_local_file.call_count >= 1
    else:
        first_chain, (video_segment,) = chains
        assert (
            isinstance(video_segment, Video)
            and video_segment.file == video_path.as_uri()
        )
        lead, still, trailing, note = first_chain
        assert isinstance(still, Image) and still.file == photo_path.as_uri()
        assert [item.text for item in (lead, trailing, note)] == [
            before.text,
            after.text,
            f"\n\n{link.url}",
        ]
        event.track_temporary_local_file.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_photo", [True, False])
async def test_failed_card_sends_only_available_content(
    make_parser_config, monkeypatch, tmp_path, has_photo
):
    config = make_parser_config("bilibili")
    sender = _make_sender(config)
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(side_effect=RuntimeError("Render failed")),
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = Post(
        Platform("bilibili", "Bilibili"),
        title="Photo post",
        like_count=12,
    )
    if has_photo:
        photo_path = tmp_path / "photo.png"
        photo_path.write_bytes(b"photo")
        result.contents.append(ImageContent(MediaSource.from_path(photo_path)))

    assert await sender.send_post(event, result)
    [(title, *attachments)] = [call.args[0] for call in event.send.await_args_list]
    assert title.text.strip() == result.title
    if has_photo:
        [photo] = attachments
        assert isinstance(photo, Image) and photo.file == photo_path.as_uri()
    else:
        assert attachments == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    ["none", "extra", "comment-total", "title", "interactions", "zero", "approximate"],
)
async def test_sender_uses_card_for_metadata_and_plain_delivery_for_bare_text(
    make_parser_config, monkeypatch, tmp_path, metadata
):
    config = make_parser_config("bilibili")
    sender = _make_sender(config)
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")

    async def render_post(post):
        return RenderedCard(
            (card_path,), frozenset(), frozenset(map(id, post.contents))
        )

    render = AsyncMock(side_effect=render_post)
    monkeypatch.setattr(sender.renderer, "render_card", render)
    result = Post(
        Platform("test", "Test"),
        title="Post title" if metadata == "title" else "",
        view_count=0 if metadata == "zero" else None,
        comment_count=42 if metadata == "comment-total" else None,
        like_count={"interactions": 12, "zero": 0}.get(metadata),
        favorite_count=0 if metadata == "zero" else None,
        share_count=0 if metadata == "zero" else None,
        approximate_counts={"share_count": "999+"} if metadata == "approximate" else {},
        extra={"info": "Spare metadata", "approximate_counts": {"share_count": "999+"}}
        if metadata == "extra"
        else {},
        contents=[TextContent("A short post")],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    chains = [call.args[0] for call in event.send.call_args_list]
    if metadata not in {"none", "extra", "comment-total"}:
        [[card]] = chains
        assert isinstance(card, Image)
        render.assert_awaited_once()
        assert render.await_args.args[0].contents == result.contents
    else:
        [parts] = chains
        assert all(isinstance(part, Plain) for part in parts)
        assert [part.text for part in parts] == ["A short post"]
        render.assert_not_awaited()


def test_merge_threshold_applies_only_to_aiocqhttp(make_parser_config, monkeypatch):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    sender = _make_sender(config)
    chains: list = [[Plain("one")], [Video(file="video")], [Plain("three")]]

    merged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains, node_name="Test"
    )
    at_threshold = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()), chains[:2], node_name="Test"
    )
    unchanged = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, object()), chains, node_name="Test"
    )
    below_threshold = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()),
        chains[:1],
        node_name="Test",
    )

    assert len(merged) == 1 and len(merged[0]) == 1
    assert isinstance(merged[0][0], Nodes)
    assert [node.content for node in merged[0][0].nodes] == chains
    assert len(at_threshold) == 1 and isinstance(at_threshold[0][0], Nodes)
    assert unchanged == chains
    assert below_threshold == chains[:1]


def test_forward_batches_count_file_nodes_and_preserve_order(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    config.send.forward_batch_size = 2
    sender = _make_sender(config)
    before = [[Plain(str(index))] for index in range(5)]
    document = [File(name="post.md", file="post.md")]
    after = [[Plain("after")]]

    batches = sender._merge_chains_if_needed(
        cast(AstrMessageEvent, AioEvent()),
        [*before, document, *after],
        node_name="Test",
    )

    forwarded = [batch[0] for batch in batches]
    assert [len(item.nodes) for item in forwarded] == [2, 2, 2, 1]
    assert [node.content for item in forwarded for node in item.nodes] == [
        *before,
        document,
        *after,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery", ["direct", "forwarded", "forward-rejected", "file-rejected"]
)
async def test_long_post_delivers_markdown_or_text_fallback(
    make_parser_config, monkeypatch, tmp_path, delivery
):
    config = make_parser_config("cnblogs")
    opening = TextContent("第一段")
    body = MarkdownContent("## 标题\n\n```python\nprint('原文')\n```")
    config.send.markdown_threshold = sum(
        not char.isspace() for char in opening.text + body.text
    )
    config.send.forward_threshold = 3
    sender = _make_sender(config)
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"image")
    online_photo = tmp_path / "online.png"
    online_photo.write_bytes(b"image")
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=video_path)
    )
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    render = AsyncMock(return_value=RenderedCard((card,), frozenset()))
    monkeypatch.setattr(sender.renderer, "render_card", render)
    attempted = []
    forwarded_payloads = []

    async def send(chain):
        if isinstance(batch := chain[0], Nodes):
            payload = await batch.to_dict()
            nodes = [node["data"]["content"] for node in payload["messages"]]
            assert all(
                len(node) == 1
                for node in nodes
                if any(
                    segment["type"] in {"video", "record", "file"} for segment in node
                )
            )
            forwarded_payloads.append(
                [segment["type"] for node in nodes for segment in node]
            )
            if delivery in {"forward-rejected", "file-rejected"}:
                raise ActionFailed({"retcode": 100, "message": "Unsupported file"})
            attempted.extend(
                segment for node in batch.nodes for segment in node.content
            )
            return
        attempted.extend(chain)
        if (
            any(isinstance(segment, File) for segment in chain)
            and delivery == "file-rejected"
        ):
            raise RuntimeError("File attachments unavailable")

    event = Mock(
        send=AsyncMock(side_effect=send),
        chain_result=lambda items: items,
        get_self_id=Mock(return_value="bot"),
    )
    if delivery != "direct":
        monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", type(event))
    image_url = "https://example.invalid/a(b).png?key=a%2Bb&width=64"
    image = ImageContent(
        MediaSource.from_url(image_url, AsyncMock(return_value=online_photo)),
        alt="插图 [一]",
        description="图注",
    )
    local_image = ImageContent(MediaSource.from_path(photo), alt="本地插图")
    video_url = "https://example.invalid/video.mp4?quality=hd&part=2"
    video = VideoContent(
        MediaSource.from_url(video_url, AsyncMock(return_value=video_path)),
        cover=image.source,
        title="演示",
    )
    post = Post(
        Platform("cnblogs", "CNBlogs"),
        title="文章",
        url="https://example.invalid/article",
        contents=[opening, image, local_image, video, body],
    )

    assert await sender.send_post(event, post)

    assert forwarded_payloads == (
        []
        if delivery == "direct"
        else [["file", "image", "text", "image", "video"]]
    )
    expected_prefix = "# 文章\n\n第一段\n\n**媒体 1**\n\n"
    before_video = "图注\n\n**媒体 2**\n\n本地插图\n\n"
    expected_suffix = "演示\n\n" + body.text + "\n"
    preview, document, *rest = attempted
    assert isinstance(preview, Image) and preview.file == card.as_uri()
    assert isinstance(document, File) and document.name == "文章.md"
    document_path = Path(await document.get_file())
    text = document_path.read_text(encoding="utf-8")
    assert text == (
        expected_prefix
        + r"![插图 \[一\]](<https://example.invalid/a(b).png?key=a%2Bb&amp;width=64>)"
        + "\n\n"
        + before_video
        + "[视频](<https://example.invalid/video.mp4?quality=hd&amp;part=2>)\n\n"
        + "[![演示](<https://example.invalid/a(b).png?key=a%2Bb&amp;width=64>)]"
        + "(<https://example.invalid/video.mp4?quality=hd&amp;part=2>)\n\n"
        + expected_suffix
    )
    media_tokens = [
        (child.type, child.attrGet("src") or child.attrGet("href"))
        for token in MarkdownIt().parse(text)
        for child in token.children or ()
        if child.type in {"image", "link_open"}
    ]
    assert media_tokens == [
        ("image", image_url),
        ("link_open", video_url),
        ("link_open", video_url),
        ("image", image_url),
    ]
    event.track_temporary_local_file.assert_any_call(str(document_path))
    assert [segment.text for segment in rest if isinstance(segment, Plain)] == (
        [
            expected_prefix + before_video + "**媒体 3**\n\n" + expected_suffix,
            "\n图注\n",
        ]
        if delivery == "file-rejected"
        else ["\n图注\n"]
    )
    assert [part.file for part in rest if isinstance(part, Image)] == [
        online_photo.as_uri(),
        photo.as_uri(),
    ]
    assert isinstance(rest[-1], Video) and rest[-1].file == video_path.as_uri()
    assert post.contents == [opening, image, local_image, video, body]


def test_markdown_video_uses_text_link_without_cover_and_keeps_local_video_note(
    tmp_path,
):
    video_url = "http://example.invalid/demo.mp4"
    source = MediaSource.from_url(video_url, AsyncMock())
    local = MediaSource.from_path(tmp_path / "video.mp4")
    post = Post(
        Platform("cnblogs", "CNBlogs"),
        contents=[
            VideoContent(source, title="演示", description="步骤"),
            VideoContent(local, cover=source, description="本地视频"),
        ],
    )

    document = format_post_markdown(post)

    assert document == (
        f"[视频](<{video_url}>)\n\n演示\n\n步骤\n\n**媒体 2**\n\n本地视频\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["single", "download-failed", "with-body"])
async def test_media_only_video_retains_long_body_and_uses_cover_on_failure(
    make_parser_config, monkeypatch, tmp_path, case
):
    config = make_parser_config("bilibili")
    config.send.single_media_mode = "media_only"
    sender = _make_sender(config)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"cover")
    render = AsyncMock(return_value=RenderedCard((card_path,), frozenset()))
    monkeypatch.setattr(sender.renderer, "render_card", render)
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=video_path)
    )
    load = AsyncMock(
        return_value=video_path,
        side_effect=ParseException("Video unavailable")
        if case == "download-failed"
        else None,
    )
    video = VideoContent(MediaSource(load), cover=MediaSource.from_path(cover_path))
    contents = (
        [TextContent("One paragraph.\n\nAnother paragraph."), video]
        if case == "with-body"
        else [TextContent("Short caption."), video]
    )
    post = Post(Platform("bilibili", "Bilibili"), title="Video", contents=contents)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    load.assert_awaited_once()
    segments = [part for call in event.send.await_args_list for part in call.args[0]]
    if case == "single":
        render.assert_not_awaited()
        assert len(segments) == 1 and isinstance(segments[0], Video)
    elif case == "download-failed":
        render.assert_not_awaited()
        (cover,) = segments
        assert isinstance(cover, Image) and cover.file == cover_path.as_uri()
    else:
        render.assert_awaited_once()
        assert isinstance(segments[0], Image)
        assert any(isinstance(part, Video) for part in segments)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "component_type"),
    [
        (GalleryContent, Image),
        (AudioContent, File),
        (FileContent, File),
        (LivePhotoContent, Video),
    ],
)
async def test_media_only_skips_extra_information_for_single_attachments(
    make_parser_config, monkeypatch, tmp_path, content_type, component_type
):
    config = make_parser_config("test")
    config.send.single_media_mode = "media_only"
    sender = _make_sender(config)
    path = tmp_path / "media.bin"
    path.write_bytes(b"media")
    source = MediaSource.from_path(path)
    content = (
        GalleryContent((ImageContent(source),))
        if content_type is GalleryContent
        else content_type(source)
    )
    render = AsyncMock()
    monkeypatch.setattr(sender.renderer, "render_card", render)
    monkeypatch.setattr(
        sender_module, "transcode_video_audio_to_lc", AsyncMock(return_value=path)
    )
    caption = TextContent("Caption")
    post = Post(
        Platform("test", "Test"),
        title="Title",
        summary="Summary",
        comment_count=2,
        like_count=30,
        favorite_count=4,
        share_count=1,
        contents=[caption, content],
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    render.assert_not_awaited()
    event.send.assert_awaited_once()
    (attachment,) = event.send.await_args.args[0]
    assert isinstance(attachment, component_type)
    assert post.contents == [caption, content]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["media_only", "smart", "full"])
async def test_single_image_with_soundtrack_follows_single_image_mode(
    make_parser_config, monkeypatch, tmp_path, mode
):
    config = make_parser_config("douyin")
    config.send.single_media_mode = mode
    sender = _make_sender(config)
    photo_path = tmp_path / "photo.png"
    photo_path.write_bytes(b"image")
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    photo = ImageContent(MediaSource.from_path(photo_path))
    render = AsyncMock(
        return_value=RenderedCard((card_path,), frozenset({photo.source}))
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    load_soundtrack = AsyncMock(
        side_effect=AssertionError("Unexpected soundtrack load")
    )
    soundtrack = MediaSource(load_soundtrack)
    gallery = GalleryContent(
        (photo,), background_audio=soundtrack, background_start=1.25
    )
    post = Post(Platform("douyin", "Douyin"), title="Title", contents=[gallery])
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    load_soundtrack.assert_not_awaited()
    assert post.contents == [gallery]
    assert gallery.background_audio is soundtrack
    assert gallery.background_start == 1.25
    chains = [call.args[0] for call in event.send.await_args_list]
    if mode == "full":
        (rendered_post,) = render.await_args.args
        assert rendered_post.title == post.title and rendered_post.contents == [photo]
        [(card,), (original,)] = chains
        assert isinstance(card, Image) and card.file == card_path.as_uri()
    else:
        render.assert_not_awaited()
        [(original,)] = chains
    assert isinstance(original, Image) and original.file == photo_path.as_uri()


@pytest.mark.asyncio
async def test_full_mode_exports_long_audio_transcript(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("test")
    config.send.single_media_mode = "full"
    config.send.markdown_threshold = 16
    sender = _make_sender(config)
    path = tmp_path / "audio.mp3"
    path.write_bytes(b"ID3")
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    transcript = "First paragraph.\n\nSecond paragraph."
    audio = AudioContent(
        MediaSource.from_path(path), title="Audio", transcript=transcript
    )
    render = AsyncMock(return_value=RenderedCard((card_path,), frozenset()))
    monkeypatch.setattr(sender.renderer, "render_card", render)
    post = Post(Platform("test", "Test"), title="Title", contents=[audio])
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, post)

    (rendered_post,) = render.await_args.args
    assert rendered_post.contents[-1].transcript == ""
    (card,), (markdown,), (attachment,), (description,) = [
        call.args[0] for call in event.send.await_args_list
    ]
    assert isinstance(card, Image)
    assert markdown.name == "Title.md"
    assert (
        Path(await markdown.get_file()).read_text(encoding="utf-8").count(transcript)
        == 1
    )
    assert Path(await attachment.get_file()) == path
    assert description.text.strip() == "Audio"
    assert audio.transcript == transcript


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True], ids=["plain", "reference"])
async def test_send_keeps_original_content_order_across_chains(
    make_parser_config, monkeypatch, tmp_path, quoted
):
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 10
    sender = _make_sender(config)
    video_path = tmp_path / "video.mp4"
    image_path = tmp_path / "image.jpg"
    video_path.write_bytes(b"video")
    image_path.write_bytes(b"image")
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    platform = Platform("test", "Test")
    video = VideoContent(MediaSource.from_path(video_path))
    image = ImageContent(MediaSource.from_path(image_path))
    middle = TextContent("between media")
    contents: list[Content] = [TextContent("before media")]
    if quoted:
        contents.append(
            PostReferenceContent(
                Post(
                    platform,
                    url="https://example.invalid/original",
                    contents=[
                        PostReferenceContent(
                            Post(platform, contents=[video]), relation="embed"
                        ),
                        middle,
                        PostReferenceContent(
                            Post(platform, contents=[TextContent("second level")]),
                            relation="quote",
                        ),
                    ],
                ),
                relation="repost",
            )
        )
    else:
        contents.extend([video, middle])
    contents.append(image)
    result = Post(platform, contents=contents)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    (lead, *reference), (clip,), (following, *nested, photo) = [
        call.args[0] for call in event.send.call_args_list
    ]
    assert lead.text == "before media"
    assert [segment.text for segment in reference] == (
        ["转发原帖", "嵌入作品"] if quoted else []
    )
    assert clip.file == video_path.as_uri()
    assert following.text == middle.text
    assert [segment.text for segment in nested] == (
        ["引用原帖", "second level"] if quoted else []
    )
    assert photo.file == image_path.as_uri()


@pytest.mark.asyncio
async def test_zhihu_legacy_card_limit_leaves_the_complete_body_in_the_card(
    make_parser_config, monkeypatch, tmp_path
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()
            self.track_temporary_local_file = Mock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("zhihu", card_text_limit=10)
    config.send.forward_threshold = 10
    sender = _make_sender(config)
    event = AioEvent()
    card_path = tmp_path / "card.png"
    card_path.write_bytes(b"card")
    paragraphs = [TextContent("First paragraph"), TextContent("Second paragraph")]
    render = AsyncMock(
        return_value=RenderedCard(
            (card_path,), frozenset(), frozenset(map(id, paragraphs))
        )
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    result = Post(
        Platform("zhihu", "Zhihu"),
        contents=paragraphs,
    )

    assert await sender.send_post(cast(AstrMessageEvent, event), result)

    render.assert_awaited_once()
    assert render.await_args.args[0].contents == paragraphs
    event.send.assert_awaited_once()
    (card,) = event.send.await_args.args[0]
    assert isinstance(card, Image)


@pytest.mark.asyncio
async def test_sender_preserves_original_gallery_order_beyond_card_preview(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("pixiv")
    sender = _make_sender(config)
    card_path = tmp_path / "card.png"
    original_paths = [tmp_path / f"photo-{index}.jpg" for index in range(10)]
    for path in (card_path, *original_paths):
        path.write_bytes(b"image")
    load_soundtrack = AsyncMock(
        side_effect=AssertionError("Unexpected soundtrack load")
    )
    gallery = GalleryContent(
        tuple(ImageContent(MediaSource.from_path(path)) for path in original_paths),
        background_audio=MediaSource(load_soundtrack),
    )
    cover = gallery.items[0]
    result = Post(
        Platform("pixiv", "Pixiv"),
        url="https://example.invalid/gallery?share=long-parameter",
        contents=[gallery],
        cover=cover,
    )
    render = AsyncMock(
        return_value=RenderedCard((card_path,), frozenset({cover.source}))
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)

    assert await sender.send_post(event, result)

    load_soundtrack.assert_not_awaited()
    assert render.await_args.args[0].contents == [gallery]
    assert result.contents == [gallery]
    images = [image for call in event.send.await_args_list for image in call.args[0]]
    assert all(isinstance(image, Image) for image in images)
    assert [image.file for image in images] == [
        path.as_uri() for path in (card_path, *original_paths)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_pages", [0, 2])
async def test_card_pages_precede_video_in_forwarded_messages(
    make_parser_config, monkeypatch, tmp_path, extra_pages
):
    class AioEvent:
        def __init__(self):
            self.send = AsyncMock()
            self.track_temporary_local_file = Mock()

        def chain_result(self, segments):
            return segments

        def get_self_id(self):
            return "bot"

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.send.forward_threshold = 2
    config.send.forward_batch_size = 3
    sender = _make_sender(config)
    card_paths = tuple(
        tmp_path / f"card-{index}.png" for index in range(1 + extra_pages)
    )
    video_path = tmp_path / "video.mp4"
    for path in card_paths:
        path.write_bytes(b"card")
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(
            return_value=RenderedCard(
                card_paths, frozenset(), comment_paths=card_paths[1:]
            )
        ),
    )
    monkeypatch.setattr(
        sender_module,
        "transcode_video_audio_to_lc",
        AsyncMock(side_effect=lambda path: path),
    )
    event = AioEvent()
    result = Post(
        Platform("test", "Test"),
        contents=[VideoContent(MediaSource.from_path(video_path))],
    )

    assert await sender.send_post(cast(AstrMessageEvent, event), result)

    sent = [call.args[0] for call in event.send.await_args_list]
    card_chains = sent[: len(card_paths)]
    rest_chains = sent[len(card_paths) :]
    images = [chain[0] for chain in card_chains]
    assert all(isinstance(image, Image) for image in images)
    assert [image.file for image in images] == [path.as_uri() for path in card_paths]
    assert len(rest_chains) == 1
    (video,) = rest_chains[0]
    assert isinstance(video, Video) and video.file == video_path.as_uri()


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
    sender = _make_sender(config)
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
    config.send.recall_results = False
    sender = _make_sender(config)
    event = AioEvent()

    await sender.recall_search_candidates(cast(AstrMessageEvent, event), "42")

    event.bot.delete_msg.assert_not_awaited()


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
    sender = _make_sender(config)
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
async def test_card_translation_passes_translations_to_renderer(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("pixiv")
    config.translate.enable = True
    config.translate.card_auto = True
    sender = _make_sender(config)
    content = TextContent("Hello world")
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    render = AsyncMock(
        return_value=RenderedCard((card,), frozenset(), frozenset({id(content)}))
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    translation = Translation("你好世界", language_code="en")
    translate_post = AsyncMock(return_value={id(content): translation})
    monkeypatch.setattr(sender.service.translator, "translate_post", translate_post)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = Post(Platform("pixiv", "Pixiv"), title="Post title", contents=[content])

    assert await sender.send_post(event, result)

    translate_post.assert_awaited_once()
    render.assert_awaited_once()
    (card_post,) = render.await_args.args
    assert card_post.contents == [content]
    assert render.await_args.kwargs == {"translations": {id(content): translation}}
    (segment,) = event.send.await_args.args[0]
    assert isinstance(segment, Image)


@pytest.mark.asyncio
async def test_card_translation_failure_still_renders_original_card(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("pixiv")
    config.translate.enable = True
    config.translate.card_auto = True
    sender = _make_sender(config)
    content = TextContent("Hello world")
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    render = AsyncMock(
        return_value=RenderedCard((card,), frozenset(), frozenset({id(content)}))
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    monkeypatch.setattr(
        sender.service.translator,
        "translate_post",
        AsyncMock(side_effect=RuntimeError("provider failed")),
    )
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = Post(Platform("pixiv", "Pixiv"), title="Post title", contents=[content])

    assert await sender.send_post(event, result)

    render.assert_awaited_once()
    assert render.await_args.kwargs == {}
    (segment,) = event.send.await_args.args[0]
    assert isinstance(segment, Image)


@pytest.mark.asyncio
async def test_card_translation_disabled_does_not_call_translator(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("pixiv")
    sender = _make_sender(config)
    content = TextContent("Hello world")
    card = tmp_path / "card.png"
    card.write_bytes(b"card")
    render = AsyncMock(
        return_value=RenderedCard((card,), frozenset(), frozenset({id(content)}))
    )
    monkeypatch.setattr(sender.renderer, "render_card", render)
    translate_post = AsyncMock()
    monkeypatch.setattr(sender.service.translator, "translate_post", translate_post)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    result = Post(Platform("pixiv", "Pixiv"), title="Post title", contents=[content])

    assert await sender.send_post(event, result)

    translate_post.assert_not_awaited()
    render.assert_awaited_once()
    assert render.await_args.kwargs == {}


@pytest.mark.asyncio
async def test_attach_images_only_sends_body_images_once(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.send.attach_images = True
    sender = _make_sender(config)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    card_path = tmp_path / "card.png"
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    cover = tmp_path / "cover.png"
    for path in (card_path, first, second, cover):
        with PILImage.new("RGB", (8, 8)) as image:
            image.save(path)

    text = TextContent("Body before the gallery")
    inline_image = ImageContent(MediaSource.from_path(first))
    cover_image = ImageContent(MediaSource.from_path(cover))
    post = Post(
        Platform("bilibili", "Bilibili"),
        cover=cover_image,
        contents=[
            text,
            inline_image,
            GalleryContent(
                (
                    ImageContent(MediaSource.from_path(first)),
                    ImageContent(MediaSource.from_path(second)),
                )
            ),
            TextContent("Body after the gallery"),
            ImageContent(MediaSource.from_path(second)),
        ],
    )
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(
            return_value=RenderedCard(
                (card_path,),
                frozenset({inline_image.source, cover_image.source}),
                frozenset({id(text)}),
            )
        ),
    )

    assert await sender.send_post(event, post)

    images = [
        segment.file
        for call in event.send.await_args_list
        for segment in call.args[0]
        if isinstance(segment, Image)
    ]
    assert images == [path.as_uri() for path in (card_path, first, second)]


@pytest.mark.asyncio
@pytest.mark.parametrize("attach_images", [False, True])
async def test_markdown_post_single_image_follows_attach_images(
    make_parser_config, monkeypatch, tmp_path, attach_images
):
    config = make_parser_config("x")
    config.send.attach_images = attach_images
    sender = _make_sender(config)
    event = Mock(send=AsyncMock(), chain_result=lambda segments: segments)
    card_path = tmp_path / "card.png"
    photo_path = tmp_path / "photo.jpg"
    card_path.write_bytes(b"card")
    with PILImage.new("RGB", (24, 36)) as photo:
        photo.save(photo_path)
    body = MarkdownContent("秦谷美鈴")
    photo = ImageContent(MediaSource.from_path(photo_path))
    post = Post(Platform("x", "X"), contents=[body, photo], like_count=3961)
    monkeypatch.setattr(
        sender.renderer,
        "render_card",
        AsyncMock(
            return_value=RenderedCard(
                (card_path,), frozenset({photo.source}), frozenset({id(body)})
            )
        ),
    )

    assert await sender.send_post(event, post)

    chains = [call.args[0] for call in event.send.await_args_list]
    if attach_images:
        (card,), (original,) = chains
        assert isinstance(card, Image) and card.file == card_path.as_uri()
        assert isinstance(original, Image) and original.file == photo_path.as_uri()
    else:
        [(card,)] = chains
        assert isinstance(card, Image) and card.file == card_path.as_uri()
