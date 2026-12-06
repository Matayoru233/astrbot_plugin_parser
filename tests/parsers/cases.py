"""Load the shared parser URL cases."""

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
