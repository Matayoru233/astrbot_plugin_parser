from __future__ import annotations

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.qzone.link import _is_safe_url


@pytest.mark.parametrize("url", ["https://example.com/path", "http://8.8.8.8/"])
def test_qzone_blue_link_ssrf_filter_allows_public_http_urls(url: str):
    assert _is_safe_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://10.0.0.1/",
        "http://[::1]/",
        "file:///etc/passwd",
        "https://user:pass@example.com/",
    ],
    ids=["loopback", "private", "ipv6-loopback", "file-scheme", "userinfo"],
)
def test_qzone_blue_link_ssrf_filter_blocks_unsafe_urls(url: str):
    assert not _is_safe_url(url)
