"""Check relative labels and date boundaries for short time display."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from data.plugins.astrbot_plugin_parser.core.utils.time import format_friendly_time


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(seconds=30), "刚刚"),
        (timedelta(minutes=25), "25分钟前"),
        (timedelta(hours=2), "2小时前"),
        (timedelta(hours=6), "09:00"),
        (timedelta(days=1), "昨天"),
        (timedelta(days=2), "2天前"),
        (timedelta(days=7), "12-06"),
        (timedelta(days=365), "2025-12-13"),
        (timedelta(hours=-1), "16:00"),
    ],
)
def test_friendly_time_formats_in_the_selected_timezone(age, expected):
    timezone = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 12, 13, 15, tzinfo=timezone)
    posted_at = now - age

    assert (
        format_friendly_time(posted_at.timestamp(), timezone, now=now.timestamp())
        == expected
    )


def test_friendly_time_omits_invalid_or_missing_timestamps():
    timezone = ZoneInfo("Asia/Shanghai")
    assert format_friendly_time(None, timezone) == ""
    assert format_friendly_time(10**30, timezone) == ""
