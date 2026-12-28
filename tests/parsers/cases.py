"""Provide shared parser URL cases and download assertions."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    Content,
    MarkdownContent,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.utils.gallery import iter_content_items


@dataclass(frozen=True, slots=True)
class Case:
    url: str
    desc: str
    expected_part: int | None = None
    live: bool = False
    media: str | None = None
    code_language: str | None = None
    table_shapes: list[list[int]] | None = None
    reference_ids: list[str] | None = None


with Path(__file__).with_suffix(".toml").open("rb") as file:
    CASES = {
        platform: {name: Case(**fields) for name, fields in entries.items()}
        for platform, entries in tomllib.load(file).items()
    }

PARSERS = {parser.platform.name: parser for parser in BaseParser.get_all_subclass()}


def contents_of_type[T: Content](result: Post, content_type: type[T]) -> list[T]:
    """Select parsed leaf content of the expected type in its original order.

    Args:
        result: Parsed result to inspect.
        content_type: Type whose instances should be selected.

    Returns:
        Contents matching the requested type.
    """
    return [
        item
        for item in iter_content_items(result.contents)
        if isinstance(item, content_type)
    ]


def body_text(result: Post) -> str:
    """Join the article's text, code, tables, and formulas in source order.

    Args:
        result: Parsed article or post.

    Returns:
        Ordered article text used in fixture assertions.
    """
    return "\n".join(
        item.text
        for item in result.contents
        if isinstance(item, (TextContent, MarkdownContent))
    )


def case_params(platform: str, *names: str):
    return [
        pytest.param(CASES[platform][name], id=f"{platform}.{name}") for name in names
    ]


def download_calls(downloader, suffix: str):
    """Return recorded calls for the requested output suffix.

    Args:
        downloader: Mock for the direct HTTP downloader.
        suffix: File extension requested by the parser.

    Returns:
        Matching calls in their original order.
    """
    return [
        call
        for call in downloader.download.call_args_list
        if (
            call.kwargs.get("default_suffix")
            or Path(call.kwargs.get("file_name") or "").suffix
        )
        == suffix
    ]
