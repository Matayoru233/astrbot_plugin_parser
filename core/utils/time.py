"""Format timestamps for compact display."""

from datetime import datetime, tzinfo
from time import time


def format_friendly_time(
    timestamp: int | float | None, timezone: tzinfo, *, now: float | None = None
) -> str:
    """Format a Unix timestamp as a short Chinese time label.

    Args:
        timestamp: Time in seconds since the Unix epoch.
        timezone: Timezone used to determine calendar dates and clock times.
        now: Optional reference time in Unix seconds. Defaults to the current time.

    Returns:
        A relative or compact calendar label, or an empty string for missing or
        invalid timestamps.
    """
    if timestamp is None:
        return ""
    now = time() if now is None else now
    try:
        posted_at = datetime.fromtimestamp(timestamp, timezone)
        current = datetime.fromtimestamp(now, timezone)
    except (OverflowError, OSError, ValueError):
        return ""

    elapsed = now - timestamp
    days_ago = (current.date() - posted_at.date()).days
    if 0 <= elapsed < 60:
        return "刚刚"
    if 60 <= elapsed < 3600:
        return f"{int(elapsed // 60)}分钟前"
    if 3600 <= elapsed < 6 * 3600:
        return f"{int(elapsed // 3600)}小时前"
    if days_ago == 0:
        return posted_at.strftime("%H:%M")
    if days_ago == 1:
        return "昨天"
    if 2 <= days_ago < 7:
        return f"{days_ago}天前"
    if posted_at.year == current.year:
        return posted_at.strftime("%m-%d")
    return posted_at.strftime("%Y-%m-%d")
