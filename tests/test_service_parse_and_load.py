"""Test routing, duplicate suppression, and media task cleanup."""

import asyncio
import re
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import ParserConfig
from data.plugins.astrbot_plugin_parser.core.exception import (
    ParseException,
    UnsupportedLinkError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
)
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_parse_message_deduplicates_links_and_aliases_per_session(
    make_parser_config, monkeypatch
):
    config = make_parser_config("bilibili")
    config.rules.debounce_interval = 60
    config.parser = ParserConfig([{"__template_key": "bilibili", "enable": True}])
    service = ParserService(config)
    platform = Platform("bilibili", "Bilibili")
    short = "https://example.invalid/short"
    canonical = "https://example.invalid/long"
    pattern = re.compile(r"https://example\.invalid/\w+")
    parser = Mock(
        spec=BaseParser,
        platform=platform,
        parse=AsyncMock(side_effect=lambda *args: ParseResult(platform, url=canonical)),
    )
    monkeypatch.setattr(
        BaseParser,
        "get_all_subclass",
        lambda: [
            Mock(
                return_value=parser,
                platform=platform,
                _key_patterns=[("example.invalid/", pattern)],
            )
        ],
    )
    parser.login_flow = None
    monkeypatch.setattr(service.renderer, "load_resources", Mock())
    await service.initialize()
    try:
        before_parse = AsyncMock(side_effect=[False, True])
        assert (
            await service.parse_message("no link", "room", before_parse=before_parse)
            is None
        )
        before_parse.assert_not_awaited()
        assert (
            await service.parse_message(short, "room", before_parse=before_parse)
            is None
        )
        parser.parse.assert_not_awaited()

        original = await service.parse_message(
            f"See {short}", "room", before_parse=before_parse
        )
        assert original is not None and original.url == canonical
        assert await service.parse_message(short, "room") is None
        parser.parse.assert_awaited_once()

        assert await service.parse_message(canonical, "room") is None
        assert parser.parse.await_count == 2
        other_room = await service.parse_message(canonical, "another-room")
        assert other_room is not None and other_room.url == canonical
        assert parser.parse.await_count == 3

        explicit = await service.parse_url(canonical)
        assert explicit.url == canonical
        match = pattern.search(canonical)
        assert match is not None
        parser.search_url.return_value = ("example.invalid/", match)
        assert (
            await service.parse_url(canonical, platform_name="bilibili")
        ).url == canonical
        parser.search_url.assert_called_once_with(canonical)
        with pytest.raises(UnsupportedLinkError, match="disabled"):
            await service.parse_url(canonical, platform_name="disabled")
        parser.search_url.side_effect = ParseException("unsupported URL")
        with pytest.raises(UnsupportedLinkError, match="unsupported URL"):
            await service.parse_url(canonical, platform_name="bilibili")
    finally:
        await service.terminate()


@pytest.mark.asyncio
async def test_closing_media_updates_cancels_unfinished_loads_and_allows_retry(
    make_parser_config, tmp_path: Path
):
    service = ParserService(make_parser_config("bilibili"))
    started = asyncio.Event()
    cancelled = asyncio.Event()
    fast_path = tmp_path / "fast.png"
    slow_path = tmp_path / "slow.png"
    fast_path.write_bytes(b"fast")
    slow_path.write_bytes(b"slow")

    async def load_slow() -> Path:
        if started.is_set():
            return slow_path
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return slow_path

    async def load_fast() -> Path:
        await started.wait()
        return fast_path

    slow_loader = AsyncMock(side_effect=load_slow)
    slow = MediaSource(slow_loader)
    fast_loader = AsyncMock(side_effect=load_fast)
    fast = MediaSource(fast_loader)
    result = ParseResult(
        Platform("bilibili", "Bilibili"),
        contents=[ImageContent(fast), ImageContent(slow)],
        send_groups=[SendGroup(contents=[ImageContent(fast)])],
    )

    async with asyncio.timeout(2), aclosing(service.load_media(result)) as updates:
        first = await anext(updates)
        assert first.source is fast
        assert first.path == fast_path
        assert first.error is None

    assert cancelled.is_set()
    assert slow.path is None
    assert not service._media_tasks
    fast_loader.assert_awaited_once()

    [retried] = [update async for update in service.load_media(result, sources=[slow])]
    assert retried.source is slow
    assert retried.path == slow_path
    assert retried.error is None
    assert slow_loader.await_count == 2
