from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientError

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import MediaSource, SearchResult
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.abogus import (
    ABogus,
    sm3_hash,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.search import (
    DouyinSearchClient,
)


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
    assert all(ch in "Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe=" for ch in signature)


@pytest.mark.asyncio
async def test_search_videos_normalizes_results(response, http_session, tmp_path):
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
    http_session.post.side_effect = None
    http_session.post.return_value = response(
        {}, headers={"Set-Cookie": "msToken=real_ms_token_value; Path=/"}
    )
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(
            name="douyin",
            cookies="sessionid=test; s_v_web_id=verify_abc; UIFID=uifid_test",
        ),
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
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == DouyinSearchClient.SEARCH_API
    assert query["offset"] == ["5"]
    assert query["count"] == ["5"]
    assert query["webid"] == ["abc"]
    assert query["uifid"] == ["uifid_test"]
    assert query["msToken"] == ["real_ms_token_value"]
    assert query["a_bogus"] and len(query["a_bogus"][0]) >= 160
    assert kwargs["headers"]["uifid"] == "uifid_test"
    assert "msToken=real_ms_token_value" in kwargs["headers"]["Cookie"]
    assert (
        kwargs["headers"]["Referer"]
        == "https://www.douyin.com/root/search/example?type=video"
    )


@pytest.mark.asyncio
async def test_search_clamps_page_size_to_max_page_size(
    response, http_session, tmp_path
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(name="douyin", cookies="sessionid=test; msToken=cookie_ms"),
        domain="douyin.com",
    )
    http_session.get.side_effect = None
    http_session.get.return_value = response({"status_code": 0, "data": []})
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    await client.search_videos("example", page=2, count=18)

    request_url = http_session.get.call_args.args[0]
    query = parse_qs(urlsplit(request_url).query)
    assert query["count"] == [str(DouyinSearchClient.MAX_PAGE_SIZE)]
    assert query["offset"] == [str(DouyinSearchClient.MAX_PAGE_SIZE)]


@pytest.mark.asyncio
async def test_search_reuses_impr_id_for_next_page(response, http_session, tmp_path):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(name="douyin", cookies="sessionid=test; msToken=cookie_ms"),
        domain="douyin.com",
    )
    http_session.get.side_effect = None
    http_session.get.return_value = response(
        {
            "status_code": 0,
            "log_pb": {"impr_id": "impr_page_1"},
            "data": [],
        }
    )
    client = DouyinSearchClient(lambda: http_session, cookiejar, retry_times=1)

    await client.search_videos("cats", page=1, count=5)
    await client.search_videos("cats", page=2, count=5)

    second_url = http_session.get.call_args_list[1].args[0]
    query = parse_qs(urlsplit(second_url).query)
    assert query["search_id"] == ["impr_page_1"]
    assert query["msToken"] == ["cookie_ms"]
    http_session.post.assert_not_called()


@pytest.mark.asyncio
async def test_search_reports_douyin_verification_check(
    response, http_session, tmp_path
):
    from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

    cookiejar = CookieJar(
        SimpleNamespace(cookie_dir=tmp_path),
        SimpleNamespace(name="douyin", cookies="sessionid=test; msToken=cookie_ms"),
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


@pytest.mark.asyncio
async def test_search_thumbnail_uses_douyin_parser_headers(make_parser):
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
    await media.get_path()

    parser.downloader.download_img.assert_called_once()
    args, kwargs = parser.downloader.download_img.call_args
    assert args == (result.thumbnail,)
    assert kwargs["headers"]["Referer"] == "https://www.douyin.com/"
    # 封面在 CDN 上，域内 Cookie 匹配不到就不该把登录态整包带过去
    assert "Cookie" not in kwargs["headers"]


def test_cover_candidates_order_and_dedup():
    video = {
        "cover": {
            "url_list": [
                "//p3-pc-sign.douyinpic.com/cover.jpg",
                "//p9-pc-sign.douyinpic.com/cover.jpg",
            ]
        },
        "origin_cover": {
            "url_list": [
                "//p9-pc-sign.douyinpic.com/cover.jpg",
                "//p3-pc-sign.douyinpic.com/origin.jpg",
            ]
        },
        "dynamic_cover": {"url_list": ["https://p3-pc-sign.douyinpic.com/dyn.webp"]},
    }

    # p3 节点会有一部分固定 403，同组里排到后面，但保留作备选
    assert DouyinSearchClient._cover_candidates(video) == [
        "https://p9-pc-sign.douyinpic.com/cover.jpg",
        "https://p3-pc-sign.douyinpic.com/cover.jpg",
        "https://p3-pc-sign.douyinpic.com/origin.jpg",
        "https://p3-pc-sign.douyinpic.com/dyn.webp",
    ]


def test_normalize_search_row_keeps_thumbnail_fallbacks():
    row = {
        "aweme_info": {
            "aweme_id": "1234567890123456",
            "desc": "Example",
            "video": {
                "cover": {
                    "url_list": [
                        "//p3-pc-sign.douyinpic.com/cover.jpg",
                        "//p9-pc-sign.douyinpic.com/cover.jpg",
                    ]
                },
                "origin_cover": {
                    "url_list": ["//p3-pc-sign.douyinpic.com/origin.jpg"]
                },
            },
        }
    }

    result = DouyinSearchClient._normalize_search_row(row)

    assert result is not None
    assert result.thumbnail == "https://p9-pc-sign.douyinpic.com/cover.jpg"
    assert result.thumbnail_fallbacks == (
        "https://p3-pc-sign.douyinpic.com/cover.jpg",
        "https://p3-pc-sign.douyinpic.com/origin.jpg",
    )
    assert "thumbnail_fallbacks" not in result.to_dict()


@pytest.mark.asyncio
async def test_search_thumbnail_falls_back_to_next_url(make_parser, tmp_path):
    parser = make_parser(DouyinParser, cookies="sessionid=test")
    calls: list[str] = []

    def download_img(url, *, headers=None, img_name=None, retries=None):
        calls.append(url)
        if "p3-pc-sign" in url:
            raise ClientError("403 Forbidden")
        return MediaSource.from_path(tmp_path / "cover.jpg")

    parser.downloader.download_img.side_effect = download_img
    result = SearchResult(
        platform="douyin",
        item_id="1234567890123456",
        title="Example",
        url="https://www.douyin.com/video/1234567890123456",
        thumbnail="https://p3-pc-sign.douyinpic.com/cover.jpg",
        thumbnail_fallbacks=("https://p9-pc-sign.douyinpic.com/cover.jpg",),
    )

    media = parser.search_thumbnail(result)
    assert media is not None
    path = await media.get_path()

    assert path.name == "cover.jpg"
    assert calls == [
        "https://p3-pc-sign.douyinpic.com/cover.jpg",
        "https://p9-pc-sign.douyinpic.com/cover.jpg",
    ]


def test_share_page_reuses_configured_ttwid(make_parser):
    parser = make_parser(DouyinParser, cookies="sessionid=test; ttwid=ttwid_from_config")

    assert parser._has_ttwid() is True
    headers = parser._sync_headers_for_url(
        "https://www.iesdouyin.com/share/video/1234567890123456/"
    )
    assert "ttwid=ttwid_from_config" in headers["Cookie"]


@pytest.mark.asyncio
async def test_ensure_ttwid_does_not_block_when_register_fails(make_parser):
    parser = make_parser(DouyinParser)
    parser._session.post.side_effect = ClientError("register endpoint down")

    await parser.ensure_ttwid()

    assert parser._has_ttwid() is False
