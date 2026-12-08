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
    # 音乐卡片里 musicUrl 是直链（如网易云 song/media/outer/url），
    # 直接下它等于跳过音质选择、也不出正常卡片；优先取页面地址。
    ("music", "jumpUrl"),
    ("music", "url"),
    ("music", "musicUrl"),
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

DIRECT_MEDIA_HINTS = (
    "music.163.com/song/media/outer/url",
    ".mp3",
    ".m4a",
    ".flac",
)


def _is_direct_media(url: str) -> bool:
    """判断是否为可直接下载的媒体直链（这类地址会跳过解析与音质选择）"""
    lowered = url.lower()
    return any(hint in lowered for hint in DIRECT_MEDIA_HINTS)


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
            if keyword in url and not _is_direct_media(url):
                return url

    # 兜底：宁可走页面解析（能出卡片、能问音质），也不要直接拿媒体直链
    for url in candidates:
        if not _is_direct_media(url):
            return url

    return candidates[0]


URL_WITH_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[A-Za-z0-9._~%&=+:/;,#@!$()*-]*")


def redact_url_params(text: str) -> str:
    """去掉文本中 URL 的查询参数，用于对外发送的提示文案。

    小红书 xsec_token 之类的分享凭证挂在查询串上，整串回显到群里既难看，
    又可能被他人拿去复用。只匹配 ASCII 查询串，避免吞掉紧跟的中文标点。
    """
    return URL_WITH_QUERY_RE.sub(r"\1", text)
