"""解析前询问音质：待选状态与回复匹配。

用户发来歌曲链接后，插件先问一句「要哪个音质」，把这次解析挂起；
在超时时间内收到**同一个会话、同一个发送者**的回复，就按选择重新解析并发送。
超时未选则按配置里的默认音质发送，不影响其他人并发使用。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from .models import Post

_ALIASES: dict[str, str] = {
    "标准": "128",
    "128": "128",
    "128k": "128",
    "较高": "192",
    "192": "192",
    "192k": "192",
    "高品质": "320",
    "320": "320",
    "320k": "320",
    "无损": "flac",
    "flac": "flac",
    "sq": "flac",
    "母带": "hires",
    "hires": "hires",
    "hi-res": "hires",
}
"""关键词 -> 音质 key；只用于识别短回复。"""

_PUNCT_RE = re.compile(r"[\s，。,.!！?？:：、\"'“”‘’()（）]+")

_QUALITY_RANK: dict[str, int] = {
    "128": 0,
    "192": 1,
    "320": 2,
    "flac": 3,
    "hires": 4,
}
"""音质高低次序，用来判断是否发生了降级。"""


def downgrade_note(
    requested: str | None, actual: str | None, labels: dict[str, str]
) -> str:
    """所选音质拿不到时给一句话说明；同档或更高档返回空串。

    Args:
        requested: 期望的音质 key（用户选的，或配置默认）。
        actual: 实际拿到的音质 key。
        labels: key -> 展示名，各平台自己的档位表。

    Returns:
        例如 ``音质「无损 FLAC」不可用，已按可用的最高档「标准 128k」发送``；
        不需要提示时为空串。
    """
    if not requested or not actual:
        return ""
    want = _QUALITY_RANK.get(requested.lower())
    got = _QUALITY_RANK.get(actual.lower())
    if want is None or got is None or got >= want:
        return ""
    return (
        f"音质「{labels.get(requested.lower(), requested)}」不可用，"
        f"已按可用的最高档「{labels.get(actual.lower(), actual)}」发送"
    )


def clean_reply(text: str) -> str:
    return _PUNCT_RE.sub("", text or "").lower()


def match_quality(text: str, options: list[tuple[str, str]]) -> str | None:
    """把用户回复解析成音质 key；认不出返回 None。

    只接受「数字序号」或「音质关键词」这类短回复，避免把普通聊天误判成选择。
    """
    cleaned = clean_reply(text)
    if not cleaned:
        return None
    keys = {key for key, _ in options}

    # 纯数字按展示顺序取第 n 项
    if cleaned.isdecimal() and len(cleaned) <= 2:
        index = int(cleaned)
        if 1 <= index <= len(options):
            return options[index - 1][0]

    if len(cleaned) > 8:
        return None
    if cleaned in _ALIASES and _ALIASES[cleaned] in keys:
        return _ALIASES[cleaned]
    for key, label in options:
        if cleaned == clean_reply(label):
            return key
    return None


@dataclass
class QualityChoice:
    """一次待选音质的上下文。"""

    umo: str
    sender_id: str
    title: str
    options: list[tuple[str, str]]
    default: str
    rebuild: Callable[[str], Awaitable[Post]]
    event: Any
    send: Callable[[Any, Post], Awaitable[Any]]
    finalize: Callable[[bool], Awaitable[None]] | None = None
    task: asyncio.Task | None = None


class QualityPromptManager:
    """按 (会话, 发送者) 保存待选音质，超时自动按默认音质发送。"""

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        self._pending: dict[tuple[str, str], QualityChoice] = {}
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    def key(umo: str, sender_id: str) -> tuple[str, str]:
        return umo, str(sender_id)

    def get(self, umo: str, sender_id: str) -> QualityChoice | None:
        return self._pending.get(self.key(umo, sender_id))

    def register(self, choice: QualityChoice) -> QualityChoice:
        key = self.key(choice.umo, choice.sender_id)
        old = self._pending.pop(key, None)
        if old and old.task:
            old.task.cancel()
        self._pending[key] = choice
        choice.task = asyncio.create_task(self._expire(key, choice))
        self._tasks.add(choice.task)
        choice.task.add_done_callback(self._tasks.discard)
        return choice

    def match_reply(self, umo: str, sender_id: str, text: str) -> str | None:
        """判断这条回复是不是音质选择；不是则返回 None，且不动待选状态。"""
        choice = self.get(umo, sender_id)
        if not choice:
            return None
        return match_quality(text, choice.options)

    def cancel(self, umo: str, sender_id: str) -> QualityChoice | None:
        key = self.key(umo, sender_id)
        old = self._pending.pop(key, None)
        if old and old.task:
            old.task.cancel()
        return old

    async def cancel_all(self) -> None:
        """Drop every pending choice and wait for its timer to stop."""
        tasks = tuple(self._tasks)
        self._pending.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def choose(self, umo: str, sender_id: str, quality: str) -> Post | None:
        """取出待选并按指定音质重建结果。"""
        key = self.key(umo, sender_id)
        choice = self._pending.pop(key, None)
        if not choice:
            return None
        if choice.task:
            choice.task.cancel()
        return await choice.rebuild(quality)

    @staticmethod
    async def _finalize(choice: QualityChoice, success: bool) -> None:
        if choice.finalize is None:
            return
        try:
            await choice.finalize(success)
        except Exception as exc:  # noqa: BLE001 - cleanup must not break delivery
            logger.warning("[音质选择] 更新发送状态失败: %s", exc)

    async def _expire(self, key: tuple[str, str], choice: QualityChoice) -> None:
        try:
            await asyncio.sleep(self.timeout)
        except asyncio.CancelledError:
            return
        if self._pending.get(key) is not choice:
            return
        self._pending.pop(key, None)
        try:
            result = await choice.rebuild(choice.default)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 超时兜底不能再抛
            logger.warning(f"[音质选择] 超时按默认音质发送失败: {exc}")
            await self._finalize(choice, False)
            await self._notify_failure(choice, self._failure_text(exc))
            return
        try:
            sent = await choice.send(choice.event, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 超时兜底不能再抛
            logger.warning(f"[音质选择] 超时按默认音质发送失败: {exc}")
            await self._finalize(choice, False)
            await self._notify_failure(choice, self._failure_text(exc))
            return
        if sent is False:
            logger.warning("[音质选择] 超时按默认音质发送失败: 发送结果为 False")
            await self._finalize(choice, False)
            await self._notify_failure(choice, "发送失败，请稍后再试")
            return
        await self._finalize(choice, True)

    @staticmethod
    def _failure_text(exc: Exception | None) -> str:
        detail = getattr(exc, "message", None)
        detail = detail.strip() if isinstance(detail, str) else ""
        return f"解析失败：{detail or '请稍后再试'}"

    @staticmethod
    async def _notify_failure(choice: QualityChoice, text: str) -> None:
        event = choice.event
        if event is None:
            return
        is_stopped = getattr(event, "is_stopped", None)
        if callable(is_stopped) and is_stopped():
            return
        try:
            await event.send(event.plain_result(text))
        except Exception as exc:  # noqa: BLE001 - 兜底通知失败只记录
            logger.warning(f"[音质选择] 发送失败提示失败: {exc}")
