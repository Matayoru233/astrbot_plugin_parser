"""含外文内容的中文翻译：判定规则、大模型返回解析、关闭开关。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

import data.plugins.astrbot_plugin_parser.core.utils.translate as translate_module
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


@pytest.mark.asyncio
async def test_translation_prompt_requires_translating_names_and_tags():
    """提示词必须要求翻译人名与标签外文，不能沿用「不要翻译人名」的旧限制。"""
    captured: dict[str, str] = {}

    async def text_chat(prompt: str, system_prompt: str):
        captured["prompt"] = prompt
        captured["system_prompt"] = system_prompt
        return SimpleNamespace(completion_text="【语言：日文】\n前岛酱")

    parser = _Parser()
    parser.cfg = SimpleNamespace(
        context=SimpleNamespace(
            get_using_provider=lambda: SimpleNamespace(text_chat=text_chat)
        )
    )

    result = await parser._translate("前島ちゃん")

    assert result is not None
    assert captured["prompt"] == "前島ちゃん"
    prompt = captured["system_prompt"]
    assert "不要翻译人名" not in prompt
    assert "已经是通用的外文缩写或人名则保留原样" not in prompt
    assert "人名" in prompt
    assert "标签" in prompt


@pytest.mark.asyncio
async def test_slow_llm_translation_gives_up_after_timeout(monkeypatch):
    async def slow_chat(prompt: str, system_prompt: str):
        await asyncio.sleep(5)
        return SimpleNamespace(completion_text="【语言：日文】\n你好")

    parser = _Parser("【语言：日文】\n你好")
    parser.cfg = SimpleNamespace(
        context=SimpleNamespace(
            get_using_provider=lambda: SimpleNamespace(text_chat=slow_chat)
        )
    )
    monkeypatch.setattr(translate_module, "_TRANSLATE_TIMEOUT", 0.05)
    started = time.monotonic()

    translated = await parser._translate("こんにちは世界")

    assert translated is None
    assert time.monotonic() - started < 1.5


def test_translate_timeout_covers_thinking_model_latency():
    """思考型模型翻译实测约 14 秒（思考 token 占大头）；预算不能退回 12 秒。"""
    assert 25 <= translate_module._TRANSLATE_TIMEOUT <= 60


@pytest.mark.asyncio
async def test_moderately_slow_llm_within_budget_still_translates(monkeypatch):
    """慢于旧的 12 秒上限、但在 30 秒预算内的响应必须正常出译文。"""

    async def slow_chat(prompt: str, system_prompt: str):
        await asyncio.sleep(0.15)
        return SimpleNamespace(completion_text="【语言：日文】\n你好")

    parser = _Parser()
    parser.cfg = SimpleNamespace(
        context=SimpleNamespace(
            get_using_provider=lambda: SimpleNamespace(text_chat=slow_chat)
        )
    )
    monkeypatch.setattr(translate_module, "_TRANSLATE_TIMEOUT", 2.0)

    translated = await parser._translate("こんにちは世界")

    assert translated is not None
    assert translated[:2] == ("你好", "日文")
