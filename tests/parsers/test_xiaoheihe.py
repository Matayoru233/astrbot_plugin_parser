"""Test Xiaoheihe post layout."""

import json
from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import ImageContent, TextContent
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import XiaoheiheParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


@pytest.mark.asyncio
async def test_post_preserves_inline_image_order(
    make_parser, http, response, downloader
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=True,
    )
    photo = "https://imgheybox.max-c.com/bbs/photo.jpg"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Sample post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(
                            [
                                {"text": "<p>Before</p>"},
                                {
                                    "type": "img",
                                    "url": f"{photo}?imageMogr2/thumbnail/850x",
                                },
                                {"text": "<p>After</p>"},
                            ]
                        ),
                    }
                },
            },
        )
    ]
    case = CASES["xiaoheihe"]["post"]
    url = case.url

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample post"
    assert result.author and result.author.name == "Alice"
    before, image, after = result.contents
    assert isinstance(before, TextContent) and before.text == "Before"
    assert isinstance(image, ImageContent)
    assert isinstance(after, TextContent) and after.text == "After"
    assert result.send_groups[0].contents == result.contents
    assert downloader.download_img.call_args.args == (photo,)
    post_id = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    assert http.get.call_args.args == ("https://api.xiaoheihe.cn/bbs/app/link/tree",)
    request = http.get.call_args.kwargs
    assert request["params"]["link_id"] == post_id
    assert request["params"]["device_id"] == "test-device"
    assert request["cookies"] == {"x_xhh_tokenid": "Btest-device"}
    http.post.assert_not_called()
