"""最小回归测试：覆盖审查中发现的边界 Bug，避免改配置或正则时再漏。

在项目根目录运行：
    python -m unittest tests.test_regression -v
"""

import asyncio
import json
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.utils import redact_url_params  # noqa: E402


def _extract_tweet_id(url: str) -> str | None:
    """直接测真实实现，避免测试里复制一份正则在旁边自娱自乐。"""
    from core.parsers.twitter import extract_tweet_id

    return extract_tweet_id(url)


class TestTweetIdExtraction(unittest.TestCase):
    def test_plain_status(self):
        self.assertEqual(_extract_tweet_id("https://x.com/u/status/123456789"), "123456789")

    def test_photo_suffix(self):
        # 之前用 rsplit 会把 "1" 当成 ID
        self.assertEqual(
            _extract_tweet_id("https://x.com/u/status/123456789/photo/1"),
            "123456789",
        )

    def test_query_string(self):
        self.assertEqual(
            _extract_tweet_id("https://twitter.com/u/status/987654321?s=20"),
            "987654321",
        )

    def test_invalid(self):
        self.assertIsNone(_extract_tweet_id("https://x.com/u/"))


class TestSafeFilename(unittest.TestCase):
    def test_keeps_extension_on_long_name(self):
        from core.sender import MessageSender

        name = "a" * 150 + ".mp3"
        result = MessageSender._safe_filename(name)
        self.assertTrue(result.endswith(".mp3"), result)
        self.assertLessEqual(len(result), 124)

    def test_no_extension(self):
        from core.sender import MessageSender

        self.assertEqual(MessageSender._safe_filename("song"), "song")

    def test_empty(self):
        from core.sender import MessageSender

        self.assertEqual(MessageSender._safe_filename(""), "audio.mp3")

    def test_illegal_chars(self):
        from core.sender import MessageSender

        self.assertEqual(MessageSender._safe_filename("a/b:c.mp3"), "a_b_c.mp3")


class TestEnableTranslate(unittest.TestCase):
    def test_schema_declares_field(self):
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        twitter_items = schema["parsers_template"]["templates"]["twitter"]["items"]
        self.assertIn("enable_translate", twitter_items)

    def test_parser_item_declares_field(self):
        from core.config import ParserItem

        self.assertIn("enable_translate", ParserItem._fields())

    def test_false_skips_translate(self):
        from core.config import ParserItem

        cfg = ParserItem({"__template_key": "twitter", "enable_translate": False})
        self.assertTrue(getattr(cfg, "enable_translate", None) is False)

    def test_missing_field_defaults_to_enabled(self):
        from core.config import ParserItem

        cfg = ParserItem({"__template_key": "twitter"})
        # 旧配置缺字段时返回 None，翻译仍按默认开启
        self.assertFalse(getattr(cfg, "enable_translate", None) is False)


class TestTwitterTranslationScope(unittest.TestCase):
    """纯中文不翻译；含外文（包括夹在汉字里的）要翻译并说明外文含义。"""

    MIXED = "今天用 Cursor 和 Claude 写了个 Rust CLI"
    PURE_CN = "今天天气很好，出门走走看了看路边的花"

    def _parser(self, llm_lang, llm_body=None):
        """构造一个只带翻译相关属性的最小解析器，绕过网络请求。"""
        from core.parsers.twitter import TwitterParser

        parser = TwitterParser.__new__(TwitterParser)
        parser.mycfg = SimpleNamespace(enable_translate=True)
        parser.context = object()  # 让 _translate_by_llm 的 provider 检查通过

        async def fake_llm(text):
            return (llm_body if llm_body is not None else text, llm_lang)

        async def fake_google(text):
            raise AssertionError("不应走到 Google 翻译分支")

        parser._translate_by_llm = fake_llm
        parser._translate_by_google = fake_google
        return parser

    def test_pure_chinese_skips_translation(self):
        """纯中文推文不应请求翻译。"""
        parser = self._parser("中文")
        self.assertIsNone(asyncio.run(parser._translate(self.PURE_CN)))

    def test_mixed_gets_translated_with_title(self):
        """中英混杂推文要翻译，标题用「含外文 · 已译」。"""
        translated = "今天用 Cursor（AI 编辑器）和 Claude（AI 助手）写了个 Rust（编程语言）CLI"
        parser = self._parser("中文", translated)
        result = asyncio.run(parser._translate(self.MIXED))
        self.assertEqual(result, (translated, "中文", "含外文 · 已译"))

    def test_mixed_hanyu_title(self):
        """模型标注「汉文」时同样用「含外文 · 已译」。"""
        parser = self._parser("汉文", "今天用 Cursor（AI 编辑器）写了个程序")
        result = asyncio.run(parser._translate(self.MIXED))
        self.assertEqual(result[2], "含外文 · 已译")

    def test_foreign_language_title(self):
        """纯外文推文标题用「翻译自{语言}」。"""
        japanese = "今日は新しいラーメン屋に行った"
        parser = self._parser("日文", "今天去了一家新的拉面店")
        result = asyncio.run(parser._translate(japanese))
        self.assertEqual(result, ("今天去了一家新的拉面店", "日文", "翻译自日文"))

    def test_identical_translation_skipped(self):
        """译文与原文相同时不附译文，避免重复显示。"""
        parser = self._parser("中文", self.MIXED)
        self.assertIsNone(asyncio.run(parser._translate(self.MIXED)))

    def test_translate_disabled(self):
        """关闭开关时不翻译。"""
        parser = self._parser("中文", "译文")
        parser.mycfg.enable_translate = False
        self.assertIsNone(asyncio.run(parser._translate(self.MIXED)))

    def test_has_foreign_content_detection(self):
        """含外文字符（哪怕夹在汉字里）应判为需要翻译；纯中文不判。"""
        from core.parsers.twitter import TwitterParser

        for text in (
            self.MIXED,
            "今天试了 Google Antigravity",
            "用了 Claude Code 写了个 demo",
            "I love 小米 phone",
            "日本語のテスト",
        ):
            self.assertTrue(TwitterParser._has_foreign_content(text), text)

        for text in (self.PURE_CN, "#バンドリ 🐹💙", "今天天气很好 123"):
            self.assertFalse(TwitterParser._has_foreign_content(text), text)


class TestSchemaParserItemAlignment(unittest.TestCase):
    def test_all_parser_item_fields_declared(self):
        """schema 中所有 parser 的 items 字段都应在 ParserItem 中声明，反之亦然。"""
        from core.config import ParserItem

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        templates = schema["parsers_template"]["templates"]
        declared = ParserItem._fields()

        all_item_keys: set[str] = set()
        for tpl in templates.values():
            all_item_keys.update(tpl.get("items", {}).keys())

        missing = all_item_keys - declared
        self.assertEqual(missing, set(), f"schema 有字段未在 ParserItem 声明: {missing}")


class TestBilibiliApiError(unittest.TestCase):
    """B 站接口错误码要翻成人话，不能把「啥都木有」原样丢给用户。"""

    def setUp(self):
        from core.parsers.bilibili import _api_error_text

        self.text = _api_error_text

    def test_404_is_deleted(self):
        self.assertEqual(
            self.text(-404, "接口返回错误代码：-404，信息：啥都木有。{'code': -404}"),
            "B站：该内容不存在或已被删除（错误码 -404）",
        )

    def test_region_limit(self):
        self.assertIn("地区限制", self.text(-10403, ""))

    def test_unknown_code_keeps_raw(self):
        self.assertIn("-9999", self.text(-9999, "未知错误"))


class TestNcmQuality(unittest.TestCase):
    """网易云音质：br 协商 + 降级顺序。"""

    @staticmethod
    def _parser(quality):
        from types import SimpleNamespace

        from core.parsers.ncm import NCMParser

        obj = object.__new__(NCMParser)
        obj.mycfg = SimpleNamespace(quality=quality)
        return obj

    def test_br_mapping(self):
        from core.parsers.ncm import NCMParser

        self.assertEqual(NCMParser._QUALITY_BR["128"][0], 128000)
        self.assertEqual(NCMParser._QUALITY_BR["192"][0], 192000)
        self.assertEqual(NCMParser._QUALITY_BR["320"][0], 320000)
        self.assertEqual(NCMParser._QUALITY_BR["flac"][0], 999000)

    def test_flac_degrades_to_320_then_128(self):
        self.assertEqual(
            self._parser("flac")._quality_chain(), ["flac", "320", "128"]
        )

    def test_default_and_unknown_use_320(self):
        self.assertEqual(self._parser(None)._quality_chain(), ["320", "128"])
        self.assertEqual(self._parser("xxx")._quality_chain(), ["320", "128"])


class TestMediaPlaceholder(unittest.TestCase):
    """无文案时给卡片的占位说明。"""

    @staticmethod
    def _call(images=0, videos=0, noun="动态"):
        from core.parsers.base import BaseParser

        contents = [SimpleNamespace() for _ in range(images)]
        # 用真实类型判断，桩对象无法通过 isinstance
        from core.data import ImageContent, VideoContent

        contents = [object.__new__(ImageContent) for _ in range(images)]
        contents += [object.__new__(VideoContent) for _ in range(videos)]
        return BaseParser.media_placeholder(contents, noun)

    def test_images_only(self):
        self.assertEqual(self._call(images=3), "（本条动态没有文字，共 3 张图片）")

    def test_video_only(self):
        self.assertEqual(self._call(videos=1), "（本条动态没有文字，仅含视频）")

    def test_mixed(self):
        self.assertEqual(
            self._call(images=2, videos=1), "（本条动态没有文字，共 2 张图片、1 个视频）"
        )

    def test_no_media_returns_placeholder(self):
        self.assertEqual(self._call(), "（本条动态没有文字）")

    def test_card_text_skips_placeholder_when_empty(self):
        """既没正文也没媒体时返回空串，交给 is_empty 走失败提示。"""
        from core.parsers.base import BaseParser

        parser = object.__new__(BaseParser)
        self.assertEqual(parser.card_text_or_placeholder(None, [], "作品"), "")
        self.assertEqual(parser.card_text_or_placeholder("", [], "作品"), "")


class TestNoTextCardCoverage(unittest.TestCase):
    """容易漏改的平台：确保「无正文也出卡」仍走统一占位。"""

    FILES = [
        "douyin/__init__.py",
        "kuaishou.py",
        "xhs.py",
        "weibo.py",
        "shipinhao.py",
        "xiaoheihe.py",
        "qzone.py",
        "acfun.py",
        "tiktok.py",
        "ncm.py",
        "twitter.py",
    ]

    def test_platforms_use_placeholder(self):
        root = Path(__file__).resolve().parent.parent / "core" / "parsers"
        missing = []
        for name in self.FILES:
            content = (root / name).read_text(encoding="utf-8")
            if "card_text_or_placeholder" not in content:
                missing.append(name)
        self.assertEqual(missing, [])


class TestQualityReplyFlow(unittest.TestCase):
    """选音质期间说别的话，不能把待选任务和超时兜底一起取消。"""

    def _manager_with_pending(self):
        from core.quality_prompt import QualityChoice, QualityPromptManager

        async def rebuild(quality):
            return SimpleNamespace(quality=quality)

        async def send(event, result):
            return None

        manager = QualityPromptManager(timeout=5)
        manager.register(
            QualityChoice(
                umo="g1",
                sender_id="u1",
                title="t",
                options=[("128", "标准 128k"), ("320", "高品质 320k")],
                default="128",
                rebuild=rebuild,
                event=None,
                send=send,
            )
        )
        return manager

    def test_unrelated_message_keeps_pending(self):
        async def run():
            manager = self._manager_with_pending()
            assert manager.match_reply("g1", "u1", "这首超好听") is None
            assert manager.get("g1", "u1") is not None
            manager.cancel_all()

        asyncio.run(run())

    def test_number_still_matches(self):
        async def run():
            manager = self._manager_with_pending()
            quality = manager.match_reply("g1", "u1", "2")
            manager.cancel_all()
            return quality

        self.assertEqual(asyncio.run(run()), "320")


class TestTwitterNoTextCard(unittest.TestCase):
    """纯图片推文没有正文，也要出卡片，不能只剩几张图。"""

    def _parser(self):
        from typing import Any

        from core.parsers.twitter import TwitterParser

        obj = object.__new__(TwitterParser)
        obj.media_headers = {}
        from core.data import ImageContent, VideoContent

        obj.create_author = lambda *a, **k: SimpleNamespace(name="作者")
        obj.create_image_contents = lambda urls, **k: [
            object.__new__(ImageContent) for _ in urls
        ]
        obj.create_video_content = lambda *a, **k: object.__new__(VideoContent)

        async def no_translate(text):
            return None

        obj._translate = no_translate
        return obj

    def test_image_only_tweet_gets_card(self):
        obj = self._parser()
        data = {
            "text": "",
            "media_extended": [
                {"type": "image", "url": "https://p/1.jpg"},
                {"type": "image", "url": "https://p/2.jpg"},
            ],
            "user_name": "作者",
            "user_screen_name": "a",
            "date_epoch": 0,
            "user_profile_image_url": "",
        }
        result = asyncio.run(obj._build_from_vx(data, "https://x.com/a/status/1"))
        self.assertTrue(result.send_groups)
        self.assertTrue(result.send_groups[0].render_card)
        self.assertIn("2 张图片", result.text)
        self.assertEqual(len(result.contents), 2)

    def test_video_only_tweet_gets_card(self):
        obj = self._parser()
        data = {
            "text": "",
            "media_extended": [{"type": "video", "url": "https://p/v.mp4"}],
            "user_name": "作者",
            "date_epoch": 0,
            "user_profile_image_url": "",
        }
        result = asyncio.run(obj._build_from_vx(data, "https://x.com/a/status/2"))
        self.assertTrue(result.send_groups[0].render_card)
        self.assertIn("仅含视频", result.text)


class TestBilibiliRetry(unittest.TestCase):
    """连接被立刻拒绝时重试一次，超时不重试（超时说明链路是通的，只是慢）。"""

    def setUp(self):
        from core.parsers.bilibili import _is_connection_error, retry_on_connection

        self.is_connection = _is_connection_error
        self.retry = retry_on_connection

    def test_detects_curl_refused(self):
        exc = ConnectionError(
            "Failed to perform, curl: (7) Failed to connect to api.bilibili.com "
            "port 443 after 1 ms: Could not connect to server."
        )
        self.assertTrue(self.is_connection(exc))

    def test_timeout_is_not_connection_error(self):
        self.assertFalse(self.is_connection(TimeoutError("timed out")))
        self.assertFalse(self.is_connection(ValueError("unrelated")))

    def test_reads_retry_times_from_config(self):
        """次数改为跟随全局「下载失败重试次数」。"""

        class Owner:
            cfg = SimpleNamespace(download_retry_times=2)

        calls = {"n": 0}

        @self.retry(delay=0)
        async def flaky(_self):
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionError("Failed to connect to api.bilibili.com")
            return "ok"

        self.assertEqual(asyncio.run(flaky(Owner())), "ok")
        self.assertEqual(calls["n"], 3)

    def test_zero_in_config_disables_retry(self):
        class Owner:
            cfg = SimpleNamespace(download_retry_times=0)

        calls = {"n": 0}

        @self.retry(delay=0)
        async def always_down(_self):
            calls["n"] += 1
            raise ConnectionError("Could not connect to server")

        with self.assertRaises(ConnectionError):
            asyncio.run(always_down(Owner()))
        self.assertEqual(calls["n"], 1)

    def test_retry_capped_at_three(self):
        class Owner:
            cfg = SimpleNamespace(download_retry_times=10)

        calls = {"n": 0}

        @self.retry(delay=0)
        async def always_down(_self):
            calls["n"] += 1
            raise ConnectionError("Could not connect to server")

        with self.assertRaises(ConnectionError):
            asyncio.run(always_down(Owner()))
        self.assertEqual(calls["n"], 4)

    def test_retries_once_then_succeeds(self):
        calls = {"n": 0}

        @self.retry(delay=0)
        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("Failed to connect to api.bilibili.com")
            return "ok"

        self.assertEqual(asyncio.run(flaky()), "ok")
        self.assertEqual(calls["n"], 2)

    def test_gives_up_after_one_retry(self):
        calls = {"n": 0}

        @self.retry(delay=0)
        async def always_down():
            calls["n"] += 1
            raise ConnectionError("Could not connect to server")

        with self.assertRaises(ConnectionError):
            asyncio.run(always_down())
        self.assertEqual(calls["n"], 2)

    def test_timeout_not_retried(self):
        calls = {"n": 0}

        @self.retry(delay=0)
        async def slow():
            calls["n"] += 1
            raise TimeoutError("timed out")

        with self.assertRaises(TimeoutError):
            asyncio.run(slow())
        self.assertEqual(calls["n"], 1)


class TestRedactUrlParams(unittest.TestCase):
    """失败提示里回显 URL 时要抹掉查询串，避免 xsec_token 等分享凭证进群。"""

    def test_query_is_stripped(self):
        text = (
            "解析失败 [xhslink.com]: 无法匹配 "
            "https://www.xiaohongshu.com/user/profile/69c4?xsec_token=SECRET&xhsshare=QQ"
        )
        self.assertEqual(
            redact_url_params(text),
            "解析失败 [xhslink.com]: 无法匹配 "
            "https://www.xiaohongshu.com/user/profile/69c4",
        )

    def test_chinese_punctuation_kept(self):
        """查询串只吃掉 ASCII 部分，紧跟的中文标点要留下。"""
        text = "无法匹配 https://www.xiaohongshu.com/explore/abc?x=1，请稍后再试"
        self.assertEqual(
            redact_url_params(text),
            "无法匹配 https://www.xiaohongshu.com/explore/abc，请稍后再试",
        )

    def test_url_without_query_untouched(self):
        text = "解析失败：https://y.qq.com/n/ryqq/songDetail/abc"
        self.assertEqual(redact_url_params(text), text)

    def test_multiple_urls(self):
        text = "a https://x.com/1?t=1 b https://y.com/2?t=2"
        self.assertEqual(redact_url_params(text), "a https://x.com/1 b https://y.com/2")


if __name__ == "__main__":
    unittest.main()
