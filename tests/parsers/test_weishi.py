"""Test public Weishi video shares."""

import json

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ContentUnavailableError
from data.plugins.astrbot_plugin_parser.core.parsers import WeishiParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    case_params,
    download_calls,
)

FEED_ID = "7BHJE5R6Z1VZLexao"
SHARE_PAGE = f"https://isee.weishi.qq.com/ws/app-pages/share/index.html?id={FEED_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("weishi", "short_link", "share_page"))
async def test_share_loads_the_requested_video(
    case, make_parser, http, response, body_response, downloader
):
    video = "v.weishi.qq.com/video.mp4?token=public"
    cover = "xp.qpic.cn/cover.jpg"
    feed = {
        "id": FEED_ID,
        "feedDesc": "Example video",
        "videoUrl": f"http://{video}",
        "videoCover": f"http://{cover}",
        "video": {"duration": 10500},
        "poster": {"nick": "Author"},
    }
    state = {"feedsList": [{"id": "other"}, feed]}
    page = body_response(
        f"<script>try {{ window.Vise.initState = {json.dumps(state)}; }} catch (e) {{}}</script>"
    )
    if case.url == CASES["weishi"]["short_link"].url:
        http.get.side_effect = [
            response(status=302, headers={"Location": SHARE_PAGE}),
            page,
        ]
    else:
        http.get.side_effect = [page]

    parser = make_parser(WeishiParser)
    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == SHARE_PAGE
    assert result.title == "Example video"
    assert result.author and result.author.name == "Author"
    assert result.video_contents[0].duration == 10.5
    assert download_calls(downloader, ".mp4")[-1].args == (f"https://{video}",)
    assert download_calls(downloader, ".jpg")[-1].args == (f"https://{cover}",)
    assert http.get.call_args.args == (SHARE_PAGE,)


@pytest.mark.asyncio
async def test_rejects_redirects_outside_weishi(make_parser, http, response):
    url = CASES["weishi"]["short_link"].url
    http.get.side_effect = [
        response(status=302, headers={"Location": "https://example.invalid/video"})
    ]
    parser = make_parser(WeishiParser)
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(url))
    assert http.get.call_count == 1
