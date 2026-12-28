"""网易云音质链路的纯逻辑测试（不联网）。"""

import asyncio
from types import SimpleNamespace

from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    MediaSource,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.ncm import NCMParser


def _parser(quality):
    parser = object.__new__(NCMParser)
    parser.mycfg = SimpleNamespace(quality=quality, ask_quality=True)
    return parser


def test_br_mapping():
    assert NCMParser._QUALITY_BR["128"][0] == 128000
    assert NCMParser._QUALITY_BR["192"][0] == 192000
    assert NCMParser._QUALITY_BR["320"][0] == 320000
    assert NCMParser._QUALITY_BR["flac"][0] == 999000


def test_flac_degrades_to_320_then_128():
    assert _parser("flac")._quality_chain() == ["flac", "320", "128"]


def test_default_and_unknown_use_320():
    assert _parser(None)._quality_chain() == ["320", "128"]
    assert _parser("xxx")._quality_chain() == ["320", "128"]


def test_override_quality():
    assert _parser("320")._quality_chain("flac") == ["flac", "320", "128"]


def _direct_mp3_pattern():
    return next(
        pattern
        for keyword, pattern in NCMParser._key_patterns
        if keyword == "music.126.net"
    )


def test_direct_mp3_requires_real_netease_host():
    pattern = _direct_mp3_pattern()

    assert pattern.search("https://p1.music.126.net/abc.mp3?auth=1 听歌")
    assert pattern.search("https://music.126.net/abc.mp3")
    assert not pattern.search("http://127.0.0.1:8080?music.126.net/a.mp3")
    assert not pattern.search("https://music.126.net.evil.com/a.mp3")
    assert not pattern.search("https://evil.com/?next=music.126.net/a.mp3")


def test_music_163_song_patterns_cover_mobile_hash_url():
    pattern = next(
        pattern
        for keyword, pattern in NCMParser._key_patterns
        if keyword == "music.163.com"
    )

    for url in (
        "https://music.163.com/song?id=123",
        "https://music.163.com/#/song?id=123",
        "https://music.163.com/m/song?id=123",
        "https://music.163.com/#/m/song?id=123",
        "https://music.163.com/song?userid=1&id=123",
    ):
        matched = pattern.search(url)
        assert matched is not None, url
        assert matched.group("song_id") == "123"


def _fake_source(url: str, filename: str = "track.mp3") -> MediaSource:
    async def _load():
        raise AssertionError("should not download in offline test")

    return MediaSource.from_url(url, _load, filename=filename)


def test_direct_mp3_sends_file_only():
    """直链 mp3 同样只发音频文件（audio_only），不画卡片也不补文字。"""
    parser = object.__new__(NCMParser)
    parser.downloader = SimpleNamespace(
        download=lambda url, *, default_suffix="", headers=None, download_filename="": (
            _fake_source(url, download_filename or "abc.mp3")
        )
    )
    searched = _direct_mp3_pattern().search("https://music.126.net/abc.mp3")
    assert searched is not None

    post = asyncio.run(parser._parse_direct_mp3(searched))

    assert post.extra.get("audio_only") is True
    assert len(post.contents) == 1
    assert isinstance(post.contents[0], AudioContent)


class _Resp:
    """一个最小的 aiohttp 响应替身。"""

    def __init__(self, payload):
        self._payload = payload
        self.status = 200

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _offline_parser(quality="320"):
    parser = _parser(quality)
    parser.headers = {}
    parser._song_details = {}
    parser.downloader = SimpleNamespace(
        download=lambda url, *, default_suffix="", download_filename="", headers=None: (
            _fake_source(url, download_filename or "track.mp3")
        )
    )
    return parser


def test_song_detail_cache_is_bounded():
    parser = _offline_parser()
    for index in range(20):
        parser._remember_song(str(index), {"name": str(index)})

    assert len(parser._song_details) == NCMParser._DETAIL_CACHE_LIMIT
    assert "0" not in parser._song_details


def test_ncm_refreshes_cookie_header_after_configuration_change():
    parser = object.__new__(NCMParser)
    parser.headers = {"Accept": "application/json"}
    parser.cookiejar = SimpleNamespace(cookies_str="MUSIC_U=new")

    parser._sync_cookie_state()

    assert parser.headers["cookie"] == "MUSIC_U=new"
    parser.cookiejar.cookies_str = ""
    parser._sync_cookie_state()
    assert "cookie" not in parser.headers


def test_quality_rebuild_reuses_song_detail():
    """先问音质、再按选择重建时，歌曲信息只查一次。"""
    parser = _offline_parser()
    calls: list[str] = []

    def get(url, **kwargs):
        calls.append(url)
        if "/song/detail/" in url:
            return _Resp(
                {
                    "songs": [
                        {
                            "name": "甲",
                            "artists": [],
                            "album": {"name": "专辑"},
                            "duration": 1000,
                        }
                    ]
                }
            )
        return _Resp({"data": [{"url": "https://p1.music.126.net/a.mp3"}]})

    parser._session = SimpleNamespace(get=get, closed=False)

    asyncio.run(parser._parse_song_by_id("1", dry_run=True))
    final = asyncio.run(parser._parse_song_by_id("1", quality="flac", dry_run=False))

    detail_calls = [url for url in calls if "/song/detail/" in url]
    assert len(detail_calls) == 1
    assert final.extra.get("audio_only") is True
    assert len(final.contents) == 1
    assert isinstance(final.contents[0], AudioContent)


def test_ask_quality_prompt_comes_before_play_url_probe():
    """音质询问不应依赖当前是否拿得到播放地址。"""
    parser = _offline_parser()
    calls: list[str] = []

    def get(url, **kwargs):
        calls.append(url)
        if "/song/detail/" in url:
            return _Resp(
                {
                    "songs": [
                        {
                            "name": "受限歌曲",
                            "artists": [],
                            "album": {"name": "专辑"},
                            "duration": 1000,
                        }
                    ]
                }
            )
        return _Resp({"data": [{"url": None}]})

    parser._session = SimpleNamespace(get=get, closed=False)

    prompt = asyncio.run(parser._parse_song_by_id("9", dry_run=True))
    assert "quality_prompt" in prompt.extra
    assert not any("player/url" in url for url in calls)

    final = asyncio.run(parser._parse_song_by_id("9", quality="flac", dry_run=False))
    assert not final.extra.get("quality_prompt")
    text_items = [c.text for c in final.contents if isinstance(c, TextContent)]
    assert any("暂无可用的播放地址" in t for t in text_items)
