"""Extract QQ Zone posts from public share pages."""

import json
from dataclasses import dataclass, field
from html import unescape
from math import isfinite
from re import findall, search, sub
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from ...exception import ParseException


@dataclass(slots=True)
class _QZoneVideo:
    url: str | None = None
    cover_url: str | None = None
    duration: float = 0
    media_indices: set[str] = field(default_factory=set)
    unavailable: bool = False
    topic_id: str | None = None
    pic_key: str | None = None


@dataclass(slots=True)
class QZoneImageRef:
    index: str
    url: str
    fallback_url: str | None = None
    topic_id: str | None = None
    pic_key: str | None = None


def _balanced_object(source: str, start: int) -> str | None:
    if start < 0 or start >= len(source) or source[start] != "{":
        return None

    depth = 0
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    for index in range(start, len(source)):
        character = source[index]
        next_character = source[index + 1 : index + 2]
        if line_comment:
            if character in "\r\n":
                line_comment = False
            continue
        if block_comment:
            if character == "*" and next_character == "/":
                block_comment = False
            continue
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            continue

        if character in {'"', "'", "`"}:
            quote = character
        elif character == "/" and next_character == "/":
            line_comment = True
        elif character == "/" and next_character == "*":
            block_comment = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
            if depth < 0:
                return None
    return None


def _frontpage_object_starts(source: str):
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    index = 0
    while index < len(source):
        character = source[index]
        next_character = source[index + 1 : index + 2]
        if line_comment:
            if character in "\r\n":
                line_comment = False
        elif block_comment:
            if character == "*" and next_character == "/":
                block_comment = False
                index += 1
        elif quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
        elif character in {'"', "'", "`"}:
            quote = character
        elif character == "/" and next_character == "/":
            line_comment = True
            index += 1
        elif character == "/" and next_character == "*":
            block_comment = True
            index += 1
        elif source.startswith("FrontPage", index):
            before = source[index - 1] if index else ""
            end = index + len("FrontPage")
            if not before or not (before.isalnum() or before in "_$"):
                cursor = end
                while cursor < len(source) and source[cursor].isspace():
                    cursor += 1
                if cursor < len(source) and source[cursor] == "=":
                    cursor += 1
                    while cursor < len(source) and source[cursor].isspace():
                        cursor += 1
                    if cursor < len(source) and source[cursor] == "{":
                        yield cursor
        index += 1


def _extract_frontpage_data(soup: BeautifulSoup, html: str) -> dict[str, object] | None:
    scripts = soup.find_all("script")
    sources = [script.get_text() for script in scripts] if scripts else [html]
    for source in sources:
        if (data := _extract_frontpage_source(source)) is not None:
            return data
    return None


def _extract_frontpage_source(source: str) -> dict[str, object] | None:
    for outer_start in _frontpage_object_starts(source):
        outer = _balanced_object(source, outer_start)
        if outer is not None and (data := _extract_top_level_data(outer)) is not None:
            return data
    return None


def _extract_top_level_data(outer: str) -> dict[str, object] | None:
    depth = 0
    quote: str | None = None
    escaped = False
    line_comment = False
    block_comment = False
    index = 0
    while index < len(outer):
        character = outer[index]
        next_character = outer[index + 1 : index + 2]
        if line_comment:
            if character in "\r\n":
                line_comment = False
            index += 1
            continue
        if block_comment:
            if character == "*" and next_character == "/":
                block_comment = False
                index += 1
            index += 1
            continue
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            index += 1
            continue

        key_end: int | None = None
        if depth == 1 and outer.startswith(('"data"', "'data'"), index):
            key_end = index + len('"data"')
        elif depth == 1 and outer.startswith("data", index):
            before = outer[index - 1] if index else ""
            after = outer[index + 4 : index + 5]
            if not (before.isalnum() or before in "_$") and not (
                after.isalnum() or after in "_$"
            ):
                key_end = index + len("data")

        if key_end is not None:
            value_start = key_end
            while value_start < len(outer) and outer[value_start].isspace():
                value_start += 1
            if value_start < len(outer) and outer[value_start] == ":":
                value_start += 1
                while value_start < len(outer) and outer[value_start].isspace():
                    value_start += 1
                value = _balanced_object(outer, value_start)
                if value is None:
                    return None
                try:
                    decoded = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
                return decoded if isinstance(decoded, dict) else None

        if character in {'"', "'", "`"}:
            quote = character
        elif character == "/" and next_character == "/":
            line_comment = True
            index += 1
        elif character == "/" and next_character == "*":
            block_comment = True
            index += 1
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        index += 1
    return None


@dataclass(slots=True)
class QZonePost:
    author_name: str
    avatar_url: str | None
    text: str
    link_urls: list[str]
    timestamp: int | None
    image_urls: list[str]
    video_url: str | None
    video_cover_url: str | None
    video_unavailable: bool = False
    video_duration: float = 0.0
    image_refs: list[QZoneImageRef] = field(default_factory=list)
    video_topic_id: str | None = None
    video_pic_key: str | None = None


def normalize_url(value: object, base_url: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = unescape(value).strip()
    if not value:
        return None
    try:
        normalized = urljoin(base_url, value)
        parsed = urlsplit(normalized)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return normalized


def deduplicate(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _looks_like_image_url(url: str) -> bool:
    text = url.lower()
    if text.startswith(("data:", "javascript:")):
        return False
    return bool(
        "qpic.cn" in text
        or "photo.store.qq.com" in text
        or "gtimg.cn" in text
        or search(r"\.(?:jpe?g|png|webp|gif)(?:[?#]|$)", text)
    )


def _to_qzone_original_url(url: str) -> str:
    """把 QQ 图片 CDN 明确的预览尺寸档提升到原图档。"""
    if "/psc?/" not in url.lower():
        return url
    upgraded = sub(r"!/(?:m|c|r)(?=&|$)", "!/b", url, flags=2)
    upgraded = sub(
        r"(/single-photo/)(?:m|c|r)(?=&|$)",
        r"\1b",
        upgraded,
        flags=2,
    )
    return upgraded


def _origin_score(url: str) -> int:
    text = url.lower()
    score = 0
    if search(r"(?:raw|origin|original|large|big|orignal)", text):
        score += 8
    if search(r"/0(?:[?#]|$)", text):
        score += 5
    if search(r"/(?:b|2000|1600)(?:[/?#]|$)", text):
        score += 4
    if search(
        r"(?:small|thumb|s_|/m(?:[/?#]|$)|/100(?:[/?#]|$)|/200(?:[/?#]|$))", text
    ):
        score -= 5
    sizes = [int(value) for value in findall(r"/(\d{2,4})(?=/|\?|#|$)", text)]
    size = sizes[-1] if sizes else 0
    if size >= 2000:
        score += 8
    elif size >= 1600:
        score += 7
    elif size >= 1280:
        score += 6
    elif size >= 1024:
        score += 5
    elif size >= 800:
        score += 4
    elif size >= 640:
        score += 2
    elif size >= 400:
        score -= 1
    elif size >= 280:
        score -= 2
    elif size >= 200:
        score -= 4
    elif size:
        score -= 6
    return score


def pick_original_candidate(
    values: list[object], base_url: str
) -> tuple[str | None, str | None]:
    normalized: list[str] = []
    for value in values:
        url = normalize_url(value, base_url)
        if url is None or not _looks_like_image_url(url):
            continue
        normalized.append(url)
    normalized = deduplicate(normalized)
    if not normalized:
        return None, None

    fallback = normalized[0]
    expanded = deduplicate(
        [
            candidate
            for url in normalized
            for candidate in (_to_qzone_original_url(url), url)
        ]
    )
    best = max(expanded, key=_origin_score)
    return best, fallback


def first_string(mapping: object, *keys: str) -> str | None:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _mapping_values(value: object) -> list[tuple[str, object]]:
    if isinstance(value, dict):
        return [(str(key), item) for key, item in value.items()]
    if isinstance(value, list):
        return [(str(index), item) for index, item in enumerate(value)]
    return []


def _mapping_image_candidates(mapping: object) -> list[object]:
    if not isinstance(mapping, dict):
        return []
    origin_fields = (
        "picrawurl",
        "rawurl",
        "raw_url",
        "originurl",
        "origin_url",
        "origin",
        "picoriginurl",
        "picOriginUrl",
        "url4",
        "url3",
        "picbigurl",
        "bigurl",
        "big_url",
        "largeurl",
        "large_url",
        "hdurl",
        "hd_url",
        "raw",
    )
    thumb_fields = (
        "smallurl",
        "small_url",
        "thumb",
        "thumburl",
        "thumb_url",
        "picsmall",
        "url1",
        "url2",
        "url",
        "pre",
        "preview",
    )
    values: list[object] = [mapping.get(key) for key in (*origin_fields, *thumb_fields)]
    for value in mapping.values():
        if isinstance(value, str):
            values.append(value)
    return values


def _extract_script_images(
    picdata: list[tuple[str, object]], base_url: str
) -> dict[str, QZoneImageRef]:
    result: dict[str, QZoneImageRef] = {}
    for index, item in picdata:
        if not isinstance(item, dict):
            continue
        flag = item.get("videoflag")
        if (type(flag) is int and flag == 1) or (isinstance(flag, str) and flag == "1"):
            continue
        best, fallback = pick_original_candidate(
            _mapping_image_candidates(item), base_url
        )
        if best is None:
            continue
        result[index] = QZoneImageRef(
            index=index,
            url=best,
            fallback_url=fallback,
            topic_id=first_string(
                item, "topicId", "topicid", "albumId", "albumid", "album_id"
            ),
            pic_key=first_string(
                item, "picKey", "pic_key", "lloc", "pic_id", "id", "key"
            ),
        )
    return result


def _image_ref_from_node(
    image_node: Tag,
    feed: Tag,
    base_url: str,
    default_index: str,
) -> QZoneImageRef | None:
    params_raw = unescape(
        str(image_node.get("data-params") or image_node.get("data-param") or "")
    )
    params = parse_qs(params_raw, keep_blank_values=True)
    index = (params.get("index") or [default_index])[0]

    containers = [image_node]
    anchor = image_node.find_parent("a")
    if isinstance(anchor, Tag):
        containers.append(anchor)

    candidates: list[object] = []
    pic_key: str | None = None
    topic_id: str | None = None
    attrs = (
        "data-originurl",
        "data-origin",
        "data-original",
        "data-bigurl",
        "data-raw",
        "data-picurl",
        "data-pic",
        "data-url",
        "data-feedlazy",
        "data-src",
        "src",
        "href",
    )
    for container in containers:
        for attr in attrs:
            value = container.get(attr)
            if not isinstance(value, str) or not value.strip():
                continue
            if attr == "data-originurl":
                candidates.extend(part for part in value.split("|") if part)
            else:
                candidates.append(value)

        pickey = container.get("data-pickey")
        if isinstance(pickey, str) and pickey.strip():
            parts = [part.strip() for part in pickey.split(",") if part.strip()]
            if parts:
                first = parts[0]
                if not first.lower().startswith(("http://", "https://", "//")):
                    pic_key = first
                    parts = parts[1:]
                candidates.extend(parts)

        own_params = parse_qs(
            unescape(
                str(container.get("data-param") or container.get("data-params") or "")
            ),
            keep_blank_values=True,
        )
        pic_key = pic_key or next(
            (
                own_params[key][0]
                for key in ("picKey", "pickey", "pic_key", "lloc")
                if own_params.get(key)
            ),
            None,
        )
        topic_id = topic_id or next(
            (
                own_params[key][0]
                for key in ("topicId", "topicid", "albumId", "albumid")
                if own_params.get(key)
            ),
            None,
        )

    topic_node = feed.select_one("[data-topicid]")
    if topic_id is None and isinstance(topic_node, Tag):
        raw_topic = topic_node.get("data-topicid")
        if isinstance(raw_topic, str) and raw_topic.strip():
            topic_id = raw_topic.strip()

    best, fallback = pick_original_candidate(candidates, base_url)
    if best is None:
        return None
    return QZoneImageRef(
        index=str(index),
        url=best,
        fallback_url=fallback,
        topic_id=topic_id,
        pic_key=pic_key,
    )


def _first_nested_url(value: object, base_url: str) -> str | None:
    for _, item in _mapping_values(value):
        if not isinstance(item, dict):
            continue
        if normalized := normalize_url(item.get("url"), base_url):
            return normalized
    return None


def _extract_script_video(
    picdata: list[tuple[str, object]], base_url: str
) -> _QZoneVideo:
    first_unavailable: _QZoneVideo | None = None
    for index, item in picdata:
        if not isinstance(item, dict):
            continue
        flag = item.get("videoflag")
        if not (
            (type(flag) is int and flag == 1) or (isinstance(flag, str) and flag == "1")
        ):
            continue

        raw = item.get("videodata")
        if not isinstance(raw, dict):
            if first_unavailable is None:
                first_unavailable = _QZoneVideo(media_indices={index}, unavailable=True)
            continue

        url = next(
            (
                normalized
                for candidate in (
                    raw.get("videourl"),
                    raw.get("actionurl"),
                )
                if (normalized := normalize_url(candidate, base_url))
            ),
            None,
        )
        if url is None:
            url = _first_nested_url(raw.get("videourls"), base_url)

        cover_url = _first_nested_url(raw.get("coverurl"), base_url)
        try:
            duration = float(raw.get("videotime", 0)) / 1000
        except (TypeError, ValueError, OverflowError):
            duration = 0.0
        if not isfinite(duration) or duration < 0:
            duration = 0.0

        video = _QZoneVideo(
            url=url,
            cover_url=cover_url,
            duration=duration,
            media_indices={index},
            unavailable=url is None,
            topic_id=first_string(
                item, "topicId", "topicid", "albumId", "albumid", "album_id"
            ),
            pic_key=first_string(
                item, "picKey", "pic_key", "lloc", "video_id", "vid", "id", "key"
            ),
        )
        if url is not None:
            return video
        if first_unavailable is None:
            first_unavailable = video
    return first_unavailable or _QZoneVideo()


def _style_url(style: object, base_url: str) -> str | None:
    if not isinstance(style, str):
        return None
    matched = search(
        r"background-image\s*:\s*url\(\s*(['\"]?)(.*?)\1\s*\)",
        unescape(style),
        flags=0,
    )
    return normalize_url(matched.group(2), base_url) if matched else None


def _resolve_text_link(value: object, base_url: str) -> str | None:
    """解出 QQ 正文链接跳转器中的公开目标地址。"""
    resolved = normalize_url(value, base_url)
    if resolved is None:
        return None

    parsed = urlsplit(resolved)
    if parsed.hostname not in {"urlshare.cn", "www.urlshare.cn"}:
        return resolved

    target_values = parse_qs(parsed.query).get("url")
    if not target_values:
        return resolved

    target = target_values[0]
    return normalize_url(target, resolved) or resolved


def _extract_text(text_node: Tag, base_url: str) -> tuple[str, list[str]]:
    link_urls: list[str] = []
    for link_node in text_node.select("a[href]"):
        resolved = _resolve_text_link(link_node.get("href"), base_url)
        if resolved is None:
            continue
        link_urls.append(resolved)

        label = link_node.get_text(" ", strip=True)
        replacement = (
            f"{label}：{resolved}" if label and label != resolved else resolved
        )
        link_node.replace_with(replacement)

    return text_node.get_text("\n", strip=True), deduplicate(link_urls)


def _extract_video(root: Tag, base_url: str) -> tuple[str | None, str | None, bool]:
    nodes = root.select(
        "video, .video, [data-video-url], [data-videourl], "
        "[data-play-url], [data-playurl], [data-v_vidioswfurl], "
        "[data-v-vidiourl], [data-param], [data-hook*='video']"
    )
    video_url: str | None = None
    cover_url: str | None = None
    has_video_marker = False
    video_attrs = (
        "data-video-url",
        "data-videourl",
        "data-play-url",
        "data-playurl",
        "data-v_vidioswfurl",
        "data-v-vidiourl",
    )
    cover_attrs = ("poster", "data-poster", "data-cover", "data-cover-url")

    for node in nodes:
        explicit_video_values = [node.get(attr) for attr in video_attrs]
        has_explicit_video_attr = any(node.has_attr(attr) for attr in video_attrs)
        legacy_params = parse_qs(
            unescape(str(node.get("data-param", ""))),
            keep_blank_values=True,
        )
        has_legacy_video_param = "videosrc" in legacy_params
        legacy_video_values = legacy_params.get("videosrc", [])
        cover_candidates = [node.get(attr) for attr in cover_attrs]
        is_video_element = node.name == "video"
        classes = node.get("class") or ()
        has_video_hint = "video" in classes or "video" in str(node.get("data-hook", ""))
        is_explicit_container = node.name not in {"img", "source"} and has_video_hint
        has_video_selector = (
            is_video_element or has_video_hint or has_explicit_video_attr
        )
        is_video_container = (
            any(explicit_video_values)
            or has_legacy_video_param
            or (any(cover_candidates) and has_video_selector)
            or is_explicit_container
        )
        if not is_video_element and not is_video_container:
            continue

        has_video_marker = True
        if cover_url is None:
            cover_url = next(
                (
                    normalized
                    for value in cover_candidates
                    if (normalized := normalize_url(value, base_url))
                ),
                None,
            )

        if is_video_element:
            video_candidates = [node.get("src")]
            video_candidates.extend(
                source.get("src") for source in node.select("source[src]")
            )
        else:
            video_candidates = explicit_video_values + legacy_video_values

        if video_url is None:
            video_url = next(
                (
                    normalized
                    for value in video_candidates
                    if (normalized := normalize_url(value, base_url))
                ),
                None,
            )

    return video_url, cover_url, has_video_marker and video_url is None


def extract_post(html: str, page_url: str) -> QZonePost:
    """Read the public HTML and embedded media data for one share.

    Args:
        html: HTML returned by the QQ Zone share page.
        page_url: Share URL used to resolve relative links.

    Returns:
        The author, body, and media available on the share page.

    Raises:
        ParseException: The page has no public post.
    """
    soup = BeautifulSoup(html, "html.parser")
    feed = soup.select_one('.feed[data-hook="info-detail"]')
    if not isinstance(feed, Tag):
        raise ParseException("未找到 QQ 空间公开动态")

    payload = _extract_frontpage_data(soup, html)
    data = payload.get("data") if payload is not None else None
    cell_pic = data.get("cell_pic") if isinstance(data, dict) else None
    picdata = (
        _mapping_values(cell_pic.get("picdata")) if isinstance(cell_pic, dict) else []
    )
    script_video = _extract_script_video(picdata, page_url)

    author_name = ""
    for selector in (
        ".feed-hd .username",
        '[data-hook="user-name"]',
        ".user-name",
        ".nickname",
        ".feed-hd .name",
    ):
        author_node = feed.select_one(selector)
        if author_node and (candidate := author_node.get_text(strip=True)):
            author_name = candidate
            break
    if not author_name:
        author_name = parse_qs(urlsplit(page_url).query).get("res_uin", ["QQ空间用户"])[
            0
        ]

    avatar_url: str | None = None
    for selector in (
        ".feed-hd .pic",
        ".feed-hd .avatar",
        '.feed-hd [data-hook*="avatar"]',
    ):
        avatar_node = feed.select_one(selector)
        if avatar_node is not None and (
            avatar_url := _style_url(avatar_node.get("style"), page_url)
        ):
            break

    body = feed.select_one(".feed-bd")
    text = ""
    link_urls: list[str] = []
    image_urls: list[str] = []
    image_refs: list[QZoneImageRef] = []
    if isinstance(body, Tag):
        text_node = feed.select_one(".feed-bd .txt")
        if isinstance(text_node, Tag):
            text, link_urls = _extract_text(text_node, page_url)

        script_images = _extract_script_images(picdata, page_url)
        for sequence, image_node in enumerate(
            body.select(
                "[data-feedlazy], "
                "img[data-hook*='viewPic'][src], "
                "img.img[data-params][src]"
            )
        ):
            image_params = image_node.get("data-params")
            media_index: str | None = None
            if isinstance(image_params, str):
                parsed_image_params = parse_qs(
                    unescape(image_params), keep_blank_values=True
                )
                media_values = parsed_image_params.get("index")
                media_index = media_values[0] if media_values else None
                if media_index and media_index in script_video.media_indices:
                    continue

            html_ref = _image_ref_from_node(
                image_node,
                feed,
                page_url,
                media_index or str(sequence),
            )
            script_ref = script_images.get(media_index or str(sequence))
            ref = script_ref or html_ref
            if ref is None:
                continue
            if script_ref is not None and html_ref is not None:
                ref.fallback_url = script_ref.fallback_url or html_ref.fallback_url
                ref.topic_id = script_ref.topic_id or html_ref.topic_id
                ref.pic_key = script_ref.pic_key or html_ref.pic_key
            image_refs.append(ref)
            image_urls.append(ref.url)

        # FrontPage can include media whose lazy-loading nodes are absent from the DOM.
        known_indices = {ref.index for ref in image_refs}
        for index, ref in script_images.items():
            if index in known_indices or index in script_video.media_indices:
                continue
            image_refs.append(ref)
            image_urls.append(ref.url)

    timestamp: int | None = None
    data_params = feed.get("data-params")
    if isinstance(data_params, str) and (
        timestamp_match := search(r"__(\d{10})(?:\D|$)", data_params)
    ):
        timestamp = int(timestamp_match.group(1))

    has_script_video = bool(
        script_video.url or script_video.unavailable or script_video.media_indices
    )
    if has_script_video:
        video_url = script_video.url
        video_cover_url = script_video.cover_url
        video_duration = script_video.duration
        video_unavailable = script_video.unavailable
    else:
        video_url, video_cover_url, video_unavailable = _extract_video(feed, page_url)
        video_duration = 0.0
    return QZonePost(
        author_name=author_name,
        avatar_url=avatar_url,
        text=text,
        link_urls=link_urls,
        timestamp=timestamp,
        image_urls=deduplicate(image_urls),
        video_url=video_url,
        video_cover_url=video_cover_url,
        video_unavailable=video_unavailable,
        video_duration=video_duration,
        image_refs=image_refs,
        video_topic_id=script_video.topic_id,
        video_pic_key=script_video.pic_key,
    )
