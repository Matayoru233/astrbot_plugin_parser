"""Test X status parsing."""

from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.x import XParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    Case,
    case_params,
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
    assert downloader.download_img.call_args.args == (cover,)
    assert downloader.download_video.call_args.args == (video,)
    assert http.post.call_args.kwargs["data"]["q"] == url


def test_xdown_headers_never_include_user_cookie(make_parser):
    parser = make_parser(XParser, cookies="auth_token=secret")

    assert "cookie" not in {name.lower() for name in parser.headers}
    assert parser.cookiejar.domain == "x.com"


@pytest.mark.asyncio
async def test_media_only_status_generates_placeholder_text(
    make_parser, downloader, monkeypatch
):
    """纯图推文没有正文时要自己描述。

    这里曾经调用已移除的基类方法 card_text_or_placeholder，
    纯媒体推文一解析就抛 AttributeError。
    """
    from unittest.mock import AsyncMock

    parser = make_parser(XParser)
    monkeypatch.setattr(parser, "_translate", AsyncMock(return_value=None))
    data = {
        "text": "",
        "user_name": "Example",
        "user_screen_name": "example",
        "media_extended": [
            {"type": "image", "url": "https://cdn.example/1.jpg"},
            {"type": "image", "url": "https://cdn.example/2.jpg"},
        ],
    }

    result = await parser._build_from_vx(data, "https://x.com/example/status/1")

    assert result is not None
    assert result.text == "分享了 2 张图片"
