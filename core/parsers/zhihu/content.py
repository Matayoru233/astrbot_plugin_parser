"""Extract Zhihu body blocks and video references."""

import html
import re
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from bs4.element import NavigableString

from .common import join_sections, safe_int
from .models import Body, BodyBlock, BodyItem, VideoEntry

_MEDIA_ATTRS = (
    "src",
    "data-src",
    "data-original",
    "data-actualsrc",
    "data-default-watermark-src",
    "poster",
    "href",
)
_VIDEO_URL_KEYS = (
    "playUrl",
    "playUrlHd",
    "videoUrl",
    "src",
    "url",
    "originVideoUrl",
    "videoPlayUrl",
    "playlist",
)
_VIDEO_COVER_KEYS = (
    "cover",
    "coverUrl",
    "thumbnail",
    "thumbnailUrl",
    "imageUrl",
    "poster",
)


def pin_plain_text(pin: dict[str, Any]) -> str:
    content = pin.get("content")
    if isinstance(content, str):
        return normalize_text(content, keep_newlines=True)
    if content is None:
        return ""
    if isinstance(content, (dict, list)):
        value = _find_text_value(
            content,
            (
                "content",
                "text",
                "description",
                "title",
            ),
        )
        return normalize_text(value or "", keep_newlines=True)
    return normalize_text(str(content), keep_newlines=True)


def extract_content(
    html_text: str,
    initial_data: dict[str, Any],
    *,
    page_url: str,
) -> Body:
    candidates: list[BodyItem] = []

    if html_text.strip():
        media_soup = BeautifulSoup(html_text, "html.parser")
        candidates = _extract_ordered_body_blocks(media_soup, page_url=page_url)
        # Recover media in markup the ordered traversal skipped.
        for node in media_soup.find_all(["video", "source", "iframe"]):
            if video := _extract_video_entry_from_tag(node, page_url):
                candidates.append(video)

    candidates.extend(_extract_video_entries_from_state(initial_data, page_url))

    body_blocks: list[BodyItem] = []
    videos: dict[str, VideoEntry] = {}
    for item in candidates:
        if isinstance(item, VideoEntry):
            key = _media_key(item.url)
            if existing := videos.get(key):
                if not existing.cover_url:
                    existing.cover_url = item.cover_url
                continue
            videos[key] = item
        body_blocks.append(item)
    body_text = join_sections(
        [
            block.value
            for block in body_blocks
            if isinstance(block, BodyBlock) and block.kind in {"text", "quote"}
        ]
    )
    return Body(body_text, body_blocks)


def build_section_blocks(
    title: str | None,
    body_blocks: list[BodyItem],
    fallback_text: str,
) -> list[BodyItem]:
    normalized_fallback = normalize_text(
        fallback_text,
        keep_newlines=True,
    )
    if not body_blocks and not normalized_fallback:
        return []

    section_blocks: list[BodyItem] = []
    if title:
        section_blocks.append(BodyBlock("text", title))
    if body_blocks:
        if normalized_fallback and all(
            isinstance(block, VideoEntry) for block in body_blocks
        ):
            section_blocks.append(BodyBlock("text", normalized_fallback))
        section_blocks.extend(body_blocks)
        return section_blocks

    section_blocks.append(BodyBlock("text", normalized_fallback))
    return section_blocks


def _extract_ordered_body_blocks(
    root: Tag | BeautifulSoup,
    *,
    page_url: str,
) -> list[BodyItem]:
    body_blocks: list[BodyItem] = []
    text_blocks: list[str] = []
    seen_images: set[str] = set()
    _append_ordered_body_container(
        root,
        body_blocks,
        text_blocks,
        seen_images,
        page_url,
    )
    _flush_body_text_blocks(body_blocks, text_blocks)
    return _merge_adjacent_body_text_blocks(body_blocks)


def _append_ordered_body_container(
    node: Tag | BeautifulSoup,
    body_blocks: list[BodyItem],
    text_blocks: list[str],
    seen_images: set[str],
    page_url: str,
) -> None:
    for child in node.children:
        if isinstance(child, (Tag, NavigableString)):
            _append_ordered_body_node(
                child,
                body_blocks,
                text_blocks,
                seen_images,
                page_url,
            )


def _append_ordered_body_node(
    node: Tag | NavigableString,
    body_blocks: list[BodyItem],
    text_blocks: list[str],
    seen_images: set[str],
    page_url: str,
) -> None:
    if isinstance(node, NavigableString):
        text = normalize_text(str(node))
        if text:
            _append_text_block(text_blocks, text)
        return

    if not isinstance(node, Tag):
        return

    name = (node.name or "").lower()
    if not name or name in {
        "script",
        "style",
        "noscript",
        "audio",
        "svg",
    }:
        return

    if name in {"video", "source", "iframe"}:
        entry = _extract_video_entry_from_tag(node, page_url)
        if entry is None and name == "video":
            for source in node.find_all("source"):
                if entry := _extract_video_entry_from_tag(source, page_url):
                    break
        if entry is not None:
            _flush_body_text_blocks(body_blocks, text_blocks)
            body_blocks.append(entry)
        return

    if name == "img":
        _flush_body_text_blocks(body_blocks, text_blocks)
        _append_body_image_block(
            body_blocks,
            seen_images,
            _extract_image_url(node, page_url),
            node,
        )
        return

    if name == "br":
        if text_blocks:
            text_blocks[-1] = text_blocks[-1].rstrip() + "\n"
        return

    if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        _append_text_block(text_blocks, _node_text(node))
        return

    if name == "blockquote":
        if quote := _format_blockquote_text(_node_text(node, keep_newlines=True)):
            _flush_body_text_blocks(body_blocks, text_blocks)
            body_blocks.append(BodyBlock("quote", quote))
        return

    if name in {"ul", "ol"}:
        _append_text_block(
            text_blocks,
            _format_list_text(
                _collect_list_items(node),
                ordered=name == "ol",
            ),
        )
        return

    if name == "li":
        item_text = _node_text(node, keep_newlines=True)
        if item_text:
            _append_text_block(
                text_blocks,
                _format_list_text([item_text], ordered=False),
            )
        return

    if name == "pre":
        _append_text_block(
            text_blocks,
            _format_code_block(
                _extract_code_block(node),
                _extract_code_language(node),
            ),
        )
        return

    if name == "code":
        parent = node.parent
        if isinstance(parent, Tag) and (parent.name or "").lower() == "pre":
            return
        _append_text_block(text_blocks, _node_text(node))
        return

    if name == "hr":
        _append_text_block(text_blocks, "---")
        return

    block_tags = {
        "p",
        "div",
        "section",
        "article",
        "main",
        "header",
        "footer",
        "aside",
        "figure",
        "figcaption",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "td",
        "th",
    }
    has_block_child = any(
        isinstance(child, Tag)
        and (child.name or "").lower()
        in {
            "p",
            "div",
            "section",
            "article",
            "blockquote",
            "ul",
            "ol",
            "pre",
            "figure",
            "table",
            "hr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        }
        for child in node.children
    )
    if name in {"figure", "figcaption"} or _has_media_child(node):
        _append_ordered_body_container(
            node,
            body_blocks,
            text_blocks,
            seen_images,
            page_url,
        )
        return

    if name in block_tags and has_block_child:
        _append_ordered_body_container(
            node,
            body_blocks,
            text_blocks,
            seen_images,
            page_url,
        )
        return

    if name in block_tags:
        text = _node_text(node, keep_newlines=True)
        if text:
            _append_text_block(text_blocks, text)
        return

    text = _node_text(node, keep_newlines=True)
    if text:
        _append_text_block(text_blocks, text)
        return

    _append_ordered_body_container(
        node,
        body_blocks,
        text_blocks,
        seen_images,
        page_url,
    )


def _flush_body_text_blocks(
    body_blocks: list[BodyItem],
    text_blocks: list[str],
) -> None:
    if not text_blocks:
        return
    text = _compact_text_blocks(text_blocks)
    text_blocks.clear()
    if text:
        body_blocks.append(BodyBlock("text", text))


def _append_body_image_block(
    body_blocks: list[BodyItem],
    seen_images: set[str],
    candidate: str | None,
    tag: Tag,
) -> None:
    normalized = _normalize_media_url(candidate)
    if not normalized or not _looks_like_image_url(normalized):
        return
    key = _media_key(normalized)
    if not key or key in seen_images:
        return
    seen_images.add(key)
    alt = tag.get("alt")
    width = safe_int(tag.get("data-rawwidth"))
    height = safe_int(tag.get("data-rawheight"))
    dimensions = (
        (width, height)
        if width is not None and height is not None and min(width, height) > 0
        else None
    )
    body_blocks.append(
        BodyBlock(
            "image",
            normalized,
            alt=alt.strip() if isinstance(alt, str) else "",
            dimensions=dimensions,
        )
    )


def _merge_adjacent_body_text_blocks(
    body_blocks: list[BodyItem],
) -> list[BodyItem]:
    merged: list[BodyItem] = []
    pending_texts: list[str] = []

    def flush_texts() -> None:
        if not pending_texts:
            return
        merged.append(BodyBlock("text", join_sections(pending_texts)))
        pending_texts.clear()

    for block in body_blocks:
        if isinstance(block, BodyBlock) and block.kind == "text":
            if value := block.value.strip():
                pending_texts.append(value)
            continue
        flush_texts()
        merged.append(block)

    flush_texts()
    return merged


def _append_text_block(text_blocks: list[str], text: str) -> None:
    value = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value:
        return
    if value.startswith("```"):
        text_blocks.append(value)
        return
    text_blocks.append(normalize_text(value, keep_newlines=True))


def _compact_text_blocks(text_blocks: list[str]) -> str:
    compacted: list[str] = []

    def is_special(block: str) -> bool:
        stripped = block.lstrip()
        return (
            not stripped
            or stripped.startswith("```")
            or stripped.startswith(">")
            or stripped.startswith("- ")
            or stripped == "---"
            or bool(re.match(r"^\d+\.\s", stripped))
            or "\n" in stripped
        )

    for block in text_blocks:
        value = block.strip()
        if not value:
            continue
        if compacted and not is_special(compacted[-1]) and not is_special(value):
            compacted[-1] = normalize_text(f"{compacted[-1]} {value}")
            continue
        compacted.append(value)
    return "\n\n".join(compacted).strip()


def _format_blockquote_text(text: str) -> str:
    value = normalize_text(text, keep_newlines=True)
    if not value:
        return ""
    return "\n".join(
        f"> {line}" if line else ">" for line in value.splitlines()
    ).strip()


def _format_list_text(items: list[str], *, ordered: bool) -> str:
    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        value = normalize_text(item, keep_newlines=True)
        if not value:
            continue
        prefix = f"{index}. " if ordered else "- "
        parts = value.splitlines() or [value]
        lines.append(prefix + parts[0])
        indent = " " * len(prefix)
        for line in parts[1:]:
            lines.append(indent + line)
    return "\n".join(lines).strip()


def _format_code_block(code: str, language: str | None = None) -> str:
    value = code.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not value.strip():
        return ""
    lang = re.sub(r"[^A-Za-z0-9_+#.-]+", "", language or "")
    if lang:
        return f"```{lang}\n{value}\n```"
    return f"```\n{value}\n```"


def _has_media_child(node: Tag) -> bool:
    return node.find(["img", "video", "source", "iframe"], recursive=True) is not None


def _collect_list_items(list_node: Tag) -> list[str]:
    items: list[str] = []
    for li in list_node.find_all("li", recursive=False):
        li_copy_soup = BeautifulSoup(str(li), "html.parser")
        li_copy = li_copy_soup.find("li")
        if li_copy is None:
            continue

        nested_blocks: list[str] = []
        for nested in li.find_all(["ul", "ol"], recursive=False):
            nested_text = _format_list_text(
                _collect_list_items(nested),
                ordered=(nested.name or "").lower() == "ol",
            )
            if nested_text:
                nested_blocks.append(
                    "\n".join(f"  {line}" for line in nested_text.splitlines())
                )

        for nested in li_copy.find_all(["ul", "ol"]):
            nested.decompose()

        base_text = _node_text(li_copy, keep_newlines=True)
        combined = "\n".join(
            part for part in [base_text, *nested_blocks] if part
        ).strip()
        if combined:
            items.append(combined)
    return items


def _extract_code_block(pre_tag: Tag) -> str:
    code_tag = pre_tag.find("code")
    source = code_tag if isinstance(code_tag, Tag) else pre_tag
    return html.unescape(source.get_text("", strip=False))


def _extract_code_language(pre_tag: Tag) -> str | None:
    for tag in (pre_tag, pre_tag.find("code")):
        if not isinstance(tag, Tag):
            continue
        for key in ("data-language", "data-lang", "lang"):
            value = tag.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for item in _iter_attr_strings(tag.get("class")):
            matched = re.search(
                r"(?:lang|language)[-_]?([A-Za-z0-9_+#.-]+)",
                item,
                re.I,
            )
            if matched:
                return matched.group(1)
    return None


def _extract_image_url(tag: Tag, page_url: str) -> str | None:
    for key in (*_MEDIA_ATTRS, "srcset"):
        if key not in tag.attrs:
            continue
        for raw in _iter_attr_strings(tag.attrs.get(key)):
            candidates = re.findall(r"https?://[^\s,'\"<>]+|//[^\s,'\"<>]+", raw)
            if not candidates:
                candidates = raw.split(maxsplit=1)[:1]
            for candidate in candidates:
                normalized = _normalize_media_url(candidate, page_url)
                if normalized and _looks_like_image_url(normalized):
                    return normalized

    for raw in _iter_attr_strings(tag.attrs):
        for candidate in re.findall(r"https?://[^\s,'\"<>]+|//[^\s,'\"<>]+", raw):
            normalized = _normalize_media_url(candidate, page_url)
            if normalized and _looks_like_image_url(normalized):
                return normalized
    return None


def _extract_video_entry_from_tag(tag: Tag, page_url: str) -> VideoEntry | None:
    url: str | None = None

    for key in (*_VIDEO_URL_KEYS, *_MEDIA_ATTRS):
        if key not in tag.attrs:
            continue
        for raw in _iter_attr_strings(tag.attrs.get(key)):
            candidates = re.findall(r"https?://[^\s,'\"<>]+|//[^\s,'\"<>]+", raw)
            if not candidates and raw:
                candidates = [raw]
            for candidate in candidates:
                normalized = _normalize_media_url(candidate, page_url)
                if normalized and _looks_like_video_url(normalized):
                    url = normalized
                    break
            if url:
                break
        if url:
            break

    if not url:
        for raw in _iter_attr_strings(tag.attrs):
            for candidate in re.findall(
                r"https?://[^\s,'\"<>]+|//[^\s,'\"<>]+",
                raw,
            ):
                normalized = _normalize_media_url(candidate, page_url)
                if normalized and _looks_like_video_url(normalized):
                    url = normalized
                    break
            if url:
                break

    if not url:
        return None

    return VideoEntry(url, _extract_cover_url(tag, page_url))


def _extract_cover_url(tag: Tag, page_url: str) -> str | None:
    for node in (tag, tag.parent if isinstance(tag.parent, Tag) else None):
        if not isinstance(node, Tag):
            continue
        for key in (*_VIDEO_COVER_KEYS, *_MEDIA_ATTRS):
            if key not in node.attrs:
                continue
            for raw in _iter_attr_strings(node.attrs.get(key)):
                normalized = _normalize_media_url(raw, page_url)
                if normalized and _looks_like_image_url(normalized):
                    return normalized
    return None


def _extract_video_entries_from_state(
    initial_data: dict[str, Any],
    page_url: str,
) -> Iterator[VideoEntry]:
    queue: list[Any] = [initial_data.get("initialState") or initial_data]
    seen: set[int] = set()

    while queue:
        value = queue.pop()
        if isinstance(value, dict):
            marker = id(value)
            if marker in seen:
                continue
            seen.add(marker)
            if entry := _extract_video_entry_from_mapping(value, page_url):
                yield entry
            queue.extend(value.values())
            continue

        if isinstance(value, list):
            marker = id(value)
            if marker in seen:
                continue
            seen.add(marker)
            queue.extend(value)


def _extract_video_entry_from_mapping(
    mapping: dict[str, Any],
    page_url: str,
) -> VideoEntry | None:
    lowered_keys = {str(key).lower() for key in mapping.keys()}
    if not lowered_keys:
        return None

    has_video_signal = any(
        token in key
        for key in lowered_keys
        for token in ("video", "play", "stream", "playlist", "cover", "poster")
    )
    if not has_video_signal:
        return None

    video_url = _find_media_value(
        mapping,
        _looks_like_video_url,
        _VIDEO_URL_KEYS,
    )
    url = _normalize_media_url(video_url, page_url)
    if not url or not _looks_like_video_url(url):
        return None

    return VideoEntry(
        url=url,
        cover_url=_normalize_media_url(
            _find_media_value(
                mapping,
                _looks_like_image_url,
                _VIDEO_COVER_KEYS,
            ),
            page_url,
        )
        or None,
    )


def _find_media_value(
    value: Any,
    predicate: Callable[[str], bool],
    preferred_keys: tuple[str, ...] = (),
) -> str | None:
    seen: set[int] = set()
    preferred = {key.lower() for key in preferred_keys}

    def visit(current: Any) -> str | None:
        if isinstance(current, str):
            normalized = _normalize_state_media_url(current)
            if normalized and predicate(normalized):
                return normalized
            return None

        if isinstance(current, dict):
            marker = id(current)
            if marker in seen:
                return None
            seen.add(marker)

            for key in preferred_keys:
                for current_key, nested in current.items():
                    if str(current_key).lower() == key.lower():
                        found = visit(nested)
                        if found:
                            return found

            for current_key, nested in current.items():
                if str(current_key).lower() in preferred:
                    continue
                found = visit(nested)
                if found:
                    return found
            return None

        if isinstance(current, list):
            marker = id(current)
            if marker in seen:
                return None
            seen.add(marker)
            for nested in current:
                found = visit(nested)
                if found:
                    return found
        return None

    return visit(value)


def _find_text_value(
    value: Any,
    preferred_keys: tuple[str, ...] = (),
) -> str | None:
    seen: set[int] = set()
    preferred = {key.lower() for key in preferred_keys}

    def pick_text(raw: str) -> str | None:
        text = normalize_text(raw)
        if not text:
            return None
        lowered = text.lower()
        if lowered.startswith("http://") or lowered.startswith("https://"):
            return None
        return text

    def visit(current: Any) -> str | None:
        if isinstance(current, str):
            return pick_text(current)

        if isinstance(current, dict):
            marker = id(current)
            if marker in seen:
                return None
            seen.add(marker)

            for key in preferred_keys:
                for current_key, nested in current.items():
                    if str(current_key).lower() == key.lower():
                        found = visit(nested)
                        if found:
                            return found

            for current_key, nested in current.items():
                if str(current_key).lower() in preferred:
                    continue
                found = visit(nested)
                if found:
                    return found
            return None

        if isinstance(current, list):
            marker = id(current)
            if marker in seen:
                return None
            seen.add(marker)
            for nested in current:
                found = visit(nested)
                if found:
                    return found
        return None

    return visit(value)


def _iter_attr_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
        return

    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_attr_strings(item)
        return

    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_attr_strings(item)


def _node_text(
    node: Tag | NavigableString,
    *,
    keep_newlines: bool = False,
) -> str:
    if isinstance(node, NavigableString):
        return normalize_text(str(node), keep_newlines=keep_newlines)
    if not isinstance(node, Tag):
        return ""
    separator = "\n" if keep_newlines else " "
    return normalize_text(
        node.get_text(separator=separator, strip=False),
        keep_newlines=keep_newlines,
    )


def html_to_text(html_text: str) -> str:
    if not html_text.strip():
        return ""
    soup = BeautifulSoup(html_text, "html.parser")
    blocks = _extract_ordered_body_blocks(soup, page_url="")
    return normalize_text(
        join_sections(
            [
                block.value
                for block in blocks
                if isinstance(block, BodyBlock) and block.kind in {"text", "quote"}
            ]
        )
    )


def normalize_text(text: str, *, keep_newlines: bool = False) -> str:
    if not text:
        return ""
    value = html.unescape(text)
    value = value.replace("\xa0", " ").replace("\u3000", " ")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t\f\v]+", " ", value)
    if keep_newlines:
        value = re.sub(r"[ \t]*\n[ \t]*", "\n", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
    else:
        value = re.sub(r"\s+", " ", value)
    return value.strip()


def _normalize_media_url(
    url: str | None,
    page_url: str | None = None,
) -> str:
    if not url:
        return ""
    value = html.unescape(str(url)).strip().strip("\"'")
    value = value.replace("\\u002F", "/").replace("\\/", "/")
    value = value.replace("&amp;", "&")
    value = value.rstrip(".,);")
    if not value or value.startswith(("data:", "blob:")):
        return ""
    if value.startswith("//"):
        value = "https:" + value
    elif page_url and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = urljoin(page_url, value)
    if not value.startswith(("http://", "https://")):
        return ""
    return value


def _normalize_state_media_url(url: str | None) -> str:
    if not url:
        return ""
    value = html.unescape(str(url)).strip().strip("\"'")
    value = value.replace("\\u002F", "/").replace("\\/", "/")
    matched = re.search(r"https?://[^\s'\"<>]+|//[^\s'\"<>]+", value)
    if matched:
        value = matched.group(0)
    return _normalize_media_url(value)


def _looks_like_video_url(url: str | None) -> bool:
    if not url:
        return False
    value = url.lower()
    if not value.startswith(("http://", "https://")):
        return False
    if _looks_like_image_url(value):
        return False
    if re.search(r"\.(mp4|m4v|mov|webm|m3u8)(?:$|[?#])", value):
        return True
    return any(
        marker in value
        for marker in (
            "video.zhihu.com",
            "/playlist.m3u8",
            "/playback/",
            "/stream/",
            ".vod.",
        )
    )


def _looks_like_image_url(url: str | None) -> bool:
    if not url:
        return False
    value = url.lower()
    if not value.startswith(("http://", "https://")):
        return False
    if re.search(r"\.(mp4|m4v|mov|webm|m3u8)(?:$|[?#])", value):
        return False
    if re.search(r"\.(jpg|jpeg|png|webp|gif|bmp|avif)(?:$|[?#])", value):
        return True
    return any(
        host in value
        for host in (
            "picx.zhimg.com",
            "pic1.zhimg.com",
            "pic2.zhimg.com",
            "zhimg.com",
        )
    )


def _media_key(url: str | None) -> str:
    normalized = _normalize_media_url(url)
    if not normalized:
        return ""
    value = normalized.split("#", 1)[0]
    if _looks_like_image_url(value) or _looks_like_video_url(value):
        value = value.split("?", 1)[0]
    return value.replace("http://", "https://")
