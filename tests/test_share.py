import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import Json
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    PatchedGroupMessage,
    QQOfficialPlatformAdapter,
)
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_event import (
    QQOfficialWebhookMessageEvent,
)
from data.plugins.astrbot_plugin_parser.core.utils.share import (
    extract_json_url,
)
from data.plugins.astrbot_plugin_parser.main import ParserPlugin

TARGET_URL = "https://www.bilibili.com/video/BV1xx411c7mD?share=a%26b"
COVER_URL = "https://example.invalid/cover.png"


@pytest.fixture
def plugin():
    instance = ParserPlugin.__new__(ParserPlugin)
    instance.cfg = SimpleNamespace(
        rules=SimpleNamespace(
            whitelist=[], blacklist=[], require_at_in_group=False, enable_reply_parse=True
        )
    )
    # 返回 None：用例只断言调用参数，不需要走后续发送流程
    instance.service = SimpleNamespace(parse_message=AsyncMock(return_value=None))
    instance.sender = SimpleNamespace(send_parse_result=AsyncMock())
    # fork 的音质询问状态：__init__ 里创建，__new__ 构造的实例需要手工补。
    # get() 返回 False 表示当前没有待选的音质询问，消息直接放行。
    instance.quality_prompts = SimpleNamespace(get=lambda *args: False)
    return instance


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_class", "text", "fields", "enable_reply_parse", "expected"),
    [
        (
            QQOfficialMessageEvent,
            "",
            {
                "ark_data": {
                    "kv": [
                        {"key": "url", "value": COVER_URL},
                        {"key": "jump_url", "value": TARGET_URL},
                    ]
                }
            },
            True,
            TARGET_URL,
        ),
        (
            QQOfficialWebhookMessageEvent,
            "[卡片消息]\npreview: " + COVER_URL + "\njump_url: " + TARGET_URL,
            {},
            True,
            TARGET_URL,
        ),
        (
            QQOfficialWebhookMessageEvent,
            "ordinary text",
            {
                "ark": json.dumps(
                    {"kv": [{"key": "preview", "value": json.dumps({"url": COVER_URL})}]}
                )
            },
            True,
            "ordinary text",
        ),
        *[
            (
                QQOfficialMessageEvent,
                "reply text",
                {
                    "message_type": 103,
                    "message_reference": {"message_id": "quoted"},
                    "msg_elements": [
                        {"ark_data": json.dumps({"jump_url": TARGET_URL})}
                    ],
                },
                enabled,
                TARGET_URL if enabled else "reply text",
            )
            for enabled in (True, False)
        ],
    ],
)
async def test_qq_official_share_card(
    plugin, event_class, text, fields, enable_reply_parse, expected
):
    plugin.cfg.rules.enable_reply_parse = enable_reply_parse
    message = PatchedGroupMessage(
        None,
        None,
        {
            "id": "msg-1",
            "content": text,
            "author": {"member_openid": "member-1"},
            "group_openid": "group-1",
            "attachments": [],
            **fields,
        },
    )
    parsed = await QQOfficialPlatformAdapter._parse_from_qqofficial(
        message, MessageType.GROUP_MESSAGE
    )
    event = event_class(
        parsed.message_str,
        parsed,
        PlatformMetadata("qq", "QQ Official", "test"),
        "group-1",
        Mock(),
    )
    await plugin.on_message(event)

    # 断言解析入口收到了卡片里的目标链接，这就是本用例要守的行为。
    # 发送流程依赖真实的 ParseResult（fork 的 sender 要读 send_groups/卡片字段），
    # 不适合用 Mock 断言，改由 test_sender 系列覆盖。
    plugin.service.parse_message.assert_awaited_once_with(
        expected, event.unified_msg_origin, before_parse=None
    )


@pytest.mark.asyncio
async def test_onebot_json_share_card(plugin):
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    event = Mock(
        spec=AstrMessageEvent,
        unified_msg_origin="session",
        message_str="[card]",
        get_messages=Mock(
            return_value=[Json(data={"meta": {"detail_1": {"qqdocurl": url}}})]
        ),
    )
    await plugin.on_message(event)

    plugin.service.parse_message.assert_awaited_once_with(
        url, "session", before_parse=None
    )


def test_music_card_prefers_page_url_over_direct_link():
    """音乐卡片同时带 jumpUrl 与 musicUrl 时，不能拿直链去跳过音质选择。"""
    card = {
        "app": "com.tencent.structmsg",
        "meta": {
            "music": {
                "title": "BRAVE JEWEL",
                "jumpUrl": "https://music.163.com/song?id=1234567",
                "musicUrl": (
                    "https://music.163.com/song/media/outer/url?id=1234567.mp3"
                ),
            }
        },
    }

    assert extract_json_url(json.dumps(card)) == (
        "https://music.163.com/song?id=1234567"
    )


def test_music_card_keeps_direct_link_as_last_resort():
    """卡片只有直链时仍要能用，不能直接丢弃。"""
    card = {
        "meta": {
            "music": {
                "musicUrl": "https://music.163.com/song/media/outer/url?id=999.mp3"
            }
        }
    }

    assert extract_json_url(json.dumps(card)) == (
        "https://music.163.com/song/media/outer/url?id=999.mp3"
    )


def test_nested_fallback_skips_direct_media():
    """字段结构不认识时，扫描结果里优先返回页面地址而不是 .mp3 直链。"""
    card = {
        "app": "com.example.unknown",
        "meta": {"detail": {"extra": "https://cdn.example.com/a.mp3"}},
        "extra": {"page": "https://music.163.com/song?id=42"},
    }

    assert extract_json_url(json.dumps(card)) == "https://music.163.com/song?id=42"


def test_bilibili_card_still_preferred():
    card = {
        "meta": {
            "detail_1": {
                "qqdocurl": "https://b23.tv/abcdefg",
                "url": "https://example.com/other",
            }
        }
    }

    assert extract_json_url(json.dumps(card)) == "https://b23.tv/abcdefg"
