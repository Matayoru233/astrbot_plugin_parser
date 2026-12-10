"""Test Douyin link matching and media parsing."""

import json
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from aiohttp import ClientError

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import DynamicContent
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import (
    DouyinParser,
    ProbedVideo,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_slides_extract_static_and_animated_images(
    make_parser, http, response, downloader
):
    parser = make_parser(DouyinParser)
    photo = "https://cdn.example/photo.jpg"
    still = "https://cdn.example/still.jpg"
    animation = "https://cdn.example/animation.mp4"
    avatar = "https://cdn.example/avatar.jpg"
    http.get.side_effect = [
        response(
            {
                "aweme_details": [
                    {
                        "desc": "Photo carousel",
                        "create_time": 1700000000,
                        "author": {
                            "nickname": "Alice",
                            "avatar_thumb": {"url_list": [avatar]},
                        },
                        "images": [
                            {
                                "url_list": [photo],
                                "width": 1920,
                                "height": 1080,
                                "alt": "Animated scene",
                                "video": {
                                    "play_addr": {"url_list": [animation]},
                                    "cover": {"url_list": [photo]},
                                    "duration": 2000,
                                },
                            },
                            {"url_list": [still]},
                        ],
                    }
                ]
            }
        )
    ]

    url = CASES["douyin"]["slides"].url
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Photo carousel"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    clip, image = result.contents
    assert isinstance(clip, DynamicContent)
    assert clip.preview is not None
    assert clip.preview.dimensions == (1920, 1080)
    assert clip.preview.alt == "Animated scene"
    assert result.img_contents == [image]
    (group,) = result.send_groups
    assert group.contents == [clip.preview, image, clip]
    assert clip.preview.origin in result.iter_media_sources()
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        photo,
        still,
        avatar,
    ]
    assert download_calls(downloader, ".mp4")[-1].args == (animation,)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 1_000_000], ids=["fallback", "probe-success"])
async def test_video_uses_probe_result_or_play_address(
    size, make_parser, monkeypatch, http, response, downloader
):
    parser = make_parser(DouyinParser)
    case = CASES["douyin"]["video"]
    video_id = urlsplit(case.url).path.rstrip("/").rsplit("/", 1)[-1]
    share_url = f"https://www.iesdouyin.com/share/video/{video_id}/"
    play_address = "https://cdn.example/aweme/playwm/?video_id=sample"
    cover = "https://cdn.example/cover.jpg"
    video = {
        "desc": "Sample video",
        "author": {"nickname": "Alice"},
        "create_time": 1700000000,
        "video": {
            "play_addr": {"url_list": [play_address]},
            "cover": {"url_list": [cover]},
            "duration": 12,
        },
    }
    state = {
        "loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [video]}}}
    }
    http.get.side_effect = [
        response(html=f"<script>window._ROUTER_DATA = {json.dumps(state)}</script>")
    ]
    monkeypatch.setattr(parser, "ensure_ttwid", AsyncMock())
    probed_url = "https://cdn.example/probed.mp4"
    probe = (
        AsyncMock(return_value=ProbedVideo(probed_url, size, {}))
        if size
        else AsyncMock(side_effect=ParseException("Probe unavailable"))
    )
    monkeypatch.setattr(parser, "probe_video_url", probe)

    result = await parser.parse(*parser.search_url(case.url))

    assert http.get.call_args.args == (share_url,)
    probe.assert_awaited_once_with("sample", share_url)
    assert result.title == "Sample video"
    assert result.author and result.author.name == "Alice"
    (content,) = result.video_contents
    assert content.duration == 12
    assert content.size == size
    assert download_calls(downloader, ".mp4")[-1].args == (
        probed_url if size else "https://cdn.example/aweme/play/?video_id=sample",
    )
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)


def test_configured_ttwid_is_reused_for_share_page(make_parser):
    parser = make_parser(
        DouyinParser, cookies="sessionid=test; ttwid=ttwid_from_config"
    )

    assert parser._has_ttwid() is True
    headers = parser._sync_headers_for_url(
        "https://www.iesdouyin.com/share/video/1234567890123456/"
    )
    assert "ttwid=ttwid_from_config" in headers["Cookie"]


@pytest.mark.asyncio
async def test_ensure_ttwid_does_not_block_when_register_fails(make_parser):
    parser = make_parser(DouyinParser)
    parser._session.post.side_effect = ClientError("register endpoint down")

    await parser.ensure_ttwid()

    assert parser._has_ttwid() is False
