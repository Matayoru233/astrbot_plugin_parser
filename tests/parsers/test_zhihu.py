"""Test Zhihu articles, answers, questions, and pins."""

import asyncio
import json
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.downloaders import CurlCffiDownloader
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import ZhihuParser
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import request as zhihu_http


def test_zhihu_link_does_not_swallow_following_punctuation():
    patterns = dict(ZhihuParser._key_patterns)
    cases = {
        "zhuanlan.zhihu.com/p/": "https://zhuanlan.zhihu.com/p/123，正文",
        "/answer/": "https://www.zhihu.com/question/1/answer/2。下一句",
        "www.zhihu.com/question/": "https://www.zhihu.com/question/1？还有",
        "www.zhihu.com/pin/": "https://www.zhihu.com/pin/1！后续",
    }

    for keyword, text in cases.items():
        match = patterns[keyword].search(text)
        assert match is not None
        assert match.group(0).endswith(("123", "2", "1"))
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    case_params,
)

ARTICLE = CASES["zhihu"]["article"]
QUESTION = CASES["zhihu"]["question"]
PIN = CASES["zhihu"]["pin"]
PHOTO_URL = "https://pic1.zhimg.com/photo.jpg"
TIMESTAMP = 1700000000


@pytest.fixture
def zhihu_get(monkeypatch):
    get = Mock(side_effect=AssertionError("Unexpected Zhihu request"))
    monkeypatch.setattr(zhihu_http.requests, "get", get)
    return get


@pytest.mark.asyncio
async def test_article_truncates_card_and_forwards_full_body_in_order(
    make_parser, zhihu_get, downloader, ytdlp_downloader, tmp_path
):
    parser = make_parser(ZhihuParser, card_text_limit=18)
    first = "A paragraph that exceeds the card limit."
    last = "The last paragraph."
    video_url = "https://cdn.example/embedded.mp4"
    attachment_url = "https://cdn.example/attachment.m3u8"
    ytdlp_downloader.download_video_relaxed.return_value = MediaSource.from_path(
        tmp_path / "attachment.mp4"
    )
    article = {
        "title": "Sample article",
        "content": (
            f'<p>{first}</p><div><span><video><source src="{video_url}">'
            f'</video></span></div><img src="   " data-src="{PHOTO_URL}" alt="Diagram" '
            f'data-rawwidth="800" data-rawheight="600"><p>{last}</p>'
        ),
        "videos": [
            {"videoUrl": f"{video_url}?signature=duplicate"},
            {"videoUrl": attachment_url},
        ],
        "author": {"name": "Alice"},
        "createdTime": TIMESTAMP,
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
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == TIMESTAMP
    assert result.text and result.text.startswith(f"{first[:18].rstrip()}…")
    assert last not in result.text
    before, inline_video, ordered_image, after, attachment = result.contents
    assert isinstance(before, TextContent) and before.text == first
    assert isinstance(inline_video, VideoContent)
    assert isinstance(ordered_image, ImageContent)
    assert isinstance(after, TextContent) and after.text == last
    assert isinstance(attachment, VideoContent)
    assert inline_video.format == ""
    assert attachment.url == attachment_url
    assert attachment.format == "mp4"
    assert downloader.download_video.call_args.args == (video_url,)
    assert downloader.download_video.call_args.kwargs["impersonate"] == "safari_ios"
    assert ytdlp_downloader.download_video_relaxed.call_args.args == (attachment_url,)

    forwarded, embedded_group, attachment_group = result.send_groups
    assert result.card_truncated is True
    assert forwarded.forward is True
    before, image, after = forwarded.contents
    assert isinstance(before, TextContent) and first in before.text
    assert isinstance(image, ImageContent)
    assert image is ordered_image
    assert image.alt == "Diagram"
    assert image.dimensions == (800, 600)
    assert isinstance(after, TextContent) and after.text == last
    assert embedded_group.contents == [inline_video]
    assert attachment_group.contents == [attachment]
    assert downloader.download_img.call_args.args == (PHOTO_URL,)
    assert downloader.download_img.call_args.kwargs["impersonate"] == "safari_ios"


@pytest.mark.asyncio
async def test_article_loads_images_independently_of_body_and_image_order(
    make_parser, zhihu_get, monkeypatch
):
    parser = make_parser(ZhihuParser, card_text_limit=0)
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

    get = AsyncMock(side_effect=download)
    parser.downloader = CurlCffiDownloader(parser.cfg)
    monkeypatch.setattr(parser.downloader, "_client", SimpleNamespace(get=get))
    service = ParserService(parser.cfg)
    monkeypatch.setitem(service._parsers, parser.platform.name, parser)
    result = await service.parse_url(ARTICLE.url, platform_name=parser.platform.name)

    assert result.text == "Body"
    first, second = result.img_contents
    get.assert_not_awaited()
    async with asyncio.timeout(3), aclosing(service.load_media(result)) as updates:
        ready = await anext(updates)
        assert ready.source is second.source
        assert ready.path is not None and ready.path.read_bytes() == b"image"
        release_first.set()
        failed = await anext(updates)
        assert failed.source is first.source
        assert isinstance(failed.error, FileNotFoundError)
        assert [update async for update in updates] == []
    assert result.img_contents == [first, second]
    assert result.text == "Body"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("zhihu", "article", "answer"))
async def test_post_falls_back_to_json_api(case: Case, make_parser, zhihu_get):
    parser = make_parser(ZhihuParser, card_text_limit=0)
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
    assert result.text == "Body from the API"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == TIMESTAMP
    assert zhihu_get.call_args.args[0].split("?")[0] == endpoint


@pytest.mark.asyncio
async def test_question_refetches_first_ranked_answer_when_truncated(
    make_parser, zhihu_get
):
    parser = make_parser(ZhihuParser)
    question = {"title": "Question title", "detail": "<p>Question details</p>"}
    embedded_answer = {
        "content": "<p>Truncated answer</p>",
        "contentNeedTruncated": True,
    }
    full_answer = {"content": "<p>Complete answer</p>", "author": {"name": "Bob"}}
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
    assert result.text == "Question details"
    assert result.author and result.author.name == "Bob"
    assert any("Complete answer" in item.text for item in result.text_contents)
    assert [call.args[0] for call in zhihu_get.call_args_list] == [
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
    assert len(result.img_contents) == 1
    assert downloader.download_img.call_args.args == (PHOTO_URL,)
    assert zhihu_get.call_args.args[0].split("?")[0] == endpoint
