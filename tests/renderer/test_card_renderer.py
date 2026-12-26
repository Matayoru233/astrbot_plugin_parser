"""Render preview cards using bundled assets and local media."""

from pathlib import Path

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    Comment,
    GraphicsContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    ParseResult,
    Platform,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_comment_card_uses_total_and_draws_inline_sticker_and_reply_picture(
    make_parser_config, plugin_dir: Path, tmp_path: Path
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.video_button_path = plugin_dir / "resources" / "media_button.png"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = ParserService(config).renderer
    renderer.load_resources()

    sticker_path = tmp_path / "sticker.png"
    picture_path = tmp_path / "picture.png"
    sticker_color = (200, 25, 75)
    picture_color = (35, 150, 110)
    with Image.new("RGB", (30, 30), sticker_color) as sticker:
        sticker.save(sticker_path)
    with Image.new("RGB", (200, 140), picture_color) as picture:
        picture.save(picture_path)

    result = ParseResult(
        Platform("bilibili", "Bilibili"),
        comment_count=104,
        comments=[
            Comment(
                "Alice",
                "Before [wave] after",
                body=(
                    TextContent("Before "),
                    StickerContent(MediaSource.from_path(sticker_path), "[wave]"),
                    TextContent(" after"),
                ),
                replies=(
                    Comment(
                        "Bob",
                        "",
                        like_count=0,
                        pictures=(MediaSource.from_path(picture_path),),
                        location="IP 属地: ",
                    ),
                ),
                reply_count=4,
                location="IP属地：四川",
                author_liked=True,
            )
        ],
    )
    section = await renderer._calculate_comments_section(result, 750)
    assert section.title == "评论 104"
    root, reply = section.rows
    assert not root.is_reply and reply.is_reply
    assert root.details == ["四川 UP主赞过 4条回复"]
    assert reply.details == [""] and reply.likes == "0"
    assert [part for _, part in root.body_lines[0] if isinstance(part, str)] == [
        "Before ",
        " after",
    ]

    path = await renderer.render_card(result)
    assert path is not None
    with Image.open(path) as image:
        pixels = image.tobytes()
        assert (
            0 <= pixels.find(bytes(sticker_color)) < pixels.find(bytes(picture_color))
        )
        assert pixels.rfind(bytes(renderer.COMMENT_HEART_COLOR)) > pixels.find(
            bytes(picture_color)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["cover", "grid", "graphics", "live-photo", "mixed"])
async def test_render_card_draws_local_media_and_nested_repost(
    make_parser_config, plugin_dir: Path, tmp_path: Path, layout: str
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.video_button_path = plugin_dir / "resources" / "media_button.png"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = ParserService(config).renderer
    renderer.load_resources()
    media_path = tmp_path / "purple.png"
    media_color = (132, 26, 188)
    with Image.new("RGB", (180, 100), media_color) as image:
        image.save(media_path)
    source = MediaSource.from_path(media_path)
    platform = Platform("bilibili", "Bilibili")
    result = ParseResult(
        platform,
        author=Author("Sample author"),
        title="Sample title",
        text="Body with a newline.\nSecond paragraph.",
        timestamp=1700000000,
        extra={"info": "Sample metadata"},
        repost=ParseResult(platform, title="Original post", text="Original body"),
    )
    if layout in {"cover", "mixed"}:
        result.contents.append(
            VideoContent(MediaSource.from_path(tmp_path / "unloaded.mp4"), cover=source)
        )
        if layout == "mixed":
            photo_path = tmp_path / "green.png"
            with Image.new("RGB", (180, 100), (25, 165, 67)) as photo:
                photo.save(photo_path)
            result.contents.insert(0, ImageContent(MediaSource.from_path(photo_path)))
            graphic_path = tmp_path / "graphic.png"
            with Image.new("RGB", (180, 100), (20, 100, 205)) as graphic:
                graphic.save(graphic_path)
            result.contents.append(
                GraphicsContent(MediaSource.from_path(graphic_path), text="Caption")
            )
    elif layout == "grid":
        result.contents.extend(
            [
                ImageContent(MediaSource.from_path(tmp_path / "missing.png")),
                ImageContent(source),
                ImageContent(source),
            ]
        )
    elif layout == "live-photo":
        result.contents.append(
            LivePhotoContent(
                MediaSource.from_path(tmp_path / "unloaded.mp4"),
                preview=ImageContent(source),
            )
        )
    else:
        result.contents.append(GraphicsContent(source, text="Caption", alt="Photo"))

    path = await renderer.render_card(result)

    assert path is not None and path.parent == tmp_path
    with Image.open(path) as image:
        assert image.format == "PNG"
        assert image.width == renderer.DEFAULT_CARD_WIDTH
        assert image.height > 200
        colors = image.getcolors(maxcolors=image.width * image.height)
        assert colors is not None
        assert any(color == media_color for _, color in colors)
        if layout == "mixed":
            assert any(color == (20, 100, 205) for _, color in colors)
            pixels = image.load()
            assert pixels is not None
            rows = (
                [pixels[x, y] for x in range(image.width)] for y in range(image.height)
            )
            row = next(row for row in rows if media_color in row)
            assert row.index((25, 165, 67)) < row.index(media_color)


@pytest.mark.asyncio
async def test_render_card_embeds_heic_story_photo(
    make_parser_config, plugin_dir: Path, tmp_path: Path
):
    pillow_heif = pytest.importorskip("pillow_heif")
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.video_button_path = plugin_dir / "resources" / "media_button.png"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = ParserService(config).renderer
    renderer.load_resources()

    heic_path = tmp_path / "story.heic"
    media_color = (132, 26, 188)
    with Image.new("RGB", (180, 240), media_color) as photo:
        pillow_heif.from_pillow(photo).save(heic_path)
    result = ParseResult(
        Platform("douyin", "抖音"),
        author=Author("Sample author"),
        contents=[ImageContent(MediaSource.from_path(heic_path))],
    )

    path = await renderer.render_card(result)

    assert path is not None
    with Image.open(path) as image:
        colors = image.getcolors(maxcolors=image.width * image.height)
        assert colors is not None
        assert any(color == media_color for _, color in colors)
