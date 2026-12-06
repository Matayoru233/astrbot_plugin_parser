"""Shared site addresses and utilities for Zhihu."""

from typing import Any

BASE_URL = "https://www.zhihu.com"
ARTICLE_BASE_URL = "https://zhuanlan.zhihu.com"


def join_sections(sections: list[str]) -> str:
    """Join nonempty sections with paragraph breaks."""
    return "\n\n".join(section for section in sections if section).strip()


def safe_int(value: Any) -> int | None:
    """Convert numeric API values to integers, returning None when unavailable.

    Args:
        value: A number, numeric string, or other API value.

    Returns:
        The integer value, or None when the value cannot be converted.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            try:
                return int(float(stripped))
            except (ValueError, OverflowError):
                return None
    try:
        return int(value)
    except Exception:
        return None
