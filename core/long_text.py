"""卡片正文截断与合并转发分段。

所有图文平台共用同一套规则：
- 正文不超过卡片上限：卡片包含全文，只补发媒体
- 正文超过卡片上限：卡片只是预览，完整正文分段后与全部媒体一起合并转发

「正文」的来源按平台而定：有的平台把文案放 ``text``，有的（抖音、快手、视频号、
TikTok、Instagram、YouTube）只放 ``title``，所以两者都要算进去。微博文章与
B站图文动态把每段配文挂在 ``GraphicsContent.text`` 上，需要先摊平成普通正文，
否则这类结果永远统计不到字数。
"""

from __future__ import annotations

from .models import (
    Content,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    SendGroup,
    TextContent,
)

CARD_TEXT_LIMIT = 2000
"""默认的卡片正文字数上限，0 表示不限制。"""

FORWARD_TEXT_LIMIT = 1200
"""合并转发里每段正文的字数。

QQ 单条消息正文上限约 1200 字，超过部分会被客户端截掉，因此固定按这个值分段，
不开放为配置项。
"""

_SENTENCE_ENDS = "。！？；…!?;\n"
_SECTION_SEP = "\n\n"


def card_body(result: ParseResult) -> str:
    """Return the full body a card would show, joining title and text.

    Args:
        result: Parse result to inspect.

    Returns:
        The title and text joined by a blank line, without surrounding spaces.
    """
    parts = [
        (result.title or "").strip(),
        (result.text or "").strip(),
    ]
    return "\n\n".join(part for part in parts if part)


def truncate_text(text: str, limit: int | None) -> tuple[str, str]:
    """Cut text at a sentence end, returning the shown part and the rest.

    Args:
        text: Full plain-text body.
        limit: Maximum characters shown; zero disables truncation.

    Returns:
        The part to show and the remaining text, both stripped.
    """
    limit = CARD_TEXT_LIMIT if limit is None or limit < 0 else limit
    if not limit or len(text) <= limit:
        return text.strip(), ""

    cut = limit
    window = text[:limit]
    last_break = max(window.rfind(mark) for mark in _SENTENCE_ENDS)
    if last_break >= limit // 2:
        cut = last_break + 1
    return text[:cut].rstrip(), text[cut:].lstrip()


def split_card_text(text: str, limit: int | None) -> str:
    """Return the card preview that points at the forwarded full body.

    Args:
        text: Full plain-text body.
        limit: Maximum characters shown in the card; zero disables truncation.

    Returns:
        The text displayed in the card.
    """
    preview, _ = truncate_text(text, limit)
    limit = CARD_TEXT_LIMIT if limit is None or limit < 0 else limit
    if not limit or len(text) <= limit:
        return preview
    return f"{preview}…\n\n正文共 {len(text)} 字，完整内容见下方合并转发"


def split_forward_text(text: str, size: int = FORWARD_TEXT_LIMIT) -> list[str]:
    """Split forwarded text into chunks, preferring line breaks."""
    chunks: list[str] = []
    text = text.strip()
    size = max(1, size)
    while len(text) > size:
        end = text.rfind("\n", 0, size + 1)
        if end < size // 2:
            end = size
        chunk = text[:end].strip()
        if chunk:
            chunks.append(chunk)
        text = text[end:].strip()
    if text:
        chunks.append(text)
    return chunks


def _is_media(content: object) -> bool:
    return not isinstance(content, TextContent)


def _media_key(content: Content) -> object:
    """Identify the same media even when it is wrapped in a new content object."""
    if not _is_media(content):
        return None
    if isinstance(content, MediaSource):
        origin = content.origin
        if origin.url:
            return ("url", origin.url)
        if origin.path is not None:
            return ("path", str(origin.path))
        return ("media", id(origin))
    return ("content", id(content))


def _graphics(contents: list[Content]) -> list[GraphicsContent]:
    return [item for item in contents if isinstance(item, GraphicsContent)]


def _graphics_body(result: ParseResult, graphics: list[GraphicsContent]) -> str:
    """Join the per-picture captions into the document-order body.

    Weibo articles and Bilibili graphic dynamics hang a paragraph in front of each
    image, and leave whatever follows the last image in ``result.text``. Reading
    them title → captions → trailing text reproduces the original article order.
    """
    parts = [(result.title or "").strip()]
    parts.extend(item.text.strip() for item in graphics if item.text.strip())
    parts.append((result.text or "").strip())
    return _SECTION_SEP.join(part for part in parts if part)


def _ordered_contents(result: ParseResult) -> list[Content]:
    """Lay captions out as text blocks in front of their picture.

    The renderer draws a ``GraphicsContent`` caption above its image, so turning
    each pair into ``TextContent`` + ``ImageContent`` keeps both the reading order
    and the picture it belongs to.
    """
    ordered: list[Content] = []
    # The title leads the body, exactly like ``_graphics_body`` counted it.
    if (result.title or "").strip():
        ordered.append(TextContent(result.title.strip()))
    for content in result.contents:
        if isinstance(content, GraphicsContent):
            if content.text.strip():
                ordered.append(TextContent(content.text.strip()))
            ordered.append(
                ImageContent(
                    content.source,
                    dimensions=content.dimensions,
                    alt=content.alt,
                    size=content.size,
                    format=content.format,
                )
            )
        else:
            ordered.append(content)
    if (result.text or "").strip():
        ordered.append(TextContent(result.text.strip()))
    return ordered


def _interleave(ordered: list[Content]) -> list[Content]:
    """Coalesce neighbouring text into 1200-character shards, keeping media order.

    One picture per paragraph would otherwise produce one forwarded node per
    caption. Merging the runs of text between pictures keeps the node count close
    to the length of the article instead of the number of images.
    """
    forwarded: list[Content] = []
    pending: list[str] = []

    def flush() -> None:
        text = _SECTION_SEP.join(pending)
        pending.clear()
        forwarded.extend(TextContent(piece) for piece in split_forward_text(text))

    for content in ordered:
        if isinstance(content, TextContent):
            pending.append(content.text)
            continue
        flush()
        forwarded.append(content)
    flush()
    return forwarded


def _finish(result: ParseResult, preview: str, forwarded: list[Content]) -> None:
    """Swap the card body for its preview and queue the full content for forwarding."""
    result.title = ""
    result.text = preview
    result.card_truncated = True
    result.contents = forwarded

    # 重写转发组时，原 send_groups 里可能有不在 contents 中的媒体
    # （Pixiv 原图/PDF/GIF、B 站转发动态的图片和视频）。只保留纯文字组会把这些
    # 媒体整组丢掉，所以这里保留含唯一媒体的分组，同时过滤掉已进转发正文的
    # 重复媒体，避免封面或图片发两遍。
    seen_media = {
        key for content in forwarded if (key := _media_key(content)) is not None
    }
    preserved: list[SendGroup] = []
    for group in result.send_groups:
        kept: list[Content] = []
        for content in group.contents:
            key = _media_key(content)
            if key is not None:
                if key in seen_media:
                    continue
                seen_media.add(key)
            kept.append(content)
        if not kept:
            # 只用于触发卡片的空分组，或整组都是已转发媒体，直接丢弃。
            continue
        preserved.append(
            SendGroup(
                contents=kept,
                forward=group.forward,
                render_card=group.render_card,
                combined_video=group.combined_video,
                send_text=group.send_text,
                card=group.card,
            )
        )
    result.send_groups = [
        SendGroup(contents=list(forwarded), forward=True),
        *preserved,
    ]


def apply_long_text_rule(result: ParseResult, *, limit: int) -> bool:
    """Turn an over-long body into a card preview plus one forwarded full text.

    Parsers that already handled their own truncation (``card_truncated``) and
    multi-card results are left untouched.

    Args:
        result: Parse result to adjust in place.
        limit: Card text limit; zero disables truncation.

    Returns:
        Whether the result was rewritten.
    """
    if result.card_truncated or limit <= 0:
        return False
    if any(group.card is not None for group in result.send_groups):
        return False

    graphics = _graphics(result.contents)
    if graphics:
        body = _graphics_body(result, graphics)
        if len(body) <= limit:
            return False
        preview = split_card_text(body, limit)
        _finish(result, preview, _interleave(_ordered_contents(result)))
        return True

    body = card_body(result)
    if len(body) <= limit:
        return False

    preview = split_card_text(body, limit)
    # 卡片正文统一放 text；标题原本是文案主体的平台（抖音、快手等）清空 title，
    # 否则卡片会把预览段和完整标题各渲染一遍。
    media = [content for content in result.contents if _is_media(content)]
    forwarded: list[Content] = [
        TextContent(piece) for piece in split_forward_text(body)
    ]
    forwarded.extend(media)
    _finish(result, preview, forwarded)
    return True
