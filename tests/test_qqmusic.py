"""QQ 音乐解析器的本地单测（不联网、不读真实 Cookie）。

覆盖音质候选生成、vkey 结果挑选、匿名 uin 提取、MV 档位选择、
单曲 audio_only 标记、降级提示以及 CDN 下载保留敏感请求头。
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    MediaSource,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.qqmusic import QQMusicParser


def _parser(
    quality: str = "320", max_size: int = 90 * 1024 * 1024, ask: bool = False
):
    """跳过 __init__（不需要网络与 Cookie），只装配被测逻辑用到的字段。"""
    obj = object.__new__(QQMusicParser)
    obj.mycfg = SimpleNamespace(quality=quality, ask_quality=ask)
    obj.cfg = SimpleNamespace(max_size=max_size)
    return obj


class TestAudioCandidates(unittest.TestCase):
    def test_320_prefers_high_then_standard(self):
        keys, names = _parser("320")._audio_candidates("abc123")
        self.assertEqual(keys, ["320", "128"])
        self.assertEqual(names, ["M800abc123abc123.mp3", "M500abc123abc123.mp3"])

    def test_flac_degrades_to_320_then_128(self):
        keys, names = _parser("flac")._audio_candidates("abc123")
        self.assertEqual(keys, ["flac", "320", "128"])
        self.assertEqual(names[0], "F000abc123abc123.flac")

    def test_hires_degrades_through_flac(self):
        keys, names = _parser("hires")._audio_candidates("abc123")
        self.assertEqual(keys, ["hires", "flac", "320", "128"])
        self.assertEqual(names[0], "AI00abc123abc123.flac")

    def test_unknown_quality_falls_back_to_320(self):
        keys, _ = _parser("999")._audio_candidates("abc123")
        self.assertEqual(keys, ["320", "128"])

    def test_empty_quality_falls_back_to_320(self):
        keys, _ = _parser(None)._audio_candidates("abc123")
        self.assertEqual(keys, ["320", "128"])


def _fake_source(url: str, filename: str = "track.mp3") -> MediaSource:
    async def _load():
        raise AssertionError("should not download in offline test")

    return MediaSource.from_url(url, _load, filename=filename)


class TestPickAudio(unittest.TestCase):
    def test_skips_empty_flac_and_uses_320(self):
        data = {
            "playUrl": {
                "data": {
                    "sip": ["http://dl.stream.qqmusic.qq.com/"],
                    "midurlinfo": [
                        {"purl": ""},
                        {"purl": "M800abc.mp3?vkey=1"},
                        {"purl": "M500abc.mp3?vkey=2"},
                    ],
                }
            }
        }
        url, ext, label = _parser()._pick_audio(data, ["flac", "320", "128"])
        self.assertEqual(url, "http://dl.stream.qqmusic.qq.com/M800abc.mp3?vkey=1")
        self.assertEqual(ext, "mp3")
        self.assertEqual(label, "高品质 320k")

    def test_prefers_https_sip(self):
        data = {
            "playUrl": {
                "data": {
                    "sip": ["http://a/", "https://b/"],
                    "midurlinfo": [{"purl": "x.mp3"}],
                }
            }
        }
        url, _, _ = _parser()._pick_audio(data, ["320"])
        self.assertTrue(url.startswith("https://b/"))

    def test_no_sip_returns_empty(self):
        url, ext, label = _parser()._pick_audio(
            {"playUrl": {"data": {}}}, ["320"]
        )
        self.assertEqual((url, ext, label), ("", "mp3", ""))

    def test_matches_by_filename_not_position(self):
        """接口若把结果乱序返回，按 filename 前缀仍能取到正确音质。"""
        data = {
            "playUrl": {
                "data": {
                    "sip": ["https://dl/"],
                    "midurlinfo": [
                        {"filename": "M500x.mp3", "purl": "m500.mp3"},
                        {"filename": "F000x.flac", "purl": "f000.flac"},
                        {"filename": "M800x.mp3", "purl": "m800.mp3"},
                    ],
                }
            }
        }
        url, ext, label = _parser()._pick_audio(data, ["flac", "320", "128"])
        self.assertEqual(url, "https://dl/f000.flac")
        self.assertEqual((ext, label), ("flac", "无损 FLAC"))

    def test_falls_back_when_flac_has_no_purl(self):
        data = {
            "playUrl": {
                "data": {
                    "sip": ["https://dl/"],
                    "midurlinfo": [
                        {"filename": "F000x.flac", "purl": ""},
                        {"filename": "M800x.mp3", "purl": "m800.mp3"},
                    ],
                }
            }
        }
        url, _, label = _parser()._pick_audio(data, ["flac", "320", "128"])
        self.assertEqual(url, "https://dl/m800.mp3")
        self.assertEqual(label, "高品质 320k")

    def test_positional_fallback_without_filename(self):
        data = {
            "playUrl": {
                "data": {
                    "sip": ["https://dl/"],
                    "midurlinfo": [{"purl": "m800.mp3"}],
                }
            }
        }
        url, _, label = _parser()._pick_audio(data, ["320"])
        self.assertEqual(url, "https://dl/m800.mp3")
        self.assertEqual(label, "高品质 320k")


class TestExtractUin(unittest.TestCase):
    def test_reads_uin_from_cookie(self):
        cookie = "ptcz=1; uin=123456789; qm_keyst=abc"
        self.assertEqual(QQMusicParser._extract_uin(cookie), "123456789")

    def test_uin_at_start_of_string(self):
        self.assertEqual(QQMusicParser._extract_uin("uin=123456; a=b"), "123456")

    def test_web_uin_with_letter_o_and_leading_zero(self):
        """网页端复制的 Cookie 是 o0123456789 这种写法。"""
        self.assertEqual(
            QQMusicParser._extract_uin("pgv_pvid=1; uin=o0123456789; qm_keyst=x"),
            "123456789",
        )

    def test_wechat_p_uin(self):
        self.assertEqual(
            QQMusicParser._extract_uin("wxuin=o1; p_uin=o0123456789; uin=0"),
            "123456789",
        )

    def test_login_uin_not_confused(self):
        """ptui_loginuin 是邮箱，不能当成 uin。"""
        self.assertEqual(
            QQMusicParser._extract_uin("ptui_loginuin=1@qq.com; uin=o0123"), "123"
        )

    def test_missing_uin_and_empty_cookie(self):
        self.assertEqual(QQMusicParser._extract_uin("ptcz=1; a=b"), "0")
        self.assertEqual(QQMusicParser._extract_uin(""), "0")


class TestPickMvUrl(unittest.TestCase):
    MB = 1024 * 1024

    @classmethod
    def _streams(cls, *pairs):
        return {
            "mp4": [
                {"code": 0, "fileSize": size * cls.MB, "freeflow_url": [url]}
                for size, url in pairs
            ]
        }

    def test_picks_largest_within_limit(self):
        streams = self._streams(
            (5, "http://s/5.mp4"),
            (10, "http://s/10.mp4"),
            (30, "http://s/30.mp4"),
        )
        url = _parser(max_size=20 * self.MB)._pick_mv_url(streams)
        self.assertEqual(url, "http://s/10.mp4")

    def test_all_exceed_limit_uses_smallest(self):
        streams = self._streams((50, "http://s/50.mp4"), (80, "http://s/80.mp4"))
        url = _parser(max_size=20 * self.MB)._pick_mv_url(streams)
        self.assertEqual(url, "http://s/50.mp4")

    def test_skips_entries_without_url(self):
        streams = {
            "mp4": [
                {"code": 0, "fileSize": 1, "freeflow_url": []},
                {"code": 0, "fileSize": 2, "freeflow_url": ["http://s/2.mp4"]},
            ]
        }
        self.assertEqual(_parser()._pick_mv_url(streams), "http://s/2.mp4")

    def test_empty_streams(self):
        self.assertEqual(_parser()._pick_mv_url({}), "")


class TestSongNoCard(unittest.TestCase):
    """歌曲直接发音频（audio_only），不出卡片；MV 仍走默认（出卡片）。"""

    SONG = {
        "songinfo": {
            "data": {
                "track_info": {
                    "name": "X",
                    "singer": [{"name": "Y"}],
                    "album": {"name": "A", "mid": "m"},
                    "interval": 100,
                }
            }
        },
        "playUrl": {
            "data": {
                "sip": ["https://dl/"],
                "midurlinfo": [{"filename": "M800xx.mp3", "purl": "p.mp3"}],
            }
        },
    }
    MV = {
        "mvInfo": {
            "data": {
                "vid1": {
                    "name": "MV",
                    "singers": [{"name": "Y", "picurl": "http://p/1.jpg"}],
                    "cover_pic": "http://p/c.jpg",
                    "duration": 100,
                    "pubdate": 0,
                }
            }
        },
        "mvUrl": {
            "data": {
                "vid1": {
                    "mp4": [
                        {
                            "code": 0,
                            "fileSize": 1,
                            "freeflow_url": ["http://v/1.mp4"],
                        }
                    ]
                }
            }
        },
    }

    def _stub(self, payload_map):
        obj = _parser()
        obj.uin = "0"
        obj.headers = {}
        obj.downloader = SimpleNamespace(
            download=lambda url, **kw: _fake_source(
                url, kw.get("download_filename") or "track.mp3"
            )
        )

        async def fake_post(payload):
            return payload_map

        obj._post = fake_post
        return obj

    def test_song_uses_audio_only_without_card(self):
        obj = self._stub(self.SONG)
        result = asyncio.run(obj._parse_song("mid1"))
        self.assertTrue(result.extra.get("audio_only"))
        self.assertEqual(len(result.contents), 1)
        self.assertIsInstance(result.contents[0], AudioContent)

    def test_chosen_flac_falls_back_with_notice(self):
        """选了无损但服务端只给 320 时，要留一句降级说明。"""
        obj = self._stub(self.SONG)
        result = asyncio.run(obj._parse_song("mid1", quality="flac", dry_run=False))
        self.assertEqual(
            result.extra.get("send_notice"),
            "音质「无损 FLAC」不可用，已按可用的最高档「高品质 320k」发送",
        )

    def test_full_quality_keeps_notice_empty(self):
        obj = self._stub(self.SONG)
        result = asyncio.run(obj._parse_song("mid1", quality="320", dry_run=False))
        self.assertEqual(result.extra.get("send_notice"), "")

    def test_mv_keeps_default_flow(self):
        obj = self._stub(self.MV)
        result = asyncio.run(obj._parse_mv("vid1"))
        self.assertFalse(result.extra.get("audio_only"))
        self.assertEqual(len(result.contents), 1)
        self.assertIsInstance(result.contents[0], VideoContent)

    def test_ask_quality_returns_prompt_without_audio(self):
        """开启询问后先返回选项，不创建音频内容（避免提前下载）。"""
        obj = self._stub(self.SONG)
        obj.mycfg = SimpleNamespace(quality="320", ask_quality=True)
        result = asyncio.run(obj._parse_song("mid1"))
        self.assertEqual(result.contents, [])
        prompt = result.extra["quality_prompt"]
        self.assertEqual(
            [key for key, _ in prompt["options"]],
            ["128", "320", "flac", "hires"],
        )
        self.assertEqual(prompt["default"], "320")
        self.assertEqual(prompt["title"], "X - Y")


class TestSongidResolve(unittest.TestCase):
    """短链跳转后常只带数字 songid，要先换成 songmid 才能取 vkey。"""

    def _stub(self, responses):
        obj = _parser()
        obj.uin = "0"
        calls = {"n": 0}

        async def fake_post(payload):
            calls["n"] += 1
            return responses[min(calls["n"] - 1, len(responses) - 1)]

        obj._post = fake_post
        obj.calls = calls
        return obj

    def test_songid_maps_to_mid(self):
        obj = self._stub(
            [{"songinfo": {"data": {"track_info": {"mid": "003vyyfT1dEdS9"}}}}]
        )
        self.assertEqual(
            asyncio.run(obj._songmid_from_id("740258344")), "003vyyfT1dEdS9"
        )

    def test_songid_not_found_raises(self):
        obj = self._stub([{"songinfo": {"data": {}}}])
        with self.assertRaises(ParseException):
            asyncio.run(obj._songmid_from_id("740258344"))

    def test_parse_song_by_songid_makes_two_calls(self):
        obj = self._stub(
            [
                {"songinfo": {"data": {"track_info": {"mid": "003vyyfT1dEdS9"}}}},
                TestSongNoCard.SONG,
            ]
        )
        obj.headers = {}
        obj.downloader = SimpleNamespace(
            download=lambda url, **kw: _fake_source(
                url, kw.get("download_filename") or "track.mp3"
            )
        )
        result = asyncio.run(obj._parse_song(None, "740258344"))
        self.assertEqual(obj.calls["n"], 2)
        self.assertTrue(result.extra.get("audio_only"))
        self.assertEqual(len(result.contents), 1)

    def test_cookie_refresh_updates_headers_and_uin(self):
        obj = _parser()
        obj.cookiejar = SimpleNamespace(cookies_str="uin=o00123; p_skey=key")
        obj.headers = {}
        obj._sync_cookie_state()

        self.assertEqual(obj.headers["cookie"], "uin=o00123; p_skey=key")
        self.assertEqual(obj.uin, "123")
        self.assertTrue(obj.has_cookie)

        obj.cookiejar.cookies_str = ""
        obj._sync_cookie_state()
        self.assertNotIn("cookie", obj.headers)
        self.assertEqual(obj.uin, "0")
        self.assertFalse(obj.has_cookie)


class TestVideoAndAuthorDownload(unittest.TestCase):
    def test_video_download_keeps_platform_headers_and_allow_sensitive(self):
        parser = _parser()
        parser.downloader = SimpleNamespace(
            download=Mock(
                side_effect=lambda url, **kw: _fake_source(
                    url, kw.get("download_filename") or "out.jpg"
                )
            )
        )
        headers = {"Referer": "https://y.qq.com/", "Cookie": "uin=1"}

        parser.create_video_content(
            "https://dl.stream.qqmusic.qq.com/a.mp4",
            cover_url="https://dl.stream.qqmusic.qq.com/a.jpg",
            duration=100,
            headers=headers,
        )

        calls = parser.downloader.download.call_args_list
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call.kwargs["headers"], headers)
            self.assertTrue(call.kwargs["allow_sensitive"])

    def test_author_avatar_download_keeps_platform_headers(self):
        parser = _parser()
        parser.downloader = SimpleNamespace(
            download=Mock(return_value=_fake_source("https://dl/avatar.jpg"))
        )
        headers = {"Referer": "https://y.qq.com/", "Cookie": "uin=1"}

        parser.create_author("Singer", "https://dl/avatar.jpg", headers=headers)

        kwargs = parser.downloader.download.call_args.kwargs
        self.assertEqual(kwargs["headers"], headers)
        self.assertTrue(kwargs["allow_sensitive"])


class TestAudioDownload(unittest.TestCase):
    def test_audio_download_keeps_platform_headers_and_allow_sensitive(self):
        """QQ 音乐 CDN 需要 Cookie/Referer，必须透传 headers 与 allow_sensitive=True。"""
        parser = _parser()
        parser.downloader = SimpleNamespace(
            download=Mock(return_value=_fake_source("https://dl/a.mp3"))
        )
        headers = {"Referer": "https://y.qq.com/", "Cookie": "uin=1"}

        parser.create_audio_content(
            "https://dl.stream.qqmusic.qq.com/a.mp3",
            headers=headers,
            name="song.mp3",
            duration=100,
        )

        parser.downloader.download.assert_called_once()
        kwargs = parser.downloader.download.call_args.kwargs
        self.assertEqual(kwargs["headers"], headers)
        self.assertTrue(kwargs["allow_sensitive"])
        self.assertEqual(kwargs["download_filename"], "song.mp3")
