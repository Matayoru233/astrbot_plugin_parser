"""Run opt-in smoke tests against the public URLs in cases.toml."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.models import MediaSource
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, PARSERS, Case


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "case"),
    [
        pytest.param(platform, case, id=f"{platform}.{name}")
        for platform, entries in CASES.items()
        for name, case in entries.items()
        if case.live
    ],
)
async def test_live_parser(
    platform: str,
    case: Case,
    request: pytest.FixtureRequest,
    make_parser_config: Callable[..., PluginConfig],
    plugin_dir: Path,
):
    if not request.config.getoption("--live-parser"):
        pytest.skip("Run with --live-parser to enable network access")

    schema_path = plugin_dir / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))
    items = schema["parsers_template"]["templates"][platform]["items"]
    options = {
        name: item["default"] for name, item in items.items() if "default" in item
    }
    config = make_parser_config(platform, **options)
    config.network.common_timeout = 15
    config.max_duration = 10 * 60
    config.rules.source_max_size = 30
    config.max_size = 30 * 1024 * 1024

    async with AsyncExitStack() as resources:
        parser = PARSERS[platform](config)
        resources.push_async_callback(parser.close_session)

        async with asyncio.timeout(90):
            keyword, match = parser.search_url(case.url)
            result = await parser.parse(keyword, match)
            media = [item for item in result.contents if isinstance(item, MediaSource)]
            downloads: list[Awaitable[Path | None]] = [
                item.get_path() for item in media
            ]
            if result.author:
                downloads.append(result.author.get_avatar_path())
            downloads.extend(
                item.cover.get_path()
                for item in result.video_contents
                if item.cover is not None
            )
            paths = await asyncio.gather(*downloads, return_exceptions=True)

        assert result.platform.name == platform
        assert result.title or result.text or result.contents
        if case.media is not None:
            assert getattr(result, f"{case.media}_contents", ()), (
                f"Missing {case.media} content"
            )
        if case.expected_part is not None:
            assert result.url
            page_num = parse_qs(urlsplit(result.url).query).get("p", ["1"])[0]
            assert int(page_num) == case.expected_part
        for path in paths[: len(media)]:
            if isinstance(path, BaseException):
                raise path
            assert path is not None and path.is_file() and path.stat().st_size > 0
