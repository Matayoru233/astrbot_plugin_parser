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
    instance.service = SimpleNamespace(parse_message=AsyncMock())
    instance.sender = SimpleNamespace(send_parse_result=AsyncMock())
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

    plugin.service.parse_message.assert_awaited_once_with(
        expected, event.unified_msg_origin, before_parse=None
    )
    plugin.sender.send_parse_result.assert_awaited_once_with(
        event, plugin.service.parse_message.return_value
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
