"""Test WeChat Channels share and preview links."""

from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.shipinhao import ShipinhaoParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
@pytest.mark.parametrize("from_share", [True, False], ids=["share", "preview"])
async def test_channels_fetches_feed(
    from_share, make_parser, http, response, downloader
):
    parser = make_parser(
        ShipinhaoParser, cookies="hy_user=fixture" if from_share else None
    )
    target: str | None = None
    preview = (
        "https://channels.weixin.qq.com/finder-preview/pages/feed?token=fixture&eid=123"
    )
    if from_share:
        url = CASES["shipinhao"]["short_link"].url
        share_id = urlsplit(url).path.rsplit("/", 1)[-1]
        target = (
            f"https://channels.weixin.qq.com/finder-preview/pages/sph?id={share_id}"
        )
        http.get.side_effect = [response(status=301, headers={"Location": target})]
        replies = [response({"data": {"playable_url": preview}})]
    else:
        url = preview
        replies = []
    video = "https://cdn.example/video.mp4"
    cover = "https://cdn.example/cover.jpg"
    http.post.side_effect = [
        *replies,
        response(
            {
                "errCode": 0,
                "data": {
                    "feedInfo": {
                        "description": "Sample feed",
                        "coverUrl": cover,
                        "h264VideoInfo": {"videoUrl": video, "duration": "24"},
                    },
                    "authorInfo": {"nickname": "Alice"},
                },
            }
        ),
    ]
    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample feed"
    assert result.author and result.author.name == "Alice"
    (content,) = result.video_contents
    assert content.duration == 24
    assert downloader.download_video.call_args.args == (video,)
    assert downloader.download_img.call_args.args == (cover,)
    if from_share:
        http.get.assert_called_once()
        assert http.get.call_args.args == (url,)
        assert http.post.call_count == 2
        first = http.post.call_args_list[0]
        assert first.args == (parser.PARSE_URL,)
        assert first.kwargs["json"]["url"] == target
    else:
        http.get.assert_not_called()
        http.post.assert_called_once()
    assert http.post.call_args.args[0].startswith(f"{parser.FEED_INFO_URL}?")
    assert http.post.call_args.kwargs["json"] == {
        "baseReq": {"generalToken": "fixture"},
        "exportId": "123",
    }
