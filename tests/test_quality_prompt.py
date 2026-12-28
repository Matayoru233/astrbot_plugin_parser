"""选音质流程的单测：回复匹配、超时兜底、状态隔离。

不联网：rebuild / send 都是桩函数，只验证状态机与匹配规则。
"""

import asyncio
import unittest
from types import SimpleNamespace

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.quality_prompt import (
    QualityChoice,
    QualityPromptManager,
    downgrade_note,
    match_quality,
)

QQ_OPTIONS = [
    ("128", "标准 128k"),
    ("320", "高品质 320k"),
    ("flac", "无损 FLAC"),
    ("hires", "母带 Hi-Res"),
]
NCM_OPTIONS = [
    ("128", "标准 128k"),
    ("192", "较高 192k"),
    ("320", "高品质 320k"),
    ("flac", "无损 FLAC"),
]


class TestMatchQuality(unittest.TestCase):
    def test_number_maps_by_display_order(self):
        self.assertEqual(match_quality("1", QQ_OPTIONS), "128")
        self.assertEqual(match_quality("3", QQ_OPTIONS), "flac")
        # 网易云第 2 项是 192，与 QQ 音乐的排序不同
        self.assertEqual(match_quality("2", NCM_OPTIONS), "192")

    def test_keywords(self):
        self.assertEqual(match_quality("无损", QQ_OPTIONS), "flac")
        self.assertEqual(match_quality("母带", QQ_OPTIONS), "hires")
        self.assertEqual(match_quality("320", NCM_OPTIONS), "320")
        self.assertEqual(match_quality(" 无损。", QQ_OPTIONS), "flac")

    def test_keyword_must_exist_in_options(self):
        """网易云没有母带档，回复「母带」不应命中。"""
        self.assertIsNone(match_quality("母带", NCM_OPTIONS))

    def test_rejects_invalid_or_long_text(self):
        self.assertIsNone(match_quality("", QQ_OPTIONS))
        self.assertIsNone(match_quality("9", QQ_OPTIONS))
        self.assertIsNone(match_quality("哈哈哈", QQ_OPTIONS))
        self.assertIsNone(match_quality("今天天气不错啊兄弟们", QQ_OPTIONS))


class TestManager(unittest.TestCase):
    def _choice(self, umo="g1", sender="u1"):
        async def rebuild(quality):
            return SimpleNamespace(quality=quality)

        sent: list[str] = []

        async def send(event, result):
            sent.append(result.quality)

        choice = QualityChoice(
            umo=umo,
            sender_id=sender,
            title="t",
            options=QQ_OPTIONS,
            default="320",
            rebuild=rebuild,
            event=None,
            send=send,
        )
        return choice, sent

    def test_choose_rebuilds_with_selection(self):
        async def run():
            manager = QualityPromptManager(timeout=5)
            choice, sent = self._choice()
            manager.register(choice)
            result = await manager.choose("g1", "u1", "flac")
            await manager.cancel_all()
            return result.quality, sent

        self.assertEqual(asyncio.run(run()), ("flac", []))

    def test_timeout_falls_back_to_default(self):
        async def run():
            manager = QualityPromptManager(timeout=0.05)
            choice, sent = self._choice()
            manager.register(choice)
            await asyncio.sleep(0.12)
            return sent

        self.assertEqual(asyncio.run(run()), ["320"])

    def test_timeout_rebuild_failure_reports_error_text(self):
        async def run():
            manager = QualityPromptManager(timeout=0.05)
            sent_messages: list[str] = []

            class _Event:
                def is_stopped(self) -> bool:
                    return False

                def plain_result(self, text: str) -> str:
                    return text

                async def send(self, result: str) -> None:
                    sent_messages.append(result)

            async def rebuild(quality: str):
                raise ParseException("媒体下载失败")

            async def send(event, result):
                raise AssertionError("should not send a failed result")

            manager.register(
                QualityChoice(
                    umo="g1",
                    sender_id="u1",
                    title="t",
                    options=QQ_OPTIONS,
                    default="320",
                    rebuild=rebuild,
                    event=_Event(),
                    send=send,
                )
            )
            await asyncio.sleep(0.12)
            return sent_messages

        self.assertEqual(asyncio.run(run()), ["解析失败：媒体下载失败"])

    def test_timeout_send_false_reports_error_text(self):
        async def run():
            manager = QualityPromptManager(timeout=0.05)
            sent_messages: list[str] = []

            class _Event:
                def is_stopped(self) -> bool:
                    return False

                def plain_result(self, text: str) -> str:
                    return text

                async def send(self, result: str) -> None:
                    sent_messages.append(result)

            async def rebuild(quality: str):
                return SimpleNamespace(quality=quality)

            async def send(event, result):
                return False

            manager.register(
                QualityChoice(
                    umo="g1",
                    sender_id="u1",
                    title="t",
                    options=QQ_OPTIONS,
                    default="320",
                    rebuild=rebuild,
                    event=_Event(),
                    send=send,
                )
            )
            await asyncio.sleep(0.12)
            return sent_messages

        self.assertEqual(asyncio.run(run()), ["发送失败，请稍后再试"])

    def test_state_isolated_per_sender(self):
        async def run():
            manager = QualityPromptManager(timeout=5)
            first, _ = self._choice(sender="u1")
            second, _ = self._choice(sender="u2")
            manager.register(first)
            manager.register(second)
            same = manager.get("g1", "u2") is second
            other = manager.get("g2", "u1")
            await manager.cancel_all()
            return same, other

        same, other = asyncio.run(run())
        self.assertTrue(same)
        self.assertIsNone(other)

    def test_new_link_replaces_pending(self):
        async def run():
            manager = QualityPromptManager(timeout=5)
            first, _ = self._choice()
            second, _ = self._choice()
            manager.register(first)
            manager.register(second)
            current = manager.get("g1", "u1") is second
            await manager.cancel_all()
            return current

        self.assertTrue(asyncio.run(run()))

    def test_special_digit_reply_is_not_treated_as_a_choice(self):
        self.assertIsNone(match_quality("²", QQ_OPTIONS))

    def test_cancel_all_waits_for_timeout_rebuild_already_in_progress(self):
        async def run():
            manager = QualityPromptManager(timeout=0.01)
            started = asyncio.Event()
            release = asyncio.Event()
            cancelled = asyncio.Event()

            async def rebuild(quality):
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return SimpleNamespace(quality=quality)

            async def send(event, result):
                return True

            manager.register(
                QualityChoice(
                    umo="g1",
                    sender_id="u1",
                    title="t",
                    options=QQ_OPTIONS,
                    default="320",
                    rebuild=rebuild,
                    event=None,
                    send=send,
                )
            )
            await asyncio.wait_for(started.wait(), timeout=1)
            cancel = asyncio.create_task(manager.cancel_all())
            await asyncio.sleep(0)
            assert not cancel.done()
            release.set()
            await cancel
            return cancelled.is_set(), manager._tasks

        cancelled, tasks = asyncio.run(run())
        self.assertTrue(cancelled)
        self.assertFalse(tasks)


LABELS = {
    "128": "标准 128k",
    "192": "较高 192k",
    "320": "高品质 320k",
    "flac": "无损 FLAC",
    "hires": "母带 Hi-Res",
}


class TestDowngradeNote(unittest.TestCase):
    """所选音质拿不到时的一句话说明。"""

    def test_note_when_actual_is_lower(self):
        self.assertEqual(
            downgrade_note("flac", "320", LABELS),
            "音质「无损 FLAC」不可用，已按可用的最高档「高品质 320k」发送",
        )
        self.assertEqual(
            downgrade_note("hires", "128", LABELS),
            "音质「母带 Hi-Res」不可用，已按可用的最高档「标准 128k」发送",
        )

    def test_no_note_when_same_or_better(self):
        self.assertEqual(downgrade_note("320", "320", LABELS), "")
        self.assertEqual(downgrade_note("128", "320", LABELS), "")

    def test_no_note_when_unknown_or_missing(self):
        self.assertEqual(downgrade_note("flac", None, LABELS), "")
        self.assertEqual(downgrade_note(None, "128", LABELS), "")
        self.assertEqual(downgrade_note("flac", "???", LABELS), "")
