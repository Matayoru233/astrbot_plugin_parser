"""Normalize comment fields from platform responses."""

import re
from collections.abc import Collection, Mapping

from ..models import StickerContent, TextContent
from .url import is_trusted_https_url


def split_comment_body(
    text: str, stickers: Mapping[str, StickerContent]
) -> tuple[TextContent | StickerContent, ...]:
    """Preserve the order of text and platform stickers in a comment."""
    if not stickers:
        return (TextContent(text),) if text else ()
    pattern = (
        "("
        + "|".join(re.escape(key) for key in sorted(stickers, key=len, reverse=True))
        + ")"
    )
    return tuple(
        sticker if (sticker := stickers.get(part)) is not None else TextContent(part)
        for part in re.split(pattern, text)
        if part
    )


def comment_media_url(value: object, hosts: Collection[str]) -> str | None:
    """Resolve comment media on a platform CDN over HTTPS.

    Args:
        value: Raw media URL from a comment.
        hosts: Allowed host suffixes.

    Returns:
        A validated HTTPS URL when available, or None.
    """
    if not isinstance(value, str):
        return None
    url = re.sub(r"^(?:http:)?//", "https://", value)
    return url if is_trusted_https_url(url, hosts) else None


def parse_comment_count(value: object) -> int | None:
    """Read a nonnegative integer reported as a number or decimal string.

    Args:
        value: Raw count from the platform.

    Returns:
        The exact count when available, or None.
    """
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and (digits := value.strip()).isdecimal():
        try:
            return int(digits)
        except ValueError:
            return None
    return None
