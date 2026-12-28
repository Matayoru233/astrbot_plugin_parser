"""Verify the WebUI-selectable card themes."""

import json
from io import BytesIO
from pathlib import Path

import blitz_py
import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import Platform, Post, TextContent
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.renderer.theme import load_theme
from data.plugins.astrbot_plugin_parser.core.service import ParserService


def _make_renderer(
    make_parser_config, plugin_dir: Path, theme: str | None
) -> PostCardRenderer:
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    if theme is None:
        del config.send.card_theme
    else:
        config.send.card_theme = theme
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    return renderer


def _tiny_png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (120, 80), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def test_schema_offers_author_original_as_default_theme(plugin_dir: Path):
    schema = json.loads((plugin_dir / "_conf_schema.json").read_text(encoding="utf-8"))
    option = schema["send"]["items"]["card_theme"]
    assert option["default"] == "original"
    assert option["options"] == ["original", "comfortable_rounded"]
    assert option["labels"] == ["简约原版", "舒适圆角"]


def test_theme_styles_keep_author_original_and_append_rounded_overlay(plugin_dir: Path):
    resources = plugin_dir / "resources"
    _, original_css = load_theme(resources, "card", "original")
    _, rounded_css = load_theme(resources, "card", "comfortable_rounded")
    assert ".repost { border-left: 4px solid #bdcdd9;" in original_css
    assert "background: #f7f7f7" not in original_css
    assert '"Segoe UI Emoji"' in original_css
    assert ".repost {" in rounded_css
    assert "border-radius: 24px" in rounded_css
    assert "background: #f7f7f7" in rounded_css
    assert '"Segoe UI Emoji"' in rounded_css


@pytest.mark.asyncio
async def test_original_theme_keeps_plain_card_and_raw_standalone_image(
    make_parser_config, plugin_dir: Path, tmp_path: Path, monkeypatch
):
    renderer = _make_renderer(make_parser_config, plugin_dir, None)
    assert renderer.card_theme == "original"
    monkeypatch.setattr(blitz_py, "render_png", lambda markup, **options: _tiny_png())
    post = Post(Platform("x", "X"), title="Title", contents=[TextContent("Body")])

    rendered = await renderer.render_card_styled(post)

    assert rendered is not None and rendered.paths[0].suffix == ".png"
    with Image.open(rendered.paths[0]) as image:
        assert image.format == "PNG"
        assert image.size == (120, 80)
    image_path = tmp_path / "photo.png"
    Image.new("RGB", (120, 80), "white").save(image_path)
    assert await renderer.style_standalone_image(image_path) == image_path


@pytest.mark.asyncio
async def test_comfortable_rounded_theme_styles_card_and_standalone_image(
    make_parser_config, plugin_dir: Path, tmp_path: Path, monkeypatch
):
    renderer = _make_renderer(
        make_parser_config, plugin_dir, "comfortable_rounded"
    )
    assert renderer.uses_rounded_theme()
    monkeypatch.setattr(blitz_py, "render_png", lambda markup, **options: _tiny_png())
    post = Post(Platform("x", "X"), title="Title", contents=[TextContent("Body")])

    rendered = await renderer.render_card_styled(post)

    assert rendered is not None and rendered.paths[0].suffix == ".jpg"
    with Image.open(rendered.paths[0]) as image:
        assert image.format == "JPEG"
        assert image.size == (120 + 56, 80 + 56)
    image_path = tmp_path / "photo.png"
    Image.new("RGB", (120, 80), "white").save(image_path)
    styled = await renderer.style_standalone_image(image_path)
    assert styled != image_path and styled.name.startswith("card_")
    with Image.open(styled) as image:
        assert image.size == (120 + 56, 80 + 56)


@pytest.mark.asyncio
async def test_rounded_standalone_transparent_image_uses_backdrop_and_gif_is_untouched(
    make_parser_config, plugin_dir: Path, tmp_path: Path
):
    renderer = _make_renderer(
        make_parser_config, plugin_dir, "comfortable_rounded"
    )
    transparent = tmp_path / "transparent.png"
    Image.new("RGBA", (120, 80), (0, 0, 0, 0)).save(transparent)

    styled = await renderer.style_standalone_image(transparent)

    assert styled != transparent
    with Image.open(styled) as image:
        pixel = image.getpixel((40, 40))
        assert all(
            abs(channel - expected) <= 8
            for channel, expected in zip(pixel, (243, 244, 246), strict=True)
        )

    animation = tmp_path / "animation.gif"
    frames = [
        Image.new("RGB", (40, 30), color) for color in ("red", "blue")
    ]
    frames[0].save(
        animation,
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
    )
    assert await renderer.style_standalone_image(animation) == animation


def test_unknown_theme_falls_back_to_author_original(make_parser_config, plugin_dir: Path):
    renderer = _make_renderer(make_parser_config, plugin_dir, "bogus")
    assert renderer.card_theme == "original"
    assert not renderer.uses_rounded_theme()