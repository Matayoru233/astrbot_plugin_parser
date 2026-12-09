"""卡片媒体加载的容错测试，不联网。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
)
from data.plugins.astrbot_plugin_parser.core import renderer as renderer_module
from data.plugins.astrbot_plugin_parser.core.renderer import Renderer


def _write_image(path, color):
    Image.new("RGB", (120, 90), color).save(path)
    return path


@pytest.mark.asyncio
async def test_grid_skips_one_failed_media(make_parser_config, tmp_path):
    config = make_parser_config("weibo")
    bad = _write_image(tmp_path / "bad.jpg", "red")
    first = _write_image(tmp_path / "first.jpg", "green")
    second = _write_image(tmp_path / "second.jpg", "blue")

    async def load(result, source):
        if source.path == bad:
            raise RuntimeError("403 from CDN")
        return source.path

    renderer = Renderer(config, load)
    result = ParseResult(
        Platform("weibo", "微博"),
        contents=[
            ImageContent(MediaSource.from_path(bad)),
            ImageContent(MediaSource.from_path(first)),
            ImageContent(MediaSource.from_path(second)),
        ],
    )

    section = await renderer._calculate_image_grid_section(result, 300)

    assert section is not None
    assert len(section.images) == 2


@pytest.mark.asyncio
async def test_missing_cover_does_not_raise(make_parser_config, tmp_path):
    config = make_parser_config("weibo")
    image = _write_image(tmp_path / "only.jpg", "gray")

    async def load(result, source):
        raise RuntimeError("download failed")

    renderer = Renderer(config, load)
    source = MediaSource.from_path(image)
    result = ParseResult(
        Platform("weibo", "微博"),
        contents=[ImageContent(source)],
    )

    # 单图封面失败时应返回 None，而不是让整张卡片渲染失败。
    assert await renderer._resolve_media(result, source) is None


@pytest.mark.asyncio
async def test_oversized_card_is_rejected_before_canvas_allocation(
    make_parser_config, monkeypatch
):
    config = make_parser_config("zhihu")
    renderer = Renderer(config)
    result = ParseResult(Platform("zhihu", "知乎"), text="超长正文")
    monkeypatch.setattr(
        renderer,
        "_calculate_sections",
        AsyncMock(return_value=[SimpleNamespace(height=renderer.MAX_CARD_HEIGHT + 1)]),
    )

    with pytest.raises(ValueError, match="卡片尺寸过大"):
        await renderer._create_card_image(result)


@pytest.mark.asyncio
async def test_emoji_failure_is_marked_and_not_retried(make_parser_config, monkeypatch):
    class Response:
        status = 500

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return b""

    class Session:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            self.calls += 1
            return Response()

    session = Session()
    monkeypatch.setattr(renderer_module.aiohttp, "ClientSession", lambda: session)
    config = make_parser_config("weibo")
    renderer = Renderer(config)

    assert await renderer._fetch_emoji_images({"1f600"}, size=16) == {}
    assert await renderer._fetch_emoji_images({"1f600"}, size=16) == {}
    assert session.calls == 2  # 第一次两次尝试，第二次命中失败标记不再请求
    marker = renderer._emoji_cache_dir("facebook") / "1f600.missing"
    assert marker.exists()
