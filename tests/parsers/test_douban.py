"""Exercise public Douban previews without contacting Douban."""

import json
from unittest.mock import call

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import ImageContent, TextContent
from data.plugins.astrbot_plugin_parser.core.parsers import DoubanParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_movie_keeps_canonical_url_and_orders_summary_before_cover(
    make_parser, http, response, body_response, downloader
):
    parser = make_parser(DoubanParser)
    url = CASES["douban"]["movie"].url
    cover = "https://img.doubanio.com/cover.jpg"
    http.get.side_effect = [
        response(status=302, headers={"Location": url}),
        body_response(
            '<h1>Sample movie</h1><div id="info">'
            '<a rel="v:directedBy">Sample director</a><br>2024</div>'
            '<span class="rating_num">8.5</span>'
            '<div id="link-report"><span class="all">Full synopsis</span></div>'
            f'<div id="mainpic"><img src="{cover}"></div>'
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample movie"
    assert result.author is not None and result.author.name == "Sample director"
    assert result.text.splitlines() == [
        "Sample director",
        "2024",
        "豆瓣评分 8.5",
        "",
        "Full synopsis",
    ]
    (image,) = result.contents
    assert isinstance(image, ImageContent)
    (group,) = result.send_groups
    caption, attachment = group.contents
    assert isinstance(caption, TextContent) and caption.text.endswith("Full synopsis")
    assert attachment is image
    assert download_calls(downloader, ".jpg") == [
        call(cover, headers={"Referer": url}, default_suffix=".jpg")
    ]
    assert all(
        call.kwargs["allow_redirects"] is False for call in http.get.call_args_list
    )


@pytest.mark.asyncio
async def test_mobile_book_uses_description_and_skips_untrusted_cover(
    make_parser, http, body_response, downloader
):
    parser = make_parser(DoubanParser)
    url = CASES["douban"]["book"].url
    http.get.side_effect = [
        body_response(
            '<h1 class="sub-title">Sample book</h1><div class="sub-info">'
            '<p class="sub-original-title">Original title</p>'
            '<p class="sub-meta">Sample publisher</p></div>'
            '<meta itemprop="ratingValue" content="0.0">'
            '<meta property="og:description" content="Book synopsis">'
            '<meta property="og:image" content="https://example.invalid/cover.jpg">'
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample book"
    assert result.author is None
    assert result.text.splitlines() == [
        "Original title",
        "Sample publisher",
        "Book synopsis",
    ]
    assert not result.contents
    assert not result.send_groups
    assert not download_calls(downloader, ".jpg")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("https://sec.douban.com/verify", VerificationRequiredError),
        ("/movie/subject/123456/", ContentUnavailableError),
        ("https://example.invalid/movie/subject/1292052/", ContentUnavailableError),
    ],
)
async def test_subject_redirect_must_stay_on_same_item(
    make_parser, http, response, body_response, location, expected
):
    parser = make_parser(DoubanParser)
    url = CASES["douban"]["movie"].url
    http.get.side_effect = [
        response(status=302, headers={"Location": location}),
        body_response('<h1>Different page</h1><div id="info">Details</div>'),
    ]

    with pytest.raises(expected):
        await parser.parse(*parser.search_url(url))

    assert http.get.call_count == (1 if "example.invalid" in location else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample", "topic_id", "layout", "expected_types"),
    [
        ("desktop_group_topic", "490753319", "horizontal", [TextContent, ImageContent]),
        (
            "mobile_group_topic",
            "472573751",
            "vertical",
            [TextContent, ImageContent, TextContent],
        ),
    ],
)
async def test_group_topic_preserves_body_photo_order(
    make_parser,
    http,
    body_response,
    downloader,
    sample,
    topic_id,
    layout,
    expected_types,
):
    parser = make_parser(DoubanParser)
    url = CASES["douban"][sample].url
    share_url = f"https://www.douban.com/group/topic/{topic_id}/?_spm_id=sample"
    image = "https://img.doubanio.com/post.jpg"
    external = "https://example.invalid/post.jpg"
    html = "<p>First paragraph</p>"
    if layout == "vertical":
        html += f'<img data-src="{image}"><p>After the photo</p>'
    html += f'<img src="{external}">'
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "id": topic_id,
                    "title": "Sample topic",
                    "author": {"name": "Sample author"},
                    "url": share_url,
                    "content": html,
                    "image_layout": layout,
                    "create_time": "2026-06-14 10:48:29",
                    "photos": [{"image": {"large": {"url": image}}}],
                }
            )
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == share_url
    assert result.title == "Sample topic"
    assert result.author and result.author.name == "Sample author"
    assert result.timestamp == 1781405309
    assert [type(item) for item in result.contents] == expected_types
    assert result.text.splitlines()[0] == "First paragraph"
    (group,) = result.send_groups
    header = group.contents[0]
    assert isinstance(header, TextContent)
    assert header.text == "豆瓣 @Sample author | Sample topic"
    assert group.contents[1:] == result.contents
    assert download_calls(downloader, ".jpg") == [
        call(image, default_suffix=".jpg", headers={"Referer": share_url})
    ]


@pytest.mark.asyncio
async def test_group_topic_rejects_mismatched_api_result(
    make_parser, http, body_response
):
    parser = make_parser(DoubanParser)
    url = CASES["douban"]["desktop_group_topic"].url
    http.get.side_effect = [body_response('{"id":"123","title":"Unrelated topic"}')]

    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(url))
