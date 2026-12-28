"""Exercise yt-dlp metadata extraction, media downloads, and HLS remuxing."""

import asyncio
import json
import socket
import subprocess
from pathlib import Path
from shutil import which
from unittest.mock import MagicMock

import pytest
from aiohttp import web

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader, ytdlp
from data.plugins.astrbot_plugin_parser.core.downloaders.ytdlp import (
    YtDlpVideoInfo,
    _as_duration,
)
from data.plugins.astrbot_plugin_parser.core.exception import SizeLimitException
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.parametrize("value", ["60", "60.5", 60, 60.5])
def test_ytdlp_normalizes_numeric_string_duration(value):
    assert _as_duration(value) == float(value)


@pytest.mark.parametrize("value", [True, False, "", "unknown", "-1", float("inf")])
def test_ytdlp_rejects_invalid_duration(value):
    assert _as_duration(value) is None


@pytest.mark.asyncio
async def test_ytdlp_accepts_missing_optional_metadata(monkeypatch, make_parser_config):
    raw = {
        "title": None,
        "channel": None,
        "uploader": None,
        "duration": None,
        "timestamp": float("nan"),
        "thumbnail": None,
        "description": None,
        "channel_id": None,
        "view_count": "N/A",
    }
    extractor = MagicMock()
    extractor.__enter__.return_value.extract_info.return_value = raw
    monkeypatch.setattr(ytdlp.yt_dlp, "YoutubeDL", lambda _opts: extractor)
    downloader = YtDlpDownloader(make_parser_config("youtube"))

    info = await downloader.extract_info(CASES["youtube"]["video"].url)

    assert info.title == ""
    assert info.channel == ""
    assert info.uploader == ""
    assert info.duration is None
    assert info.timestamp is None
    assert info.thumbnail == ""
    assert info.description == ""
    assert info.channel_id == ""
    assert info.view_count is None


@pytest.mark.asyncio
async def test_ytdlp_download_tolerates_unknown_duration(
    monkeypatch, make_parser_config
):
    downloader = YtDlpDownloader(make_parser_config("youtube"))
    url = "https://example.invalid/video"
    downloader.info_cache[url, "best", False] = YtDlpVideoInfo(title="Sample")

    def client(options):
        def write_video(urls):
            Path(options["outtmpl"].replace("%(ext)s", "mp4")).write_bytes(b"clip")
            return 0

        manager = MagicMock()
        manager.__enter__.return_value.download.side_effect = write_video
        return manager

    monkeypatch.setattr(downloader, "client", client)
    source = downloader.download(url)
    path = await source.get_path()

    assert path.read_bytes() == b"clip"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["single", "merged", "fragmented", "unavailable"])
async def test_ytdlp_retains_only_complete_media_url(
    mode, monkeypatch, make_parser_config
):
    direct_url = "https://cdn.example/video.mp4"
    raw = {
        "title": "Sample video",
        "channel": "Sample channel",
        "uploader": "alice",
        "duration": 35,
        "timestamp": 1700000000,
        "thumbnail": "https://cdn.example/cover.jpg",
        "description": "",
        "channel_id": "UCsample",
        "url": None if mode == "unavailable" else direct_url,
        "filesize": 123456,
        "like_count": 0,
        "view_count": "12000",
        "tags": ["Travel", "Nature"],
        "save_count": "123",
        "repost_count": None,
        "chapters": [
            {"title": "Intro", "start_time": 0, "end_time": 12},
            {"title": "Main", "start_time": 12},
            {"title": "Invalid", "start_time": float("nan")},
        ],
    }
    if mode == "merged":
        raw["requested_formats"] = [
            {"url": direct_url, "acodec": "none"},
            {"url": "https://cdn.example/audio.m4a", "vcodec": "none"},
        ]
    if mode == "fragmented":
        raw["protocol"] = "http_dash_segments"
    extractor = MagicMock()
    extractor.__enter__.return_value.extract_info.return_value = raw
    monkeypatch.setattr(ytdlp.yt_dlp, "YoutubeDL", lambda _opts: extractor)
    downloader = YtDlpDownloader(make_parser_config("youtube"))
    url = CASES["youtube"]["video"].url
    info = await downloader.extract_info(url)
    raw["url"] = f"{direct_url}?signature=fresh"
    refreshed = await downloader.extract_info(url)

    assert info.url == (direct_url if mode == "single" else "")
    assert info.size == (123456 if mode == "single" else 0)
    assert (info.like_count, info.save_count, info.repost_count) == (0, 123, None)
    assert info.view_count == 12000
    assert info.tags == ("Travel", "Nature")
    assert [
        (chapter.title, chapter.start, chapter.end) for chapter in info.chapters
    ] == [
        ("Intro", 0, 12),
        ("Main", 12, None),
    ]
    if mode == "single":
        assert refreshed.url == f"{direct_url}?signature=fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["download", "download_video_relaxed"])
async def test_ytdlp_uses_backup_when_first_file_exceeds_limit(
    method, monkeypatch, make_parser_config, tmp_path
):
    primary = "https://example.invalid/primary"
    backup = "https://example.invalid/backup"
    attempts = []

    def client(options):
        def write_video(urls):
            (url,) = urls
            attempts.append(url)
            path = Path(options["outtmpl"].replace("%(ext)s", "mp4"))
            path.write_bytes(b"oversized" if url == primary else b"clip")
            return 0

        manager = MagicMock()
        manager.__enter__.return_value.download.side_effect = write_video
        return manager

    config = make_parser_config("youtube")
    config.max_size = 4
    downloader = YtDlpDownloader(config)
    monkeypatch.setattr(downloader, "client", client)
    info = YtDlpVideoInfo(
        title="Sample video",
        channel="Sample channel",
        uploader="alice",
        duration=1,
        timestamp=0,
        thumbnail="",
        description="",
        channel_id="sample",
    )
    for url in (primary, backup):
        downloader.info_cache[url, "best", False] = info

    source = getattr(downloader, method)(primary, backup_urls=(backup,))
    assert attempts == []
    path = await source.get_path()
    assert path.read_bytes() == b"clip"
    assert attempts == [primary, backup]
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fresh", "legacy-cache", "over-limit", "backup"])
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
                playlist.replace("/playlist.m3u8", "/missing.m3u8")
                if mode == "backup"
                else playlist,
                video_name=video_name,
                legacy_cache_name=legacy_cache_name,
                backup_urls=(playlist,) if mode == "backup" else (),
            )
            assert source.url.endswith(
                "/missing.m3u8" if mode == "backup" else "/playlist.m3u8"
            )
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
