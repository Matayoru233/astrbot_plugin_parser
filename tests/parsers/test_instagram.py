"""Test Instagram carousel parsing."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.instagram import InstagramParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


def test_redirect_headers_only_attach_cookie_to_instagram_hosts():
    parser = object.__new__(InstagramParser)
    parser.headers = {"User-Agent": "test"}
    parser.cookiejar = SimpleNamespace(
        get_cookie_header_for_url=lambda url: "sessionid=secret"
    )

    instagram = parser._redirect_headers("https://www.instagram.com/reel/abc/")
    short_domain = parser._redirect_headers("https://www.instagr.am/p/abc/")
    external = parser._redirect_headers("https://evil.example/reel/abc/")

    assert instagram["Cookie"] == "sessionid=secret"
    assert short_domain["Cookie"] == "sessionid=secret"
    assert "Cookie" not in external


@pytest.mark.asyncio
async def test_carousel_keeps_mixed_media_in_source_order(
    make_parser, monkeypatch, http, response, downloader
):
    parser = make_parser(InstagramParser, use_proxy=True)
    proxy = "http://127.0.0.1:7897"
    parser.cfg.network.proxy = proxy
    url = CASES["instagram"]["carousel"].url
    final_url = url.replace("www.instagram.com", "instagram.com")
    page = response()
    page.url = final_url
    http.get.side_effect = [page]
    first = "https://cdn.example/first.jpg"
    first_video = "https://cdn.example/first-clip.mp4"
    second_video = "https://cdn.example/second-clip.mp4"
    last = "https://cdn.example/last.png"
    post_url = final_url.split("?", 1)[0]
    stdout = json.dumps(
        [
            [3, first, {}],
            [3, f"ytdl:{post_url}2.mp4", {"video_url": first_video}],
            [3, f"ytdl:{post_url}3.mp4", {"video_url": second_video}],
            [3, last, {}],
        ]
    ).encode()
    gallery = AsyncMock(
        return_value=SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(stdout, b""))
        )
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", gallery)

    result = await parser.parse(*parser.search_url(url))

    assert result.url == final_url
    assert [type(content) for content in result.contents] == [
        ImageContent,
        VideoContent,
        VideoContent,
        ImageContent,
    ]
    assert [call.args[0] for call in downloader.download_img.call_args_list] == [
        first,
        last,
    ]
    assert [call.args[0] for call in downloader.download_video.call_args_list] == [
        first_video,
        second_video,
    ]
    http.get.assert_called_once_with(
        url, headers=parser.headers, allow_redirects=True, proxy=proxy
    )
    gallery.assert_awaited_once_with(
        sys.executable,
        "-m",
        "gallery_dl",
        "-j",
        "--proxy",
        proxy,
        final_url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True], ids=["single", "split"])
async def test_video_source_preserves_only_complete_direct_url(
    split, make_parser, monkeypatch, http, response, downloader, tmp_path
):
    parser = make_parser(InstagramParser)
    url = CASES["instagram"]["carousel"].url.split("?")[0]
    page = response()
    page.url = url
    http.get.side_effect = [page]
    video_url = "https://cdn.example/clip.mp4"
    audio_url = "https://cdn.example/sound.m4a"
    cover_url = "https://cdn.example/cover.jpg"
    formats = [
        {
            "url": video_url,
            "width": 1280,
            "height": 720,
            "vcodec": "avc1",
            "acodec": "none" if split else "aac",
            "filesize": 123456,
        },
    ]
    if split:
        formats.append({"url": audio_url, "vcodec": "none", "acodec": "aac"})
    info = {
        "title": "Sample video",
        "duration": 12,
        "thumbnail": cover_url,
        "formats": formats,
    }
    monkeypatch.setattr(parser, "_fetch_ytdlp_info", AsyncMock(return_value=info))
    downloader.download_av_and_merge.return_value = MediaSource.from_path(
        tmp_path / "merged.mp4"
    )

    result = await parser.parse(*parser.search_url(url))

    (video,) = result.video_contents
    assert video.title == "Sample video"
    assert video.duration == 12
    assert video.dimensions == (1280, 720)
    assert video.url == ("" if split else video_url)
    assert video.size == (0 if split else 123456)
    assert video.format == "mp4"
    assert downloader.download_img.call_args.args == (cover_url,)
    if split:
        assert downloader.download_av_and_merge.call_args.args == (video_url, audio_url)
    else:
        assert downloader.download_video.call_args.args == (video_url,)
