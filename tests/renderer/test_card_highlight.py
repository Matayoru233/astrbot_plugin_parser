"""卡片正文的链接 / #标签 / @提及高亮。"""

from pathlib import Path

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import ParseResult, Platform
from data.plugins.astrbot_plugin_parser.core.service import ParserService

LINK = (29, 155, 240)
TEXT = (51, 51, 51)


def _renderer(make_parser_config, plugin_dir: Path):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.video_button_path = plugin_dir / "resources" / "media_button.png"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = ParserService(config).renderer
    renderer.load_resources()
    return renderer


def test_link_tag_and_mention_get_the_link_color(make_parser_config, plugin_dir):
    renderer = _renderer(make_parser_config, plugin_dir)
    card = type(renderer)

    runs = card._highlight_runs("看 https://a.com/x 和 #话题 以及 @某人", TEXT)
    colored = [run for run, color in runs if color == LINK]

    assert "https://a.com/x" in colored
    assert "#话题" in colored
    assert "@某人" in colored
    assert all(color in (LINK, TEXT) for _, color in runs)


def test_trailing_punctuation_stays_out_of_the_link(make_parser_config, plugin_dir):
    renderer = _renderer(make_parser_config, plugin_dir)
    card = type(renderer)

    colors = card._highlight_colors("见 https://a.com/x。然后", TEXT)

    assert colors[2:17] == [LINK] * 15
    assert colors[17] == TEXT


@pytest.mark.asyncio
async def test_card_draws_link_color_only_when_text_has_links(
    make_parser_config, plugin_dir: Path, tmp_path: Path
):
    renderer = _renderer(make_parser_config, plugin_dir)
    platform = Platform("bilibili", "Bilibili")

    plain = await renderer.render_card(
        ParseResult(platform, text="普通正文，没有链接")
    )
    linked = await renderer.render_card(
        ParseResult(platform, text="正文见 https://example.com/x 和 #话题")
    )

    assert plain is not None and linked is not None
    with Image.open(plain) as image:
        assert LINK not in image.getcolors(maxcolors=image.width * image.height)
    with Image.open(linked) as image:
        colors = image.getcolors(maxcolors=image.width * image.height)
        assert colors is not None
        assert LINK in [color for _, color in colors]


def test_missing_glyphs_use_the_fallback_font_or_are_skipped(
    make_parser_config, plugin_dir
):
    renderer = _renderer(make_parser_config, plugin_dir)
    if not renderer._main_cmap:
        pytest.skip("the font glyph map is unavailable")
    missing = next(
        (char for char in "✧₊∘ᴖ☃⛄" if not renderer._has_glyph(char)), None
    )
    if missing is None:
        pytest.skip("the bundled font covers every probe character")

    font = renderer.fontset.text_font
    cells = renderer._font_cells(
        f"A{missing}B", [renderer.TEXT_COLOR] * 3, font
    )
    fonts = {text: target for text, target, _ in cells}

    assert "A" in fonts and "B" in fonts
    if renderer._fallback_font_for(font.pixel_size) is None:
        # 没有可用回退字体时直接跳过该字符，避免画出方块
        assert missing not in fonts
    else:
        assert fonts[missing] is not font.font


def test_emoji_stay_on_the_main_font(make_parser_config, plugin_dir):
    renderer = _renderer(make_parser_config, plugin_dir)
    font = renderer.fontset.text_font

    cells = renderer._font_cells(
        "hi 🐹", [renderer.TEXT_COLOR] * 5, font
    )

    assert any("🐹" in text and target is font.font for text, target, _ in cells)


def test_wrapped_link_stays_colored_on_the_next_line(
    make_parser_config, plugin_dir
):
    renderer = _renderer(make_parser_config, plugin_dir)

    groups = renderer._color_groups(
        ["看 https://example.com/very/long", "/path?x=1"],
        (False, True),
        TEXT,
    )

    # 软折行的第二行仍是同一段落，链接后半段继续染蓝
    assert set(groups[1]) == {LINK}


def test_hard_line_break_stops_the_link(make_parser_config, plugin_dir):
    renderer = _renderer(make_parser_config, plugin_dir)

    groups = renderer._color_groups(
        ["看 https://example.com/", "第二段正文"],
        (False, False),
        TEXT,
    )

    assert set(groups[1]) == {TEXT}
