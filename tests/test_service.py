from types import SimpleNamespace
from typing import ClassVar

import pytest

from data.plugins.astrbot_plugin_parser.core.models import Platform
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_enabled_platforms_follow_config_order(make_parser_config, monkeypatch):
    class TestParser:
        platform: ClassVar[Platform]
        _key_patterns = []
        login_flow = None

        def __init__(self, config):
            self.platform = self.__class__.platform

        async def close_session(self):
            return None

    class FirstParser(TestParser):
        platform = Platform("first", "First")

    class SecondParser(TestParser):
        platform = Platform("second", "Second")

    monkeypatch.setattr(
        BaseParser,
        "get_all_subclass",
        classmethod(lambda cls: [FirstParser, SecondParser]),
    )
    config = make_parser_config("first")
    config.parser = SimpleNamespace(enabled_platforms=lambda: ["second", "first"])
    service = ParserService(config)
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)

    await service.initialize()
    try:
        assert [platform.name for platform in service.enabled_platforms()] == [
            "second",
            "first",
        ]
    finally:
        await service.terminate()
