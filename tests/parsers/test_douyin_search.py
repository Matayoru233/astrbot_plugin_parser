from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import SearchResult
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.abogus import (
    ABogus,
    sm3_hash,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.search import (
    DouyinSearchClient,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls


def test_sm3_known_test_vector():
    # GB/T 32905-2016 standard test vector for "abc"
    assert (
        sm3_hash(b"abc").hex()
        == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    )


def test_abogus_produces_valid_signature():
    signer = ABogus(DouyinSearchClient.USER_AGENT)
    signature = signer.get_value(
        "device_platform=webapp&aid=6383&keyword=test",
        now_ms=1_750_000_000_000,
    )
    assert len(signature) >= 160
    assert all(
        ch in "Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe="
        for ch in signature
    )


@pytest.mark.asyncio
async def test_search_videos_normalizes_results(
    response, http_session, make_parser_config
):
    payload = {
        "status_code": 0,
        "log_pb": {"impr_id": "20261208000001"},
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

    config = make_parser_config(
        "douyin", cookies="sessionid=test; s_v_web_id=verify_abc; msToken=cookie_ms"
    )
    cookiejar = CookieJar(
        config,
        config.parser.douyin,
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
    args, kwargs = http_session.get.call_args
    parsed = urlsplit(args[0])
    query = parse_qs(parsed.query)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        DouyinSearchClient.SEARCH_API
    )
    # offset 按实际单页条数推进，不再固定 10
    assert query["offset"] == ["5"]
    assert query["count"] == ["5"]
    assert query["webid"] == ["abc"]
    assert query["msToken"] == ["cookie_ms"]
    assert query["a_bogus"] and len(query["a_bogus"][0]) >= 160
    assert "msToken=cookie_ms" in kwargs["headers"]["Cookie"]
    assert (
        kwargs["headers"]["Referer"]
        == "https://www.douyin.com/root/search/example?type=video"
    )


@pytest.mark.asyncio
async def test_search_clamps_page_size_to_max_page_size(
    response, http_session, make_parser_config
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    config = make_parser_config("douyin", cookies="sessionid=test; msToken=cookie_ms")
    cookiejar = CookieJar(
        config,
        config.parser.douyin,
        domain="douyin.com",
    )
    http_session.get.side_effect = None
    http_session.get.return_value = response({"status_code": 0, "data": []})
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    await client.search_videos("example", page=2, count=18)

    args, _ = http_session.get.call_args
    query = parse_qs(urlsplit(args[0]).query)
    assert query["count"] == [str(DouyinSearchClient.MAX_PAGE_SIZE)]
    assert query["offset"] == [str(DouyinSearchClient.MAX_PAGE_SIZE)]


@pytest.mark.asyncio
async def test_search_reuses_impr_id_as_search_id(
    response, http_session, make_parser_config
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    config = make_parser_config("douyin", cookies="sessionid=test; msToken=cookie_ms")
    cookiejar = CookieJar(
        config,
        config.parser.douyin,
        domain="douyin.com",
    )
    http_session.get.side_effect = [
        response({"status_code": 0, "log_pb": {"impr_id": "impr-1"}, "data": []}),
        response({"status_code": 0, "log_pb": {"impr_id": "impr-2"}, "data": []}),
    ]
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    await client.search_videos("example", page=1, count=10)
    await client.search_videos("example", page=2, count=10)

    first = parse_qs(urlsplit(http_session.get.call_args_list[0].args[0]).query)
    second = parse_qs(urlsplit(http_session.get.call_args_list[1].args[0]).query)
    assert "search_id" not in first
    assert second["search_id"] == ["impr-1"]


@pytest.mark.asyncio
async def test_search_reports_douyin_verification_check(
    response, http_session, make_parser_config
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    config = make_parser_config("douyin", cookies="sessionid=test; msToken=cookie_ms")
    cookiejar = CookieJar(
        config,
        config.parser.douyin,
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
async def test_parser_search_uses_requested_count(make_parser, monkeypatch):
    parser = make_parser(DouyinParser)
    search_videos = AsyncMock(return_value=[])
    monkeypatch.setattr(parser.search_client, "search_videos", search_videos)

    assert parser.supports_search
    assert await parser.search("example", page=2, count=5) == []
    search_videos.assert_awaited_once_with("example", page=2, count=5)


@pytest.mark.parametrize(
    ("thumbnail_url", "cookie"),
    [
        ("https://www.douyin.com/cover.jpg", "sessionid=test"),
        ("https://p.example/cover.jpg", None),
    ],
)
def test_search_thumbnail_uses_douyin_parser_headers(
    make_parser, thumbnail_url, cookie
):
    parser = make_parser(DouyinParser, cookies="sessionid=test")
    result = SearchResult(
        platform="douyin",
        item_id="1234567890123456",
        title="Example",
        url="https://www.douyin.com/video/1234567890123456",
        thumbnail=thumbnail_url,
    )

    media = parser.search_thumbnail(result)

    assert media is not None
    assert len(download_calls(parser.downloader, ".jpg")) == 1
    args, kwargs = download_calls(parser.downloader, ".jpg")[-1]
    assert args == (result.thumbnail,)
    assert kwargs["headers"]["Referer"] == "https://www.douyin.com/"
    assert kwargs["headers"].get("Cookie") == cookie


def test_cover_prefers_non_p3_node():
    row = {
        "aweme_info": {
            "aweme_id": "1234567890123456",
            "desc": "Example",
            "video": {
                "cover": {
                    "url_list": [
                        "//p3-pc-sign.douyinpic.com/cover.jpeg",
                        "//p9-pc-sign.douyinpic.com/cover.jpeg",
                    ]
                }
            },
        }
    }

    result = DouyinSearchClient._normalize_search_row(row)

    assert result is not None
    assert result.thumbnail == "https://p9-pc-sign.douyinpic.com/cover.jpeg"


def test_cover_keeps_p3_when_it_is_the_only_node():
    row = {
        "aweme_info": {
            "aweme_id": "1234567890123456",
            "desc": "Example",
            "video": {"cover": {"url_list": ["//p3-pc-sign.douyinpic.com/cover.jpeg"]}},
        }
    }

    result = DouyinSearchClient._normalize_search_row(row)

    assert result is not None
    assert result.thumbnail == "https://p3-pc-sign.douyinpic.com/cover.jpeg"


def test_cover_keeps_p3_as_a_fallback_when_p9_leads():
    row = {
        "aweme_info": {
            "aweme_id": "1234567890123456",
            "desc": "Example",
            "video": {
                "cover": {
                    "url_list": [
                        "//p3-pc-sign.douyinpic.com/cover.jpeg",
                        "//p9-pc-sign.douyinpic.com/cover.jpeg",
                    ]
                },
                "origin_cover": {"url_list": ["//p11.douyinpic.com/origin.jpeg"]},
            },
        }
    }

    result = DouyinSearchClient._normalize_search_row(row)

    assert result is not None
    assert result.thumbnail == "https://p9-pc-sign.douyinpic.com/cover.jpeg"
    assert result.thumbnail_fallbacks == (
        "https://p3-pc-sign.douyinpic.com/cover.jpeg",
        "https://p11.douyinpic.com/origin.jpeg",
    )
