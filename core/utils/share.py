"""Extract target links from share cards."""

import html
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .url import is_trusted_https_url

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

QQ_CARD_TARGET_KEYS = (
    "jump_url",
    "jumpurl",
    "qqdocurl",
    "pcjumpurl",
    "legacyurl",
    "targeturl",
    "shareurl",
    "sourceurl",
    "musicurl",
    "_url",
    "url",
)
QQ_CARD_ASSET_KEYS = {
    "attachments",
    "avatar",
    "cover",
    "icon",
    "image",
    "img",
    "logo",
    "pic",
    "preview",
    "source_logo",
    "sourcelogo",
}
QQ_CARD_FIELD_RE = re.compile(r"^\s*([a-zA-Z0-9_]+)\s*[:：]\s*(.+)$")

# Bound decoded card payloads so an oversized card cannot block the event loop or
# exhaust memory while its fields are collected.
_CARD_JSON_MAX_BYTES = 256 * 1024
_CARD_LIST_MAX_ITEMS = 32

# Fields that describe where a share card comes from, used to identify its platform
# when the card carries no usable target link. Only explicit source/application
# fields are used; free-form descriptions and titles must not identify a platform.
QQ_SHARE_SOURCE_KEYS = (
    "source",
    "sourcename",
    "source_name",
    "appname",
    "app_name",
    "app",
    "prompt",
    "tag",
    "subsource",
)
QQ_SHARE_TITLE_KEYS = ("title", "summary", "brief", "prompt")
QQ_SHARE_TITLE_PREFIX_RE = re.compile(
    r"^\[(?:QQ小程序|QQ小程|小程序|分享[^\]]*|卡片消息)\]\s*"
)
# Remove only invisible/format characters that cannot distinguish titles. ZWJ
# (U+200D) and ZWNJ (U+200C) are meaningful (e.g. emoji sequences) and kept.
_ZW_RE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
# Media platforms a title-only card may be resolved against. Only platforms whose
# parser implements search can actually be used.
QQ_SHARE_PLATFORMS = (("bilibili", re.compile(r"哔哩|bilibili|b站", re.IGNORECASE)),)


@dataclass(frozen=True, slots=True)
class QQShareCard:
    """Public fields of a QQ share card that carries no usable target URL."""

    platform: str
    title: str


@dataclass(frozen=True, slots=True)
class QQChannelCard:
    """Public fields needed to resolve a QQ Channel post card."""

    url: str
    feed_id: str = ""
    title: str = ""
    cover: str = ""


def extract_qqchannel_card(data: object) -> QQChannelCard | None:
    """Read the channel target and its matching metadata from a QQ card.

    Args:
        data: QQ JSON card or the official adapter's card wrapper.

    Returns:
        The validated public fields, or None for other cards.
    """
    pending = [data]
    for _ in range(64):
        if not pending:
            return None
        payload = pending.pop()
        if isinstance(payload, str) and len(payload) <= _CARD_JSON_MAX_BYTES:
            try:
                pending.append(json.loads(payload))
            except (ValueError, RecursionError):
                continue
        elif isinstance(payload, list):
            pending.extend(reversed(payload[:_CARD_LIST_MAX_ITEMS]))
        elif isinstance(payload, dict):
            meta = payload.get("meta")
            feed = meta.get("feed") if isinstance(meta, dict) else None
            if not isinstance(feed, dict):
                pending.extend(
                    payload[key]
                    for key in ("ark_data", "ark", "kv", "value")
                    if key in payload
                )
                continue
            url = feed.get("jumpUrl")
            if (
                not isinstance(url, str)
                or len(url) > 8192
                or not is_trusted_https_url(url, ("pd.qq.com",), allow_fragment=False)
            ):
                continue
            parsed = urlsplit(url)
            if parsed.hostname != "pd.qq.com" or parsed.path != "/qqweb/qunpro/share":
                continue
            params = (
                parse_qs(parsed.query, max_num_fields=128)
                if parsed.query.count("&") < 128
                else {}
            )
            if not any(
                len(values) == 1 and re.fullmatch(pattern, values[0])
                for key, pattern in (
                    ("contentID", r"[A-Za-z0-9_-]{1,128}"),
                    ("attaContentID", r"[A-Fa-f0-9]{1,128}"),
                )
                if (values := params.get(key))
            ):
                continue
            business = feed.get("busiData")
            if isinstance(business, str) and len(business) <= 32768:
                try:
                    business = json.loads(business)
                except (ValueError, RecursionError):
                    business = None
            share = (
                business.get("share_biz_data") if isinstance(business, dict) else None
            )
            feed_id = (
                share.get("feed_id") if isinstance(share, dict) else None
            ) or feed.get("ark_reserved3")
            title = feed.get("title") or payload.get("prompt")
            cover = feed.get("cover")
            return QQChannelCard(
                url=url,
                feed_id=feed_id
                if isinstance(feed_id, str)
                and re.fullmatch(r"B_[A-Za-z0-9_-]{1,190}", feed_id)
                else "",
                title=" ".join(title.removeprefix("[分享帖子]").split())[:300]
                if isinstance(title, str)
                else "",
                cover=cover if isinstance(cover, str) and len(cover) <= 8192 else "",
            )
    return None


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


def extract_qq_card_url(text: str, raw_data: object = None) -> str | None:
    """Extract a target URL from a QQ Official share card.

    Args:
        text: Plain message or quoted text exposed by AstrBot.
        raw_data: Raw QQ message payload or quoted message element.

    Returns:
        The preferred jump URL, or None if no card target is present.
    """
    data = raw_data if isinstance(raw_data, dict) else {}
    ark = data.get("ark_data") or data.get("ark")
    is_card = str(data.get("message_type")) == "3"
    if not ark and not is_card and "卡片消息" not in text:
        return None

    # Ark fields can be direct keys or entries in a key/value list.
    fields: list[tuple[str, str]] = []
    pending = [ark or data] if ark or is_card else []
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            key, value = node.get("key"), node.get("value")
            if isinstance(key, str) and key.lower() in QQ_CARD_ASSET_KEYS:
                continue
            if isinstance(key, str) and isinstance(value, str):
                fields.append((key.lower(), value))
            for key, value in node.items():
                name = key.lower()
                if name in QQ_CARD_TARGET_KEYS and isinstance(value, str):
                    fields.append((name, value))
            pending.extend(
                value
                for key, value in reversed(node.items())
                if key.lower() not in QQ_CARD_ASSET_KEYS
            )
        elif isinstance(node, list):
            pending.extend(reversed(node[:_CARD_LIST_MAX_ITEMS]))
        elif (
            isinstance(node, str)
            and len(node) <= _CARD_JSON_MAX_BYTES
            and node.lstrip().startswith(("{", "["))
        ):
            try:
                pending.append(json.loads(node))
            except (ValueError, RecursionError):
                continue

    for line in text.splitlines():
        if match := QQ_CARD_FIELD_RE.match(line):
            fields.append((match[1].lower(), match[2]))

    for target_key in QQ_CARD_TARGET_KEYS:
        for key, value in fields:
            if key == target_key:
                # Preserve percent escapes within an already usable URL.
                cleaned = value.strip().replace("\\/", "/")
                if match := URL_RE.search(cleaned) or URL_RE.search(unquote(cleaned)):
                    return match.group(0)
    return None


def _collect_share_fields(
    text: str, raw_data: object = None
) -> list[tuple[str, str]] | None:
    """Flatten a QQ share card into lower-cased key/value pairs.

    Returns:
        The collected fields, or None when the input is not a share card at all.
    """
    data = raw_data if isinstance(raw_data, dict) else {}
    ark = data.get("ark_data") or data.get("ark")
    is_card_message = str(data.get("message_type")) == "3"
    if not ark and not is_card_message and "卡片消息" not in text:
        return None

    pairs: list[tuple[str, str]] = []
    pending: list[object] = [ark or data] if ark or is_card_message else []
    seen = 0
    while pending and seen < 2048:
        seen += 1
        node = pending.pop()
        if isinstance(node, dict):
            key, value = node.get("key"), node.get("value")
            if isinstance(key, str) and isinstance(value, str):
                pairs.append((key.lower(), value))
            for name, item in node.items():
                if not isinstance(name, str) or name in ("key", "value"):
                    continue
                if isinstance(item, str):
                    pairs.append((name.lower(), item))
                elif isinstance(item, (dict, list)):
                    pending.append(item)
        elif isinstance(node, list):
            pending.extend(reversed(node[:_CARD_LIST_MAX_ITEMS]))
        elif (
            isinstance(node, str)
            and len(node) <= _CARD_JSON_MAX_BYTES
            and node.lstrip().startswith(("{", "["))
        ):
            try:
                pending.append(json.loads(node))
            except (ValueError, RecursionError):
                continue

    for line in text.splitlines():
        if match := QQ_CARD_FIELD_RE.match(line):
            pairs.append((match[1].lower(), match[2]))
    return pairs


def _first_share_value(pairs: list[tuple[str, str]], keys: tuple[str, ...]) -> str:
    for key in keys:
        for name, value in pairs:
            if name == key and value.strip():
                return value.strip()
    return ""


def _detect_share_platform(pairs: list[tuple[str, str]]) -> str:
    sources = " ".join(value for name, value in pairs if name in QQ_SHARE_SOURCE_KEYS)
    for platform, pattern in QQ_SHARE_PLATFORMS:
        if pattern.search(sources):
            return platform
    return ""


def normalize_card_title(title: str) -> str:
    """Normalize a card or search title for exact comparison.

    Only markup, HTML entities, invisible characters, character width and case are
    folded; meaningful punctuation, symbols and underscores are preserved so
    different titles never collide or share a debounce key.
    """
    text = html.unescape(re.sub(r"<[^>]+>", "", title))
    text = _ZW_RE.sub("", text)
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(text.split())


_SEARCH_KEYWORD_DECOR_RE = re.compile(r"[^\w\s]+")
_SEARCH_KEYWORD_BRACKET_RE = re.compile(
    r"[《「『【\[（(]([^》」』】\]）)]+)[》」』】\]）)]"
)
_MAX_SEARCH_KEYWORDS = 3


def search_title_keywords(title: str) -> list[str]:
    """Build recall-oriented search keywords from a card title.

    The full title is tried first. If it yields no exact match the caller may retry
    with a de-decorated variant and the longest bracketed phrase. Keywords are only
    recall aids: callers must still accept a result only on an exact title match.
    """
    base = " ".join(html.unescape(re.sub(r"<[^>]+>", "", title)).split())
    if not base:
        return []
    values = [base, " ".join(_SEARCH_KEYWORD_DECOR_RE.sub(" ", base).split())]
    values.extend(
        sorted(
            (
                match.group(1).strip()
                for match in _SEARCH_KEYWORD_BRACKET_RE.finditer(base)
            ),
            key=len,
            reverse=True,
        )
    )
    keywords: list[str] = []
    for value in values:
        if value and value not in keywords:
            keywords.append(value)
        if len(keywords) >= _MAX_SEARCH_KEYWORDS:
            break
    return keywords


def extract_qq_share_card(text: str, raw_data: object = None) -> QQShareCard | None:
    """Read the platform and title of a QQ share card that has no usable URL.

    Official QQ bots often deliver a Bilibili share card with only a title: the
    jump link is stripped for security. This returns enough metadata to resolve
    such a card through a platform title search.

    Args:
        text: Plain message or quoted text exposed by AstrBot.
        raw_data: Raw QQ message payload or quoted message element.

    Returns:
        The detected platform and title, or None when the card cannot be resolved
        by a title search.
    """
    pairs = _collect_share_fields(text, raw_data)
    if not pairs:
        return None
    platform = _detect_share_platform(pairs)
    if not platform:
        return None
    raw_title = _first_share_value(pairs, QQ_SHARE_TITLE_KEYS)
    title = " ".join(QQ_SHARE_TITLE_PREFIX_RE.sub("", raw_title).split())
    if not title:
        return None
    return QQShareCard(platform=platform, title=title[:300])
