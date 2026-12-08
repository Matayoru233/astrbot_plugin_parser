"""Provide isolated dependencies for parser tests."""

import inspect
import json
from collections.abc import Callable
from pathlib import Path
from sys import modules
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


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live-parser",
        action="store_true",
        help="Run opt-in parser smoke tests against public platform URLs.",
    )


def _downloader_mock(cls: type) -> Mock:
    # Python 3.13 的 Mock(spec=...) 会把 @defer_media 的同步包装误判为协程，
    # 这里按 __wrapped__ 识别并强制改回普通 Mock（包装运行时是同步返回 MediaSource）。
    mock = Mock(spec=cls)
    for name in dir(cls):
        attr = getattr(cls, name, None)
        if inspect.isfunction(attr) and inspect.iscoroutinefunction(
            getattr(attr, "__wrapped__", None)
        ):
            setattr(mock, name, Mock())
    return mock


@pytest.fixture
def downloader(tmp_path: Path) -> Mock:
    mock = _downloader_mock(AiohttpDownloader)
    mock.download_img.return_value = MediaSource.from_path(tmp_path / "image.jpg")
    mock.download_video.return_value = MediaSource.from_path(tmp_path / "video.mp4")
    return mock


@pytest.fixture
def ytdlp_downloader(tmp_path: Path) -> Mock:
    mock = _downloader_mock(YtDlpDownloader)
    mock.download_video.return_value = MediaSource.from_path(tmp_path / "video.mp4")
    mock.download_audio.return_value = MediaSource.from_path(tmp_path / "audio.flac")
    return mock


@pytest.fixture
def http() -> Mock:
    session = Mock(spec_set=["closed", "get", "post"])
    session.closed = False
    session.get.side_effect = AssertionError("Unexpected GET")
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
def make_parser(
    make_parser_config: Callable[..., PluginConfig],
    downloader: Mock,
    ytdlp_downloader: Mock,
    http_session: ClientSession,
    monkeypatch: pytest.MonkeyPatch,
):
    def create(parser_type: type[Parser], **options: object) -> Parser:
        config = make_parser_config(parser_type.platform.name, **options)
        # 知乎等平台已改为跟随全局上限，用例里写的 card_text_limit 要同步到
        # send 分组，否则断言看的仍是默认 2000。
        if "card_text_limit" in options:
            config.send.card_text_limit = options["card_text_limit"]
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
