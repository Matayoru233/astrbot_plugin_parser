"""Pixiv 卡片正文组装：翻译简介、保留标签原文。"""

import asyncio

from data.plugins.astrbot_plugin_parser.core.parsers.pixiv import PixivParser

BODY = {
    "title": "夏の海辺で",
    "description": "夏の海辺を描きました。https://example.com/art",
    "tags": {
        "tags": [
            {"tag": "オリジナル", "translation": {"en": "原创"}},
            {"tag": "風景"},
        ]
    },
}


def _parser(translate):
    parser = object.__new__(PixivParser)
    parser._translate = translate
    return parser


def test_translated_text_layout():
    seen: list[str] = []

    async def translate(text):
        seen.append(text)
        return ("在夏日海边画了海边的景色。", "日文", "翻译自日文")

    text = asyncio.run(_parser(translate)._build_card_text(BODY, BODY["title"]))

    assert text.startswith("【翻译自日文】\n在夏日海边画了海边的景色。")
    assert "标签: #オリジナル(原创), #風景" in text
    assert "【原文】\n夏の海辺を描きました。https://example.com/art" in text
    # 标签不送给模型翻译，否则会被译掉
    assert "#オリジナル" not in seen[0]
    # 标题参与翻译，读者才知道作品叫什么
    assert "夏の海辺で" in seen[0]


def test_untranslated_keeps_description():
    async def translate(text):
        return None

    text = asyncio.run(_parser(translate)._build_card_text(BODY, BODY["title"]))

    assert text.startswith("简介: 夏の海辺を描きました。")
    assert "标签: #オリジナル(原创), #風景" in text
    assert "【原文】" not in text


def test_empty_body_returns_empty():
    async def translate(text):
        return None

    assert asyncio.run(_parser(translate)._build_card_text({}, "")) == ""
