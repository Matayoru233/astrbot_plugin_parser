"""Test Xiaoheihe post layout."""

import json
from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import ImageContent, TextContent
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import XiaoheiheParser
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe.game import (
    _devalue_resolve_root,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe.card import (
    find_split,
    split_card_text,
    split_forward_text,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


def test_nuxt_scalar_values_are_not_resolved_as_indexes_again():
    payload = [
        {"like": 1, "is_top": 2, "name": 3},
        1,
        True,
        "Sample",
    ]

    root = _devalue_resolve_root(payload)

    assert root == {"like": 1, "is_top": True, "name": "Sample"}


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


def test_split_card_text_truncates_at_sentence_boundary():
    text = "甲" * 2600
    preview, cut = split_card_text(text, 2000)

    assert cut == 2000
    assert preview.startswith("甲" * 2000)
    assert "正文共 2600 字" in preview


def test_split_card_text_zero_disables_limit():
    text = "甲" * 2600
    preview, cut = split_card_text(text, 0)

    assert preview == text
    assert cut == len(text)


def test_find_split_maps_offset_to_segment():
    segments = [("text", "甲" * 10), ("image", "https://x/1.jpg"), ("text", "乙" * 10)]

    assert find_split(segments, 5) == (0, 5)
    # 落在两段正文之间的分隔符里，余下从下一段开始
    assert find_split(segments, 11) == (2, 0)
    assert find_split(segments, 15) == (2, 3)


def test_split_forward_text_prefers_newline():
    text = "甲" * 8 + "\n" + "乙" * 8

    assert split_forward_text(text, 10) == ["甲" * 8, "乙" * 8]


@pytest.mark.asyncio
async def test_long_post_truncates_card_and_forwards_full_body(
    make_parser, http, response, downloader
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=True,
        card_text_limit=2000,
    )
    parser.cfg.send.render_card = True
    early = "https://imgheybox.max-c.com/bbs/early.jpg"
    late = "https://imgheybox.max-c.com/bbs/late.jpg"
    body = [
        {"text": f"<p>{'甲' * 1500}</p>"},
        {"type": "img", "url": early},
        {"text": f"<p>{'乙' * 1500}</p>"},
        {"type": "img", "url": late},
    ]
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Long post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(body),
                    }
                },
            },
        )
    ]

    result = await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    assert "正文共 3002 字" in result.text
    assert result.card_truncated is True
    assert result.card_images is not None
    assert len(result.card_images) == 1
    text_items = [item for item in result.contents if isinstance(item, TextContent)]
    # 卡片只是预览：完整正文都要进合并转发，且按 1200 字分段
    assert "".join(item.text for item in text_items) == "甲" * 1500 + "乙" * 1500
    assert all(len(item.text) <= 1200 for item in text_items)
    # 全部原图按原文顺序穿插在正文里
    assert isinstance(result.contents[0], TextContent)
    assert sum(isinstance(item, ImageContent) for item in result.contents) == 2
    assert isinstance(result.contents[-1], ImageContent)
    assert result.send_groups[0].forward is True
    assert result.send_groups[0].contents == result.contents


@pytest.mark.asyncio
async def test_short_post_keeps_only_images_after_card(
    make_parser, http, response, downloader
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=True,
        card_text_limit=2000,
    )
    parser.cfg.send.render_card = True
    photo = "https://imgheybox.max-c.com/bbs/short.jpg"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Short post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(
                            [
                                {"text": "<p>Short body</p>"},
                                {"type": "img", "url": photo},
                            ]
                        ),
                    }
                },
            },
        )
    ]

    result = await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    # 正文全在卡片里，卡片外不再重复文字，只补原图
    assert result.card_truncated is False
    assert result.text == "Short body"
    assert result.card_images is None
    assert len(result.contents) == 1
    assert isinstance(result.contents[0], ImageContent)
    assert result.send_groups[0].forward is None
