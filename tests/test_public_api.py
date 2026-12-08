"""Test the parser API exposed to companion plugins."""

from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    Platform,
    SearchResult,
)
from data.plugins.astrbot_plugin_parser.core.public_api import ParserApi


@pytest.mark.asyncio
async def test_search_uses_fallback_and_returns_serializable_candidates():
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    service = Mock()
    service.searchable_platforms.return_value = [Platform("bilibili", "Bilibili")]
    service.search_batch = AsyncMock(
        return_value=Mock(
            results=[result],
            platform="bilibili",
            attempted_platforms=["bilibili"],
        )
    )
    sender = Mock()
    api = ParserApi(service, sender)

    assert api.version == 1
    assert api.searchable_platforms() == [
        {"name": "bilibili", "display_name": "Bilibili"}
    ]
    assert await api.search("example", limit=3) == [result.to_dict()]
    assert await api.search_detailed("example", limit=3) == {
        "platform": "bilibili",
        "attempted_platforms": ["bilibili"],
        "results": [result.to_dict()],
    }
    assert service.search_batch.await_count == 2
    service.search_batch.assert_awaited_with(
        "example", platform_name="", page=1, count=3
    )


@pytest.mark.asyncio
async def test_parse_and_send_delegates_to_service_and_sender():
    parsed_result = object()
    event = object()
    service = Mock()
    service.parse_url = AsyncMock(return_value=parsed_result)
    sender = Mock()
    sender.send_parse_result = AsyncMock(return_value=True)
    api = ParserApi(service, sender)

    assert await api.parse_and_send(event, "https://example.invalid/video/1")

    service.parse_url.assert_awaited_once_with(
        "https://example.invalid/video/1", platform_name=None
    )
    sender.send_parse_result.assert_awaited_once_with(event, parsed_result)
