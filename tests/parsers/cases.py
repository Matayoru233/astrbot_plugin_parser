"""Provide shared parser URL cases and download assertions."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser


@dataclass(frozen=True, slots=True)
class Case:
    url: str
    desc: str
    reject: bool = False
    expected_part: int | None = None
    live: bool = False
    media: str | None = None
    webui: bool = True


with Path(__file__).with_suffix(".toml").open("rb") as file:
    CASES = {
        platform: {name: Case(**fields) for name, fields in entries.items()}
        for platform, entries in tomllib.load(file).items()
    }

PARSERS = {parser.platform.name: parser for parser in BaseParser.get_all_subclass()}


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
