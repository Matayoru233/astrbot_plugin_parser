"""群聊 @ 门槛由「艾特触发」开关控制，对所有平台一致。

历史上有过一段 QQ 例外（aiocqhttp 不强制 @），但它会让配置项开关失效，
现已取消：开关打开时任何平台群聊都要 @，关闭时都可以直接发链接。
"""

from types import SimpleNamespace

from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from data.plugins.astrbot_plugin_parser.main import _requires_mention


def _fake_event(cls, message_type: MessageType):
    event = object.__new__(cls)
    event.message_obj = SimpleNamespace(type=message_type, self_id="10000")
    return event


def test_qq_group_needs_mention_by_default():
    event = _fake_event(AiocqhttpMessageEvent, MessageType.GROUP_MESSAGE)

    assert _requires_mention(event, set(), "10000") is True
    assert _requires_mention(event, {"10000"}, "10000") is False


def test_qq_private_chat_never_needs_mention():
    event = _fake_event(AiocqhttpMessageEvent, MessageType.FRIEND_MESSAGE)

    assert _requires_mention(event, set(), "10000") is False


class _OtherPlatformEvent:
    def get_message_type(self) -> MessageType:
        return MessageType.GROUP_MESSAGE


def test_other_platform_group_requires_mention():
    event = _OtherPlatformEvent()

    assert _requires_mention(event, set(), "10000") is True
    assert _requires_mention(event, {"10000"}, "10000") is False
