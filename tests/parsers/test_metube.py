"""Test MeTube limits and video assembly."""

from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers.metube import MetubeParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [35, 61], ids=["within-limit", "over-limit"])
async def test_youtube_link_respects_duration_limit(
    duration, make_parser, monkeypatch, tmp_path
):
    parser = make_parser(
        MetubeParser,
        metube_url="http://127.0.0.1:8081",
        wait_timeout=600,
        delete_after_fetch=True,
        video_quality="720",
        video_format="mp4",
        video_codec="h264",
    )
    metadata = AsyncMock(
        return_value={"title": "Sample video", "channel": "Alice", "duration": duration}
    )
    destination = tmp_path / "metube.mp4"
    load = AsyncMock(return_value=destination)
    download = Mock(return_value=MediaSource(load))
    monkeypatch.setattr(parser, "_extract_video_meta", metadata)
    monkeypatch.setattr(parser.metube, "download_video", download)
    url = CASES["metube"]["video"].url

    result = await parser.parse(*parser.search_url(url))

    metadata.assert_awaited_once_with(url)
    assert result.title == "Sample video"
    assert result.author and result.author.name == "Alice"
    if duration <= 60:
        (video,) = result.video_contents
        load.assert_not_awaited()
        assert await video.source.get_path() == destination
        assert video.duration == duration
        parts = urlsplit(url)
        video_id = parse_qs(parts.query).get("v", [parts.path.rsplit("/", 1)[-1]])[0]
        download.assert_called_once_with(
            url,
            video_id=video_id,
            canonical_url=f"https://www.youtube.com/watch?v={video_id}",
            file_name=f"{video_id}.mp4",
            quality="720",
            codec="h264",
            format="mp4",
        )
        load.assert_awaited_once_with()
    else:
        assert not result.contents
        assert result.text and "\u8d85\u9650" in result.text
        download.assert_not_called()
