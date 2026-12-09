"""Test Kuaishou share link parsing."""

import json
from unittest.mock import call

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.kuaishou import KuaiShouParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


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
                "timestamp": 1700000000123,
                "duration": 125000,
                "userName": "Alice",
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
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.video_contents) == 1
    assert result.video_contents[0].duration == 125
    assert downloader.download_video.call_args.args == (video,)
