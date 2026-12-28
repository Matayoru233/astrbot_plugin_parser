"""Format post content for chat delivery and Markdown attachments."""

from collections.abc import Iterator
from html import escape
from urllib.parse import quote

from ..models import (
    Comment,
    Content,
    ImageContent,
    LinkContent,
    LiveRoomContent,
    MarkdownContent,
    MediaContent,
    MediaSource,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .gallery import iter_content_items
from .markdown import escape_markdown


def live_preview(room: LiveRoomContent) -> ImageContent | None:
    """Choose the current frame when live and the cover otherwise.

    Args:
        room: The source room and its available previews.

    Returns:
        The preferred available preview.
    """
    if room.status == "live":
        return room.keyframe or room.cover
    return room.cover or room.keyframe


def format_live_details(room: LiveRoomContent) -> str:
    """Format a live preview for text delivery.

    Args:
        room: Live room metadata in source order.

    Returns:
        Status and any available viewer count, categories, and tags.
    """
    status = {
        "live": "直播中",
        "offline": "未开播",
        "ended": "已结束",
        "unknown": "未知",
    }[room.status]
    lines = [f"直播状态 {status}"]
    if room.viewer_count is not None:
        lines.append(f"观看人数 {room.viewer_count:,}")
    elif room.viewer_label:
        lines.append(f"观看人数 {room.viewer_label}")
    if room.categories:
        lines.append("分区 " + " | ".join(room.categories))
    if room.tags:
        lines.append("标签 " + "、".join(room.tags))
    return "\n".join(lines)


def reference_heading(reference: PostReferenceContent) -> str:
    """Return the presentation label for a post reference.

    Args:
        reference: The quoted, reposted, or embedded work.

    Returns:
        The heading for that relationship.
    """
    return {"repost": "转发原帖", "quote": "引用原帖", "embed": "嵌入作品"}[
        reference.relation
    ]


def iter_chat_contents(
    post: Post, *, describe_reference: bool = False
) -> Iterator[Content]:
    """Yield content in order, expanding referenced posts.

    Args:
        post: Source post.
        describe_reference: Include a heading before each referenced post.

    Yields:
        Content from the post and its visible references.
    """
    for item in post.contents or ():
        if isinstance(item, PostReferenceContent):
            if describe_reference:
                heading = reference_heading(item)
                if item.post.author:
                    heading += f" · {item.post.author.name}"
                if item.post.title:
                    heading += f"\n{item.post.title}"
                yield TextContent(heading)
            yield from iter_chat_contents(
                item.post,
                describe_reference=describe_reference,
            )
        else:
            yield item


def _markdown_media_url(source: MediaSource | None) -> str:
    if source is None or not source.url.startswith(("https://", "http://")):
        return ""
    url = quote(source.url, safe=":/?#[]@!$&'()*+,;=%")
    return f"<{escape(url, quote=False)}>"


def format_post_markdown(post: Post, *, include_media_links: bool = True) -> str:
    """Format a post for Markdown attachment delivery.

    Args:
        post: Source post with its ordered content.
        include_media_links: Include remote image and video links.

    Returns:
        Markdown text ending with a newline.
    """
    blocks = []
    if post.title:
        title = escape_markdown(" ".join(post.title.splitlines()))
        blocks.append(f"# {title}")
    if post.author:
        blocks.append(escape_markdown(post.author.name))
    number = 0
    previous: Content | None = None
    for item in iter_content_items(iter_chat_contents(post, describe_reference=True)):
        match item:
            case TextContent() | MarkdownContent():
                text = (
                    item.markdown
                    if isinstance(item, TextContent) and item.markdown
                    else item.text
                )
                if isinstance(previous, StickerContent) and not previous.block:
                    blocks[-1] += text
                else:
                    blocks.append(text)
            case StickerContent():
                # An inline sticker belongs to its neighboring text rather than
                # acquiring its own Markdown paragraph.
                if not item.block and isinstance(
                    previous, (TextContent, MarkdownContent, StickerContent)
                ):
                    blocks[-1] += item.alt
                else:
                    blocks.append(item.alt)
            case LinkContent() | PollContent():
                blocks.append(item.plain_text)
            case LiveRoomContent():
                blocks.append(format_live_details(item))
            case MediaContent():
                number += 1
                parts = [f"**媒体 {number}**"]
                if include_media_links and isinstance(
                    item, (ImageContent, VideoContent)
                ):
                    url = _markdown_media_url(item.source)
                    if isinstance(item, ImageContent) and url:
                        alt = item.alt or item.description or f"图片 {number}"
                        alt = escape_markdown(" ".join(alt.split()))
                        parts.append(f"![{alt}]({url})")
                    elif isinstance(item, VideoContent) and url:
                        link_label = "视频"
                        parts[0] = f"[{link_label}]({url})"
                        cover = _markdown_media_url(item.cover)
                        if cover:
                            alt = escape_markdown(
                                " ".join(item.title.split()) or link_label
                            )
                            parts.append(f"[![{alt}]({cover})]({url})")
                label = (
                    getattr(item, "title", "")
                    or getattr(item, "description", "")
                    or getattr(item, "alt", "")
                )
                if label:
                    parts.append(escape_markdown(label))
                if (
                    isinstance(item, VideoContent)
                    and item.description != label
                    and item.description
                ):
                    parts.append(escape_markdown(item.description))
                blocks.append("\n\n".join(parts))
        previous = item
    return "\n\n".join(blocks) + "\n"


def reply_display_name(comment: Comment, parent: Comment | None) -> str:
    """Return a reply target when it needs to be shown in the current thread.

    Args:
        comment: The comment being displayed.
        parent: The root comment of this thread, if present.

    Returns:
        The target's display name, or an empty string for a direct root reply.
    """
    target = comment.reply_name.strip()
    if (
        parent is not None
        and comment.reply_id is not None
        and comment.reply_id == parent.source_id
    ):
        return ""
    if target and comment.text.lstrip().startswith(f"@{target}"):
        return ""
    return target


def format_chat_comments(post: Post) -> str:
    """Format selected comments and replies for text delivery.

    Args:
        post: Chat preview with selected comments and the source total.

    Returns:
        The comment section in display order.
    """
    heading = f"评论 {post.comment_count}" if post.comment_count is not None else "评论"
    lines = [heading]
    for comment in post.comments:
        for row in (comment, *comment.replies):
            details = [f"{row.like_count} 赞"] if row.like_count else []
            if device := row.device.strip():
                details.append(device)
            if row.author_liked:
                details.append("作者赞过")
            if row.author_replied:
                details.append("作者回复过")
            metadata = f"（{' · '.join(details)}）" if details else ""
            is_reply = row is not comment
            target = reply_display_name(row, comment if is_reply else None)
            reply = f" 回复 {target}" if target else ""
            indent = "  " if is_reply else ""
            lines.append(
                f"{indent}{row.author}{reply}{metadata}：{row.text or '[图片]'}"
            )
    return "\n".join(lines)
