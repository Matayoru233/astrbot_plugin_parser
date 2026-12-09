"""网易云音质链路的纯逻辑测试（不联网）。"""

from types import SimpleNamespace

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
