"""Render preview cards using bundled assets and local media."""

from pathlib import Path

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    DynamicContent,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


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
            DynamicContent(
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
            pixels = image.load()
            assert pixels is not None
            rows = (
                [pixels[x, y] for x in range(image.width)] for y in range(image.height)
            )
            row = next(row for row in rows if media_color in row)
            assert row.index((25, 165, 67)) < row.index(media_color)
