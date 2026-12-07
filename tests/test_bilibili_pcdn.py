"""B 站第三方 PCDN 节点应被识别并跳过。

2026-12-07 实测：`upos-lcdn-*.solseed.cn` 的分片下到 512KB 就被掐断
（ContentLengthError: received 524288 of 872946 bytes），重试同一节点仍然失败。
"""

from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import _is_pcdn_url


def test_solseed_host_is_treated_as_pcdn():
    url = "https://upos-lcdn-cqgl01.solseed.cn/upgcxcode/95/12/28584971295/x.m4s?e=abc"

    assert _is_pcdn_url(url) is True


def test_known_pcdn_hosts_are_still_blocked():
    assert _is_pcdn_url("https://mcdn.bilivideo.com/x.m4s") is True
    assert _is_pcdn_url("https://xy1x2x3x4x5.szbdyd.com/x.m4s") is True


def test_official_cdn_is_not_blocked():
    assert _is_pcdn_url("https://upos-sz-mirrorakam.akamaized.net/x.m4s") is False
