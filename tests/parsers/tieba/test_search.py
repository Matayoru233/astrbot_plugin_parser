"""Test Tieba keyword search."""

import json

import pytest
from aiohttp import ClientConnectionError
from yarl import URL

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import ImageContent, MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers import TiebaParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls

SEARCH_URL = "https://tieba.baidu.com/mo/q/search/thread"
AVATAR_URL = "https://gss0.bdstatic.com/avatar.jpg"
COVER_URL = "https://tiebapic.baidu.com/cover.jpg"
VIDEO_COVER_URL = "https://tiebapic.baidu.com/video-cover.jpg"


def _row(tid: str | int, **overrides: object) -> dict:
    row = {
        "tid": tid,
        "title": f"Thread {tid}",
        "content": f"Body {tid}",
        "forum_name": "python",
        "time": 1700000000,
        "create_time": 1700000100,
        "user": {
            "user_name": f"user-{tid}",
            "user_id": 123,
            "show_nickname": f"Nick {tid}",
            "portrait": AVATAR_URL,
            "portraith": AVATAR_URL,
        },
        "post_num": 3,
        "like_num": 4,
        "share_num": 2,
        "play_count": 0,
        "duration": 0,
        "media": None,
    }
    row.update(overrides)
    return row


def _payload(rows: object) -> dict:
    return {"no": 0, "error": "success", "data": {"post_list": rows, "has_more": 0}}


@pytest.mark.asyncio
async def test_search_returns_normalized_thread_candidates(
    make_parser, http, body_response, downloader
):
    parser = make_parser(TiebaParser, cookies="fixture=value")
    first = _row(
        "11308265169",
        title="Thread <b>One</b> &amp; more",
        content="  Body &amp; <i>text</i>\n",
        post_num=5,
        like_num=6,
        user={
            "user_name": "user-one",
            "user_id": 345,
            "show_nickname": "Nick One",
            "portrait": AVATAR_URL,
            "portraith": AVATAR_URL,
        },
        media=[
            {
                "type": "pic",
                "small_pic": COVER_URL,
                "water_pic": "https://tiebapic.baidu.com/water.jpg",
                "big_pic": "https://tiebapic.baidu.com/big.jpg",
            }
        ],
    )
    second = _row(
        11310626606,
        title="Video thread",
        content="视频来自：",
        forum_name="火影忍者手游",
        create_time=None,
        time=1700000200,
        duration=222,
        play_count=17177,
        user={
            "user_name": "fallback-name",
            "user_id": "678",
            "show_nickname": "",
            "portrait": AVATAR_URL,
        },
        media=[
            {
                "type": "flash",
                "vpic": VIDEO_COVER_URL,
                "vsrc": "https://tieba.baidu.com/mo/q/movideo/page?video=1",
            }
        ],
    )
    http.get.side_effect = [body_response(json.dumps(_payload([first, second])))]

    posts = await parser.search("python", count=20)

    assert parser.supports_search
    assert [post.source_id for post in posts] == ["11308265169", "11310626606"]

    post = posts[0]
    assert post.platform.name == "tieba"
    assert post.contents is None
    assert post.title == "Thread One & more"
    assert post.url == "https://tieba.baidu.com/p/11308265169"
    assert post.summary == "Body & text"
    assert isinstance(post.cover, ImageContent)
    assert isinstance(post.cover.source, MediaSource)
    assert post.author is not None
    assert (post.author.name, post.author.source_id) == ("Nick One", "345")
    assert isinstance(post.author.avatar, MediaSource)
    assert (
        post.timestamp,
        post.like_count,
        post.share_count,
        post.comment_count,
    ) == (1700000100, 6, 2, 5)
    assert (post.duration, post.view_count) == (None, None)

    post = posts[1]
    assert post.title == "Video thread"
    assert post.summary == "火影忍者手游"
    assert isinstance(post.cover, ImageContent)
    assert isinstance(post.cover.source, MediaSource)
    assert post.author is not None
    assert (post.author.name, post.author.source_id) == ("fallback-name", "678")
    assert isinstance(post.author.avatar, MediaSource)
    assert (post.timestamp, post.duration, post.view_count) == (
        1700000200,
        222,
        17177,
    )

    request = http.get.call_args
    assert request.args == (SEARCH_URL,)
    assert request.kwargs["params"] == {"word": "python", "pn": 0, "rn": 20}
    assert request.kwargs["allow_redirects"] is False
    assert "Cookie" not in request.kwargs["headers"]

    downloads = download_calls(downloader, ".jpg")
    assert len(downloads) == 4
    assert {call.args[0] for call in downloads} == {
        AVATAR_URL,
        COVER_URL,
        VIDEO_COVER_URL,
    }


@pytest.mark.asyncio
async def test_search_pushes_page_and_count_to_request(
    make_parser, http, body_response
):
    parser = make_parser(TiebaParser)
    http.get.side_effect = [
        body_response(json.dumps(_payload([]))),
        body_response(json.dumps(_payload([]))),
    ]

    assert await parser.search("python", page=3, count=20) == []
    assert await parser.search("python", page=0, count=100) == []
    assert await parser.search("python", count=0) == []
    assert await parser.search("   ", count=10) == []

    assert [call.kwargs["params"] for call in http.get.call_args_list] == [
        {"word": "python", "pn": 2, "rn": 20},
        {"word": "python", "pn": 0, "rn": 50},
    ]


@pytest.mark.asyncio
async def test_search_dedupes_and_skips_invalid_rows(
    make_parser, http, body_response, downloader
):
    parser = make_parser(TiebaParser)
    plain_user = {"user_name": "plain", "user_id": 1, "show_nickname": "Plain"}
    rows = [
        _row("100", title="First", content="First body", user=plain_user),
        _row("100", title="Duplicate", content="Duplicate body", user=plain_user),
        _row("0", title="Zero", user=plain_user),
        _row("bad", title="Bad", user=plain_user),
        _row(True, title="Bool", user=plain_user),
        "not a row",
        _row(
            101,
            title="",
            content="",
            forum_name="rust",
            user={
                "user_name": "untrusted",
                "user_id": 1,
                "show_nickname": "Untrusted",
                "portraith": "https://evil.example/avatar.jpg",
            },
            media=[
                {
                    "type": "pic",
                    "small_pic": "http://tiebapic.baidu.com/insecure.jpg",
                    "big_pic": "https://evil.example/cover.jpg",
                }
            ],
        ),
        _row("102", title="Same", content="Same", forum_name="golang", user=plain_user),
        _row(
            103,
            title="Subdomain",
            content="Subdomain body",
            user={
                "user_name": "subdomain",
                "user_id": 1,
                "show_nickname": "Subdomain",
                "portraith": "https://evil.tiebapic.baidu.com/avatar.jpg",
            },
            media=[
                {
                    "type": "pic",
                    "small_pic": "https://evil.tiebapic.baidu.com/cover.jpg",
                }
            ],
        ),
    ]
    http.get.side_effect = [body_response(json.dumps(_payload(rows)))]

    posts = await parser.search("python")

    assert [post.source_id for post in posts] == ["100", "101", "102", "103"]
    fallback = posts[1]
    assert fallback.title == "贴吧帖子 101"
    assert fallback.summary == "rust"
    assert fallback.cover is None
    assert fallback.author is not None
    assert fallback.author.avatar is None
    assert posts[2].summary == "golang"
    assert posts[3].cover is None
    assert posts[3].author is not None
    assert posts[3].author.avatar is None
    assert downloader.download.call_count == 0


@pytest.mark.asyncio
async def test_search_returns_empty_for_null_results(make_parser, http, body_response):
    parser = make_parser(TiebaParser)
    http.get.side_effect = [
        body_response(json.dumps(_payload([]))),
        body_response(json.dumps({"no": 0, "data": {"post_list": None}})),
    ]

    assert await parser.search("python") == []
    assert await parser.search("python", page=2) == []


@pytest.mark.asyncio
async def test_search_rejects_failed_or_invalid_responses(
    make_parser, http, body_response, response
):
    parser = make_parser(TiebaParser)
    failures = [
        response(status=503),
        body_response("not json"),
        body_response(json.dumps({"no": 210009, "error": "param error"})),
        body_response(json.dumps({"no": 0, "data": {}})),
        body_response(json.dumps({"no": 0, "data": {"post_list": {}}})),
    ]

    for reply in failures:
        http.get.side_effect = [reply]
        with pytest.raises(ContentUnavailableError):
            await parser.search("python")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [ClientConnectionError("network down"), TimeoutError("timed out")]
)
async def test_search_converts_transport_errors(make_parser, http, error):
    parser = make_parser(TiebaParser)
    http.get.side_effect = error

    with pytest.raises(ContentUnavailableError) as exc_info:
        await parser.search("python")

    assert exc_info.value.__cause__ is error


@pytest.mark.asyncio
async def test_search_converts_oversized_response(make_parser, http, body_response):
    parser = make_parser(TiebaParser)
    http.get.side_effect = [body_response("x" * (8 * 1024 * 1024 + 1))]

    with pytest.raises(ContentUnavailableError) as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ParseException)


@pytest.mark.asyncio
async def test_search_session_does_not_keep_response_cookies(make_parser_config):
    parser = TiebaParser(make_parser_config("tieba"))
    url = URL(SEARCH_URL)
    try:
        session = parser.session
        session.cookie_jar.update_cookies({"BDUSS": "fixture"}, response_url=url)

        assert parser.session is session
        assert not parser.session.cookie_jar.filter_cookies(url)
    finally:
        await parser.close_session()
