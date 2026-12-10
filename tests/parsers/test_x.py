"""Test X status parsing."""

from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.x import XParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    Case,
    case_params,
    download_calls,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("x", "status", "legacy_mobile_status"))
async def test_status_extracts_video_and_cover(
    case: Case, make_parser, http, response, downloader
):
    parser = make_parser(XParser)
    url = urlsplit(case.url)._replace(query="", fragment="").geturl()
    cover = "https://cdn.example/cover.jpg"
    video = "https://cdn.example/video.mp4"
    http.post.side_effect = [
        response(
            {
                "status": "ok",
                "data": (
                    f'<h3>Example status</h3><img src="{cover}">'
                    f'<a class="tw-button-dl" href="{video}">\u4e0b\u8f7d MP4</a>'
                ),
            }
        )
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == url
    assert (result.platform.name, result.platform.display_name) == ("x", "X")
    assert result.title == "Example status"
    assert len(result.video_contents) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    assert download_calls(downloader, ".mp4")[-1].args == (video,)
    assert http.post.call_args.kwargs["data"]["q"] == url
