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


def test_bundled_noto_sans_is_first_in_the_fallback_chain(
    make_parser_config, plugin_dir
):
    renderer = _renderer(make_parser_config, plugin_dir)
    font = renderer.fontset.text_font
    chain = renderer._fallback_chain(font.pixel_size)

    assert chain
    assert Path(chain[0][0].path) == plugin_dir / "resources" / "NotoSans-Regular.ttf"


def test_missing_japanese_kanji_uses_a_covering_fallback_font(
    make_parser_config, plugin_dir
):
    renderer = _renderer(make_parser_config, plugin_dir)
    if not renderer._main_cmap:
        pytest.skip("the font glyph map is unavailable")
    font = renderer.fontset.text_font
    char = "恥"
    if renderer._has_glyph(char):
        pytest.skip("the bundled font already covers the probe kanji")

    cells = renderer._font_cells(f"破廉{char}", [renderer.TEXT_COLOR] * 3, font)
    fallback = renderer._fallback_for_char(
        char, renderer._fallback_chain(font.pixel_size)
    )
    if fallback is None:
        # 回退链里没有字体能画该字时才跳过，避免 tofu
        assert all(char not in text for text, _, _ in cells)
    else:
        target = next(t for text, t, _ in cells if char in text)
        assert target is not font.font
        # 系统有日文字体时，缺字应该用日文字体而不是 Arial Unicode
        if Path("C:/Windows/Fonts/YuGothM.ttc").exists():
            assert Path(target.path) == Path("C:/Windows/Fonts/YuGothM.ttc")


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


@pytest.mark.asyncio
async def test_title_tags_get_link_color(make_parser_config, plugin_dir):
    """抖音等把描述放在标题区的平台，标题里的 #话题 也要染蓝。"""
    renderer = _renderer(make_parser_config, plugin_dir)
    platform = Platform("douyin", "抖音")

    card = await renderer.render_card(
        ParseResult(platform, title="周末去海边玩 #旅行 #海边")
    )

    assert card is not None
    with Image.open(card) as image:
        colors = image.getcolors(maxcolors=image.width * image.height)
        assert colors is not None
        assert LINK in [color for _, color in colors]


@pytest.mark.asyncio
async def test_title_section_carries_wrap_continuation(make_parser_config, plugin_dir):
    """标题折行后，跨行的 #话题 后半段要沿用链接色。"""
    from data.plugins.astrbot_plugin_parser.core.renderer.card_renderer import (
        TitleSectionData,
    )

    renderer = _renderer(make_parser_config, plugin_dir)
    platform = Platform("douyin", "抖音")
    title = "今天分享一段很长很长的文字用来把标题挤到第二行然后再接上话题 #旅行"
    content_width = renderer.DEFAULT_CARD_WIDTH - 2 * renderer.PADDING

    sections = await renderer._calculate_sections(
        ParseResult(platform, title=title), content_width
    )
    section = next(s for s in sections if isinstance(s, TitleSectionData))

    assert len(section.lines) > 1
    assert section.continued is not None
    assert section.continued[0] is False
    assert section.continued[1] is True


def test_hard_line_break_stops_the_link(make_parser_config, plugin_dir):
    renderer = _renderer(make_parser_config, plugin_dir)

    groups = renderer._color_groups(
        ["看 https://example.com/", "第二段正文"],
        (False, False),
        TEXT,
    )

    assert set(groups[1]) == {TEXT}
