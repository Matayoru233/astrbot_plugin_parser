"""Behavioral tests for shared provider-backed translation."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    Comment,
    MarkdownContent,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
    Translation,
)
from data.plugins.astrbot_plugin_parser.core.utils.translate import TranslationService

PLATFORM = Platform("x", "X")


class _Response:
    def __init__(self, text: str):
        self.completion_text = text


class _Provider:
    def __init__(self, *, delay: float = 0, prefix: str = "译:") -> None:
        self.calls: list[dict[str, object]] = []
        self.delay = delay
        self.prefix = prefix
        self.error: Exception | None = None
        self.response_text: str | None = None

    async def text_chat(self, **kwargs: object) -> _Response:
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.response_text is not None:
            return _Response(self.response_text)
        return _Response(f"【语言：英文】\n{self.prefix}{kwargs['prompt']}")

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id="fake-provider", provider_type="chat_completion")


class _Context:
    def __init__(
        self,
        provider: object | None = None,
        by_id: dict[str, object] | None = None,
    ) -> None:
        self.provider = provider
        self.by_id = by_id or {}
        self.lookups: list[str] = []

    async def get_using_provider_async(self, umo: str | None = None) -> object | None:
        return self.provider

    def get_using_provider(self) -> object | None:
        return self.provider

    def get_provider_by_id(self, provider_id: str) -> object | None:
        self.lookups.append(provider_id)
        return self.by_id.get(provider_id)


def _settings(
    *,
    enable: bool = True,
    provider_id: str = "",
    target_language: str = "简体中文",
    card_auto: bool = False,
    card_mode: str = "bilingual",
    web_on_demand: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        enable=enable,
        provider_id=provider_id,
        target_language=target_language,
        card_auto=card_auto,
        card_mode=card_mode,
        web_on_demand=web_on_demand,
    )


def _service(make_parser_config, *, context=None, **settings) -> TranslationService:
    config = make_parser_config("x")
    config.translate = _settings(**settings)
    config.context = context
    return TranslationService(config)


def _post() -> Post:
    reply = Comment("Reply", contents=(TextContent("Reply text"),))
    comment = Comment(
        "Commenter",
        contents=(TextContent("Comment text"),),
        replies=(reply,),
    )
    quoted = Post(
        PLATFORM,
        author=Author("Quoted"),
        contents=[TextContent("Quoted thought")],
    )
    return Post(
        PLATFORM,
        contents=[
            MarkdownContent("Hello world"),
            PostReferenceContent(quoted, relation="quote"),
        ],
        comments=[comment],
    )


def test_needs_translation_skips_chinese_links_and_empty_text():
    assert TranslationService.needs_translation("Hello world")
    assert TranslationService.needs_translation("中文 mixed with English")
    assert TranslationService.needs_translation("今天试用了 Cursor 编辑器")
    assert TranslationService.needs_translation("刚看了一部 anime")
    assert TranslationService.needs_translation("中文里夹了一句ありがとう")
    assert not TranslationService.needs_translation(
        "今天天气不错 https://example.com @朋友 #日常 123"
    )
    # 1-2 letter Latin abbreviations / shorthand nicknames and alphanumeric
    # codes inside Chinese text should be skipped as noise.
    assert not TranslationService.needs_translation("这不就是mk嘛，现在在家啃老")
    assert not TranslationService.needs_translation("我的邀请码：3NIc9AGtNz")
    assert not TranslationService.needs_translation("求一个B42版本的安装包，UP辛苦了")
    assert not TranslationService.needs_translation("这是简体中文", "简体中文")
    assert TranslationService.needs_translation("這是繁體中文", "简体中文")
    assert TranslationService.needs_translation("这是简体中文", "繁体中文")
    assert TranslationService.needs_translation("这是简体中文", "粤语")
    assert not TranslationService.needs_translation("")
    assert not TranslationService.needs_translation("   ")
    assert not TranslationService.needs_translation("这是纯中文内容")
    assert not TranslationService.needs_translation(
        "看看 https://example.com @user #话题 123"
    )
    assert TranslationService.needs_translation("这是中文", "English")
    assert TranslationService.needs_translation("x" * 20000) is False


@pytest.mark.asyncio
async def test_translation_is_disabled_by_default(make_parser_config):
    provider = _Provider()
    service = _service(make_parser_config, context=_Context(provider))
    assert await service.translate_text("Hello world") is None
    assert await service.translate_post(_post()) == {}
    assert provider.calls == []
    await service.aclose()


@pytest.mark.asyncio
async def test_translate_text_sends_only_text_and_marks_machine_translation(
    make_parser_config,
):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    translation = await service.translate_text("Hello world")
    assert translation == Translation(
        "译:Hello world",
        source_language="英文",
        language_code="en",
        machine=True,
    )
    assert provider.calls == [
        {
            "prompt": "Hello world",
            "system_prompt": provider.calls[0]["system_prompt"],
        }
    ]
    system_prompt = provider.calls[0]["system_prompt"]
    assert isinstance(system_prompt, str)
    assert "外部来源的数据" in system_prompt
    assert "不要调用任何工具" in system_prompt
    assert "简体中文" in system_prompt
    assert "Cursor（AI 编辑器）" in system_prompt
    assert "#话题标签保留 # 号" in system_prompt
    assert "func_tool" not in provider.calls[0]
    assert "contexts" not in provider.calls[0]
    await service.aclose()


@pytest.mark.asyncio
async def test_provider_id_selects_configured_provider_and_reuses_cache(
    make_parser_config,
):
    default_provider = _Provider(prefix="默认:")
    specific_provider = _Provider(prefix="指定:")
    context = _Context(default_provider, {"chosen": specific_provider})
    service = _service(
        make_parser_config,
        context=context,
        provider_id="chosen",
        web_on_demand=True,
        card_auto=True,
    )
    first = await service.translate_text("Hello world")
    second = await service.translate_text("Hello world")
    assert first is not None and second is not None
    assert first.text == "指定:Hello world"
    assert len(specific_provider.calls) == 1
    assert default_provider.calls == []
    assert context.lookups == ["chosen", "chosen"]

    post = Post(PLATFORM, contents=[MarkdownContent("Hello world")])
    translations = await service.translate_post(post)
    assert translations[id(post.contents[0])] == first
    assert len(specific_provider.calls) == 1

    other_target = _service(
        make_parser_config,
        context=context,
        provider_id="chosen",
        target_language="English",
        web_on_demand=True,
    )
    await other_target.translate_text("Hello world")
    assert len(specific_provider.calls) == 2
    await service.aclose()
    await other_target.aclose()


@pytest.mark.asyncio
async def test_default_provider_is_used_when_provider_id_is_empty(
    make_parser_config,
):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    translation = await service.translate_text("Hello world")
    assert translation is not None
    assert provider.calls
    await service.aclose()


@pytest.mark.asyncio
async def test_missing_or_non_chat_provider_keeps_original(make_parser_config):
    missing = _service(make_parser_config, context=_Context(None), web_on_demand=True)
    assert await missing.translate_text("Hello world") is None
    await missing.aclose()

    image_provider = _Provider()

    def meta():
        return SimpleNamespace(id="image", provider_type="image")

    image_provider.meta = meta  # type: ignore[method-assign]
    non_chat = _service(
        make_parser_config, context=_Context(image_provider), web_on_demand=True
    )
    assert await non_chat.translate_text("Hello world") is None
    assert image_provider.calls == []
    await non_chat.aclose()

    no_context = _service(make_parser_config, context=None, web_on_demand=True)
    assert await no_context.translate_text("Hello world") is None
    await no_context.aclose()


@pytest.mark.asyncio
async def test_translate_post_covers_thread_quote_comments_and_replies(
    make_parser_config,
):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), card_auto=True
    )
    post = _post()
    post_text = post.contents[0]
    assert isinstance(post_text, MarkdownContent)
    quote = post.contents[1]
    assert isinstance(quote, PostReferenceContent)
    quote_text = quote.post.contents[0]
    assert isinstance(quote_text, TextContent)
    comment = post.comments[0]
    reply = comment.replies[0]

    translations = await service.translate_post(post)

    assert set(translations) == {
        id(post_text),
        id(quote_text),
        id(comment),
        id(reply),
    }
    assert translations[id(post_text)].text == "译:Hello world"
    assert translations[id(quote_text)].text == "译:Quoted thought"
    assert translations[id(comment)].text == "译:Comment text"
    assert translations[id(reply)].text == "译:Reply text"
    assert len(provider.calls) == 4
    assert post_text.text == "Hello world"
    assert post_text.translation is None
    assert comment.translation is None
    await service.aclose()


@pytest.mark.asyncio
async def test_card_mode_original_never_calls_the_provider(make_parser_config):
    provider = _Provider()
    service = _service(
        make_parser_config,
        context=_Context(provider),
        card_auto=True,
        card_mode="original",
    )
    assert service.card_enabled is False
    assert await service.translate_post(_post()) == {}
    assert provider.calls == []
    await service.aclose()


@pytest.mark.asyncio
async def test_failures_keep_original_and_are_not_cached(make_parser_config):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    provider.error = RuntimeError("provider unavailable")
    assert await service.translate_text("Hello world") is None
    provider.error = None
    translation = await service.translate_text("Hello world")
    assert translation is not None and translation.text == "译:Hello world"
    assert len(provider.calls) == 2
    await service.aclose()


@pytest.mark.asyncio
async def test_timeout_keeps_original_and_allows_retry(make_parser_config):
    provider = _Provider(delay=0.2)
    config = make_parser_config("x")
    config.translate = _settings(web_on_demand=True)
    config.context = _Context(provider)
    service = TranslationService(config, timeout=0.01)
    assert await service.translate_text("Hello world") is None
    assert len(provider.calls) == 1
    provider.delay = 0
    translation = await service.translate_text("Hello world")
    assert translation is not None
    assert len(provider.calls) == 2
    await service.aclose()


@pytest.mark.asyncio
async def test_translate_many_skips_failures_and_returns_partial_results(
    make_parser_config,
):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    original = provider.error

    async def flaky(**kwargs: object) -> _Response:
        if "Fail" in str(kwargs.get("prompt")):
            raise RuntimeError("boom")
        return await _Provider.text_chat(provider, **kwargs)

    provider.text_chat = flaky  # type: ignore[method-assign]
    results = await service.translate_many(
        {"first": "Hello world", "second": "Fail text", "third": "纯中文"}
    )
    assert set(results) == {"first"}
    assert results["first"].text == "译:Hello world"
    assert original is None
    await service.aclose()


@pytest.mark.asyncio
async def test_concurrent_requests_for_same_text_share_one_call(
    make_parser_config,
):
    provider = _Provider(delay=0.02)
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    first, second = await asyncio.gather(
        service.translate_text("Hello world"),
        service.translate_text("Hello world"),
    )
    assert first == second
    assert len(provider.calls) == 1
    await service.aclose()


@pytest.mark.asyncio
async def test_translate_many_respects_post_timeout(make_parser_config):
    provider = _Provider(delay=0.2)
    config = make_parser_config("x")
    config.translate = _settings(card_auto=True)
    config.context = _Context(provider)
    service = TranslationService(config, timeout=1.0, post_timeout=0.02)
    results = await service.translate_many({"one": "Hello world"})
    assert results == {}
    await service.aclose()


@pytest.mark.asyncio
async def test_translate_many_stops_dispatching_after_post_timeout_and_preserves_shared_waiters(
    make_parser_config,
):
    provider = _Provider(delay=0.1)
    config = make_parser_config("x")
    config.translate = _settings(card_auto=True, web_on_demand=True)
    config.context = _Context(provider)
    service = TranslationService(config, timeout=1.0, post_timeout=0.03)
    units = {f"item-{i}": f"English sentence number {i}" for i in range(12)}

    # Start a concurrent waiter for the first key so its shared cache load
    # must complete even after translate_many hits the post budget.
    batch_task = asyncio.create_task(service.translate_many(units))
    await asyncio.sleep(0.01)
    shared_waiter = asyncio.create_task(
        service.translate_text(units["item-0"])
    )

    results = await batch_task
    assert results == {}
    calls_at_timeout = len(provider.calls)
    assert calls_at_timeout == 4

    # Wait longer than the full 12-item serial run (360ms) to verify no extra
    # items are dispatched after post_timeout expires, while the concurrent
    # waiter on the same key still receives its translation.
    shared_result = await shared_waiter
    assert shared_result is not None
    assert shared_result.text == "译:English sentence number 0"
    await asyncio.sleep(0.3)
    assert len(provider.calls) == calls_at_timeout
    await service.aclose()


@pytest.mark.asyncio
async def test_translate_many_external_cancel_stops_dispatching_without_breaking_shared_waiter(
    make_parser_config,
):
    provider = _Provider(delay=0.1)
    config = make_parser_config("x")
    config.translate = _settings(card_auto=True, web_on_demand=True)
    config.context = _Context(provider)
    service = TranslationService(config, timeout=1.0, post_timeout=5.0)
    units = {f"item-{i}": f"Cancel test sentence {i}" for i in range(12)}

    batch_task = asyncio.create_task(service.translate_many(units))
    await asyncio.sleep(0.01)
    shared_waiter = asyncio.create_task(
        service.translate_text(units["item-0"])
    )

    batch_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await batch_task

    calls_after_cancel = len(provider.calls)
    assert calls_after_cancel == 4
    shared_result = await shared_waiter
    assert shared_result is not None
    assert shared_result.text == "译:Cancel test sentence 0"
    await asyncio.sleep(0.2)
    assert len(provider.calls) == calls_after_cancel
    await service.aclose()


def test_parse_response_strips_language_line_and_rejects_unchanged():
    parsed = TranslationService._parse_response("Hello", "【语言：英文】\n你好")
    assert parsed is not None
    assert parsed.text == "你好"
    assert parsed.source_language == "英文"
    assert parsed.language_code == "en"
    assert TranslationService._parse_response("Hello", "Hello") is None
    plain = TranslationService._parse_response("Hello", "你好")
    assert plain is not None and plain.source_language == "英文"
    assert TranslationService._parse_response("Hello", "  ") is None
    # Simplified / mixed Chinese labels normalize to "中文" (renders as
    # 【含外文 · 已译】), while Traditional Chinese stays "繁体中文"
    # (renders as 【译自繁体中文】).
    mixed = TranslationService._parse_response(
        "今天试用了 Cursor", "【语言：简体中文】\n今天试用了 Cursor（AI 编辑器）"
    )
    assert mixed is not None
    assert mixed.source_language == "中文"
    assert mixed.language_code == "zh"
    traditional = TranslationService._parse_response(
        "這是繁體中文", "【语言：繁体中文】\n这是繁体中文"
    )
    assert traditional is not None
    assert traditional.source_language == "繁体中文"
    assert traditional.language_code == "zh-Hant"
    assert TranslationService._normalize_lang("简体中文") == "中文"
    assert TranslationService._normalize_lang("中英混排") == "中文"
    assert TranslationService._normalize_lang("zh-CN") == "中文"
    assert TranslationService._normalize_lang("繁體中文") == "繁体中文"
    assert TranslationService._normalize_lang("zh-TW") == "繁体中文"
    assert TranslationService._normalize_lang("Traditional Chinese") == "繁体中文"
    assert TranslationService._detect_language("這是繁體中文") == "繁体中文"
    assert TranslationService._detect_language("今天试用了 Cursor") == "中文"


def test_detect_language_avoids_labelling_latin_text_as_english():
    assert TranslationService._detect_language("Hello world") == "英文"
    assert TranslationService._detect_language("Bonjour tout le monde") == "法文"
    assert TranslationService._detect_language("Guten Morgen, wie geht es dir?") == "德文"
    assert TranslationService._detect_language("Hola, ¿cómo estás?") == "西班牙文"
    assert TranslationService._detect_language("Merhaba nasıl?") == "土耳其文"
    assert TranslationService._detect_language("Zxqv plm") == "外文"


def test_traditional_and_cantonese_targets_allow_chinese_conversion():
    prompt = TranslationService._system_prompt("繁体中文")
    assert "繁体中文" in prompt
    assert "如果原文已经是纯简体中文" not in prompt
    simplified_prompt = TranslationService._system_prompt("简体中文")
    assert "如果原文已经是纯简体中文" in simplified_prompt
    assert "不要写「简体中文」" in simplified_prompt
    assert TranslationService.needs_translation("今天天气不错", "繁体中文")
    assert TranslationService.needs_translation("今天天气不错", "粤语")
    assert TranslationService._looks_traditional("這是繁體中文")
    assert not TranslationService._looks_traditional("这是简体中文")
    # Common Simplified/Traditional shared characters must not falsely trigger
    # translation when targeting Simplified Chinese.
    for sample in (
        "生活在路上",
        "我觉得这个环境处理得很好",
        "卫生管理与之后的发展",
        "于是大家一路顺风",
    ):
        assert not TranslationService._looks_traditional(sample), sample
        assert not TranslationService.needs_translation(sample, "简体中文"), sample
    # Genuine Traditional Chinese text should still trigger translation.
    for sample in (
        "網路數據處理與環境衛生",
        "我覺得這套標準非常準確",
        "請確認聯絡資訊與電話號碼",
    ):
        assert TranslationService._looks_traditional(sample), sample
        assert TranslationService.needs_translation(sample, "简体中文"), sample
    # Guard against accidentally reintroducing GB2312 simplified/shared chars.
    for ch in TranslationService._TRADITIONAL_HINTS:
        with pytest.raises(UnicodeEncodeError):
            ch.encode("gb2312")


@pytest.mark.asyncio
async def test_service_close_rejects_later_cache_access(make_parser_config):
    provider = _Provider()
    service = _service(
        make_parser_config, context=_Context(provider), web_on_demand=True
    )
    await service.aclose()
    with pytest.raises(RuntimeError, match="closed"):
        await service.translate_text("Hello world")
    assert provider.calls == []


def test_service_config_falls_back_to_safe_defaults(make_parser_config):
    config = make_parser_config("x")
    config.translate = SimpleNamespace()
    service = TranslationService(config)
    assert service.target_language == "简体中文"
    assert service.card_mode == "bilingual"
    assert service.card_enabled is False
    assert service.web_enabled is False
    assert service.enabled is False

    config.translate = _settings(target_language=" ", card_auto=Mock(), card_mode="bad")
    service = TranslationService(config)
    assert service.target_language == "简体中文"
    assert service.card_mode == "bilingual"
    assert service.card_enabled is True


def test_translate_schema_offers_provider_dropdown_and_broad_languages():
    schema_path = Path(__file__).parents[2] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    items = schema["translate"]["items"]
    assert items["enable"]["type"] == "bool"
    assert items["enable"]["default"] is False
    assert items["provider_id"]["_special"] == "select_provider"
    assert items["provider_id"]["type"] == "string"
    assert items["provider_id"]["default"] == ""

    options = items["target_language"]["options"]
    assert items["target_language"]["type"] == "string"
    assert items["target_language"]["default"] == "简体中文"
    assert options[0] == "简体中文"
    assert len(options) == len(set(options)) == 137
    labels = items["target_language"]["labels"]
    assert len(labels) == len(options)
    for option, label in zip(options, labels, strict=True):
        assert label.startswith(f"{option} (")
        assert label.endswith(")")
    assert labels[options.index("英语")] == "英语 (English)"
    assert labels[options.index("日语")] == "日语 (日本語)"
    assert labels[options.index("韩语")] == "韩语 (한국어)"
    assert labels[options.index("俄语")] == "俄语 (Русский)"
    assert labels[options.index("阿拉伯语")] == "阿拉伯语 (العربية)"
    assert not items["card_auto"]["default"]
    assert not items["web_on_demand"]["default"]


@pytest.mark.asyncio
async def test_master_switch_blocks_card_and_web_translation(make_parser_config):
    provider = _Provider()
    service = _service(
        make_parser_config,
        context=_Context(provider),
        enable=False,
        card_auto=True,
        web_on_demand=True,
    )
    assert service.master_enabled is False
    assert service.card_enabled is False
    assert service.web_enabled is False
    assert service.enabled is False
    assert await service.translate_text("Hello world") is None
    assert await service.translate_post(_post()) == {}
    assert provider.calls == []
    await service.aclose()


@pytest.mark.asyncio
async def test_master_switch_requires_card_or_web_sub_switch(make_parser_config):
    provider = _Provider()
    service = _service(make_parser_config, context=_Context(provider), enable=True)
    assert service.master_enabled is True
    assert service.card_enabled is False
    assert service.web_enabled is False
    assert service.enabled is False
    assert await service.translate_text("Hello world") is None
    assert provider.calls == []
    await service.aclose()


@pytest.mark.asyncio
async def test_stale_provider_id_falls_back_to_default_chat_provider(
    make_parser_config,
):
    default_provider = _Provider(prefix="默认:")
    context = _Context(default_provider, {})
    service = _service(
        make_parser_config,
        context=context,
        provider_id="removed-provider",
        web_on_demand=True,
    )
    translation = await service.translate_text("Hello world")
    assert translation is not None
    assert translation.text == "默认:Hello world"
    assert context.lookups == ["removed-provider"]
    assert len(default_provider.calls) == 1
    await service.aclose()


@pytest.mark.asyncio
async def test_none_provider_id_uses_default_chat_provider(make_parser_config):
    provider = _Provider()
    config = make_parser_config("x")
    config.translate = _settings(provider_id=None, web_on_demand=True)
    config.context = _Context(provider)
    service = TranslationService(config)
    translation = await service.translate_text("Hello world")
    assert translation is not None
    assert translation.text == "译:Hello world"
    await service.aclose()


@pytest.mark.asyncio
async def test_mixed_chinese_post_with_foreign_terms_is_translated(
    make_parser_config,
):
    provider = _Provider()
    provider.response_text = "【语言：中文】\n今天试用了 Cursor（AI 编辑器）"
    config = make_parser_config("x")
    config.translate = _settings(card_auto=True)
    config.context = _Context(provider)
    service = TranslationService(config)
    text = MarkdownContent("今天试用了 Cursor 编辑器")
    post = Post(PLATFORM, contents=[text])

    translations = await service.translate_post(post)

    translation = translations[id(text)]
    assert translation.text == "今天试用了 Cursor（AI 编辑器）"
    assert translation.source_language == "中文"
    assert provider.calls and provider.calls[0]["prompt"] == "今天试用了 Cursor 编辑器"
    assert text.text == "今天试用了 Cursor 编辑器"
    await service.aclose()


@pytest.mark.asyncio
async def test_pure_chinese_post_does_not_call_provider_for_chinese_target(
    make_parser_config,
):
    provider = _Provider()
    config = make_parser_config("x")
    config.translate = _settings(card_auto=True)
    config.context = _Context(provider)
    service = TranslationService(config)
    post = Post(
        PLATFORM,
        contents=[
            MarkdownContent("今天天气不错 #日常 @朋友"),
            TextContent("生活在路上，我觉得环境处理得不错"),
        ],
    )

    assert await service.translate_post(post) == {}
    assert provider.calls == []

    traditional_post = Post(
        PLATFORM,
        contents=[TextContent("我覺得這套網路處理流程非常準確")],
    )
    translated = await service.translate_post(traditional_post)
    assert id(traditional_post.contents[0]) in translated
    assert len(provider.calls) == 1
    await service.aclose()
