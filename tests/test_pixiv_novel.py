"""Pixiv 小说：原文卡与译文卡分开，超长截断并合并转发。"""

import asyncio
from types import SimpleNamespace

from data.plugins.astrbot_plugin_parser.core.models import Author
from data.plugins.astrbot_plugin_parser.core.parsers.pixiv import PixivParser

BODY = {
    "title": "夏の海辺で",
    "description": "夏の海辺を描きました。",
    "tags": {"tags": [{"tag": "オリジナル", "translation": {"en": "原创"}}]},
    "content": "本文の冒頭。[newpage]続きの本文。",
    "characterCount": 1200,
    "userId": "1",
    "coverUrl": "",
    "xRestrict": 0,
}


def _parser(tmp_path, translate, limit=2000):
    parser = object.__new__(PixivParser)
    parser.cfg = SimpleNamespace(temp_dir=tmp_path, send=SimpleNamespace(card_text_limit=limit))
    parser.mycfg = SimpleNamespace(max_page=0)
    parser._cover_contents = lambda url: []

    async def get_author(uid):
        return Author("作者")

    parser._get_author = get_author
    parser._translate = translate
    return parser


def _translated(text):
    async def translate(source):
        return ("在夏日海边画了画。", "日文", "翻译自日文")

    return translate


def _untranslated(text):
    async def translate(source):
        return None

    return translate


def test_two_cards_when_translated(tmp_path):
    parser = _parser(tmp_path, _translated(None))
    result = asyncio.run(parser._handle_novel_core("123", BODY))

    # 原文卡 + 译文卡 + 小说文件
    assert len(result.send_groups) == 3
    original, translated, attachment = result.send_groups

    assert original.card.title == "[原文] 夏の海辺で"
    assert "简介: 夏の海辺を描きました。" in original.card.text
    assert "标签: #オリジナル(原创)" in original.card.text

    assert translated.card.title == "[译文] 夏の海辺で"
    assert "【翻译自日文】\n在夏日海边画了画。" in translated.card.text
    assert "标签: #オリジナル(原创)" in translated.card.text

    # 文件仍是原文 txt
    assert attachment.card is None
    assert len(attachment.contents) == 1


def test_single_card_without_translation(tmp_path):
    parser = _parser(tmp_path, _untranslated(None))
    result = asyncio.run(parser._handle_novel_core("123", BODY))

    assert len(result.send_groups) == 2
    card, attachment = result.send_groups
    assert card.card.title == "夏の海辺で"
    assert "简介:" in card.card.text


def test_long_description_is_truncated_and_forwarded(tmp_path):
    long_body = dict(BODY, description="長い説明。" * 600)  # 3000 字
    parser = _parser(tmp_path, _translated(None), limit=2000)
    result = asyncio.run(parser._handle_novel_core("123", long_body))

    # 原文卡、译文卡、溢出文本、文件
    assert len(result.send_groups) == 4
    original, _translated_card, overflow, attachment = result.send_groups

    assert len(original.card.title) > 0
    assert len(original.card.text) <= 2000
    # 溢出组强制合并转发，内容含原文续段
    assert overflow.force_merge is True
    assert any("【原文·续】" in content.text for content in overflow.contents)
    assert attachment.card is None


def test_zero_limit_disables_truncation(tmp_path):
    long_body = dict(BODY, description="長い説明。" * 600)
    parser = _parser(tmp_path, _translated(None), limit=0)
    result = asyncio.run(parser._handle_novel_core("123", long_body))

    # 不限字数时没有溢出组
    assert len(result.send_groups) == 3
