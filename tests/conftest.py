"""Shared fixtures for parser plugin tests."""

import json
import os
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig, TranslateConfig


@pytest.fixture
def plugin_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live-parser",
        action="store_true",
        help="Run opt-in parser smoke tests against public platform URLs.",
    )


@pytest.fixture
def make_parser_config(tmp_path: Path, plugin_dir: Path) -> Callable[..., PluginConfig]:
    schema = json.loads(
        (plugin_dir / "_conf_schema.json").read_text(encoding="utf-8-sig")
    )
    translation_defaults = {
        key: field["default"] for key, field in schema["translate"]["items"].items()
    }

    def create(name: str, **options: object) -> PluginConfig:
        settings = {"name": name, "use_proxy": False, "cookies": None, **options}
        config = SimpleNamespace(
            data_dir=tmp_path,
            cookie_dir=tmp_path,
            temp_dir=tmp_path,
            resource_dir=plugin_dir / "resources",
            timezone=UTC,
            max_duration=60,
            max_size=10 * 1024 * 1024,
            result_ttl=900,
            network=SimpleNamespace(
                common_timeout=1,
                download_retry_times=1,
                download_timeout=60,
                source_max_size=10,
                source_max_minute=1,
                proxy="",
            ),
            translate=TranslateConfig({**translation_defaults, "card_auto": False}),
            context=None,
            rules=SimpleNamespace(debounce_interval=0),
            collection=SimpleNamespace(
                max_comments=0, fetch_comment_replies=True, search_count=10
            ),
            send=SimpleNamespace(
                card_page_height=1760,
                card_text_limit=2000,
                markdown_threshold=5000,
                single_media_mode="smart",
                attach_images=schema["send"]["items"]["attach_images"]["default"],
                card_theme=os.environ.get("PARSER_TEST_CARD_THEME", "original"),
                forward_threshold=4,
                forward_batch_size=10,
                show_download_fail_tip=True,
                recall_results=True,
            ),
            parser=SimpleNamespace(**{name: SimpleNamespace(**settings)}),
        )
        config.get_cookies = MethodType(PluginConfig.get_cookies, config)
        config.set_cookies = MethodType(PluginConfig.set_cookies, config)
        config.save_config = Mock()
        getattr(config.parser, name).raw_data = lambda: settings
        return cast(PluginConfig, config)

    return create
