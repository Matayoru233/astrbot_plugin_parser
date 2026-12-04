from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from core.config import ParserItem
from core.data import ImageContent, SendGroup, TextContent
from core.parsers.zhihu.card import ZhihuCardMixin
from core.parsers.zhihu.content import _FORWARD_TEXT_CHUNK_LIMIT, ZhihuContentMixin
from core.parsers.zhihu.parser import ZhihuParser
from core.sender import MessageSender

SENTENCE_MARKERS = ("。", "！", "？", "；", "…", "!", "?", ";")


class FakeZhihu(ZhihuCardMixin, ZhihuContentMixin):
    """只装配被测试的 mixin，避免拉起完整的解析器依赖。"""

    _CARD_SUMMARY_LIMIT = 80
    _CARD_SENTENCE_MARKERS = SENTENCE_MARKERS

    def __init__(self, limit: object = 0):
        self.mycfg = SimpleNamespace(card_text_limit=limit)
        self.image_requests: list[list[str]] = []

    def _build_video_contents(self, video_entries, *, request_headers):
        return []

    def create_image_contents(self, image_urls, headers=None):
        self.image_requests.append(list(image_urls))
        return [ImageContent(Path(f"img{i}.jpg")) for i, _ in enumerate(image_urls)]


def long_text(count: int, *, sentence: int = 30) -> str:
    """生成 count 个字符、按句号断句的正文。"""
    unit = "一" * (sentence - 1) + "。"
    text = unit * (count // len(unit) + 1)
    return text[:count]


class CardTextLimitTest(unittest.TestCase):
    def test_zero_limit_keeps_full_text(self):
        parser = FakeZhihu(0)
        text = long_text(500)
        card_text, overflow = parser._apply_card_text_limit(text)
        self.assertEqual(card_text, text)
        self.assertFalse(overflow)

    def test_text_under_limit_is_unchanged(self):
        parser = FakeZhihu(600)
        text = long_text(500)
        card_text, overflow = parser._apply_card_text_limit(text)
        self.assertEqual(card_text, text)
        self.assertFalse(overflow)

    def test_text_exactly_at_limit_is_unchanged(self):
        parser = FakeZhihu(120)
        text = long_text(120)
        card_text, overflow = parser._apply_card_text_limit(text)
        self.assertEqual(card_text, text)
        self.assertFalse(overflow)

    def test_overflow_truncates_and_appends_notice(self):
        parser = FakeZhihu(200)
        text = long_text(900)
        card_text, overflow = parser._apply_card_text_limit(text)
        self.assertTrue(overflow)
        self.assertIsNotNone(card_text)
        body, _, notice = card_text.partition("\n\n……（")
        self.assertLessEqual(len(body), 200)
        self.assertIn("正文共 900 字", notice)
        self.assertIn("合并转发", notice)

    def test_truncation_prefers_sentence_boundary(self):
        parser = FakeZhihu(100)
        text = long_text(400)
        body = parser._truncate_card_text(text, 100)
        self.assertTrue(body.endswith("。"))
        self.assertLessEqual(len(body), 100)

    def test_truncation_hard_cut_when_no_sentence_marker(self):
        parser = FakeZhihu(60)
        text = "字" * 500
        body = parser._truncate_card_text(text, 60)
        self.assertTrue(body.endswith("…"))
        self.assertLessEqual(len(body), 61)

    def test_threshold_2000(self):
        parser = FakeZhihu(2000)
        text = long_text(2600)
        card_text, overflow = parser._apply_card_text_limit(text)
        self.assertTrue(overflow)
        body, _, notice = card_text.partition("\n\n……（")
        self.assertLessEqual(len(body), 2000)
        self.assertGreater(len(body), 1900)
        self.assertTrue(body.endswith("。"))
        self.assertIn("正文共 2600 字", notice)

    def test_invalid_limit_falls_back_to_off(self):
        for value in (None, "", "abc", -5, 0):
            parser = FakeZhihu(value)
            text = long_text(300)
            card_text, overflow = parser._apply_card_text_limit(text)
            self.assertEqual(card_text, text, msg=f"limit={value!r}")
            self.assertFalse(overflow, msg=f"limit={value!r}")

    def test_empty_text_is_safe(self):
        parser = FakeZhihu(50)
        for value in (None, "", "   "):
            card_text, overflow = parser._apply_card_text_limit(value)
            self.assertFalse(overflow)
            self.assertEqual(card_text, value)


class ForwardChunkTest(unittest.TestCase):
    def test_short_text_returns_single_chunk(self):
        parser = FakeZhihu(100)
        self.assertEqual(parser._split_forward_text("短文本", 100), ["短文本"])

    def test_chunks_respect_limit(self):
        parser = FakeZhihu(100)
        text = "\n\n".join(long_text(500) for _ in range(3))
        chunks = parser._split_forward_text(text, 100)
        self.assertTrue(chunks)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)

    def test_chunks_keep_all_characters(self):
        parser = FakeZhihu(100)
        text = "\n\n".join(
            ["第一段" + long_text(320), "尾段文字"] + ["中间段" * 40]
        )
        chunks = parser._split_forward_text(text, 120)
        joined = "".join(chunks).replace("\n", "")
        self.assertEqual(joined, text.replace("\n", ""))

    def test_single_huge_paragraph_is_split_by_sentence(self):
        parser = FakeZhihu(100)
        text = long_text(1200)
        chunks = parser._split_forward_text(text, 300)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks[:-1]:
            self.assertLessEqual(len(chunk), 300)
            self.assertTrue(chunk.endswith("。"))
        self.assertLessEqual(len(chunks[-1]), 300)


class GroupBuildingTest(unittest.TestCase):
    BLOCKS = [
        {"kind": "text", "value": long_text(400)},
        {"kind": "image", "value": "https://pic.example/a.jpg"},
        {"kind": "text", "value": long_text(400)},
    ]

    def test_overflow_builds_card_and_merged_forward(self):
        parser = FakeZhihu(300)
        contents, groups = parser._build_contents_and_groups(
            "标题: 测试\n\n答主: someone",
            self.BLOCKS,
            [],
            request_headers={},
            text_in_card=True,
            send_text_in_forward=True,
        )
        self.assertEqual(len(groups), 2)
        self.assertTrue(groups[0].render_card)
        self.assertEqual(groups[0].contents, [])
        self.assertTrue(groups[1].force_merge)

        kinds = [type(item) for item in contents]
        self.assertIn(TextContent, kinds)
        self.assertIn(ImageContent, kinds)
        # 原文顺序：文字 -> 图片 -> 文字
        self.assertIsInstance(contents[0], TextContent)
        self.assertIsInstance(contents[1], ImageContent)
        self.assertIsInstance(contents[2], TextContent)
        # 首片带 header，分片后每片不超过上限
        self.assertTrue(contents[0].text.startswith("标题: 测试"))
        for item in contents:
            if isinstance(item, TextContent):
                self.assertLessEqual(len(item.text), _FORWARD_TEXT_CHUNK_LIMIT)

    def test_no_overflow_keeps_text_out_of_messages(self):
        parser = FakeZhihu(10000)
        contents, groups = parser._build_contents_and_groups(
            "",
            self.BLOCKS,
            [],
            request_headers={},
            text_in_card=True,
            send_text_in_forward=False,
        )
        self.assertEqual(len(groups), 2)
        self.assertTrue(groups[0].render_card)
        self.assertIsNone(groups[1].force_merge)
        self.assertFalse(any(isinstance(item, TextContent) for item in contents))
        self.assertEqual(len(contents), 1)
        self.assertIsInstance(contents[0], ImageContent)

    def test_overflow_without_images_still_forwards_text(self):
        parser = FakeZhihu(100)
        contents, groups = parser._build_contents_and_groups(
            "标题: 纯文字",
            [{"kind": "text", "value": long_text(600)}],
            [],
            request_headers={},
            text_in_card=True,
            send_text_in_forward=True,
        )
        self.assertEqual(len(groups), 2)
        self.assertTrue(groups[1].force_merge)
        self.assertTrue(contents)
        self.assertTrue(all(isinstance(item, TextContent) for item in contents))

    def test_sender_plan_sends_card_alone_then_forward(self):
        parser = FakeZhihu(300)
        contents, groups = parser._build_contents_and_groups(
            "标题: 测试",
            self.BLOCKS,
            [],
            request_headers={},
            text_in_card=True,
            send_text_in_forward=True,
        )
        sender = object.__new__(MessageSender)
        sender.cfg = SimpleNamespace(
            forward_threshold=3,
            single_heavy_render_card=True,
        )
        result = SimpleNamespace(
            contents=contents,
            send_groups=groups,
            repost=None,
        )

        card_plan = sender._build_send_plan(
            result,
            groups[0].contents,
            force_merge_override=groups[0].force_merge,
            render_card_override=groups[0].render_card,
        )
        self.assertTrue(card_plan["preview_card"])
        self.assertFalse(card_plan["force_merge"])

        forward_plan = sender._build_send_plan(
            result,
            groups[1].contents,
            force_merge_override=groups[1].force_merge,
            render_card_override=groups[1].render_card,
        )
        self.assertTrue(forward_plan["force_merge"])
        self.assertFalse(forward_plan["render_card"])

    def test_groups_without_text_in_card_unchanged(self):
        parser = FakeZhihu(100)
        contents, groups = parser._build_contents_and_groups(
            "标题: 旧路径",
            [{"kind": "text", "value": "正文"}, {"kind": "image", "value": "u"}],
            [],
            request_headers={},
            text_in_card=False,
        )
        self.assertEqual(len(groups), 1)
        self.assertIsInstance(groups[0], SendGroup)
        self.assertFalse(groups[0].force_merge)
        self.assertTrue(groups[0].render_card)
        self.assertEqual(groups[0].contents, contents)
        self.assertIsInstance(contents[0], TextContent)
        self.assertTrue(contents[0].text.startswith("标题: 旧路径"))


class ConfigParsingTest(unittest.TestCase):
    def test_schema_default_is_2000(self):
        schema_file = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_file.read_text(encoding="utf-8-sig"))
        item = schema["parsers_template"]["templates"]["zhihu"]["items"]
        self.assertEqual(item["card_text_limit"]["default"], 2000)

    def test_new_field_is_read_from_parser_template(self):
        item = ParserItem(
            {
                "__template_key": "zhihu",
                "enable": True,
                "use_proxy": False,
                "cookies": "",
                "card_text_limit": 1500,
            }
        )
        self.assertEqual(item.card_text_limit, 1500)
        # 旧配置没有该字段时不报错，按关闭处理
        legacy = ParserItem(
            {
                "__template_key": "zhihu",
                "enable": True,
                "use_proxy": False,
                "cookies": "",
            }
        )
        self.assertIsNone(legacy.card_text_limit)


class HandlerWiringTest(unittest.TestCase):
    """验证 parse_article 真正把配置接进了卡片文本与发送分组。"""

    BLOCKS = [
        {"kind": "text", "value": long_text(400)},
        {"kind": "image", "value": "https://pic.example/a.jpg"},
        {"kind": "text", "value": long_text(400)},
    ]

    def _build_parser(self, limit):
        parser = object.__new__(ZhihuParser)
        parser.mycfg = SimpleNamespace(card_text_limit=limit)
        parser.cfg = SimpleNamespace(timezone=ZoneInfo("Asia/Shanghai"))
        parser.headers = {}
        parser._article_url = (
            lambda article_id: f"https://zhuanlan.zhihu.com/p/{article_id}"
        )
        parser._entities = lambda data: data["entities"]
        parser._build_author = lambda author, headers=None: None
        parser.create_image_contents = (
            lambda image_urls, headers=None: [
                ImageContent(Path(f"img{i}.jpg")) for i, _ in enumerate(image_urls)
            ]
        )

        async def fetch(url, validator=None, **kwargs):
            return (
                {
                    "entities": {
                        "articles": {
                            "123": {
                                "title": "长文测试",
                                "content": "",
                                "created": 1796000000,
                                "voteupCount": 12,
                                "commentCount": 3,
                            }
                        }
                    }
                },
                {},
            )

        async def extract(content, data, page_url=None, **kwargs):
            return ("压缩正文", list(self.BLOCKS), [])

        parser._fetch_initial_data = fetch
        parser._extract_content = extract
        return parser

    def test_overflow_sends_truncated_card_and_merged_forward(self):
        parser = self._build_parser(200)
        result = asyncio.run(parser.parse_article("123"))

        self.assertIn("合并转发", result.text or "")
        self.assertLess(len(result.text or ""), len(long_text(800)))
        self.assertEqual(len(result.send_groups), 2)
        self.assertTrue(result.send_groups[0].render_card)
        self.assertTrue(result.send_groups[1].force_merge)
        self.assertTrue(
            any(isinstance(item, TextContent) for item in result.contents)
        )

    def test_under_limit_keeps_single_card_flow(self):
        parser = self._build_parser(5000)
        result = asyncio.run(parser.parse_article("123"))

        self.assertNotIn("合并转发", result.text or "")
        body = long_text(400)
        self.assertEqual(result.text, f"{body}\n\n{body}")
        self.assertEqual(len(result.send_groups), 2)
        self.assertIsNone(result.send_groups[1].force_merge)
        self.assertFalse(
            any(isinstance(item, TextContent) for item in result.contents)
        )


if __name__ == "__main__":
    unittest.main()
