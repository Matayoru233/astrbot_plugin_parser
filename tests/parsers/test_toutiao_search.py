"""Exercise Toutiao keyword search through the public mobile search page."""

import json

import pytest
from aiohttp import ClientConnectionError, ClientResponseError
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import ImageContent, MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers import ToutiaoParser
from data.plugins.astrbot_plugin_parser.core.utils.webpage import MOBILE_PAGE_HEADERS
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import download_calls

SEARCH_URL = "https://m.toutiao.com/search/"
AVATAR_URL = "https://p3-passport.byteacctimg.com/avatar.jpg"
COVER_URL = "https://p11-sign.toutiaoimg.com/cover.jpg?x-signature=a%2Fb"
LARGE_COVER_URL = "https://p3.toutiaoimg.com/large.jpg"


def _search_page(*payloads: object) -> str:
    scripts = "\n".join(
        "<script>window.T && (T.qf || T.flow) && (T.qf || T.flow).call("
        f"T,{{ data: {json.dumps(payload, ensure_ascii=False)} }});</script>"
        for payload in payloads
    )
    return (
        "<html><head><title>python-头条搜索</title></head>"
        f"<body>{scripts}</body></html>"
    )


def _raw_search_page(script: str) -> str:
    return (
        f"<html><head><title>python-头条搜索</title></head><body>{script}</body></html>"
    )


def _article(article_id: str | int, **overrides: object) -> dict:
    article = {
        "group_id": article_id,
        "title": f"Article {article_id}",
        "abstract": f"Body {article_id}",
        "source": f"Author {article_id}",
        "media_avatar_url": AVATAR_URL,
        "image_url": COVER_URL,
        "create_time": "1700000000",
        "publish_time": "1699999999",
        "read_count": "10",
        "digg_count": 2,
        "forward_count": 1,
        "repin_count": 9,
        "comment_count": 3,
    }
    article.update(overrides)
    return article


@pytest.mark.asyncio
async def test_search_returns_parseable_article_candidates(
    make_parser, http, body_response, downloader
):
    first = _article(
        "7723791859999146550",
        title=" Python &amp; async ",
        abstract="First line\n second &amp; <tag>",
        source=" 每天一杯咖 ",
        media_name="ignored",
        user_id=123,
        read_count="1234",
        digg_count=56,
        forward_count="7",
        comment_count="8",
    )
    second = _article(
        7723064565009564195,
        title="",
        abstract="",
        display={"summary": {"text": " Fallback summary "}},
        source="",
        media_name="Fallback Author",
        media_avatar_url="https://evil.example/avatar.jpg",
        image_url="",
        large_image_url=LARGE_COVER_URL,
        create_time=None,
        publish_time="1699999999",
        read_count=0,
        digg_count=0,
        forward_count=0,
        repin_count=5,
        comment_count=0,
    )
    http.get.side_effect = [body_response(_search_page(first, second))]
    parser = make_parser(ToutiaoParser)

    posts = await parser.search(" Python & async ", count=20)

    assert parser.supports_search
    assert [post.source_id for post in posts] == [
        "7723791859999146550",
        "7723064565009564195",
    ]
    assert all(post.platform.name == "toutiao" for post in posts)
    assert all(post.contents is None for post in posts)
    assert all(
        parser.search_url(post.url)[1].group("kind", "id")
        == ("article", post.source_id)
        for post in posts
    )
    assert posts[0].url == "https://www.toutiao.com/article/7723791859999146550/"

    post = posts[0]
    assert post.title == "Python & async"
    assert post.summary == "First line second & <tag>"
    assert isinstance(post.cover, ImageContent)
    assert isinstance(post.cover.source, MediaSource)
    assert post.author is not None
    assert (post.author.name, post.author.source_id) == ("每天一杯咖", "123")
    assert isinstance(post.author.avatar, MediaSource)
    assert (
        post.timestamp,
        post.view_count,
        post.like_count,
        post.share_count,
        post.comment_count,
    ) == (1700000000, 1234, 56, 7, 8)

    post = posts[1]
    assert post.title == "Fallback summary"
    assert post.summary == ""
    assert isinstance(post.cover, ImageContent)
    assert isinstance(post.cover.source, MediaSource)
    assert post.author is not None
    assert post.author.name == "Fallback Author"
    assert post.author.avatar is None
    assert (
        post.timestamp,
        post.view_count,
        post.like_count,
        post.share_count,
        post.comment_count,
    ) == (1699999999, None, 0, 0, 0)

    request = http.get.call_args
    assert request.args == (
        "https://m.toutiao.com/search/"
        "?keyword=Python+%26+async&pd=information&offset=0",
    )
    assert request.kwargs["headers"] == MOBILE_PAGE_HEADERS
    assert request.kwargs["allow_redirects"] is False
    assert not any(name.lower() == "cookie" for name in request.kwargs["headers"])

    downloads = download_calls(downloader, ".jpg")
    assert len(downloads) == 3
    assert {call.args[0] for call in downloads} == {
        AVATAR_URL,
        COVER_URL,
        LARGE_COVER_URL,
    }
    assert all(
        call.kwargs["headers"]["Referer"].startswith("https://www.toutiao.com/article/")
        for call in downloads
    )


@pytest.mark.asyncio
async def test_search_pushes_page_offset_to_request(make_parser, http, body_response):
    http.get.side_effect = [
        body_response(_search_page()),
        body_response(_search_page()),
    ]
    parser = make_parser(ToutiaoParser)

    assert await parser.search(" Python ", page=3, count=20) == []
    assert await parser.search("python", page=0, count=100) == []
    assert [request.args[0] for request in http.get.call_args_list] == [
        "https://m.toutiao.com/search/?keyword=Python&pd=information&offset=20",
        "https://m.toutiao.com/search/?keyword=python&pd=information&offset=0",
    ]
    for request in http.get.call_args_list:
        assert request.kwargs["headers"] == MOBILE_PAGE_HEADERS
        assert request.kwargs["allow_redirects"] is False
    assert await parser.search("  ", page=2, count=10) == []
    assert await parser.search("python", page=2, count=0) == []
    assert http.get.call_count == 2


@pytest.mark.asyncio
async def test_search_handles_empty_and_non_article_pages(
    make_parser, http, body_response, downloader
):
    http.get.side_effect = [
        body_response(_search_page()),
        body_response(_search_page({"cell_type": 20, "title": "query card"})),
        body_response(
            _search_page(
                {"group_id": "bad", "title": "Bad id"},
                {"title": "No id"},
            )
        ),
    ]
    parser = make_parser(ToutiaoParser)

    assert await parser.search("python") == []
    assert await parser.search("python") == []
    assert await parser.search("python") == []
    assert not downloader.download.called


@pytest.mark.asyncio
async def test_search_dedupes_and_skips_invalid_rows(
    make_parser, http, body_response, downloader
):
    rows = [
        _article("7723791859999146550", title="First"),
        _article("7723791859999146550", title="Duplicate"),
        _article("0", title="Zero"),
        _article("-1", title="Negative"),
        _article(True, title="Boolean"),
        _article("abc", title="Alpha"),
        _article("  ", title="Blank"),
        {"title": "Missing id"},
        _article(
            " 7722934325766914601 ",
            title=" Trimmed ",
            abstract=" Body ",
            source=" Carol ",
            media_avatar_url="https://evil.example/avatar.jpg",
            image_url="https://evil.example/cover.jpg",
        ),
        _article(
            7722934325766914602,
            title="  ",
            abstract="",
            image_url="",
            large_image_url="",
            image_list=[
                {"url": "https://p3.toutiaoimg.com/first.jpg"},
                {"url": "https://p3.toutiaoimg.com/second.jpg"},
            ],
        ),
        _article(
            7722934325766914603,
            title="Untrusted avatar",
            source="D",
            media_avatar_url="https://evil.byteacctimg.com.evil.com/a.jpg",
            image_url="https://evil.toutiaoimg.com.evil.com/cover.jpg",
            large_image_url=LARGE_COVER_URL,
        ),
        _article(
            7722934325766914604,
            title="String image list",
            image_url=None,
            large_image_url=None,
            image_list=["https://p3.toutiaoimg.com/string.jpg"],
        ),
        _article(
            7722934325766914605,
            title="",
            abstract="Only summary",
        ),
        _article(
            7722934325766914606,
            title="",
            abstract=" ",
        ),
    ]
    http.get.side_effect = [body_response(_search_page(*rows))]
    parser = make_parser(ToutiaoParser)

    posts = await parser.search("python")

    assert [post.source_id for post in posts] == [
        "7723791859999146550",
        "7722934325766914601",
        "7722934325766914602",
        "7722934325766914603",
        "7722934325766914604",
        "7722934325766914605",
        "7722934325766914606",
    ]
    assert posts[1].title == "Trimmed" and posts[1].summary == "Body"
    assert posts[1].cover is None
    assert posts[1].author is not None and posts[1].author.name == "Carol"
    assert posts[1].author.avatar is None
    assert posts[2].title == "头条文章 7722934325766914602"
    assert posts[2].summary == ""
    assert isinstance(posts[2].cover, ImageContent)
    assert posts[3].cover is not None
    assert posts[3].author is not None and posts[3].author.avatar is None
    assert isinstance(posts[4].cover, ImageContent)
    assert posts[5].title == "Only summary" and posts[5].summary == ""
    assert posts[6].title == "头条文章 7722934325766914606"
    assert posts[6].summary == ""

    downloads = download_calls(downloader, ".jpg")
    assert {call.args[0] for call in downloads} == {
        AVATAR_URL,
        COVER_URL,
        "https://p3.toutiaoimg.com/first.jpg",
        LARGE_COVER_URL,
        "https://p3.toutiaoimg.com/string.jpg",
    }


@pytest.mark.asyncio
async def test_search_reports_unavailable_page(make_parser, http, body_response):
    reply = body_response("")
    reply.status = 404
    http.get.side_effect = [reply]
    parser = make_parser(ToutiaoParser)

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ContentUnavailableError)


@pytest.mark.asyncio
async def test_search_converts_http_error(make_parser, http, body_response):
    reply = body_response("<html>error</html>")
    reply.status = 503
    reply.raise_for_status.side_effect = ClientResponseError(None, (), status=503)
    http.get.side_effect = [reply]
    parser = make_parser(ToutiaoParser)

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ClientResponseError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ClientConnectionError("connection lost"), TimeoutError("timed out")],
    ids=["connection", "timeout"],
)
async def test_search_converts_transport_errors(make_parser, http, error):
    parser = make_parser(ToutiaoParser)
    http.get.side_effect = error

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert exc_info.value.__cause__ is error


@pytest.mark.asyncio
async def test_search_converts_oversized_response(make_parser, http, body_response):
    parser = make_parser(ToutiaoParser)
    http.get.side_effect = [body_response("x" * (4 * 1024 * 1024 + 1))]

    with pytest.raises(ContentUnavailableError, match="暂不可用") as exc_info:
        await parser.search("python")

    assert isinstance(exc_info.value.__cause__, ParseException)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        _raw_search_page(
            "<script>window.T && (T.qf || T.flow) && (T.qf || T.flow).call("
            "T,{ data: {broken} });</script>"
        ),
        _raw_search_page(
            "<script>window.T && (T.qf || T.flow) && (T.qf || T.flow).call("
            "T,{ data: [1, 2] });</script>"
        ),
        _raw_search_page(
            "<script>window.T && (T.qf || T.flow) && (T.qf || T.flow).call("
            'T,{ data: "text" });</script>'
        ),
        _raw_search_page(
            "<script>window.T && (T.qf || T.flow) && (T.qf || T.flow).call("
            "T,{ data: null });</script>"
        ),
    ],
    ids=["invalid-json", "array", "string", "null"],
)
async def test_search_rejects_invalid_payloads(make_parser, http, body_response, page):
    http.get.side_effect = [body_response(page)]
    parser = make_parser(ToutiaoParser)

    with pytest.raises(ContentUnavailableError, match="数据无效"):
        await parser.search("python")


@pytest.mark.asyncio
async def test_search_rejects_non_search_page(make_parser, http, body_response):
    http.get.side_effect = [body_response("<html><body>error</body></html>")]
    parser = make_parser(ToutiaoParser)

    with pytest.raises(ContentUnavailableError, match="暂不可用"):
        await parser.search("python")
