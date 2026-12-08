"""Extract target links from share cards."""

import json
import re
from typing import Any
from urllib.parse import unquote

URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")

PRIORITY_PATHS = (
    ("miniapp", "legacyUrl"),
    ("miniapp", "pcJumpUrl"),
    ("miniapp", "jumpUrl"),
    ("miniapp", "sourceUrl"),
    ("miniapp", "url"),
    ("detail_1", "qqdocurl"),
    ("detail_1", "jumpUrl"),
    ("detail_1", "url"),
    ("detail_1", "sourceUrl"),
    ("detail_1", "shareUrl"),
    ("detail_1", "targetUrl"),
    ("news", "jumpUrl"),
    ("news", "url"),
    ("news", "sourceUrl"),
    ("news", "shareUrl"),
    ("music", "musicUrl"),
    ("music", "jumpUrl"),
    ("music", "url"),
)

PREFERRED_KEYWORDS = (
    "mobile.qzone.qq.com/l",
    "h5.qzone.qq.com/ugc/share",
    "m.qzone.qq.com",
    "user.qzone.qq.com",
    "qzone.qq.com",
    "b23.tv",
    "bili2233.cn",
    "bilibili.com",
    "xhslink.cn",
    "xhslink.com",
    "xiaohongshu.com",
)


def _iter_json_string_values(obj: Any):
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _iter_json_string_values(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_string_values(item)
    elif isinstance(obj, str):
        yield obj


def _clean_embedded_url(value: str) -> str:
    return unquote(value.strip().replace("\\/", "/"))


def extract_json_url(data: dict | str) -> str | None:
    """Extract a target URL from a JSON share card.

    Args:
        data: Decoded card data or its JSON representation.

    Returns:
        The preferred target URL, or None if the card contains no usable URL.
    """
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return None

    if not isinstance(data, dict):
        return None

    meta = data.get("meta")
    if not isinstance(meta, dict):
        meta = {}

    # Prefer the fields that explicitly identify the share target.
    for key1, key2 in PRIORITY_PATHS:
        node = meta.get(key1)
        if not isinstance(node, dict):
            continue
        value = node.get(key2)
        if not isinstance(value, str):
            continue
        match = URL_RE.search(_clean_embedded_url(value))
        if match:
            return match.group(0)

    # Some OneBot cards place the target URL in nested fields.
    candidates: list[str] = []
    for value in _iter_json_string_values(data):
        cleaned = _clean_embedded_url(value)
        candidates.extend(match.group(0) for match in URL_RE.finditer(cleaned))

    if not candidates:
        return None

    for keyword in PREFERRED_KEYWORDS:
        for url in candidates:
            if keyword in url:
                return url

    return candidates[0]
