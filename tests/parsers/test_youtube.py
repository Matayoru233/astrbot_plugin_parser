"""Test YouTube media selection."""

from unittest.mock import MagicMock

import pytest

from data.plugins.astrbot_plugin_parser.core.downloaders import YtDlpDownloader, ytdlp
from data.plugins.astrbot_plugin_parser.core.downloaders.ytdlp import YtDlpVideoInfo
from data.plugins.astrbot_plugin_parser.core.parsers.youtube import YouTubeParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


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
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    if duration <= 60:
        (video,) = result.video_contents
        assert video.duration == duration
        assert video.dimensions == dimensions
        assert video.title == "Sample video"
        assert video.url == direct_url
        assert video.size == 123456
        assert video.format == "mp4"
        ytdlp_downloader.download.assert_called_once()
    else:
        assert len(result.img_contents) == 1
        assert not result.video_contents
        ytdlp_downloader.download.assert_not_called()


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_previous_audio_prefix_routes_the_url_as_video(scheme):
    url = f"{scheme}://youtu.be/EKkzbbLYPuI"
    regular_keyword, regular_match = YouTubeParser.search_url(url)
    keyword, match = YouTubeParser.search_url(f"ym{url}")
    assert keyword == regular_keyword
    assert match.group(0) == regular_match.group(0)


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
