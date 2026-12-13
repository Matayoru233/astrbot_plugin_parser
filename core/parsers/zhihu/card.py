"""Format Zhihu card text and display metadata."""

import re
from datetime import datetime, tzinfo

from .common import join_sections
from .content import html_to_text, normalize_text
from .models import BodyBlock, BodyItem

_SENTENCE_ENDS = "。！？；…!?;"


def card_body(
    blocks: list[BodyItem], fallback: str, limit: int | None
) -> tuple[str | None, bool]:
    """Build the card body, indicating whether to forward its full text.

    Args:
        blocks: Body blocks in document order.
        fallback: Plain text to use when there are no text blocks.
        limit: Maximum body length, with zero disabling truncation.

    Returns:
        The displayed body and whether it was truncated.
    """
    text = (
        join_sections(
            [
                block.value
                for block in blocks
                if isinstance(block, BodyBlock) and block.kind in {"text", "quote"}
            ]
        )
        or fallback.strip()
    )
    limit = limit if limit is not None and limit >= 0 else 2000
    if not limit or len(text) <= limit:
        return text or None, False

    preview = text[:limit]
    last_break = max(preview.rfind(mark) for mark in _SENTENCE_ENDS)
    if last_break >= limit // 2:
        preview = preview[: last_break + 1]
    return f"{preview.rstrip()}…\n\n正文共 {len(text)} 字，完整内容见下方合并转发", True


def summarize(*sources: str) -> str | None:
    """Read the first usable source and shorten it for the card.

    Args:
        sources: HTML or plain text in preferred display order.

    Returns:
        A short summary when a source contains readable text.
    """
    for source in sources:
        text = (
            html_to_text(source)
            if re.search(r"<[A-Za-z!/][^>]*>", source)
            else normalize_text(source)
        )
        for prefix in (
            "问题描述:",
            "回答正文:",
            "默认排序首条回答:",
            "专栏:",
            "标题:",
            "问题:",
        ):
            if text.startswith(prefix):
                text = text.removeprefix(prefix).strip()
                break
        if not text:
            continue
        if len(text) <= 80:
            return text
        last_break = max(text[:81].rfind(mark) for mark in _SENTENCE_ENDS)
        if last_break >= 40:
            return text[: last_break + 1].strip()
        return text[:80].rstrip(" ，,；;。！？!?、") + "…"
    return None


def card_info(kind: str, *stats: tuple[str, int | None], column: str = "") -> str:
    """Format the content type and available metrics for a card."""
    tokens = [kind]
    if column:
        tokens.append(column[:12].rstrip() + "…" if len(column) > 12 else column)
    for label, value in stats:
        if value is None:
            continue
        if abs(value) >= 100_000_000:
            count = f"{value / 100_000_000:.1f}".rstrip("0").rstrip(".") + "亿"
        elif abs(value) >= 10_000:
            count = f"{value / 10_000:.1f}".rstrip("0").rstrip(".") + "万"
        else:
            count = str(value)
        tokens.append(f"{label} {count}")
    return " · ".join(tokens)


def format_timestamp(timestamp: int | None, timezone: tzinfo) -> str:
    """Format an API timestamp using the configured timezone."""
    if timestamp is None or timestamp <= 0:
        return ""
    if timestamp >= 10**12:
        timestamp //= 1000
    try:
        return datetime.fromtimestamp(timestamp, timezone).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""
