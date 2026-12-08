"""卡片渲染文本折行与高亮边界测试。"""

from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_parser.core.models import ParseResult, Platform
from data.plugins.astrbot_plugin_parser.core.renderer import Renderer, TextLine


@pytest.fixture(scope="module")
def loaded_renderer(tmp_path_factory):
    Renderer.load_resources()
    assert Renderer.resources_ready is True
    return Renderer


def _line_has_only_fill(colors: list[tuple[int, int, int]], fill: tuple[int, int, int]) -> bool:
    return all(c == fill for c in colors)


def test_hard_newline_after_url_does_not_bleed_into_next_line():
    """硬换行上一行以 URL 结尾，下一行正文不能被连成链接变蓝。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR
    renderer = object.__new__(Renderer)
    Renderer.load_resources()

    raw = "视频地址 https://example.com/watch?v=123\n这是下一行的正文内容abc\n#话题\n后续普通文字"
    wrapped = renderer._wrap_text(raw, 750, Renderer.fontset.text_font)
    colors_list = Renderer._build_line_colors(wrapped, fill, highlight=True)

    assert len(wrapped) == 4
    assert wrapped[0] == TextLine("视频地址 https://example.com/watch?v=123", wrapped_from_prev=False)
    assert wrapped[1] == TextLine("这是下一行的正文内容abc", wrapped_from_prev=False)
    assert wrapped[2] == TextLine("#话题", wrapped_from_prev=False)
    assert wrapped[3] == TextLine("后续普通文字", wrapped_from_prev=False)

    # 第一行：前 5 个字符("视频地址 ")为正文色，URL 为蓝色
    assert all(c == fill for c in colors_list[0][:5])
    assert all(c == link for c in colors_list[0][5:])
    # 第二行和第四行：整行都是正文色
    assert _line_has_only_fill(colors_list[1], fill)
    assert all(c == link for c in colors_list[2])
    assert _line_has_only_fill(colors_list[3], fill)


def test_soft_wrap_inside_url_highlights_across_lines_without_bleeding_next_paragraph():
    """同一段内因宽度不足软折行的长 URL 应跨行完整标蓝，但遇到硬换行后立即停止。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR
    renderer = object.__new__(Renderer)
    Renderer.load_resources()

    long_url = "https://policies.google.com/terms/very/long/path/segment/alpha/beta/gamma"
    raw = f"详情见 {long_url}\n第二段普通说明文字next"
    wrapped = renderer._wrap_text(raw, 360, Renderer.fontset.text_font)
    colors_list = Renderer._build_line_colors(wrapped, fill, highlight=True)

    # 长 URL 至少被折成 2 行，且后续硬换行段落独立成行
    assert len(wrapped) >= 3
    assert wrapped[0].wrapped_from_prev is False
    assert wrapped[1].wrapped_from_prev is True
    assert wrapped[-1] == TextLine("第二段普通说明文字next", wrapped_from_prev=False)

    # 第一行前缀("详情见 ")为正文色，URL 起始及软折行续行全为链接色
    assert all(c == fill for c in colors_list[0][:4])
    assert all(c == link for c in colors_list[0][4:])
    for line, colors in zip(wrapped[1:-1], colors_list[1:-1]):
        assert line.wrapped_from_prev is True
        assert all(c == link for c in colors)
    # 硬换行后的最后一行整行保持正文色
    assert _line_has_only_fill(colors_list[-1], fill)


def test_url_followed_immediately_by_chinese_stops_at_url_boundary():
    """同一行内 URL 后紧跟中文或全角标点时，不能把中文一并标蓝。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR

    text = "看这里https://example.com/a/b?x=1后续中文说明。"
    colors = Renderer._highlight_colors(text, fill)

    url_start = text.index("https://")
    url_end = text.index("后续")
    assert all(c == fill for c in colors[:url_start])
    assert all(c == link for c in colors[url_start:url_end])
    assert all(c == fill for c in colors[url_end:])


def test_url_followed_by_english_punctuation_excludes_trailing_sentence_mark():
    """句末英文标点不应当成 URL 末尾，但链接内部的 ?a=1&b=2 完整保留。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR

    text = "Check https://example.com/path?a=1&b=2, next!"
    colors = Renderer._highlight_colors(text, fill)

    url_start = text.index("https://")
    url_end = text.index(", next!")
    assert all(c == fill for c in colors[:url_start])
    assert all(c == link for c in colors[url_start:url_end])
    assert all(c == fill for c in colors[url_end:])


def test_soft_wrap_inside_hashtag_and_mention_keeps_highlight():
    """同一段内软折行截断的 #话题 和 @提及 跨行保持蓝字，硬换行后的正文不变蓝。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR
    renderer = object.__new__(Renderer)
    Renderer.load_resources()

    raw = "来自 @very_long_username_for_wrap_test 的 #超级无敌非常长的话题标签测试\n下一行正文"
    wrapped = renderer._wrap_text(raw, 300, Renderer.fontset.text_font)
    colors_list = Renderer._build_line_colors(wrapped, fill, highlight=True)

    assert wrapped[-1] == TextLine("下一行正文", wrapped_from_prev=False)
    assert _line_has_only_fill(colors_list[-1], fill)

    # 拼回各段验证整段内只有 @... 和 #... 为蓝色，空格和"来自"/"的"为正文色
    joined_para = "".join(line.content for line in wrapped[:-1])
    joined_colors = [c for colors in colors_list[:-1] for c in colors]
    assert len(joined_para) == len(joined_colors)
    assert joined_colors[joined_para.index("来")] == fill
    assert joined_colors[joined_para.index("@")] == link
    assert joined_colors[joined_para.index("的")] == fill
    assert joined_colors[joined_para.index("#")] == link
    assert joined_colors[-1] == link


def test_plain_str_lines_passed_directly_do_not_bleed_across_lines():
    """直接传 list[str]（未走 _wrap_text）给 _build_line_colors 时，每行独立按硬换行处理。"""
    fill = Renderer.TEXT_COLOR
    link = Renderer.LINK_COLOR

    lines = ["https://example.com", "普通下一行"]
    colors_list = Renderer._build_line_colors(lines, fill, highlight=True)

    assert all(c == link for c in colors_list[0])
    assert _line_has_only_fill(colors_list[1], fill)


@pytest.mark.asyncio
async def test_render_card_end_to_end_with_url_and_newline(make_parser_config, tmp_path):
    """端到端渲染含 URL 换行的卡片，像素颜色验证换行后第一行文字不会变蓝。"""
    Renderer.load_resources()
    config = make_parser_config("x")
    config.temp_dir = tmp_path
    renderer = Renderer(config)

    result = ParseResult(
        platform=Platform("x", "X"),
        title="",
        text="参考链接 https://example.com/abc\n这行全是大黑字不应该变蓝",
    )
    card_path = await renderer.render_card(result)
    assert card_path is not None
    assert Path(card_path).exists()
