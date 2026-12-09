"""Test YouTube media selection."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from msgspec import convert

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader, ytdlp
from data.plugins.astrbot_plugin_parser.core.downloaders.ytdlp import YtDlpVideoInfo
from data.plugins.astrbot_plugin_parser.core.parsers.youtube import (
    YouTubeParser,
    _single_video_url,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("duration", "width", "height", "dimensions"),
    [
        pytest.param(35, 1280, 720, (1280, 720), id="video"),
        pytest.param(35, 1280, None, None, id="missing-height"),
        pytest.param(35, 0, 720, None, id="zero-width"),
        pytest.param(61, 1280, 720, None, id="cover-only"),
    ],
)
async def test_video_uses_cover_only_when_over_duration_limit(
    duration,
    width,
    height,
    dimensions,
    make_parser,
    http,
    response,
    downloader,
    ytdlp_downloader,
):
    parser = make_parser(YouTubeParser)
    cover = "https://cdn.example/cover.jpg"
    direct_url = "https://cdn.example/video.mp4"
    ytdlp_downloader.extract_info.return_value = YtDlpVideoInfo(
        title="Sample video",
        channel="Sample channel",
        uploader="alice",
        duration=duration,
        timestamp=1700000000,
        thumbnail=cover,
        description="",
        channel_id="UCsample",
        width=width,
        height=height,
        url=direct_url,
        size=123456,
    )
    http.post.side_effect = [
        response(
            {
                "metadata": {
                    "channelMetadataRenderer": {
                        "title": "Alice",
                        "description": "Channel description",
                        "avatar": {"thumbnails": []},
                    }
                }
            }
        )
    ]
    url = CASES["youtube"]["video"].url

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Sample video"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert http.post.call_args.kwargs["json"]["browseId"] == "UCsample"
    assert downloader.download_img.call_args.args == (cover,)
    if duration <= 60:
        (video,) = result.video_contents
        assert video.duration == duration
        assert video.dimensions == dimensions
        assert video.title == "Sample video"
        assert video.url == direct_url
        assert video.size == 123456
        assert video.format == "mp4"
        ytdlp_downloader.download_video.assert_called_once()
    else:
        assert len(result.img_contents) == 1
        assert not result.video_contents
        ytdlp_downloader.download_video.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("has_track", [True, False], ids=["track", "no-track"])
async def test_audio_retains_track_metadata_and_reuses_cover(
    scheme, has_track, make_parser, monkeypatch, downloader, ytdlp_downloader
):
    parser = make_parser(YouTubeParser)
    monkeypatch.setattr(parser, "_fetch_author_info", AsyncMock(return_value=None))
    ytdlp_downloader.extract_info.return_value = YtDlpVideoInfo(
        title="Video title",
        channel="Sample channel",
        uploader="alice",
        duration=35,
        timestamp=1700000000,
        thumbnail="https://cdn.example/cover.jpg",
        description="",
        channel_id="UCsample",
        track="Sample track" if has_track else None,
        artists=["Alice", "Bob"] if has_track else None,
        album="Sample album" if has_track else None,
        url="https://cdn.example/media",
        size=123456,
        vcodec="none" if has_track else "avc1",
    )
    url = CASES["youtube"]["video"].url.replace("https://", f"{scheme}://", 1)

    result = await parser.parse(*parser.search_url(f"ym{url}"))

    (audio,) = result.audio_contents
    (image,) = result.img_contents
    assert audio.title == ("Sample track" if has_track else "")
    assert audio.artists == ("Alice, Bob" if has_track else "")
    assert audio.album == ("Sample album" if has_track else "")
    assert audio.transcript == ""
    assert audio.duration == 35
    assert audio.cover is image.source
    assert audio.url == ("https://cdn.example/media" if has_track else "")
    assert audio.size == (123456 if has_track else 0)
    assert audio.format == "flac"
    downloader.download_img.assert_called_once()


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
    if mode == "single":
        assert refreshed.url == f"{direct_url}?signature=fresh"


def test_ytdlp_info_accepts_float_duration_and_missing_timestamp():
    info = convert(
        {
            "title": "Live",
            "duration": 12.5,
            "timestamp": None,
        },
        YtDlpVideoInfo,
    )

    assert info.duration == 12.5
    assert info.timestamp is None
    assert info.channel == ""
    assert info.channel_id == ""


@pytest.mark.asyncio
async def test_author_lookup_failure_falls_back_to_channel_name(make_parser, http):
    parser = make_parser(YouTubeParser)
    http.post.side_effect = ClientError("browse API down")

    author = await parser._fetch_author_info("UCx", fallback_name="Channel")

    assert author is not None and author.name == "Channel"


def test_shared_video_drops_playlist_parameter():
    assert (
        _single_video_url("https://youtu.be/abc123?list=PL123")
        == "https://youtu.be/abc123"
    )
    assert (
        _single_video_url("https://www.youtube.com/watch?v=abc123&list=PL123")
        == "https://www.youtube.com/watch?v=abc123"
    )
