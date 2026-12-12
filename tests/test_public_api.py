"""Test the cross-plugin media parser service."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from astrbot.api.star import Context, ServiceUnavailableError
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.service_contract import discover_service_names
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope
from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.exception import SizeLimitException
from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    FileContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SearchBatch,
    SearchResult,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.public_api import MediaParserImpl
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.main import ParserPlugin
from data.plugins.astrbot_plugin_parser.service_protocol import MediaParser


@pytest.mark.asyncio
async def test_plugin_publishes_media_parser_and_reacquires_after_reload(
    plugin_dir: Path,
):
    metadata = yaml.safe_load(
        (plugin_dir / "metadata.yaml").read_text(encoding="utf-8")
    )
    owner = StarMetadata(name=metadata["name"], author=metadata["author"])
    registry = PluginServiceRegistry()
    plugin = object.__new__(ParserPlugin)
    plugin.context = Mock(spec=Context, service=registry)
    service = Mock(spec=ParserService)
    plugin.service = service
    bilibili = Platform("bilibili", "Bilibili")
    zhihu = Platform("zhihu", "Zhihu")
    service.enabled_platforms.return_value = [bilibili, zhihu]
    service.searchable_platforms.return_value = [bilibili]

    assert discover_service_names(plugin_dir) == ["media-parser"]
    assert owner.plugin_id == "饰乐/astrbot_plugin_parser"
    with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
        await plugin.initialize()
        assert not registry.probe(owner.plugin_id, "media-parser")
    service.initialize.assert_awaited_once()

    parser = cast(
        MediaParser, await registry.require(owner.plugin_id, "media-parser", timeout=0)
    )
    assert await parser.list_platforms() == [
        {"name": "bilibili", "display_name": "Bilibili", "supports_search": True},
        {"name": "zhihu", "display_name": "Zhihu", "supports_search": False},
    ]

    registry._remove(owner)
    with pytest.raises(ServiceUnavailableError):
        await parser.list_platforms()
    with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
        await plugin.initialize()
    reloaded = cast(
        MediaParser, await registry.require(owner.plugin_id, "media-parser", timeout=0)
    )
    assert reloaded is not parser
    assert len(await reloaded.list_platforms()) == 2


@pytest.mark.asyncio
async def test_search_returns_serializable_fallback_batch():
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
    )
    service = Mock(spec=ParserService)
    service.search_batch.return_value = SearchBatch(
        [result], "bilibili", ["douyin", "bilibili"]
    )
    parser = MediaParserImpl(service)

    payload = await parser.search(" example ", page=2, limit=3)
    assert json.loads(json.dumps(payload)) == {
        "platform": "bilibili",
        "attempted_platforms": ["douyin", "bilibili"],
        "results": [result.to_dict()],
    }
    service.search_batch.assert_awaited_once_with(
        "example", platform_name="", page=2, count=3
    )


@pytest.mark.asyncio
async def test_parse_loads_shared_assets_once_and_keeps_partial_results(
    make_parser_config: Callable[[str], PluginConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    service = ParserService(make_parser_config("bilibili"))
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    image_url = "https://example.invalid/cover.png"
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"png")
    cover_loader = AsyncMock(return_value=cover_path)
    cover = MediaSource.from_url(image_url, cover_loader)
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    video_loader = AsyncMock(return_value=video_path)
    denied_loader = AsyncMock(side_effect=SizeLimitException)
    platform = Platform("bilibili", "Bilibili")
    result = ParseResult(
        platform,
        url=url,
        title="Example",
        author=Author("Example author", avatar=cover),
        contents=[
            TextContent("First"),
            VideoContent(MediaSource(video_loader), cover=cover),
            FileContent(MediaSource(denied_loader), name="big.zip"),
        ],
        repost=ParseResult(platform, contents=[ImageContent(cover)]),
    )
    parse_url = AsyncMock(return_value=result)
    monkeypatch.setattr(service, "parse_url", parse_url)
    parser = MediaParserImpl(service)

    preview = await parser.parse(url)
    assert preview["contents"][1].get("media") == {
        "url": None,
        "path": None,
        "size_bytes": None,
        "error": None,
    }
    cover_loader.assert_not_awaited()
    video_loader.assert_not_awaited()
    denied_loader.assert_not_awaited()

    post = await parser.parse(url, platform="bilibili", download_media=True)
    assert json.loads(json.dumps(post)) == post
    assert [item["kind"] for item in post["contents"]] == ["text", "video", "file"]
    video, attachment = post["contents"][1:]
    video_asset = video.get("media")
    file_asset = attachment.get("media")
    assert video_asset is not None and video_asset["path"] == str(video_path)
    assert file_asset is not None and file_asset["error"] == "limit"
    assert attachment.get("name") == "big.zip"
    assert post["author"] is not None
    assert post["repost"] is not None
    assert (
        post["author"]["avatar"]
        == post["repost"]["contents"][0].get("media")
        == video.get("cover")
        == {"url": image_url, "path": str(cover_path), "size_bytes": 3, "error": None}
    )
    parse_url.assert_awaited_with(url, platform_name="bilibili")
    cover_loader.assert_awaited_once()
    video_loader.assert_awaited_once()
    denied_loader.assert_awaited_once()
