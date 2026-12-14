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
