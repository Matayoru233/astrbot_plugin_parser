from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import UnsupportedLinkError
from data.plugins.astrbot_plugin_parser.core.models import Platform, SearchResult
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
async def test_search_dispatches_to_enabled_search_parser(make_parser_config):
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    parser = SimpleNamespace(
        platform=Platform("bilibili", "Bilibili"),
        supports_search=True,
        search=AsyncMock(return_value=[result]),
    )
    service = ParserService(make_parser_config("bilibili"))
    service._parsers["bilibili"] = parser

    assert service.searchable_platforms() == [parser.platform]
    assert await service.search("bilibili", "example", page=2, count=5) == [result]
    parser.search.assert_awaited_once_with("example", page=2, count=5)

    with pytest.raises(UnsupportedLinkError):
        await service.search("disabled", "example")
