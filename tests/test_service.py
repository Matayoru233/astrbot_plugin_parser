from types import SimpleNamespace
from typing import ClassVar

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import Platform
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_enabled_platforms_follow_config_order(make_parser_config, monkeypatch):
    class TestParser:
        platform: ClassVar[Platform]
        _key_patterns = []
        login_flow = None

        def __init__(self, config):
            self.platform = self.__class__.platform

        async def close_session(self):
            return None

    class FirstParser(TestParser):
        platform = Platform("first", "First")

    class SecondParser(TestParser):
        platform = Platform("second", "Second")

    monkeypatch.setattr(
        BaseParser,
        "get_all_subclass",
        classmethod(lambda cls: [FirstParser, SecondParser]),
    )
    config = make_parser_config("first")
    config.parser = SimpleNamespace(enabled_platforms=lambda: ["second", "first"])
    service = ParserService(config)
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)

    await service.initialize()
    try:
        assert [platform.name for platform in service.enabled_platforms()] == [
            "second",
            "first",
        ]
    finally:
        await service.terminate()


@pytest.mark.asyncio
async def test_parse_url_defers_audio_quality_until_user_selects(
    make_parser_config, monkeypatch
):
    """WebUI 先探测歌名与可选音质，用户选完才真正下载。"""
    from data.plugins.astrbot_plugin_parser.core.models import ParseResult

    config = make_parser_config("ncm")
    service = ParserService(config)
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)
    monkeypatch.setattr(service, "_match_text", lambda url: ("ncm", object()))
    # _parse_with_recovery 已被替换，这里只要求 key 存在
    monkeypatch.setitem(service._parser_map, "ncm", object())

    rebuilds: list[str] = []

    async def fake_rebuild(quality: str):
        rebuilds.append(quality)
        return ParseResult(platform=Platform("ncm", "网易云"), title="鱼仔")

    def make_prompt():
        return {
            "title": "鱼仔",
            "options": [
                ("128", "标准 128k"),
                ("320", "高品质 320k"),
                ("flac", "无损 FLAC"),
            ],
            "default": "320",
            "rebuild": fake_rebuild,
        }

    async def fake_parse(parser, keyword, match):
        return ParseResult(
            platform=Platform("ncm", "网易云"),
            title="鱼仔",
            extra={"quality_prompt": make_prompt()},
        )

    monkeypatch.setattr(service, "_parse_with_recovery", fake_parse)

    url = "https://music.163.com/#/song?id=1309330593"

    # 第一趟：只回选项，不能触发下载
    deferred = await service.parse_url(url, defer_quality=True)
    assert rebuilds == []
    assert "quality_prompt" not in deferred.extra
    assert [item["value"] for item in deferred.extra["quality_options"]] == [
        "128",
        "320",
        "flac",
    ]
    assert deferred.extra["quality_default"] == "320"
    # 前端把 label 直接当选项文字，空值会让下拉框变成空白
    assert all(item["label"] for item in deferred.extra["quality_options"])

    # 第二趟：带着用户选的音质才真正解析
    await service.parse_url(url, quality="flac")
    assert rebuilds == ["flac"]

    # 非法音质回落到默认值，不抛错
    rebuilds.clear()
    await service.parse_url(url, quality="999")
    assert rebuilds == ["320"]


@pytest.mark.asyncio
async def test_only_bilibili_response_exception_is_translated(make_parser_config):
    from bilibili_api.exceptions import ResponseCodeException

    class HttpLikeError(Exception):
        code = 404

    class HttpLikeParser:
        async def parse(self, keyword, match):
            raise HttpLikeError("not found")

    class BilibiliParser:
        async def parse(self, keyword, match):
            raise ResponseCodeException(-404, "啥都木有")

    config = make_parser_config("bilibili")
    service = ParserService(config)

    with pytest.raises(HttpLikeError, match="not found"):
        await service._parse_with_recovery(HttpLikeParser(), "x", object())

    with pytest.raises(ParseException, match="B站：该内容不存在"):
        await service._parse_with_recovery(BilibiliParser(), "x", object())


@pytest.mark.asyncio
async def test_failed_parse_does_not_record_link_debounce(make_parser_config):
    from data.plugins.astrbot_plugin_parser.core.models import ParseResult

    class Match:
        def group(self, index):
            return "https://example.com/post/1"

    calls = 0

    class Parser:
        async def parse(self, keyword, match):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary failure")
            return ParseResult(
                platform=Platform("test", "Test"),
                text="ok",
            )

    config = make_parser_config("test")
    config.rules.debounce_interval = 60
    service = ParserService(config)
    service._match_text = lambda text: ("test", Match())
    service._parser_map = {"test": Parser()}

    with pytest.raises(RuntimeError, match="temporary failure"):
        await service.parse_message("https://example.com/post/1", "session")

    result = await service.parse_message("https://example.com/post/1", "session")

    assert result is not None and result.text == "ok"
    assert calls == 2
