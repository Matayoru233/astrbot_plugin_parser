"""Test Kuaishou share link parsing."""

import json
from unittest.mock import call

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.kuaishou import KuaiShouParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_short_link_resolves_to_video_page(
    make_parser, http, response, downloader
):
    parser = make_parser(KuaiShouParser)
    url = CASES["kuaishou"]["short_link"].url
    redirected = "https://v.m.chenzhongtech.com/fw/long-video/sample"
    video = "https://cdn.example/video.mp4"
    state = {
        "photoEntry": {
            "result": 1,
            "photo": {
                "caption": "Kuaishou video",
                "photoId": "12345",
                "timestamp": 1700000000123,
                "userName": "Alice",
                "duration": 11180,
                "mainMvUrls": [{"cdn": "cdn.example", "url": video}],
            },
        }
    }
    http.get.side_effect = [
        response(status=302, headers={"Location": redirected}),
        response(html=f"<script>window.INIT_STATE = {json.dumps(state)}</script>"),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert http.get.call_args_list == [
        call(url, headers=parser.ios_headers, allow_redirects=False, proxy=None),
        call(
            "https://v.m.chenzhongtech.com/fw/photo/sample", headers=parser.ios_headers
        ),
    ]
    assert result.title == "Kuaishou video"
    assert result.url == "https://m.gifshow.com/fw/photo/12345"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    (item,) = result.video_contents
    assert item.duration == 11.18
    assert download_calls(downloader, ".mp4")[-1].args == (video,)


@pytest.mark.asyncio
@pytest.mark.parametrize("sample", ["gifshow_photo", "mobile_photo"])
async def test_mobile_aliases_return_the_same_gallery_url(
    make_parser, http, response, downloader, sample
):
    parser = make_parser(KuaiShouParser)
    url = CASES["kuaishou"][sample].url
    state = {
        "photoEntry": {
            "result": 1,
            "photo": {
                "caption": "Photo album",
                "photoId": "12345",
                "timestamp": 1700000000123,
                "duration": None,
                "mainMvUrls": None,
                "ext_params": {
                    "atlas": {
                        "cdnList": [{"cdn": "cdn.example"}],
                        "list": ["album.jpg"],
                        "size": [{"width": 1280, "height": 720}],
                    }
                },
            },
        }
    }
    http.get.side_effect = [
        response(),
        response(
            html=f"<script>window.INIT_STATE = {json.dumps(state, indent=2)};\n</script>"
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == "https://m.gifshow.com/fw/photo/12345"
    (image,) = result.img_contents
    assert image.dimensions == (1280, 720)
    assert download_calls(downloader, ".jpg") == [
        call("https://cdn.example/album.jpg", default_suffix=".jpg")
    ]
