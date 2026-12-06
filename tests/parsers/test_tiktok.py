"""Test TikTok short links, photo posts, and videos."""

from types import SimpleNamespace
from unittest.mock import call

import pytest

from data.plugins.astrbot_plugin_parser.core.constants import COMMON_HEADER
from data.plugins.astrbot_plugin_parser.core.downloaders.common import (
    generate_file_name,
)
from data.plugins.astrbot_plugin_parser.core.parsers.tiktok import TikTokParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
async def test_short_link_uses_photo_endpoint_after_redirect(
    make_parser, http, response, downloader, ytdlp_downloader
):
    parser = make_parser(TikTokParser)
    short = CASES["tiktok"]["photo_short_link"].url
    post_url = (
        "https://www.tiktok.com/@chillax_66/photo/7508442021644782866"
        "?_r=1&_d=a%2Bb&share_item_id=7508442021644782866"
    )
    photos = ["https://cdn.example/first.jpg", "https://cdn.example/second.jpg"]
    http.get.side_effect = [
        response(status=302, headers={"Location": post_url}),
        response(
            {
                "code": 0,
                "data": {
                    "title": "Photo &amp; post&#x20;",
                    "author": {"nickname": "Alice"},
                    "create_time": 1700000000,
                    "images": photos,
                },
            }
        ),
    ]

    result = await parser.parse(*parser.search_url(short))

    assert http.get.call_args_list == [
        call(short, headers=COMMON_HEADER, allow_redirects=False, proxy=None),
        call("https://www.tikwm.com/api/", params={"url": post_url}),
    ]
    assert result.title == "Photo & post"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.img_contents) == 2
    assert [
        call.kwargs["url"] for call in downloader.download_img.call_args_list
    ] == photos
    ytdlp_downloader.extract_info.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("codec_settings", "selector"),
    [
        ({}, "best[vcodec=h264]/best[vcodec^=avc]/best"),
        (
            {"video_codec_list": ["HEV", "AVC"]},
            "best[vcodec=h265]/best[vcodec^=hev]/best[vcodec^=hvc]/"
            "best[vcodec=h264]/best[vcodec^=avc]/best",
        ),
        ({"video_codec_list": []}, "best[vcodec=h264]/best[vcodec^=avc]/best"),
    ],
    ids=["older-config", "configured-order", "empty-list"],
)
async def test_video_uses_configured_codec_order_for_selection_and_caching(
    make_parser, ytdlp_downloader, codec_settings, selector
):
    parser = make_parser(TikTokParser, **codec_settings)
    url = CASES["tiktok"]["video"].url
    ytdlp_downloader.extract_info.return_value = SimpleNamespace(
        title="Video",
        channel="Alice",
        thumbnail="https://cdn.example/cover.jpg",
        duration=6,
        timestamp=1700000000,
        width=540,
        height=960,
        size=658136,
        url="https://cdn.example/video.mp4",
        webpage_url=url,
    )

    result = await parser.parse(*parser.search_url(url))

    ytdlp_downloader.extract_info.assert_awaited_once_with(
        url, cookiefile=parser.cookiejar.cookie_file, format=selector
    )
    download = ytdlp_downloader.download_video.call_args
    assert download.args == (url,)
    assert download.kwargs["format"] == selector
    assert download.kwargs["video_name"] == (
        f"tiktok-{generate_file_name(f'{url}#{selector}', '.mp4')}"
    )
    assert result.video_contents[0].dimensions == (540, 960)
