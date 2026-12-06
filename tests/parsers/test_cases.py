"""Check every maintained input with its platform's registered matchers."""

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, PARSERS, Case


@pytest.mark.parametrize(
    ("platform", "case"),
    [
        pytest.param(platform, case, id=f"{platform}.{name}")
        for platform, entries in CASES.items()
        for name, case in entries.items()
    ],
)
def test_platform_accepts_or_rejects_input(platform: str, case: Case):
    parser = PARSERS[platform]
    if case.reject:
        with pytest.raises(ParseException):
            parser.search_url(case.url)
    else:
        parser.search_url(case.url)
