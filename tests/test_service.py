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


@pytest.mark.asyncio
async def test_search_fallback_returns_first_nonempty_platform_batch(
    make_parser_config,
):
    results = [
        SearchResult(
            platform="third",
            item_id=str(index),
            title=f"Result {index}",
            url=f"https://third.example/video/{index}",
        )
        for index in range(2)
    ]
    empty_parser = SimpleNamespace(
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = SimpleNamespace(
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("search unavailable")),
    )
    matching_parser = SimpleNamespace(
        platform=Platform("third", "Third"),
        supports_search=True,
        search=AsyncMock(return_value=results),
    )
    later_parser = SimpleNamespace(
        platform=Platform("fourth", "Fourth"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    disabled_parser = SimpleNamespace(
        platform=Platform("disabled", "Disabled"),
        supports_search=False,
        search=AsyncMock(return_value=[]),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(
        first=empty_parser,
        second=failed_parser,
        third=matching_parser,
        fourth=later_parser,
        disabled=disabled_parser,
    )

    batch = await service.search_batch("keyword", page=2, count=5)
    assert batch.results == results
    assert batch.platform == "third"
    assert batch.attempted_platforms == ["first", "second", "third"]

    empty_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    failed_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    matching_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    later_parser.search.assert_not_awaited()
    disabled_parser.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_limits_results_to_requested_count(make_parser_config):
    results = [
        SearchResult(
            platform="bilibili",
            item_id=str(index),
            title=f"Example {index}",
            url=f"https://example.invalid/{index}",
        )
        for index in range(3)
    ]
    parser = SimpleNamespace(
        platform=Platform("bilibili", "Bilibili"),
        supports_search=True,
        search=AsyncMock(return_value=results),
    )
    service = ParserService(make_parser_config("bilibili"))
    service._parsers["bilibili"] = parser

    assert await service.search("bilibili", "keyword", count=2) == results[:2]


@pytest.mark.asyncio
async def test_search_fallback_reports_attempted_platforms_without_results(
    make_parser_config,
):
    first_parser = SimpleNamespace(
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = SimpleNamespace(
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=failed_parser)

    batch = await service.search_batch("keyword")

    assert batch.results == []
    assert batch.platform == ""
    assert batch.attempted_platforms == ["first", "second"]


@pytest.mark.asyncio
async def test_search_batch_uses_one_requested_platform_without_fallback(
    make_parser_config,
):
    result = SearchResult(
        platform="second",
        item_id="2",
        title="Second result",
        url="https://second.example/video/2",
    )
    first_parser = SimpleNamespace(
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    selected_parser = SimpleNamespace(
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(return_value=[result]),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=selected_parser)

    batch = await service.search_batch("keyword", platform_name="second")

    assert batch.results == [result]
    assert batch.platform == "second"
    assert batch.attempted_platforms == ["second"]
    first_parser.search.assert_not_awaited()
    selected_parser.search.assert_awaited_once_with("keyword", page=1, count=10)

    with pytest.raises(UnsupportedLinkError):
        await service.search_batch("keyword", platform_name="disabled")
