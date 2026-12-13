"""Normalize comment fields from platform responses."""

import json
import re
from collections.abc import Collection, Mapping
from typing import Any

from aiohttp import ClientError, ClientSession

from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import ImageContent, MediaSource, StickerContent, TextContent
from .article import article_contents
from .url import is_trusted_https_url
from .webpage import read_page_body


async def fetch_comment_json(
    session: ClientSession, url: str, method: str = "GET", **kwargs: Any
) -> dict[str, Any]:
    """Read an optional comment response without following redirects.

    Args:
        session: The platform's HTTP session.
        url: The platform's comment endpoint.
        method: The endpoint's HTTP method.
        **kwargs: Request parameters, headers, or JSON body.

    Returns:
        The response object, or an empty mapping if comments are unavailable.
    """
    try:
        async with session.request(
            method, url, allow_redirects=False, **kwargs
        ) as response:
            if response.status != 200:
                return {}
            payload = json.loads(await read_page_body(response))
    except (ClientError, TimeoutError, ValueError, RecursionError, ParseException):
        return {}
    return payload if isinstance(payload, dict) else {}


def html_comment_content(
    html: str, url: str, hosts: tuple[str, ...], downloader: AiohttpDownloader
) -> tuple[str, tuple[MediaSource, ...]]:
    """Extract visible comment text and deferred sources for trusted images.

    Args:
        html: Comment HTML.
        url: The containing post URL.
        hosts: Approved image hosts.
        downloader: Owner of the deferred media requests.

    Returns:
        Plain text and the images in display order.
    """
    contents = article_contents(html, url, hosts, downloader)
    return (
        "\n".join(
            item.text.strip() for item in contents if isinstance(item, TextContent)
        ),
        tuple(item.origin for item in contents if isinstance(item, ImageContent)),
    )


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
