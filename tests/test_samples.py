"""WebUI 的默认测试链接必须覆盖 QQ 音乐与网易云音乐。"""

import tomllib
from pathlib import Path

CASES = Path(__file__).resolve().parent / "parsers" / "cases.toml"

EXPECTED = {
    "qqmusic": "https://c6.y.qq.com/base/fcgi-bin/u?__=M4dvtv9UqFf5",
    "ncm": "https://163cn.tv/bmHKnF1K",
}


def test_webui_samples_cover_music_platforms():
    cases = tomllib.loads(CASES.read_text(encoding="utf-8"))

    for platform, url in EXPECTED.items():
        entries = cases.get(platform) or {}
        visible = [
            case
            for case in entries.values()
            if not case.get("reject", False) and case.get("webui", True)
        ]
        assert visible, f"{platform} 没有可展示的测试样例"
        assert any(case.get("url") == url for case in visible), (
            f"{platform} 缺少默认测试链接 {url}"
        )
