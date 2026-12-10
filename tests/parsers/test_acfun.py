"""Test AcFun videos and community posts."""

import asyncio
import json
import socket
import subprocess
from shutil import which
from unittest.mock import call
from urllib.parse import urlsplit

import pytest
from aiohttp import web

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader
from data.plugins.astrbot_plugin_parser.core.exception import (
    ParseException,
    SizeLimitException,
)
from data.plugins.astrbot_plugin_parser.core.models import MediaSource, SearchResult
from data.plugins.astrbot_plugin_parser.core.parsers.acfun import AcfunParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls

MOMENT = CASES["acfun"]["moment"]


@pytest.mark.asyncio
async def test_search_maps_video_results_and_uses_acfun_pagination(
    make_parser, http, response
):
    parser = make_parser(AcfunParser)
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "result": 0,
            "totalNum": 2,
            "videoList": [
                {
                    "videoId": "25663087",
                    "contentId": "30405460",
                    "id": "30405460",
                    "title": "Python tutorial",
                    "userName": "Example creator",
                    "playDuration": "36:41",
                    "viewCount": 5588,
                    "viewCountInfo": "5588次播放",
                    "coverUrl": "https://cdn.example/cover.jpg",
                },
                {"title": "Missing video ID"},
                {
                    "videoId": "12345678",
                    "contentId": "22334455",
                    "title": "Second result",
                },
            ],
        }
    )

    (item,) = await parser.search("python", page=2, count=1)

    assert parser.supports_search
    assert item.platform == "acfun"
    assert item.item_id == "30405460"
    assert item.title == "Python tutorial"
    assert item.url == "https://www.acfun.cn/v/ac30405460"
    assert item.subtitle == "Example creator \u00b7 36:41 \u00b7 5588\u6b21\u64ad\u653e"
    assert item.thumbnail == "https://cdn.example/cover.jpg"
    assert item.author == "Example creator"
    assert item.duration == "36:41"
    assert item.play_count == 5588
    assert http.get.call_args.args == (
        "https://www.acfun.cn/rest/pc-direct/search/video",
    )
    assert http.get.call_args.kwargs["params"] == {
        "keyword": "python",
        "pCursor": 2,
    }


@pytest.mark.asyncio
async def test_search_rejects_unsuccessful_acfun_response(make_parser, http, response):
    parser = make_parser(AcfunParser)
    http.get.side_effect = None
    http.get.return_value = response({"result": 1, "videoList": []})

    with pytest.raises(ParseException, match="AcFun video search failed"):
        await parser.search("python")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"result": 0},
        {"result": 0, "videoList": None},
        {"result": 0, "videoList": {}},
    ],
)
async def test_search_rejects_malformed_video_list(
    payload, make_parser, http, response
):
    parser = make_parser(AcfunParser)
    http.get.side_effect = None
    http.get.return_value = response(payload)

    with pytest.raises(ParseException, match="invalid response"):
        await parser.search("python")


@pytest.mark.asyncio
async def test_search_accepts_empty_video_list(make_parser, http, response):
    parser = make_parser(AcfunParser)
    http.get.side_effect = None
    http.get.return_value = response({"result": 0, "videoList": []})

    assert await parser.search("python") == []


def test_search_thumbnail_uses_parser_downloader(make_parser):
    parser = make_parser(AcfunParser)
    result = SearchResult(
        platform="acfun",
        item_id="30405460",
        title="Python tutorial",
        url="https://www.acfun.cn/v/ac30405460",
        thumbnail="https://cdn.example/cover.jpg",
    )

    image = parser.search_thumbnail(result)

    assert image is not None
    assert download_calls(parser.downloader, ".jpg") == [
        call(result.thumbnail, default_suffix=".jpg")
    ]


@pytest.mark.asyncio
async def test_moment_extracts_text_and_uses_each_image_once(
    make_parser, http, response, downloader
):
    parser = make_parser(AcfunParser)
    image = "https://cdn.example/photo.jpg"
    http.get.side_effect = [
        response(
            {
                "moment": {
                    "text": "Community post",
                    "user": {"name": "Alice"},
                    "imgs": [{"expandedUrl": image}, {"originUrl": image}],
                }
            }
        )
    ]

    result = await parser.parse(*parser.search_url(MOMENT.url))

    assert result.url == MOMENT.url
    assert result.text == "Community post"
    assert result.author and result.author.name == "Alice"
    assert len(result.img_contents) == 1
    assert result.send_groups == []
    assert http.get.call_args.kwargs["params"] == {
        "momentId": urlsplit(MOMENT.url).path.rstrip("/").rsplit("/", 1)[-1]
    }
    assert download_calls(downloader, ".jpg")[-1].args == (image,)


@pytest.mark.asyncio
async def test_moment_rejects_deleted_post(make_parser, http, response):
    parser = make_parser(AcfunParser)
    http.get.side_effect = [response({})]

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(MOMENT.url))


@pytest.mark.asyncio
async def test_video_extracts_playlist_and_separates_preview_card(
    make_parser, http, response, tmp_path, ytdlp_downloader
):
    parser = make_parser(AcfunParser)
    playlist = "https://cdn.example/playlist.m3u8"
    metadata = {
        "title": "Sample video",
        "description": "Video description",
        "user": {"name": "Alice"},
        "currentVideoInfo": {
            "ksPlayJson": json.dumps(
                {
                    "adaptationSet": [
                        {
                            "representation": [
                                {"url": playlist, "width": 1280, "height": 720}
                            ]
                        }
                    ]
                }
            )
        },
    }
    # Ajaxpipe embeds the JSON in an escaped script fragment.
    script_data = json.dumps(json.dumps(metadata))[1:-1]
    http.get.side_effect = [
        response(html=f"<script>window.videoInfo = {script_data}</script>")
    ]
    case = CASES["acfun"]["video"]
    acid = int(urlsplit(case.url).path.rstrip("/").rsplit("/ac", 1)[-1])
    destination = tmp_path / f"ac{acid}.mp4"

    async def load_video():
        return destination

    download = ytdlp_downloader.download_hls_video
    download.return_value = MediaSource.from_url(playlist, load_video)
    result = await parser.parse(*parser.search_url(case.url))

    (video,) = result.video_contents
    assert video.url == playlist
    assert video.dimensions == (1280, 720)
    assert await video.source.get_path() == destination
    download.assert_called_once_with(
        playlist,
        video_name=f"acfun_{acid}_remuxed.mp4",
        legacy_cache_name=f"acfun_{acid}.mp4",
    )
    assert result.title == "Sample video"
    assert result.text == "Video description"
    assert result.author and result.author.name == "Alice"
    assert result.contents == [video]
    assert result.send_groups == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fresh", "legacy-cache", "over-limit"])
@pytest.mark.skipif(
    not which("ffmpeg") or not which("ffprobe"), reason="Requires FFmpeg"
)
async def test_video_packages_transport_stream_as_mp4(
    mode, make_parser_config, tmp_path
):
    config = make_parser_config("acfun")
    headers = {"referer": "https://www.acfun.cn/", "cookie": "example=test"}
    downloader = YtDlpDownloader(config, headers=headers)
    legacy_cache_name = "acfun_39477926.mp4"
    video_name = "acfun_39477926_remuxed.mp4"
    cached = mode == "legacy-cache"
    transport_stream = tmp_path / (legacy_cache_name if cached else "sample.ts")
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=32x32",
            "-f",
            "lavfi",
            "-i",
            "sine",
            "-t",
            "1",
            "-c:v",
            "mpeg2video",
            "-c:a",
            "mp2",
            "-f",
            "mpegts",
            str(transport_stream),
        ],
        check=True,
    )

    segment_requests = []

    async def manifest(request):
        assert request.headers["Referer"] == headers["referer"]
        assert request.cookies.get("example") == "test"
        return web.Response(
            text="#EXTM3U\n#EXT-X-TARGETDURATION:1\n"
            "#EXTINF:1,\nsegment0.ts\n#EXTINF:1,\nsegment1.ts\n#EXT-X-ENDLIST\n"
        )

    async def segment(request):
        assert request.headers["Referer"] == headers["referer"]
        assert request.cookies.get("example") == "test"
        segment_requests.append(request.path)
        return web.FileResponse(transport_stream)

    app = web.Application()
    app.router.add_get("/playlist.m3u8", manifest)
    app.router.add_get("/segment{index}.ts", segment)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            await web.SockSite(runner, listener).start()
            playlist = f"http://127.0.0.1:{port}/playlist.m3u8"
            source = downloader.download_hls_video(
                playlist, video_name=video_name, legacy_cache_name=legacy_cache_name
            )
            assert source.url == playlist
            if mode == "over-limit":
                config.max_size = transport_stream.stat().st_size + 1
                with pytest.raises(SizeLimitException):
                    await source.get_path()
                assert list(tmp_path.iterdir()) == [transport_stream]
                return
            result = await source.get_path()
    finally:
        await runner.cleanup()

    probe = await asyncio.to_thread(
        subprocess.run,
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=format_name:stream=codec_name,profile",
            "-of",
            "json",
            str(result),
        ],
        capture_output=True,
        check=True,
    )
    media = json.loads(probe.stdout)
    assert "mp4" in media["format"]["format_name"].split(",")
    assert media["streams"][0]["codec_name"] == "mpeg2video"
    assert (media["streams"][1]["codec_name"], media["streams"][1]["profile"]) == (
        "aac",
        "LC",
    )
    assert result != transport_stream
    assert (
        await downloader.download_hls_video(playlist, video_name=video_name) == result
    )
    assert sorted(segment_requests) == (
        [] if cached else ["/segment0.ts", "/segment1.ts"]
    )
