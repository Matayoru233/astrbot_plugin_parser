"""Provide isolated dependencies for parser tests."""

import json
from collections.abc import Callable
from inspect import iscoroutinefunction
from pathlib import Path
from sys import modules
from types import SimpleNamespace
from typing import TypeVar, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientSession
from multidict import CIMultiDict

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.downloaders import (
    AiohttpDownloader,
    CurlCffiDownloader,
    YtDlpDownloader,
)
from data.plugins.astrbot_plugin_parser.core.models import MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser

Parser = TypeVar("Parser", bound=BaseParser)


def _sync_deferred(mock: Mock, cls: type) -> None:
    """把 @defer_media 包装的方法换回同步 Mock。

    @defer_media 包装后的方法是同步函数、直接返回 MediaSource，
    但 Python 3.13 的 Mock(spec=...) 会把包装下的协程原函数识别成异步，
    生成 AsyncMock，parser 拿到的就变成协程。
    """
    for name in dir(cls):
        if name.startswith("_") or not callable(getattr(cls, name, None)):
            continue
        if iscoroutinefunction(getattr(cls, name)):
            continue
        if isinstance(getattr(mock, name, None), AsyncMock):
            setattr(mock, name, Mock())


@pytest.fixture
def downloader(tmp_path: Path) -> Mock:
    mock = Mock(spec=AiohttpDownloader)
    _sync_deferred(mock, AiohttpDownloader)
    mock.download.return_value = MediaSource.from_path(tmp_path / "media")
    return mock


@pytest.fixture
def ytdlp_downloader(tmp_path: Path) -> Mock:
    mock = Mock(spec=YtDlpDownloader)
    _sync_deferred(mock, YtDlpDownloader)
    mock.download.return_value = MediaSource.from_path(tmp_path / "video.mp4")
    return mock


@pytest.fixture
def http() -> Mock:
    session = Mock(spec_set=["closed", "get", "post", "request"])
    session.closed = False
    session.get.side_effect = AssertionError("Unexpected GET")
    session.request.side_effect = AssertionError("Unexpected request")
    session.post.side_effect = AssertionError("Unexpected POST")
    return session


@pytest.fixture
def http_session(http: Mock) -> ClientSession:
    return cast(ClientSession, http)


@pytest.fixture
def response() -> Callable[..., MagicMock]:
    def make_response(
        payload: object = None,
        *,
        html: str = "",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> MagicMock:
        result = MagicMock()
        result.__aenter__.return_value = result
        result.status = status
        result.headers = CIMultiDict(headers or {})
        result.json = AsyncMock(return_value=payload)
        result.text = AsyncMock(return_value=html)
        result.read = AsyncMock(return_value=json.dumps(payload).encode())
        return result

    return make_response


@pytest.fixture
def body_response(response: Callable[..., MagicMock]) -> Callable[[str], MagicMock]:
    def create(html: str) -> MagicMock:
        async def chunks(size: int):
            data = html.encode()
            for offset in range(0, len(data), size):
                yield data[offset : offset + size]

        reply = response()
        reply.content = SimpleNamespace(iter_chunked=chunks)
        reply.charset = "utf-8"
        return reply

    return create


@pytest.fixture
def make_parser(
    make_parser_config: Callable[..., PluginConfig],
    downloader: Mock,
    ytdlp_downloader: Mock,
    http_session: ClientSession,
    monkeypatch: pytest.MonkeyPatch,
):
    def create(parser_type: type[Parser], **options: object) -> Parser:
        config = make_parser_config(parser_type.platform.name, **options)
        module = modules[parser_type.__module__]
        with monkeypatch.context() as constructors:
            for downloader_type in (AiohttpDownloader, CurlCffiDownloader):
                name = downloader_type.__name__
                if hasattr(module, name):
                    constructors.setattr(module, name, Mock(return_value=downloader))
            if hasattr(module, "YtDlpDownloader"):
                constructors.setattr(
                    module, "YtDlpDownloader", Mock(return_value=ytdlp_downloader)
                )
            parser = parser_type(config)
        parser._session = http_session
        return parser

    return create
