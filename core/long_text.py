"""卡片正文截断与合并转发分段。

所有图文平台共用同一套规则：
- 正文不超过卡片字数上限（默认 2000 字）：卡片直接展示全文，不分页
- 正文超过卡片字数上限：卡片仅展示自然断句处截取的前 2000 字预览与提示，
  完整正文按 1200 字分段（防 QQ 单条消息截断），连同全部图片/媒体一起合并转发
- 若同时超过 Markdown 文件阈值（默认 5000 字）：在合并转发之后再附发完整 `.md` 文件
"""

from __future__ import annotations

from dataclasses import replace

from .models import (
    Content,
    GalleryContent,
    ImageContent,
    MarkdownContent,
    Post,
    TextContent,
)
from .utils.chat import iter_chat_contents

CARD_TEXT_LIMIT = 2000
"""默认的卡片正文字数上限，0 表示不限制。"""

FORWARD_TEXT_LIMIT = 1200
"""合并转发里每段正文的字数。

QQ 单条消息正文上限约 1200 字，超过部分会被客户端截掉，因此固定按这个值分段，
不开放为配置项。
"""

_SENTENCE_ENDS = "。！？；…!?;\n"
_SECTION_SEP = "\n\n"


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


def split_card_text(text: str, limit: int | None, *, total_chars: int | None = None) -> str:
    """Return the card preview that points at the forwarded full body.

    Args:
        text: Full plain-text body.
        limit: Maximum characters shown in the card; zero disables truncation.
        total_chars: Optional total character count shown in the hint.

    Returns:
        The text displayed in the card.
    """
    preview, _ = truncate_text(text, limit)
    limit = CARD_TEXT_LIMIT if limit is None or limit < 0 else limit
    if not limit or len(text) <= limit:
        return preview
    shown_total = total_chars if total_chars is not None else len(text)
    return f"{preview}…\n\n正文共 {shown_total} 字，完整内容见下方合并转发"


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


def extract_post_body(post: Post, contents: list[Content]) -> str:
    """Collect the full text body of a post in reading order.

    Includes ``post.title``, ``TextContent``/``MarkdownContent``, and image
    captions (``ImageContent.description``) when present so graphic posts
    (e.g. Weibo articles / Bilibili graphic dynamics) are counted accurately.
    """
    parts: list[str] = []
    title = (post.title or "").strip()
    if title:
        parts.append(title)
    for item in contents:
        if isinstance(item, (TextContent, MarkdownContent)):
            text = item.text.strip()
            if text:
                parts.append(text)
        elif isinstance(item, ImageContent):
            desc = item.description.strip()
            if desc:
                parts.append(desc)
        elif isinstance(item, GalleryContent):
            for entry in item.items:
                if isinstance(entry, ImageContent) and entry.description.strip():
                    parts.append(entry.description.strip())
    return _SECTION_SEP.join(parts)


def build_truncated_card_post(post: Post, contents: list[Content], limit: int) -> Post:
    """Build a single-card preview Post truncated to ``limit`` characters.

    Preserves author, metadata, comments, cover and up to 9 preview images,
    while replacing the long text body with a single truncated preview block
    pointing to the merged forward message below.
    """
    body = extract_post_body(post, contents)
    preview = split_card_text(body, limit)
    # Keep media items (non-text) in the preview card so the card still shows
    # the post's cover/gallery thumbnail nicely, while clearing image captions
    # that were already counted in ``body`` to avoid duplicating text.
    media_preview: list[Content] = []
    for item in contents:
        if isinstance(item, (TextContent, MarkdownContent)):
            continue
        if isinstance(item, ImageContent):
            media_preview.append(
                replace(item, description="") if item.description else item
            )
            continue
        if isinstance(item, GalleryContent):
            cleaned_items = tuple(
                replace(entry, description="")
                if isinstance(entry, ImageContent) and entry.description
                else entry
                for entry in item.items
            )
            media_preview.append(replace(item, items=cleaned_items))
            continue
        media_preview.append(item)

    # Title was folded into ``body`` for length counting (for platforms like
    # Douyin/Kuaishou/TikTok where the caption lives in ``title``). Avoid
    # rendering both the full title and the preview containing the title.
    return replace(
        post,
        title="",
        summary="",
        contents=[TextContent(preview), *media_preview],
    )


def build_forwarded_contents(post: Post, contents: list[Content]) -> list[Content]:
    """Build ordered full contents for merged forwarding (1200-char text shards).

    Preserves the original reading order between text paragraphs and media items
    while coalescing adjacent text blocks into ``FORWARD_TEXT_LIMIT`` chunks so
    QQ won't truncate long messages or create excessive tiny forward nodes.
    Referenced (quoted/reposted/embedded) posts are expanded in place with their
    reference heading, and galleries keep their structure (and soundtrack) so
    live-photo combining still applies.
    """
    ordered: list[Content] = []
    title = (post.title or "").strip()
    if title:
        ordered.append(TextContent(title))
    expanded = replace(post, contents=list(contents))
    for item in iter_chat_contents(expanded, describe_reference=True):
        if isinstance(item, (TextContent, MarkdownContent)):
            text = item.text.strip()
            if text:
                ordered.append(TextContent(text))
        elif isinstance(item, ImageContent):
            desc = item.description.strip()
            if desc:
                ordered.append(TextContent(desc))
                ordered.append(replace(item, description=""))
            else:
                ordered.append(item)
        elif isinstance(item, GalleryContent):
            entries: list[Content] = []
            for entry in item.items:
                if isinstance(entry, ImageContent) and entry.description.strip():
                    ordered.append(TextContent(entry.description.strip()))
                    entries.append(replace(entry, description=""))
                else:
                    entries.append(entry)
            ordered.append(replace(item, items=tuple(entries)))
        else:
            ordered.append(item)

    forwarded: list[Content] = []
    pending_text: list[str] = []

    def flush() -> None:
        if not pending_text:
            return
        merged = _SECTION_SEP.join(pending_text)
        pending_text.clear()
        forwarded.extend(TextContent(piece) for piece in split_forward_text(merged))

    for item in ordered:
        if isinstance(item, TextContent):
            pending_text.append(item.text)
        else:
            flush()
            forwarded.append(item)
    flush()
    return forwarded
