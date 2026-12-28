import asyncio
import re
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from data.plugins.astrbot_plugin_parser.core.cache import Page
from data.plugins.astrbot_plugin_parser.core.config import (
    ConfigNode,
    ParserConfig,
    PluginConfig,
)
from data.plugins.astrbot_plugin_parser.core.exception import UnsupportedLinkError
from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    Comment,
    CommentThread,
    LoginEvent,
    LoginStatus,
    Platform,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.models.login import LoginCredential
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils import debounce


@pytest.mark.asyncio
async def test_comment_page_cache_respects_request_size(
    make_parser_config, monkeypatch
):
    config = make_parser_config("csdn")
    config.collection.max_comments = 1
    thread = CommentThread("article", "123", state="more", next_position=2)
    service = ParserService(config)

    async def fetch(_thread, position):
        return Page(
            (
                Comment(
                    "Reader", source_id=str(position * config.collection.max_comments)
                ),
            )
        )

    parser = SimpleNamespace(get_comment_page=fetch)
    monkeypatch.setattr(service, "get_parser", lambda _: parser)
    try:
        first = await service.get_comment_page("csdn", thread, 2)
        config.collection.max_comments = 3
        later = await service.get_comment_page("csdn", thread, 2)
    finally:
        await service.terminate()

    assert [first.items[0].source_id, later.items[0].source_id] == ["2", "6"]


@pytest.mark.asyncio
async def test_parse_search_result_preserves_known_values(
    make_parser_config, monkeypatch
):
    service = ParserService(make_parser_config("bilibili"))
    platform = Platform("bilibili", "Bilibili")
    candidate = Post(
        platform,
        url="https://example.invalid/video",
        title="Search title",
        source_id="123",
        duration=20,
        view_count=12,
        updated_at=1700000000,
        tags=("Example",),
        like_count=70,
        favorite_count=23,
        share_count=4,
        approximate_counts={"favorite_count": "20+"},
        author=Author(
            "Creator", source_id="42", profile_url="https://example.invalid/creator"
        ),
        contents=[TextContent("Existing body")],
    )
    detail = Post(
        platform,
        author=Author("", description="Author description"),
        contents=[],
        view_count=0,
        like_count=0,
        share_count=6,
    )
    parse_url = AsyncMock(return_value=detail)
    monkeypatch.setattr(service, "parse_url", parse_url)

    merged = await service.parse_search_result(candidate)

    assert merged.source_id == "123"
    assert merged.title == "Search title"
    assert merged.duration == 20
    assert merged.view_count == 0
    assert merged.updated_at == 1700000000
    assert merged.tags == ("Example",)
    assert (merged.like_count, merged.favorite_count, merged.share_count) == (0, 23, 6)
    assert merged.approximate_counts == {"favorite_count": "20+"}
    assert merged.contents == []
    assert merged.author == Author(
        "Creator",
        description="Author description",
        source_id="42",
        profile_url="https://example.invalid/creator",
    )
    assert candidate.contents[0].text == "Existing body"

    detail.contents = None
    detail.author = Author("Another creator", source_id="43")
    detail.tags = ("Detail tag",)
    detail.approximate_counts = {"share_count": "5+"}
    merged = await service.parse_search_result(candidate)
    assert merged.contents == candidate.contents
    assert merged.author == detail.author
    assert merged.tags == ("Detail tag",)
    assert merged.approximate_counts == {"share_count": "5+"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
async def test_link_debounce_only_records_success(
    make_parser_config, monkeypatch, failure
):
    now = 0
    monkeypatch.setattr(debounce, "time", SimpleNamespace(monotonic=lambda: now))
    config = make_parser_config("example")
    config.rules.debounce_interval = 10
    service = ParserService(config)
    service._key_patterns = [("example", re.compile(r"https://example\.com/\w+"))]
    result = Post(Platform("example", "Example"), title="Example")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def fail_parse(*args):
        started.set()
        await finish.wait()
        raise failure()

    parse = AsyncMock(side_effect=fail_parse)
    service._parser_map["example"] = Mock(
        spec=BaseParser, platform=result.platform, parse=parse
    )
    url = "https://example.com/post"
    first = asyncio.create_task(service.parse_message(url, "session"))
    await started.wait()
    try:
        now = 20
        assert await service.parse_message(url, "session") is None
        assert parse.await_count == 1
    finally:
        finish.set()
        with pytest.raises(failure):
            await first

    parse.side_effect = None
    parse.return_value = result
    post = await service.parse_message(url, "session")
    assert post is not None and post.title == result.title
    assert await service.parse_message(url, "session") is None
    assert parse.await_count == 2
    assert await service.parse_message("https://example.com/alias", "session") is None
    assert parse.await_count == 3


@pytest.mark.asyncio
async def test_quality_prompt_debounce_waits_for_final_delivery(
    make_parser_config,
):
    config = make_parser_config("example")
    config.rules.debounce_interval = 10
    service = ParserService(config)
    service._key_patterns = [("example", re.compile(r"https://example\.com/\w+"))]
    prompt = {"default": "320", "rebuild": AsyncMock()}
    result = Post(Platform("example", "Example"), extra={"quality_prompt": prompt})
    service._parser_map["example"] = Mock(
        spec=BaseParser, platform=result.platform, parse=AsyncMock(return_value=result)
    )
    delivered = AsyncMock(return_value=True)
    url = "https://example.com/song"

    assert await service.parse_message(url, "session", send_post=delivered) is result
    assert await service.parse_message(url, "session", send_post=delivered) is None
    await prompt["finalize"](False)
    assert await service.parse_message(url, "session", send_post=delivered) is result
    await prompt["finalize"](True)
    assert await service.parse_message(url, "session", send_post=delivered) is None
    assert delivered.await_count == 2


@pytest.mark.asyncio
async def test_login_persists_cookie_in_astrbot_config(make_parser_config, tmp_path):
    defaults = {
        "parsers_template": [{"__template_key": "bilibili", "cookies": "SESSDATA=old"}]
    }
    path = str(tmp_path / "parser_config.json")
    config = make_parser_config("bilibili")
    stored = AstrBotConfig(path, default_config=defaults)
    config.parser = ParserConfig(stored["parsers_template"])
    config.save_config = stored.save_config
    service = ParserService(config)

    async def flow():
        yield LoginCredential("SESSDATA=new")

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    assert [event.status async for event in service.login("bilibili")] == [
        LoginStatus.SUCCESS
    ]
    assert config.get_cookies("bilibili") == "SESSDATA=new"
    assert service.credential_status("bilibili") == "valid"

    reopened = PluginConfig.__new__(PluginConfig)
    ConfigNode.__init__(reopened, AstrBotConfig(path, default_config=defaults))
    reopened.parser = ParserConfig(reopened.parsers_template)
    assert reopened.get_cookies("bilibili") == "SESSDATA=new"


@pytest.mark.asyncio
async def test_failed_login_save_keeps_existing_cookie(make_parser_config):
    config = make_parser_config("bilibili", cookies="SESSDATA=old")
    config.save_config.side_effect = OSError("Could not write configuration")
    service = ParserService(config)

    async def flow():
        yield LoginCredential("SESSDATA=new")

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    assert [event.status async for event in service.login("bilibili")] == [
        LoginStatus.SAVE_FAILED
    ]
    assert config.get_cookies("bilibili") == "SESSDATA=old"


@pytest.mark.asyncio
async def test_qr_login_preserves_cookie_saved_while_waiting_for_scan(
    make_parser_config,
):
    config = make_parser_config("bilibili")
    service = ParserService(config)

    async def flow():
        yield LoginEvent(LoginStatus.QR_READY, qr_code=b"test")
        yield LoginCredential("SESSDATA=from_scan")

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    async with aclosing(service.login("bilibili")) as updates:
        assert (await anext(updates)).status == LoginStatus.QR_READY
        config.set_cookies("bilibili", "SESSDATA=from_config")
        assert (await anext(updates)).status == LoginStatus.SAVE_FAILED

    assert config.get_cookies("bilibili") == "SESSDATA=from_config"


@pytest.mark.asyncio
async def test_parallel_login_is_busy_and_shutdown_closes_stream(make_parser_config):
    service = ParserService(make_parser_config("bilibili"))
    closed = asyncio.Event()

    async def flow():
        try:
            yield LoginEvent(LoginStatus.QR_READY, qr_code=b"test")
        finally:
            closed.set()

    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), flow)
    async with aclosing(service.login("bilibili")) as first:
        assert (await anext(first)).status == LoginStatus.QR_READY
        assert [event.status async for event in service.login("bilibili")] == [
            LoginStatus.BUSY
        ]
        await service.terminate()
        assert closed.is_set()


@pytest.mark.asyncio
async def test_credential_check_tracks_only_the_current_cookies(make_parser_config):
    config = make_parser_config("bilibili")
    service = ParserService(config)
    check = AsyncMock(side_effect=[True, None, False])
    service._parsers["bilibili"] = Mock(spec=BaseParser, check_login=check)
    assert service.credential_status("bilibili") == "missing"

    config.set_cookies("bilibili", "SESSDATA=first")
    assert await service.check_login("bilibili") == "valid"
    assert service.credential_status("bilibili") == "valid"
    assert await service.check_login("bilibili") == "unavailable"
    assert service.credential_status("bilibili") == "valid"

    config.set_cookies("bilibili", "SESSDATA=second")
    assert service.credential_status("bilibili") == "unverified"
    assert await service.check_login("bilibili") == "invalid"
    assert service.credential_status("bilibili") == "invalid"


@pytest.mark.asyncio
async def test_enabled_platforms_follow_config_order(make_parser_config, monkeypatch):
    class TestParser:
        _key_patterns = []
        login_flow = None

        def __init__(self, config):
            pass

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
    result = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        source_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    parser = Mock(
        spec=BaseParser,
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
async def test_search_fallback_returns_first_nonempty_platform_results(
    make_parser_config,
):
    results = [
        Post(
            Platform("third", "Third"),
            contents=None,
            source_id=str(index),
            title=f"Result {index}",
            url=f"https://third.example/video/{index}",
        )
        for index in range(2)
    ]
    empty_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("search unavailable")),
    )
    matching_parser = Mock(
        spec=BaseParser,
        platform=Platform("third", "Third"),
        supports_search=True,
        search=AsyncMock(return_value=results),
    )
    later_parser = Mock(
        spec=BaseParser,
        platform=Platform("fourth", "Fourth"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    disabled_parser = Mock(
        spec=BaseParser,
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

    assert await service.search_with_fallback("keyword", page=2, count=5) == results

    empty_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    failed_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    matching_parser.search.assert_awaited_once_with("keyword", page=2, count=5)
    later_parser.search.assert_not_awaited()
    disabled_parser.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_caches_full_pages_and_retries_empty_results(make_parser_config):
    results = [
        Post(
            Platform("bilibili", "Bilibili"),
            contents=None,
            source_id=str(index),
            title=f"Example {index}",
            url=f"https://example.invalid/{index}",
        )
        for index in range(3)
    ]
    parser = Mock(
        spec=BaseParser,
        platform=Platform("bilibili", "Bilibili"),
        supports_search=True,
        search=AsyncMock(side_effect=[[], results, results[1:]]),
    )
    service = ParserService(make_parser_config("bilibili"))
    service._parsers["bilibili"] = parser

    assert await service.search("bilibili", "keyword", count=2) == []
    page = await service.search("bilibili", "keyword", count=2)
    assert page == results
    page[0].title = "Changed"
    assert await service.search("bilibili", "keyword", page=2, count=2) == results[1:]
    assert await service.search_with_fallback("keyword", count=2) == results
    assert parser.search.await_count == 3


@pytest.mark.asyncio
async def test_cookie_replacement_invalidates_search_and_post_cache(make_parser_config):
    config = make_parser_config("example", cookies="token=first")
    service = ParserService(config)
    platform = Platform("example", "Example")
    url = "https://example.com/post"

    def post():
        return Post(platform, title=config.get_cookies("example"))

    parser = Mock(
        spec=BaseParser,
        platform=platform,
        supports_search=True,
        parse=AsyncMock(side_effect=lambda *args: post()),
        search=AsyncMock(side_effect=lambda *args, **kwargs: [post()]),
    )
    service._key_patterns = [("example", re.compile(r"https://example\.com/post"))]
    service._parser_map["example"] = parser
    service._parsers["example"] = parser

    for cookies in ("token=first", "token=second", "token=first"):
        if config.get_cookies("example") != cookies:
            assert service.set_platform_cookies("example", cookies)
        assert (await service.parse_url(url)).title == cookies
        assert (await service.search("example", "query"))[0].title == cookies

    assert parser.parse.await_count == 3
    assert parser.search.await_count == 3


@pytest.mark.asyncio
async def test_search_fallback_returns_empty_list_when_no_platform_matches(
    make_parser_config,
):
    first_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    failed_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=failed_parser)

    assert await service.search_with_fallback("keyword") == []


@pytest.mark.asyncio
async def test_search_with_fallback_uses_only_the_requested_platform(
    make_parser_config,
):
    result = Post(
        Platform("second", "Second"),
        contents=None,
        source_id="2",
        title="Second result",
        url="https://second.example/video/2",
    )
    first_parser = Mock(
        spec=BaseParser,
        platform=Platform("first", "First"),
        supports_search=True,
        search=AsyncMock(return_value=[]),
    )
    selected_parser = Mock(
        spec=BaseParser,
        platform=Platform("second", "Second"),
        supports_search=True,
        search=AsyncMock(return_value=[result]),
    )
    service = ParserService(make_parser_config("first"))
    service._parsers.update(first=first_parser, second=selected_parser)

    assert await service.search_with_fallback("keyword", platform_name="second") == [
        result
    ]
    first_parser.search.assert_not_awaited()
    selected_parser.search.assert_awaited_once_with("keyword", page=1, count=10)

    with pytest.raises(UnsupportedLinkError):
        await service.search_with_fallback("keyword", platform_name="disabled")
