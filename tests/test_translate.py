"""含外文内容的中文翻译：判定规则、大模型返回解析、关闭开关。"""

from types import SimpleNamespace

import pytest

from data.plugins.astrbot_plugin_parser.core.utils.translate import TranslateMixin


class _Parser(TranslateMixin):
    """只装配翻译用到的字段，不联网。"""

    def __init__(self, completion: str = "", enable: bool = True):
        self.mycfg = SimpleNamespace(enable_translate=enable)
        self.cfg = SimpleNamespace(
            context=SimpleNamespace(
                get_using_provider=lambda: SimpleNamespace(
                    text_chat=_chat(completion)
                )
            )
        )


def _chat(completion: str):
    async def text_chat(prompt: str, system_prompt: str):
        return SimpleNamespace(completion_text=completion)

    return text_chat


def test_detects_foreign_letters_but_ignores_links_and_tags():
    assert TranslateMixin._has_foreign_content("今天看了 Cursor 的介绍")
    assert TranslateMixin._has_foreign_content("はじめまして")
    assert not TranslateMixin._has_foreign_content("纯中文推文")
    assert not TranslateMixin._has_foreign_content("看 https://example.com/abc 和 #tag")
    assert not TranslateMixin._has_foreign_content("@user 12345")


def test_language_names_come_from_unicode_ranges():
    assert TranslateMixin._detect_language("はじめまして") == "日文"
    assert TranslateMixin._detect_language("안녕하세요") == "韩文"
    assert TranslateMixin._detect_language("hello there") == "英文"
    assert TranslateMixin._detect_language("你好") == "中文"


@pytest.mark.asyncio
async def test_llm_translation_strips_language_line():
    parser = _Parser("【语言：日文】\n你好，世界")
    translated = await parser._translate("こんにちは世界")

    assert translated == ("你好，世界", "日文", "翻译自日文")


@pytest.mark.asyncio
async def test_pure_chinese_is_not_translated():
    parser = _Parser("不该被调用")
    assert await parser._translate("今天天气不错") is None


@pytest.mark.asyncio
async def test_disabled_by_config():
    parser = _Parser("【语言：英文】\n你好", enable=False)
    assert await parser._translate("hello") is None


@pytest.mark.asyncio
async def test_missing_context_skips_translation():
    parser = _Parser("【语言：英文】\n你好")
    parser.cfg = SimpleNamespace()
    assert await parser._translate("hello") is None


@pytest.mark.asyncio
async def test_same_text_is_not_attached():
    parser = _Parser("hello there")

    # 译文与原文相同时不附译文，避免卡片里重复两遍
    assert await parser._translate("hello there") is None


@pytest.mark.asyncio
async def test_chinese_label_for_mixed_text():
    parser = _Parser("【语言：中文】\n今天试了 Cursor（AI 编辑器）")
    translated = await parser._translate("今天试了 Cursor")

    assert translated is not None
    assert translated[2] == "含外文 · 已译"
