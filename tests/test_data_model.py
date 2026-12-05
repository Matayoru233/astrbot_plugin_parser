"""解析结果数据结构测试。

价值：`is_empty` 决定「没解析出内容时要不要报错」，判断错了要么静默无响应，
要么把正常的纯文字内容误判成失败；`get_resource_id` 影响防抖是否会把两条不同内容当成同一条。

在项目根目录运行：
    python -m unittest tests.test_data_model -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.utils import extract_json_url  # noqa: E402

from core.data import (  # noqa: E402
    Author,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
)

PLATFORM = Platform(name="test", display_name="测试平台")


def make(**kwargs) -> ParseResult:
    return ParseResult(platform=PLATFORM, **kwargs)


class TestIsEmpty(unittest.TestCase):
    def test_fully_empty(self):
        self.assertTrue(make().is_empty)

    def test_title_and_url_only(self):
        """只有标题和链接、没有任何可发送内容，视为空。"""
        self.assertTrue(make(title="标题", url="https://example.com/1").is_empty)

    def test_text_only(self):
        """纯文字动态是合法结果，不算空。"""
        self.assertFalse(make(text="只有一段正文").is_empty)

    def test_contents(self):
        self.assertFalse(make(contents=[TextContent("x")]).is_empty)

    def test_send_groups_only(self):
        """只靠发送分组出卡片的平台（卡片组内容为空）也不算空。"""
        groups = [SendGroup(contents=[], render_card=True)]
        self.assertFalse(make(send_groups=groups).is_empty)

    def test_author_does_not_count(self):
        """只有作者信息、没有正文和媒体，仍然算空。"""
        self.assertTrue(make(author=Author(name="某人")).is_empty)


class TestResourceId(unittest.TestCase):
    def test_stable_for_same_input(self):
        a = make(url="https://example.com/1", timestamp=1700000000)
        b = make(url="https://example.com/1", timestamp=1700000000)
        self.assertEqual(a.get_resource_id(), b.get_resource_id())

    def test_differs_by_url(self):
        a = make(url="https://example.com/1")
        b = make(url="https://example.com/2")
        self.assertNotEqual(a.get_resource_id(), b.get_resource_id())

    def test_differs_by_platform(self):
        a = ParseResult(platform=Platform("p1", "平台一"), url="https://example.com/1")
        b = ParseResult(platform=Platform("p2", "平台二"), url="https://example.com/1")
        self.assertNotEqual(a.get_resource_id(), b.get_resource_id())

    def test_cached(self):
        result = make(url="https://example.com/1")
        self.assertEqual(result.get_resource_id(), result.get_resource_id())


class TestExtractCardUrl(unittest.TestCase):
    """QQ 卡片取链接：优先命中已知字段，兜底时不能把封面/头像当成内容链接。"""

    def test_music_card_uses_music_url(self):
        card = {
            "app": "com.tencent.music.lua",
            "meta": {
                "music": {
                    "preview": "http://thirdqq.qlogo.cn/g?b=sdk&uin=1&s=140",
                    "musicUrl": "https://c6.y.qq.com/base/fcgi-bin/u?__=abc123",
                }
            },
        }
        self.assertEqual(
            extract_json_url(card), "https://c6.y.qq.com/base/fcgi-bin/u?__=abc123"
        )

    def test_fallback_scan_finds_mobile_page(self):
        card = {
            "meta": {
                "news": {
                    "preview": "https://a.com/cover.jpg",
                    "jumpUrl": "https://i2.y.qq.com/n3/other/pages/playsong/index.html?songmid=004DEfKg0ATnBG",
                }
            }
        }
        self.assertIn("songmid=004DEfKg0ATnBG", extract_json_url(card))

    def test_image_does_not_beat_real_link(self):
        card = {
            "meta": {
                "other": {
                    "img": "https://picsum.photos/200.jpg",
                    "link": "https://c6.y.qq.com/base/fcgi-bin/u?__=xyz",
                }
            }
        }
        self.assertEqual(
            extract_json_url(card), "https://c6.y.qq.com/base/fcgi-bin/u?__=xyz"
        )

    def test_only_image_still_returned(self):
        card = {"meta": {"x": {"img": "https://picsum.photos/200.jpg"}}}
        self.assertEqual(extract_json_url(card), "https://picsum.photos/200.jpg")

    def test_no_url_returns_none(self):
        self.assertIsNone(extract_json_url({"meta": {"x": {"text": "无链接"}}}))


if __name__ == "__main__":
    unittest.main()
