"""直链下载和 Cookie 的安全回归测试，不联网。"""

import pytest

from data.plugins.astrbot_plugin_parser.core.downloaders.aiohttp import (
    AiohttpDownloader,
)
from data.plugins.astrbot_plugin_parser.core.downloaders.common import (
    sanitize_download_headers,
)
from data.plugins.astrbot_plugin_parser.core.exception import DownloadException


def test_sanitize_removes_credentials_but_keeps_referer():
    headers = {
        "Cookie": "SESSDATA=secret",
        "cookie": "lower=secret",
        "Authorization": "Bearer secret",
        "Proxy-Authorization": "Basic secret",
        "Referer": "https://www.bilibili.com/",
        "User-Agent": "test-agent",
    }

    cleaned = sanitize_download_headers(headers)

    assert cleaned == {
        "Referer": "https://www.bilibili.com/",
        "User-Agent": "test-agent",
    }


def test_sanitize_can_be_opted_out_for_platform_api():
    headers = {"Cookie": "need=this"}

    assert sanitize_download_headers(headers, allow_sensitive=True) == headers


def test_aiohttp_downloader_never_keeps_default_cookie(make_parser_config):
    config = make_parser_config("douyin")
    downloader = AiohttpDownloader(
        config,
        headers={
            "Cookie": "ttwid=secret",
            "Referer": "https://www.douyin.com/",
        },
    )

    assert "Cookie" not in downloader.default_headers
    assert downloader.default_headers["Referer"] == "https://www.douyin.com/"


@pytest.mark.asyncio
async def test_http_404_is_not_retried(make_parser_config):
    class Response:
        status = 404
        reason = "Not Found"
        content_length = 0
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Client:
        calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return Response()

    config = make_parser_config("douyin")
    downloader = AiohttpDownloader(config)
    client = Client()
    downloader._client = client

    with pytest.raises(DownloadException):
        await downloader.download(
            "https://cdn.example/missing.jpg", retries=2
        ).get_path()

    assert client.calls == 1


def test_download_strips_credentials_from_call_headers(make_parser_config):
    """按调用传入的请求头也要剥掉凭据，除非明确允许。"""
    import data.plugins.astrbot_plugin_parser.core.downloaders.aiohttp as aio
    import data.plugins.astrbot_plugin_parser.core.downloaders.curl_cffi as cffi
    from data.plugins.astrbot_plugin_parser.core.downloaders import (
        AiohttpDownloader,
        CurlCffiDownloader,
    )

    config = make_parser_config("qqmusic")
    call_headers = {"Cookie": "uin=1", "Referer": "https://y.qq.com/"}
    for downloader in (AiohttpDownloader(config), CurlCffiDownloader(config)):
        captured: dict = {}

        def fake_download_http(url, cache_dir, transfer, **kwargs):
            captured["transfer"] = transfer
            return None

        module = aio if isinstance(downloader, AiohttpDownloader) else cffi
        original = module.download_http
        module.download_http = fake_download_http
        try:
            downloader.download("https://cdn.example/a.mp3", headers=call_headers)
            plain = captured["transfer"].keywords["headers"]
            downloader.download(
                "https://cdn.example/a.mp3",
                headers=call_headers,
                allow_sensitive=True,
            )
            allowed = captured["transfer"].keywords["headers"]
        finally:
            module.download_http = original

        assert plain == {"Referer": "https://y.qq.com/"}
        assert allowed == call_headers
