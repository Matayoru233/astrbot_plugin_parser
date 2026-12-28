"""Verify bundled fallback fonts keep foreign glyphs in chat renders."""

from pathlib import Path
from unittest.mock import Mock

import blitz_py
import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    MediaSource,
    Platform,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.renderer import (
    PostCardRenderer,
    SearchCandidateRenderer,
)
from data.plugins.astrbot_plugin_parser.core.renderer.theme import (
    FALLBACK_FONT_FILENAME,
    FONT_FAMILY_CHAIN,
    ORIGINAL_FONT_FAMILY_CHAIN,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


def test_bundled_fallback_font_and_theme_font_chain(plugin_dir: Path):
    font = plugin_dir / "resources" / FALLBACK_FONT_FILENAME
    assert font.is_file()
    assert font.stat().st_size > 100_000
    search_css = (
        plugin_dir / "resources" / "themes" / "default" / "search.css"
    ).read_text(encoding="utf-8")
    card_css = (
        plugin_dir / "resources" / "themes" / "default" / "card.css"
    ).read_text(encoding="utf-8")
    rounded_css = (
        plugin_dir / "resources" / "themes" / "comfortable_rounded" / "card.css"
    ).read_text(encoding="utf-8")
    assert ORIGINAL_FONT_FAMILY_CHAIN in card_css
    assert '"Segoe UI Emoji"' not in card_css
    for css in (search_css, rounded_css):
        assert FONT_FAMILY_CHAIN in css
        assert '"Noto Sans"' in css
        assert '"Segoe UI Emoji"' in css
        assert '"Apple Color Emoji"' in css
        assert '"Noto Color Emoji"' in css
        assert css.index('"Segoe UI Emoji"') < css.index('"Yu Gothic Medium"')
        assert '"Arial Unicode MS"' in css


@pytest.mark.asyncio
async def test_card_renderer_passes_bundled_fallback_font(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    fallback = (plugin_dir / "resources" / FALLBACK_FONT_FILENAME).read_bytes()
    assert renderer._fallback_font == fallback

    captured: dict[str, object] = {}

    def fake_render(markup: str, **options: object) -> bytes:
        captured.update(options)
        return b"png"

    monkeypatch.setattr(blitz_py, "render_png", fake_render)
    text = "한국어 العربية ไทย हिन्दी 日本語 中文"
    post = Post(
        Platform("x", "X"),
        title=text,
        contents=[TextContent(text)],
    )
    rendered = await renderer.render_card(post)
    assert rendered is not None
    fonts = captured["fonts"]
    assert isinstance(fonts, list)
    assert fonts == [config.font_path.read_bytes(), fallback]
    assert '"Noto Sans"' in str(captured["css"])


@pytest.mark.asyncio
async def test_search_renderer_passes_bundled_fallback_font(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    renderer = SearchCandidateRenderer(config)
    fallback = (plugin_dir / "resources" / FALLBACK_FONT_FILENAME).read_bytes()

    captured: dict[str, object] = {}

    def fake_jpeg(html: str, **options: object) -> bytes:
        captured.update(options)
        return b"jpeg"

    monkeypatch.setattr(blitz_py, "render_jpeg", fake_jpeg)
    post = Post(
        Platform("x", "X"),
        title="한국어 العربية ไทย हिन्दी 日本語",
        summary="외국어 中文",
        author=None,
    )
    data = await renderer.render({1: post}, thumbnails={})
    assert data == b"jpeg"
    assert renderer._fallback_font == fallback
    fonts = captured["fonts"]
    assert isinstance(fonts, list)
    assert fonts == [config.font_path.read_bytes(), fallback]
    assert '"Noto Sans"' in str(captured["css"])
