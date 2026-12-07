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
