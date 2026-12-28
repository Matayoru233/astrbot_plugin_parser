"""Run opt-in smoke tests against the public URLs in cases.toml."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
    MediaContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.utils.gallery import iter_content_items
from data.plugins.astrbot_plugin_parser.core.utils.markdown import render_markdown
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    PARSERS,
    Case,
    contents_of_type,
)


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
    config.max_size = 30 * 1024 * 1024

    async with AsyncExitStack() as resources:
        parser = PARSERS[platform](config)
        resources.push_async_callback(parser.close_session)

        async with asyncio.timeout(90):
            keyword, match = parser.search_url(case.url)
            result = await parser.parse(keyword, match)
            media = [
                item.source
                for item in iter_content_items(result.contents)
                if isinstance(item, MediaContent)
            ]
            downloads: list[Awaitable[Path | None]] = [
                item.get_path() for item in media
            ]
            if result.author and result.author.avatar is not None:
                downloads.append(result.author.avatar.get_path())
            downloads.extend(
                item.cover.get_path()
                for item in contents_of_type(result, VideoContent)
                if item.cover is not None
            )
            paths = await asyncio.gather(*downloads, return_exceptions=True)

        assert result.platform.name == platform
        assert result.title or result.contents
        if case.reference_ids is not None:
            assert [post.source_id for post in result.iter_referenced_posts()] == (
                case.reference_ids
            )
        if case.media is not None:
            content_type = {"img": ImageContent, "video": VideoContent}[case.media]
            assert contents_of_type(result, content_type), (
                f"Missing {case.media} content"
            )
        if case.code_language is not None or case.table_shapes is not None:
            html = "".join(
                fragment
                for item in contents_of_type(result, MarkdownContent)
                for fragment in render_markdown(item.text)
            )
            article = BeautifulSoup(html, "html.parser")
            if case.code_language is not None:
                assert any(
                    code.get_text(strip=True)
                    and f"language-{case.code_language}"
                    in code.get_attribute_list("class")
                    for code in article.select("pre > code")
                ), f"Missing {case.code_language} code block"
            if case.table_shapes is not None:
                assert [
                    [len(table.select("tr")), len(table.select("thead th"))]
                    for table in article.select("table")
                ] == case.table_shapes
        if case.expected_part is not None:
            assert result.url
            page_num = parse_qs(urlsplit(result.url).query).get("p", ["1"])[0]
            assert int(page_num) == case.expected_part
        for path in paths[: len(media)]:
            if isinstance(path, BaseException):
                raise path
            assert path is not None and path.is_file() and path.stat().st_size > 0
