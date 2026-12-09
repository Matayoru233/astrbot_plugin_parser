"""Test QQ Zone public share parsing."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.parsers.qzone import QZoneParser
from data.plugins.astrbot_plugin_parser.core.parsers.qzone.media import (
    upgrade_post_media,
)
from data.plugins.astrbot_plugin_parser.core.parsers.qzone.share_page import (
    QZoneImageRef,
    QZonePost,
    extract_post,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES

SHARE_URL = CASES["qzone"]["public_share"].url


def test_share_page_extracts_images_and_video_from_frontpage():
    photo = "https://cdn.example/original.jpg"
    video = "https://cdn.example/video.mp4"
    cover = "https://cdn.example/cover.jpg"
    payload = {
        "data": {
            "cell_pic": {
                "picdata": [
                    {
                        "videoflag": 1,
                        "videodata": {
                            "videourl": video,
                            "videotime": 12000,
                            "coverurl": [{"url": cover}],
                        },
                    },
                    {"picrawurl": photo},
                ],
            },
        },
    }
    html = f"""
        <script>var FrontPage = {{data: {json.dumps(payload)}}};</script>
        <div class="feed" data-hook="info-detail">
            <div class="feed-bd">
                <div class="txt">Public update</div>
                <img data-hook="viewPic" data-params="index=0" src="{cover}">
            </div>
        </div>
    """

    post = extract_post(html, SHARE_URL)

    assert post.text == "Public update"
    assert post.image_urls == [photo]
    assert post.video_url == video
    assert post.video_cover_url == cover
    assert post.video_duration == 12


@pytest.mark.asyncio
@pytest.mark.parametrize("has_onebot", [False, True])
async def test_public_post_extracts_text_and_photo(
    has_onebot, make_parser, http, response, downloader
):
    parser = make_parser(QZoneParser)
    photo = "https://cdn.example/photo.jpg"
    original = "https://example.qpic.cn/original.jpg"
    cookies = "uin=o12345; p_skey=onebot-key"
    get_cookies = AsyncMock(return_value={"cookies": cookies})
    platform = Mock()
    platform.meta.return_value.name = "aiocqhttp"
    platform.get_client.return_value.get_cookies = get_cookies
    parser.cfg.context = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[platform] if has_onebot else []
        )
    )
    responses = [
        response(
            html=f"""
            <div class="feed" data-hook="info-detail" data-params="abc__1700000000">
                <div class="feed-hd"><span class="username">Alice</span></div>
                <div class="feed-bd">
                    <div class="txt">Public update</div>
                    <img data-hook="viewPic" src="{photo}">
                </div>
            </div>
            """
        )
    ]
    if has_onebot:
        responses.append(
            response(
                html=json.dumps(
                    {
                        "data": {
                            "feeds": [
                                {
                                    "time": 1700000000,
                                    "photos": [{"raw": original}],
                                }
                            ]
                        }
                    }
                )
            )
        )
    http.get.side_effect = responses

    result = await parser.parse(*parser.search_url(SHARE_URL))

    assert result.url == SHARE_URL
    assert result.author and result.author.name == "Alice"
    assert result.text == "Public update"
    assert result.timestamp == 1700000000
    assert len(result.img_contents) == 1
    assert result.send_groups[0].contents == result.img_contents
    assert downloader.download_img.call_args.args == (
        (original if has_onebot else photo),
    )
    if has_onebot:
        get_cookies.assert_awaited_once_with(domain="user.qzone.qq.com")
        assert http.get.call_args.kwargs["headers"]["Cookie"] == cookies
    else:
        get_cookies.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_page_without_public_post_raises_parse_error(
    make_parser, http, response
):
    parser = make_parser(QZoneParser)
    http.get.side_effect = [response(html="<html><title>Unavailable</title></html>")]

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(SHARE_URL))


@pytest.mark.asyncio
async def test_media_detail_timeout_falls_back_to_preview():
    post = QZonePost(
        author_name="Alice",
        avatar_url=None,
        text="",
        link_urls=[],
        timestamp=1,
        image_urls=["https://cdn.example/preview.jpg"],
        video_url=None,
        video_cover_url=None,
        image_refs=[
            QZoneImageRef(
                index="0",
                url="https://cdn.example/preview.jpg",
                fallback_url="https://cdn.example/preview.jpg",
                topic_id="topic",
                pic_key="key",
            )
        ],
    )

    async def slow_detail(**kwargs):
        await asyncio.sleep(1)
        return None

    api = SimpleNamespace(
        available=True,
        load_onebot_cookies=AsyncMock(),
        get_photo_feed=AsyncMock(side_effect=RuntimeError("feed down")),
        get_media_detail=AsyncMock(side_effect=slow_detail),
    )

    upgraded = await upgrade_post_media(
        post,
        "https://h5.qzone.qq.com/ugc/share/?res_uin=123&cellid=1",
        api,
        context=None,
        timeout=1,
        media_timeout=0.01,
    )

    assert upgraded.image_urls == ["https://cdn.example/preview.jpg"]
