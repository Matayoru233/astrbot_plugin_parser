"""Test Zhihu articles, answers, questions, and pins."""

import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.downloaders import CurlCffiDownloader
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
    MediaSource,
    Post,
    PostReferenceContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import ZhihuParser
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import request as zhihu_http
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    body_text,
    case_params,
    contents_of_type,
    download_calls,
)

ARTICLE = CASES["zhihu"]["article"]
QUESTION = CASES["zhihu"]["question"]
PIN = CASES["zhihu"]["pin"]
PHOTO_URL = "https://pic1.zhimg.com/photo.jpg"
TIMESTAMP = 1700000000


@pytest.fixture
def zhihu_get(monkeypatch):
    get = AsyncMock(side_effect=AssertionError("Unexpected Zhihu request"))
    monkeypatch.setattr(zhihu_http.AsyncSession, "get", get)
    return get


@pytest.mark.asyncio
async def test_article_preserves_full_body_and_attachments_in_order(
    make_parser, zhihu_get, downloader, ytdlp_downloader, tmp_path
):
    parser = make_parser(ZhihuParser)
    first = "The first paragraph."
    last = "The last paragraph."
    video_url = "https://cdn.example/embedded.mp4"
    attachment_url = "https://cdn.example/attachment.m3u8"
    ytdlp_downloader.download_video_relaxed.return_value = MediaSource.from_path(
        tmp_path / "attachment.mp4"
    )
    article = {
        "title": "Sample article",
        "voteupCount": 91,
        "favlistsCount": 0,
        "favorite_count": 13,
        "content": (
            f'<p>{first}</p><div><span><video><source src="{video_url}">'
            f'</video></span></div><img src="   " data-src="{PHOTO_URL}" alt="Diagram" '
            'data-rawwidth="800" data-rawheight="600"><blockquote>Quoted text</blockquote>'
            '<ul><li>List item</li></ul><pre><code class="language-python">'
            f"    print(42)</code></pre><p>{last}</p>"
        ),
        "videos": [
            {"videoUrl": f"{video_url}?signature=duplicate"},
            {"videoUrl": attachment_url},
        ],
        "author": {"name": "Alice", "id": "user-42", "urlToken": "alice"},
        "createdTime": TIMESTAMP,
        "updated": TIMESTAMP + 30,
    }
    article_id = urlsplit(ARTICLE.url).path.rstrip("/").rsplit("/", 1)[-1]
    url = f"https://zhuanlan.zhihu.com/p/{article_id}"
    state = {"initialState": {"entities": {"articles": {article_id: article}}}}
    zhihu_get.side_effect = [
        SimpleNamespace(status_code=403, url=url, text="Access denied"),
        SimpleNamespace(
            status_code=200,
            url=url,
            text=f'<script id="js-initialData" type="text/json">{json.dumps(state)}</script>',
        ),
    ]

    result = await parser.parse(*parser.search_url(ARTICLE.url))

    assert result.url == url
    assert result.title == "Sample article"
    assert "赞同" not in result.extra["info"]
    assert "收藏" not in result.extra["info"]
    assert (result.like_count, result.favorite_count, result.share_count) == (
        91,
        0,
        None,
    )
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == TIMESTAMP
    assert result.updated_at == TIMESTAMP + 30
    assert result.author.source_id == "user-42"
    assert result.author.profile_url == "https://www.zhihu.com/people/alice"
    before, inline_video, ordered_image, quote, listing, code, after, attachment = (
        result.contents
    )
    assert isinstance(before, TextContent) and before.text == first
    assert isinstance(inline_video, VideoContent)
    assert isinstance(ordered_image, ImageContent)
    assert isinstance(quote, MarkdownContent) and quote.text == "> Quoted text"
    assert isinstance(listing, MarkdownContent) and listing.text == "- List item"
    assert isinstance(code, MarkdownContent)
    assert code.text == "\x60\x60\x60python\n    print(42)\n\x60\x60\x60"
    assert isinstance(after, TextContent) and after.text == last
    assert isinstance(attachment, VideoContent)
    assert inline_video.source.format is None
    assert attachment.source.url == attachment_url
    assert attachment.source.format is None
    assert download_calls(downloader, ".mp4")[-1].args == (video_url,)
    assert download_calls(downloader, ".mp4")[-1].kwargs["impersonate"] == "safari_ios"
    assert ytdlp_downloader.download_video_relaxed.call_args.args == (attachment_url,)

    assert ordered_image.alt == "Diagram"
    assert ordered_image.dimensions == (800, 600)
    assert download_calls(downloader, ".jpg")[-1].args == (PHOTO_URL,)
    assert download_calls(downloader, ".jpg")[-1].kwargs["impersonate"] == "safari_ios"


@pytest.mark.asyncio
async def test_article_loads_images_independently_of_body_and_image_order(
    make_parser, zhihu_get, monkeypatch
):
    parser = make_parser(ZhihuParser)
    image_url = "https://pic1.zhimg.com/second.jpg"
    article_id = urlsplit(ARTICLE.url).path.rstrip("/").rsplit("/", 1)[-1]
    article = {
        "title": "Sample article",
        "content": f'<p>Body</p><img src="{PHOTO_URL}"><img src="{image_url}">',
    }
    state = {"initialState": {"entities": {"articles": {article_id: article}}}}
    zhihu_get.side_effect = [
        SimpleNamespace(
            status_code=200,
            url=ARTICLE.url,
            text=f'<script id="js-initialData" type="text/json">{json.dumps(state)}</script>',
        )
    ]
    release_first = asyncio.Event()

    async def download(url, *, content_callback, **kwargs):
        if url == PHOTO_URL:
            await release_first.wait()
            raise FileNotFoundError
        content_callback(b"image")
        return SimpleNamespace(headers={"Content-Type": "image/jpeg"})

    get = AsyncMock(side_effect=download)
    parser.downloader = CurlCffiDownloader(parser.cfg)
    monkeypatch.setattr(parser.downloader, "_client", SimpleNamespace(get=get))
    service = ParserService(parser.cfg)
    monkeypatch.setitem(service._parsers, parser.platform.name, parser)
    result = await service.parse_url(ARTICLE.url, platform_name=parser.platform.name)

    assert body_text(result) == "Body"
    first, second = contents_of_type(result, ImageContent)
    get.assert_not_awaited()
    async with (
        asyncio.timeout(3),
        aclosing(service.load_media(sources=(first.source, second.source))) as updates,
    ):
        ready = await anext(updates)
        assert ready.source is second.source
        assert ready.path is not None and ready.path.read_bytes() == b"image"
        release_first.set()
        failed = await anext(updates)
        assert failed.source is first.source
        assert isinstance(failed.error, FileNotFoundError)
        assert [update async for update in updates] == []
    assert contents_of_type(result, ImageContent) == [first, second]
    assert body_text(result) == "Body"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("zhihu", "article", "answer"))
async def test_post_falls_back_to_json_api(case: Case, make_parser, zhihu_get):
    parser = make_parser(ZhihuParser)
    parts = urlsplit(case.url)
    if parts.hostname == "zhuanlan.zhihu.com":
        article_id = parts.path.rstrip("/").rsplit("/", 1)[-1]
        url = f"https://zhuanlan.zhihu.com/p/{article_id}"
        endpoint = f"https://zhuanlan.zhihu.com/api/articles/{article_id}"
        payload = {"id": int(article_id), "title": "API title"}
    else:
        _, question_id, _, answer_id = parts.path.strip("/").split("/")
        url = f"https://www.zhihu.com/question/{question_id}/answer/{answer_id}"
        endpoint = f"https://www.zhihu.com/api/v4/answers/{answer_id}"
        payload = {
            "id": int(answer_id),
            "question": {"id": int(question_id), "title": "API title"},
        }

    denied = SimpleNamespace(status_code=403, url=url, text="Access denied")
    data = {
        **payload,
        "content": "<p>Body from the API</p>",
        "author": {"name": "Alice"},
        "created_time": TIMESTAMP,
    }
    zhihu_get.side_effect = [
        denied,
        denied,
        denied,
        SimpleNamespace(status_code=200, url=endpoint, text=json.dumps(data)),
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == url
    assert result.title == "API title"
    assert body_text(result) == "Body from the API"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == TIMESTAMP
    assert zhihu_get.await_args.args[0].split("?")[0] == endpoint


@pytest.mark.asyncio
async def test_question_refetches_first_ranked_answer_when_truncated(
    make_parser, zhihu_get
):
    parser = make_parser(ZhihuParser)
    question_details = ("Question details. " * 8).strip()
    question = {
        "title": "Question title",
        "detail": f'<p>{question_details}</p><img src="{PHOTO_URL}">',
        "visitCount": 1234,
        "updatedTime": TIMESTAMP + 30,
    }
    embedded_answer = {
        "content": "<p>Truncated answer</p>",
        "contentNeedTruncated": True,
    }
    full_answer = {
        "content": "<p>Complete answer</p>",
        "author": {"name": "Bob"},
        "updatedTime": TIMESTAMP + 60,
    }
    question_id = urlsplit(QUESTION.url).path.rstrip("/").rsplit("/", 1)[-1]
    answer_id = "30"
    answer_url = f"{QUESTION.url}/answer/{answer_id}"
    question_state = {
        "entities": {
            "questions": {question_id: question},
            "answers": {answer_id: embedded_answer},
        },
        "question": {
            "answers": {
                question_id: {"ids": [{"target": int(answer_id)}, {"target": 31}]}
            }
        },
    }
    answer_state = {
        "entities": {
            "questions": {question_id: question},
            "answers": {answer_id: full_answer},
        }
    }
    zhihu_get.side_effect = [
        SimpleNamespace(
            status_code=200,
            url=url,
            text=(
                '<script id="js-initialData" type="text/json">'
                f"{json.dumps({'initialState': state})}</script>"
            ),
        )
        for url, state in [(QUESTION.url, question_state), (answer_url, answer_state)]
    ]

    result = await parser.parse(*parser.search_url(QUESTION.url))

    assert result.url == QUESTION.url
    assert result.title == "Question title"
    assert result.view_count == 1234
    assert result.updated_at == TIMESTAMP + 30
    assert isinstance(result.contents[0], TextContent)
    assert result.contents[0].text == question_details
    assert isinstance(result.contents[1], ImageContent)
    assert result.author and result.author.name == "Bob"
    assert any(
        "Complete answer" in item.text for item in contents_of_type(result, TextContent)
    )
    assert [call.args[0] for call in zhihu_get.await_args_list] == [
        QUESTION.url,
        answer_url,
    ]


@pytest.mark.asyncio
async def test_pin_uses_json_endpoint_and_extracts_image(
    make_parser, zhihu_get, downloader
):
    parser = make_parser(ZhihuParser)
    pin_id = urlsplit(PIN.url).path.rstrip("/").rsplit("/", 1)[-1]
    endpoint = f"https://www.zhihu.com/api/v4/pins/{pin_id}"
    data = {
        "id": int(pin_id),
        "content_html": f'<p>Sample pin</p><img src="{PHOTO_URL}">',
        "author": {"name": "Alice"},
        "created_time": TIMESTAMP,
    }
    zhihu_get.side_effect = [
        SimpleNamespace(status_code=200, url=endpoint, text=json.dumps(data))
    ]

    result = await parser.parse(*parser.search_url(PIN.url))

    assert result.url == PIN.url
    assert result.title == "Sample pin"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == TIMESTAMP
    assert len(contents_of_type(result, ImageContent)) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (PHOTO_URL,)
    assert zhihu_get.await_args.args[0].split("?")[0] == endpoint


@pytest.mark.asyncio
async def test_pin_keeps_each_level_of_quoted_content_in_its_own_post(
    make_parser, zhihu_get, downloader
):
    parser = make_parser(ZhihuParser)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    pin_id = urlsplit(PIN.url).path.rstrip("/").rsplit("/", 1)[-1]
    endpoint = f"https://www.zhihu.com/api/v4/pins/{pin_id}"
    video_url = "https://cdn.example/quoted.mp4"
    data = {
        "id": pin_id,
        "content_html": "<p>Comment on the original</p>",
        "author": {"name": "Alice"},
        "origin_pin": {
            "id": "12345",
            "content_html": f'<p>Original pin</p><img src="{PHOTO_URL}">',
            "author": {"name": "Bob"},
            "videos": [{"videoUrl": video_url}],
            "origin_pin": {
                "id": "12346",
                "videos": [{"videoUrl": "https://cdn.example/nested.mp4"}],
            },
        },
    }
    zhihu_get.side_effect = [
        SimpleNamespace(status_code=200, url=endpoint, text=json.dumps(data))
    ]

    result = await parser.parse(*parser.search_url(PIN.url))

    assert [type(item) for item in result.contents] == [
        TextContent,
        PostReferenceContent,
    ]
    original, nested = result.iter_referenced_posts()
    assert original.url == "https://www.zhihu.com/pin/12345"
    assert original.source_id == "12345"
    assert original.author and original.author.name == "Bob"
    assert body_text(original) == "Original pin"
    assert [image.source.url for image in contents_of_type(original, ImageContent)] == [
        PHOTO_URL
    ]
    assert [video.source.url for video in contents_of_type(original, VideoContent)] == [
        video_url
    ]
    assert nested.source_id == "12346"
    assert [video.source.url for video in contents_of_type(nested, VideoContent)] == [
        "https://cdn.example/nested.mp4"
    ]
    zhihu_get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("next_host", ["www.zhihu.com", "invalid.example"])
async def test_zhihu_only_follows_comment_paging_for_the_same_resource(
    make_parser, zhihu_get, next_host
):
    parser = make_parser(ZhihuParser)
    parser.cfg.collection.max_comments = 1
    post = Post(parser.platform)
    path = "/api/v4/comment_v5/answers/123/root_comment"
    endpoint = f"https://www.zhihu.com{path}"
    query = "offset=opaque%2Fvalue&limit=1"
    zhihu_get.side_effect = [
        SimpleNamespace(
            status_code=200,
            url=endpoint,
            text=json.dumps(
                {
                    "data": [
                        {"id": "1", "author": {"name": "Ada"}, "content": "First"}
                    ],
                    "paging": {
                        "next": f"https://{next_host}{path}?{query}",
                        "is_end": False,
                    },
                }
            ),
        ),
        SimpleNamespace(
            status_code=200,
            url=f"{endpoint}?{query}",
            text=json.dumps(
                {
                    "data": [{"id": "2", "author": {"name": "Bob"}, "content": "Last"}],
                    "paging": {"is_end": True},
                }
            ),
        ),
    ]

    await parser._add_comments(post, "answers", "123")

    assert [comment.text for comment in post.comments] == ["First"]
    thread = post.comment_thread
    if next_host != "www.zhihu.com":
        assert thread.state == "preview_only"
        zhihu_get.assert_awaited_once()
        return
    assert thread.state == "more" and thread.next_position == query
    last = await parser.get_comment_page(thread, thread.next_position)
    assert zhihu_get.call_args.args[0] == f"{endpoint}?{query}"
    assert [comment.text for comment in last.items] == ["Last"]
    assert last.next_position is None
