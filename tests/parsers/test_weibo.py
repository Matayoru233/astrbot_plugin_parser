"""Test Weibo statuses, reposts, videos, and articles."""

from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ContentUnavailableError
from data.plugins.astrbot_plugin_parser.core.parsers.weibo import WeiBoParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    case_params,
)


@pytest.mark.asyncio
async def test_status_retains_original_post_and_full_size_image(
    make_parser, http, response, downloader
):
    parser = make_parser(WeiBoParser, cookies="SUB=secret")
    case = CASES["weibo"]["status"]
    post_id = urlsplit(case.url).path.rstrip("/").rsplit("/", 1)[-1]
    photo = "https://cdn.example/large.jpg"
    http.get.side_effect = [
        response(
            {
                "ok": 1,
                "data": {
                    "user": {"id": 7, "screen_name": "Alice", "profile_image_url": ""},
                    "bid": post_id,
                    "text": "First line<br />Second <b>line</b>",
                    "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                    "retweeted_status": {
                        "user": {
                            "id": 8,
                            "screen_name": "Bob",
                            "profile_image_url": "",
                        },
                        "bid": "xyz456",
                        "text": "Original post",
                        "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                        "pics": [
                            {
                                "url": "https://cdn.example/thumb.jpg",
                                "large": {"url": photo},
                            }
                        ],
                    },
                },
            },
            headers={"Content-Type": "application/json"},
        )
    ]

    result = await parser.parse(*parser.search_url(case.url))

    requested_id = parse_qs(urlsplit(http.get.call_args.kwargs["url"]).query)["id"][0]
    sent_headers = http.get.call_args.kwargs["headers"]
    assert requested_id == post_id
    assert sent_headers["x-requested-with"] == "XMLHttpRequest"
    assert sent_headers["accept"] == "application/json, text/plain, */*"
    assert "cookie" not in {name.lower() for name in sent_headers}
    assert result.url == f"https://weibo.com/7/{post_id}"
    assert result.text == "First line\nSecond line"
    assert result.author and result.author.name == "Alice"
    assert result.repost and result.repost.text == "Original post"
    assert result.repost.url == "https://weibo.com/8/xyz456"
    assert len(result.repost.img_contents) == 1
    assert downloader.download_img.call_args.args == (photo,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "use_quality_list", [True, False], ids=["highest-quality", "stream-fallback"]
)
async def test_fid_video_selects_stream_and_cover(
    use_quality_list, make_parser, http, response, downloader
):
    parser = make_parser(WeiBoParser)
    cover = "https://cdn.example/cover.jpg"
    high_quality = "https://cdn.example/video-1080p.mp4"
    fallback = "https://cdn.example/video.mp4"
    urls = {
        "1080p": "//cdn.example/video-1080p.mp4",
        "720p": "//cdn.example/video-720p.mp4",
    }
    http.post.side_effect = [
        response(
            {
                "data": {
                    "Component_Play_Playinfo": {
                        "title": "Sample video",
                        "text": "<b>Video description</b>",
                        "cover_image": "//cdn.example/cover.jpg",
                        "urls": urls if use_quality_list else {},
                        "stream_url": fallback,
                        "reward": {"user": {"name": "Alice"}},
                        "real_date": 1700000000,
                    }
                }
            }
        )
    ]
    case = CASES["weibo"]["video"]
    fid = parse_qs(urlsplit(case.url).query)["fid"][0]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.title == "Sample video"
    assert result.text == "Video description"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.video_contents) == 1
    assert http.post.call_args.args == (
        f"https://h5.video.weibo.com/api/component?page=/show/{fid}",
    )
    sent_headers = http.post.call_args.kwargs["headers"]
    assert sent_headers["Referer"] == f"https://h5.video.weibo.com/show/{fid}"
    assert sent_headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert downloader.download_video.call_args.args == (
        high_quality if use_quality_list else fallback,
    )
    assert downloader.download_img.call_args.args == (cover,)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("weibo", "card_article", "web_article"))
async def test_article_preserves_order_of_text_and_images(
    case: Case, make_parser, http, response, downloader
):
    parser = make_parser(WeiBoParser)
    parts = urlsplit(case.url)
    article_id = parse_qs(parts.query).get(
        "id", [parts.path.rstrip("/").rsplit("/", 1)[-1]]
    )[0]
    canonical_url = f"https://card.weibo.com/article/m/show/id/{article_id}"
    first = "https://cdn.example/first.jpg"
    second = "https://cdn.example/second.jpg"
    http.get.side_effect = [
        response(
            {
                "code": "100000",
                "msg": "success",
                "data": {
                    "url": canonical_url,
                    "title": "Sample article",
                    "content": (
                        f'<p>First paragraph</p><img src="{first}">'
                        f'<p>Second paragraph</p><img src="{second}">'
                        "<p>Closing paragraph</p>"
                    ),
                    "userinfo": {"screen_name": "Alice", "profile_image_url": ""},
                    "create_at_unix": 1700000000,
                },
            }
        )
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == canonical_url
    assert result.title == "Sample article"
    assert result.text == "Closing paragraph"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.contents) == 2
    assert [item.text for item in result.graphics_contents] == [
        "First paragraph",
        "Second paragraph",
    ]
    assert http.get.call_args.kwargs["params"] == {"id": article_id}
    assert [call.args[0] for call in downloader.download_img.call_args_list] == [
        first,
        second,
    ]


@pytest.mark.asyncio
async def test_article_reports_unavailable_without_decoding_error_data(
    make_parser, http, response
):
    parser = make_parser(WeiBoParser)
    http.get.side_effect = [
        response({"code": 100002, "msg": "Invalid article ID", "data": {}})
    ]

    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(CASES["weibo"]["web_article"].url))
