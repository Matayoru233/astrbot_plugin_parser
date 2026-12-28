"""Exercise V2EX keyword search through the SoV2EX index."""

import json

import pytest
from aiohttp import ClientConnectionError, DummyCookieJar
from yarl import URL

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.parsers import V2EXParser


@pytest.mark.asyncio
async def test_search_returns_parseable_topics(
    make_parser, http, body_response, downloader
):
    payload = {
        "took": 5,
        "total": 4,
        "hits": [
            {
                "_id": 1001,
                "_source": {
                    "id": 1001,
                    "title": " Python &amp; async ",
                    "content": "First line\n second &amp; <tag>",
                    "member": " alice ",
                    "created": "2024-01-02T03:04:05Z",
                    "replies": 7,
                },
            },
            {
                "_id": "1002",
                "_source": {
                    "id": "1002",
                    "title": "No content",
                    "content": "  ",
                    "member": "bob",
                    "created": "2024-01-02T03:04:05",
                    "replies": 0,
                },
            },
            {
                "_id": 1003,
                "_source": {
                    "id": 1003,
                    "title": "Title",
                    "content": "Title",
                    "member": "",
                    "created": 1704164645,
                    "replies": "3",
                },
            },
            {
                "_id": 1004,
                "_source": {
                    "id": 1004,
                    "title": "Long content",
                    "content": "a" * 250,
                },
            },
        ],
    }
    http.get.side_effect = [body_response(json.dumps(payload))]
    parser = make_parser(V2EXParser)

    posts = await parser.search(" Python async ")

    assert parser.supports_search
    assert [post.source_id for post in posts] == ["1001", "1002", "1003", "1004"]
    assert [post.url for post in posts] == [
        f"https://www.v2ex.com/t/{post.source_id}" for post in posts
    ]
    assert all(post.contents is None and post.cover is None for post in posts)
    assert all(parser.search_url(post.url)[1][1] == post.source_id for post in posts)
    assert all(post.timestamp == 1704164645 for post in posts[:3])
    assert posts[3].timestamp is None
    assert [post.comment_count for post in posts] == [7, 0, 3, None]
    assert posts[0].title == "Python & async"
    assert posts[0].summary == "First line second & <tag>"
    assert posts[0].author and posts[0].author.name == "alice"
    assert posts[0].author.avatar is None
    assert posts[1].title == "No content" and posts[1].summary == ""
    assert posts[1].author and posts[1].author.name == "bob"
    assert posts[2].title == "Title" and posts[2].summary == ""
    assert posts[2].author is None
    assert posts[3].title == "Long content"
    assert posts[3].summary == "a" * 200 + "…"
    assert posts[3].author is None
    request = http.get.call_args
    assert request.args == (
        "https://www.sov2ex.com/api/search?q=Python+async&from=0&size=10",
    )
    assert request.kwargs["headers"] == {"Accept": "application/json"}
    assert request.kwargs["allow_redirects"] is False
    assert not any(name.lower() == "cookie" for name in request.kwargs["headers"])
    assert http.get.call_count == 1
    assert not downloader.download.called


@pytest.mark.asyncio
async def test_search_pushes_page_and_count_to_request(
    make_parser, http, body_response
):
    http.get.side_effect = [
        body_response('{"hits": []}'),
        body_response('{"hits": []}'),
    ]
    parser = make_parser(V2EXParser)

    assert await parser.search("python", page=3, count=20) == []
    assert await parser.search("python", page=0, count=100) == []
    assert [request.args[0] for request in http.get.call_args_list] == [
        "https://www.sov2ex.com/api/search?q=python&from=40&size=20",
        "https://www.sov2ex.com/api/search?q=python&from=0&size=50",
    ]
    assert await parser.search("  ", page=2, count=10) == []
    assert await parser.search("python", page=2, count=0) == []
    assert http.get.call_count == 2


@pytest.mark.asyncio
async def test_search_handles_empty_results(make_parser, http, body_response):
    http.get.side_effect = [
        body_response(json.dumps({"took": 1, "total": 0, "hits": []}))
    ]
    parser = make_parser(V2EXParser)

    assert await parser.search("python") == []


@pytest.mark.asyncio
async def test_search_skips_invalid_and_duplicate_rows(
    make_parser, http, body_response, downloader
):
    hits = [
        {
            "_id": 2001,
            "_source": {
                "id": 2001,
                "title": "First",
                "content": "First body",
                "member": "alice",
                "replies": 1,
            },
        },
        {"_id": 2001, "_source": {"id": "2001", "title": "Duplicate"}},
        {"_id": 2002, "_source": {"id": 0, "title": "Zero"}},
        {"_id": 2003, "_source": {"id": -5, "title": "Negative"}},
        {"_id": 2004, "_source": {"id": True, "title": "Boolean"}},
        {"_id": 2005, "_source": {"id": "abc", "title": "Alpha"}},
        {
            "_id": 2006,
            "_source": {
                "id": " 2007 ",
                "title": "Trimmed",
                "content": "Body",
                "member": "carol",
                "created": "not-a-date",
                "replies": "bad",
            },
        },
        "not a dict",
        {"_id": 2008, "_source": "not a dict"},
        {"_id": 2009, "_source": {"title": "Fallback"}},
        {"_id": 2010, "_source": {"id": 2010, "title": "   "}},
        {
            "_id": 2011,
            "_source": {
                "id": 2011,
                "title": "No member",
                "member": None,
                "created": None,
                "replies": 0,
            },
        },
    ]
    http.get.side_effect = [body_response(json.dumps({"hits": hits}))]
    parser = make_parser(V2EXParser)

    posts = await parser.search("python")

    assert [post.source_id for post in posts] == ["2001", "2007", "2009", "2011"]
    assert [post.title for post in posts] == [
        "First",
        "Trimmed",
        "Fallback",
        "No member",
    ]
    assert posts[0].summary == "First body"
    assert posts[0].author and posts[0].author.name == "alice"
    assert posts[0].comment_count == 1
    assert posts[1].summary == "Body"
    assert posts[1].author and posts[1].author.name == "carol"
    assert posts[1].timestamp is None
    assert posts[1].comment_count is None
    assert posts[2].summary == "" and posts[2].author is None
    assert posts[2].timestamp is None and posts[2].comment_count is None
    assert posts[3].author is None and posts[3].comment_count == 0
    assert all(post.contents is None and post.cover is None for post in posts)
    assert not downloader.download.called


@pytest.mark.asyncio
async def test_search_reports_unavailable_index(make_parser, http, body_response):
    reply = body_response("")
    reply.status = 404
    http.get.side_effect = [reply]
    parser = make_parser(V2EXParser)

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ContentUnavailableError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ClientConnectionError("connection lost"), TimeoutError("timed out")],
    ids=["connection", "timeout"],
)
async def test_search_converts_transport_errors(make_parser, http, error):
    parser = make_parser(V2EXParser)
    http.get.side_effect = error

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert exc_info.value.__cause__ is error


@pytest.mark.asyncio
async def test_search_converts_oversized_response(make_parser, http, body_response):
    parser = make_parser(V2EXParser)
    http.get.side_effect = [body_response("x" * (4 * 1024 * 1024 + 1))]

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ParseException)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    ["not json", "[]", "null", '{"hits": {}}', '{"total": 0}'],
    ids=["invalid-json", "array", "null", "hits-object", "missing-hits"],
)
async def test_search_rejects_invalid_payload(make_parser, http, body_response, raw):
    http.get.side_effect = [body_response(raw)]
    parser = make_parser(V2EXParser)

    with pytest.raises(ContentUnavailableError, match="数据无效"):
        await parser.search("python")


@pytest.mark.asyncio
async def test_search_session_does_not_keep_response_cookies(make_parser_config):
    parser = V2EXParser(make_parser_config("v2ex"))
    try:
        session = parser.session
        assert isinstance(session.cookie_jar, DummyCookieJar)
        url = URL("https://www.sov2ex.com/api/search")
        session.cookie_jar.update_cookies({"sid": "secret"}, url)
        assert not session.cookie_jar.filter_cookies(url)
    finally:
        await parser.close_session()
