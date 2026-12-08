"""Shared fixtures for parser plugin tests."""

from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig


@pytest.fixture
def make_parser_config(tmp_path: Path) -> Callable[..., PluginConfig]:
    def create(name: str, **options: object) -> PluginConfig:
        settings = {"name": name, "use_proxy": False, "cookies": None, **options}
        config = SimpleNamespace(
            data_dir=tmp_path,
            cookie_dir=tmp_path,
            temp_dir=tmp_path,
            timezone=UTC,
            emoji_cdn="https://example.invalid/emoji",
            emoji_style="FACEBOOK",
            max_duration=60,
            max_size=10 * 1024 * 1024,
            network=SimpleNamespace(
                common_timeout=1, download_retry_times=1, download_timeout=60, proxy=""
            ),
            rules=SimpleNamespace(source_max_size=10, debounce_interval=0),
            search=SimpleNamespace(
                result_limit=10,
                cards_per_row=3,
                timeout=60,
                recall_results=True,
            ),
            send=SimpleNamespace(
                render_card=False,
                forward_threshold=4,
                audio_to_file=True,
                show_download_fail_tip=True,
                quality_prompt_timeout=30,
                card_text_limit=2000,
            ),
            parser=SimpleNamespace(**{name: SimpleNamespace(**settings)}),
        )
        return cast(PluginConfig, config)

    return create
