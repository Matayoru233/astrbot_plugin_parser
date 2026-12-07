from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import SearchResult
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.search import (
    DouyinSearchClient,
)


@pytest.mark.asyncio
async def test_search_videos_normalizes_results(response, http_session, tmp_path):
    payload = {
        "status_code": 0,
        "data": [
            {
                "aweme_info": {
                    "aweme_id": "1234567890123456",
                    "desc": "Example Douyin video",
                    "author": {"nickname": "Example creator"},
                    "video": {
                        "duration": 81300,
                        "cover": {"url_list": ["//p.example/cover.jpg"]},
                    },
                    "statistics": {"play_count": 12000},
                }
            },
            {"aweme_info": {"desc": "Missing video id"}},
        ],
    }
    http_session.get.side_effect = None
    http_session.get.return_value = response(payload)
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(name="douyin", cookies="sessionid=test; s_v_web_id=verify_abc"),
        domain="douyin.com",
    )
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    (item,) = await client.search_videos("example", page=2, count=5)

    assert item == SearchResult(
        platform="douyin",
        item_id="1234567890123456",
        title="Example Douyin video",
        url="https://www.douyin.com/video/1234567890123456",
        subtitle="Example creator · 1:21 · 1.2万播放",
        thumbnail="https://p.example/cover.jpg",
        author="Example creator",
        duration="1:21",
        play_count=12000,
    )
    _, kwargs = http_session.get.call_args
    assert kwargs["params"]["offset"] == "10"
    assert kwargs["params"]["webid"] == "abc"
    assert kwargs["headers"]["Cookie"] == "sessionid=test; s_v_web_id=verify_abc"
    assert (
        kwargs["headers"]["Referer"]
        == "https://www.douyin.com/search/python?source=switch_tab&type=video"
    )


@pytest.mark.asyncio
async def test_search_reports_douyin_verification_check(
    response, http_session, tmp_path
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(name="douyin", cookies="sessionid=test"),
        domain="douyin.com",
    )
    http_session.get.side_effect = None
    http_session.get.return_value = response(
        {
            "status_code": 0,
            "data": [],
            "search_nil_info": {"search_nil_type": "verify_check"},
        }
    )
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    with pytest.raises(ParseException, match="verification check"):
        await client.search_videos("example")


@pytest.mark.asyncio
async def test_parser_search_uses_configured_count(make_parser, monkeypatch):
    parser = make_parser(DouyinParser, search_count=7)
    search_videos = AsyncMock(return_value=[])
    monkeypatch.setattr(parser.search_client, "search_videos", search_videos)

    assert parser.supports_search
    assert await parser.search("example", page=2, count=5) == []
    search_videos.assert_awaited_once_with("example", page=2, count=7)


def test_search_thumbnail_uses_douyin_parser_headers(make_parser):
    parser = make_parser(DouyinParser, cookies="sessionid=test")
    result = SearchResult(
        platform="douyin",
        item_id="1234567890123456",
        title="Example",
        url="https://www.douyin.com/video/1234567890123456",
        thumbnail="https://p.example/cover.jpg",
    )

    media = parser.search_thumbnail(result)

    assert media is not None
    parser.downloader.download_img.assert_called_once()
    args, kwargs = parser.downloader.download_img.call_args
    assert args == (result.thumbnail,)
    assert kwargs["headers"]["Referer"] == "https://www.douyin.com/"
    assert kwargs["headers"]["Cookie"] == "sessionid=test"
