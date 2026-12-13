"""Test public Miyoushe post parsing."""

import json
from unittest.mock import AsyncMock, call

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ContentUnavailableError
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import MiyousheParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_public_post_preserves_inline_images_and_adds_videos(
    make_parser, http, body_response, downloader
):
    url = CASES["miyoushe"]["image_post"].url
    image = "https://upload-bbs.miyoushe.com/inline.jpg"
    video = "https://prod-vod-sign.miyoushe.com/video?auth_key=preview"
    mirror = "https://prod-vod-sign.miyoushe.com/video-hd?auth_key=preview"
    load_image = AsyncMock()
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, load_image
    )
    detail = {
        "post": {
            "post_id": url.rsplit("/", 1)[1],
            "subject": "Example",
            "content": f'<p>Before</p><img src="{image}"><p>After</p>',
            "images": [image, "https://example.invalid/image.jpg"],
            "created_at": 1700000000,
        },
        "user": {"nickname": "Author"},
        "vod_list": [
            {
                "duration": 10500,
                "resolutions": [
                    {"format": "MP4", "url": video},
                    {"format": "MP4", "url": mirror},
                ],
            }
        ],
    }
    http.get.side_effect = [
        body_response(json.dumps({"retcode": 0, "data": {"post": detail}}))
    ]

    parser = make_parser(MiyousheParser)
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Example"
    assert result.text == "Before\nAfter"
    assert result.author and result.author.name == "Author"
    assert result.timestamp == 1700000000
    assert list(map(type, result.contents)) == [
        TextContent,
        ImageContent,
        TextContent,
        VideoContent,
    ]
    assert result.video_contents[0].duration == 10.5
    assert download_calls(downloader, ".jpg") == [
        call(image, headers={"Referer": url}, default_suffix=".jpg")
    ]
    assert download_calls(downloader, ".mp4")[-1].args == (video,)
    assert download_calls(downloader, ".mp4")[-1].kwargs["backup_urls"] == (mirror,)
    assert http.get.call_args.kwargs["params"] == {"post_id": detail["post"]["post_id"]}
    load_image.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403])
async def test_post_preview_survives_optional_comment_request(
    make_parser, http, body_response, status
):
    url = CASES["miyoushe"]["image_post"].url
    post_id = url.rsplit("/", 1)[1]
    post = {"post_id": post_id, "subject": "Example", "content": "Main post"}
    http.get.side_effect = [
        body_response(json.dumps({"retcode": 0, "data": {"post": {"post": post}}}))
    ]
    reply = {
        "reply": {
            "struct_content": '[{"insert":"Example reply"}]',
            "created_at": 1700000000,
        },
        "user": {"nickname": "Reader"},
        "stat": {"like_num": 2},
    }
    comment_response = body_response(
        json.dumps(
            {"retcode": 0, "data": {"list": [reply, reply], "total_reply_num": 2}}
        )
    )
    comment_response.status = status
    http.request.side_effect = [comment_response]
    parser = make_parser(MiyousheParser)
    parser.cfg.rules.max_comments = 1
    result = await parser.parse(*parser.search_url(url))
    assert result.text == "Main post"
    assert [comment.text for comment in result.comments] == (
        ["Example reply"] if status == 200 else []
    )
    assert result.comment_count == (2 if status == 200 else None)


@pytest.mark.asyncio
async def test_rejects_a_response_for_a_different_post(
    make_parser, http, body_response
):
    url = CASES["miyoushe"]["image_post"].url
    http.get.side_effect = [
        body_response(
            '{"retcode":0,"data":{"post":{"post":{"post_id":"1","subject":"Other post"}}}}'
        )
    ]
    parser = make_parser(MiyousheParser)
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(url))


@pytest.mark.asyncio
@pytest.mark.parametrize("region", ["cn_gf01", "cn_qd01"])
async def test_ugc_level_checks_region_and_loads_published_media(
    make_parser, http, body_response, downloader, region
):
    url = CASES["miyoushe"]["ugc_level"].url
    level_id = "28498621183"
    image = "https://ugc-upload.mihoyo.com/pictures/preview.png"
    video = "https://prod-vod-sign.miyoushe.com/video.mp4"
    info = {
        "level_id": level_id,
        "region": region,
        "level_name": "Star Realm",
        "level_intro": "About the level",
        "desc": "About the level",
        "images": [{"url": image}],
        "video_info": {"video_url": video, "video_cover": image},
    }
    http.post.side_effect = [
        body_response(
            json.dumps(
                {
                    "retcode": 0,
                    "data": {
                        "resp_map": {
                            "level_detail": {
                                "data": {"level_detail_response": {"level_info": info}}
                            },
                            "developer_info": {
                                "data": {
                                    "developer_news_response": {
                                        "developer": {
                                            "mys_user_info": {"nickname": "Creator"}
                                        }
                                    }
                                }
                            },
                        }
                    },
                }
            )
        )
    ]
    parser = make_parser(MiyousheParser)
    if region != "cn_gf01":
        with pytest.raises(ContentUnavailableError):
            await parser.parse(*parser.search_url(url))
        return
    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Star Realm" and result.text == "About the level"
    assert result.author and result.author.name == "Creator"
    assert list(map(type, result.contents)) == [ImageContent, VideoContent]
    assert download_calls(downloader, ".mp4")[-1].args == (video,)
    assert http.post.call_args.kwargs["json"]["level_id"] == int(level_id)
