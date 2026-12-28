"""Parse public X posts through FxTwitter, vxtwitter and XDown."""

from base64 import urlsafe_b64decode
from contextlib import suppress
from datetime import UTC, datetime
from html import escape as escape_html
from json import loads
from re import Match, escape, fullmatch, sub
from time import monotonic
from typing import Any, ClassVar
from urllib.parse import parse_qs, quote, urlsplit

from aiohttp import ClientError, ClientTimeout
from bs4 import BeautifulSoup, Tag

from astrbot.api import logger

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    Comment,
    Content,
    GalleryContent,
    ImageContent,
    MarkdownContent,
    MediaSource,
    Platform,
    PollContent,
    PollOption,
    Post,
    PostReferenceContent,
    TextContent,
    VideoContent,
)
from ..utils.comments import fetch_comment_json, parse_comment_count, parse_comment_id
from ..utils.counts import parse_count
from ..utils.markdown import escape_markdown
from ..utils.url import is_trusted_https_url
from .base import BaseParser, handle

_FXTWITTER_THREAD_URL = "https://api.fxtwitter.com/2/thread"
_FXTWITTER_CONVERSATION_URL = "https://api.fxtwitter.com/2/conversation"
_VXTWITTER_STATUS_URL = "https://api.vxtwitter.com/i/status"
_XDOWN_SEARCH_URL = "https://xdown.app/api/ajaxSearch"
_FAILURE_MESSAGE = "推特解析失败：多个解析源均无响应，请稍后再试"
_MEDIA_DOMAINS = ("twimg.com",)
_XDOWN_MEDIA_DOMAINS = ("twimg.com", "xdown.app", "snapcdn.app")
_POST_DOMAINS = ("x.com", "twitter.com")
_XDOWN_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://xdown.app",
    "Referer": "https://xdown.app/",
}


class _SourceUnavailable(Exception):
    """解析源不可用（连接失败、非 200、无效数据），换下一个源。"""


def _trusted_media_url(value: object) -> str | None:
    if isinstance(value, str) and is_trusted_https_url(value, _MEDIA_DOMAINS):
        return value
    return None


def _xdown_token_url(href: str) -> str | None:
    """从 XDown 的下载跳转链接里解出 token 内的原始媒体直链。"""
    tokens = parse_qs(urlsplit(href).query).get("token")
    if not tokens or tokens[0].count(".") < 2:
        return None
    payload = tokens[0].split(".")[1]
    try:
        data = loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        return None
    url = data.get("url") if isinstance(data, dict) else None
    return url if isinstance(url, str) and _trusted_media_url(url) else None


def _xdown_media_url(href: str) -> str | None:
    if url := _xdown_token_url(href):
        return url
    return href if is_trusted_https_url(href, _XDOWN_MEDIA_DOMAINS) else None


class XParser(BaseParser):
    """Parse X posts and their quoted posts."""

    platform: ClassVar[Platform] = Platform(name="x", display_name="X")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        # 代理连不上时直连再试一次；连接阶段短超时，别让坏代理/被墙 CDN 把发送拖住
        self.downloader = AiohttpDownloader(
            config,
            proxy=self.proxy,
            direct_fallback=True,
            timeout=ClientTimeout(
                total=config.network.download_timeout,
                sock_connect=10,
                sock_read=30,
            ),
        )
        self._resources.push_async_callback(self.downloader.close)

    def _download(self, url: str, suffix: str) -> MediaSource:
        """X 的媒体下载不做额外重试：连不上时快速放弃，避免拖住整条消息。"""
        return self.downloader.download(url, default_suffix=suffix, retries=0)

    @handle(
        "twitter.com",
        (
            r"(?<![A-Za-z0-9.-])(?:(?:www|mobile)\.)?twitter\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/(?P<id>[0-9]+)"
        ),
    )
    @handle(
        "x.com",
        (
            r"(?<![A-Za-z0-9.-])(?:www\.)?x\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/(?P<id>[0-9]+)"
        ),
    )
    async def _parse(self, searched: Match[str]) -> Post:
        post_id = searched["id"]
        url = f"https://{searched[0]}"
        started = monotonic()
        # 三源依次兜底：任一个源挂了、限流或超时都换下一个，全挂才报错。
        for name, source in (
            ("fxtwitter", self._parse_fx),
            ("vxtwitter", self._parse_vx),
        ):
            if (result := await source(post_id, url)) is not None:
                logger.info(f"X 解析命中 {name}，耗时 {monotonic() - started:.1f}s")
                return result
        if (result := await self._parse_xdown(url)) is not None:
            logger.info(f"X 解析命中 xdown，耗时 {monotonic() - started:.1f}s")
            return result
        raise ParseException(_FAILURE_MESSAGE)

    async def _request(self, method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        """直连优先，失败且配置了代理时再走代理兜底。

        Returns:
            (HTTP 状态码, JSON 数据)；非 200 响应不解析 JSON，数据为 None。

        Raises:
            _SourceUnavailable: 连接失败、超时、5xx 或响应不是合法 JSON。
        """
        # aiohttp 里 proxy=None 仍会用会话默认代理，空串才是强制直连。
        proxies: tuple[str, ...] = ("", self.proxy) if self.proxy else ("",)
        error: Exception | None = None
        for proxy in proxies:
            try:
                send = self.session.get if method == "GET" else self.session.post
                async with send(url, proxy=proxy, **kwargs) as response:
                    if response.status >= 500:
                        error = _SourceUnavailable(f"HTTP {response.status}")
                        continue
                    payload = await response.json() if response.status == 200 else None
                    return response.status, payload
            except (ClientError, TimeoutError, ValueError) as exc:
                error = exc
        raise _SourceUnavailable(str(error) if error else "请求失败")

    async def _parse_fx(self, post_id: str, url: str) -> Post | None:
        """主源 FxTwitter：正文、引用、投票与评论最完整。"""
        try:
            status, payload = await self._request(
                "GET",
                f"{_FXTWITTER_THREAD_URL}/{post_id}",
                headers={"Accept": "application/json"},
                allow_redirects=False,
            )
        except _SourceUnavailable as exc:
            logger.debug(f"FxTwitter 请求失败: {exc}")
            return None

        code = payload.get("code", status) if isinstance(payload, dict) else status
        if code in (401, 403, 404):
            raise ParseException("帖子不存在或不可见")
        if code != 200:
            logger.debug(f"FxTwitter 返回状态码 {code}，尝试下一个解析源")
            return None

        match payload:
            case {"status": {"type": "status", "id": status_id} as post} if (
                status_id == post_id
            ):
                result = self._build_post(post, url)
            case {"status": {"type": "tombstone"}}:
                raise ParseException("帖子不存在或不可见")
            case _:
                logger.debug("FxTwitter 返回了无效的帖子数据，尝试下一个解析源")
                return None
        parent = result
        seen_ids = {post_id}
        while True:
            match post.get("quote"):
                case {
                    "type": "status" | "tombstone" as kind,
                    "id": str(quote_id),
                } as quoted_status if quote_id.isdecimal() and quote_id not in seen_ids:
                    pass
                case _:
                    break
            seen_ids.add(quote_id)
            quote_url = quoted_status.get("url")
            if not (
                isinstance(quote_url, str)
                and is_trusted_https_url(quote_url, _POST_DOMAINS)
            ):
                quote_url = f"https://x.com/i/web/status/{quote_id}"
            if kind == "tombstone":
                address = quote(quote_url, safe=":/?#[]@!$&'()*+,;=%")
                unavailable = Post(
                    self.platform,
                    source_id=quote_id,
                    url=quote_url,
                    contents=[MarkdownContent(f"<{address}>")],
                )
                parent.contents.append(
                    PostReferenceContent(unavailable, relation="quote")
                )
                break
            quoted_post = self._build_post(quoted_status, quote_url)
            parent.contents.append(PostReferenceContent(quoted_post, relation="quote"))
            parent, post = quoted_post, quoted_status
        if not result.contents:
            return None
        await self._add_comments(result, post_id)
        return result

    async def _parse_vx(self, post_id: str, url: str) -> Post | None:
        """次源 vxtwitter：一次请求拿到正文、作者与媒体直链。"""
        try:
            status, data = await self._request(
                "GET",
                f"{_VXTWITTER_STATUS_URL}/{post_id}",
                headers={"Accept": "application/json"},
            )
        except _SourceUnavailable as exc:
            logger.debug(f"vxtwitter 请求失败: {exc}")
            return None
        if status != 200 or not isinstance(data, dict) or data.get("error"):
            logger.debug(f"vxtwitter 返回异常（状态码 {status}），尝试下一个解析源")
            return None
        return self._build_vx(data, url)

    def _build_vx(self, data: dict[str, Any], url: str) -> Post | None:
        media: list[ImageContent | VideoContent] = []
        for entry in data.get("media_extended") or []:
            if not isinstance(entry, dict):
                continue
            media_url = _trusted_media_url(entry.get("url"))
            if not media_url:
                continue
            kind = entry.get("type")
            if kind in ("video", "gif"):
                thumbnail = _trusted_media_url(entry.get("thumbnail_url"))
                duration = entry.get("duration_millis")
                media.append(
                    VideoContent(
                        self._download(media_url, ".mp4"),
                        cover=self._download(thumbnail, ".jpg") if thumbnail else None,
                        duration=duration / 1000
                        if kind == "video"
                        and isinstance(duration, (int, float))
                        and duration > 0
                        else 0.0,
                        animated=kind == "gif",
                    )
                )
            elif kind == "image":
                media.append(ImageContent(self._download(media_url, ".jpg")))

        body = data.get("text")
        body = body.strip() if isinstance(body, str) else ""
        contents: list[Content] = (
            [GalleryContent(tuple(media))] if len(media) > 1 else list(media)
        )
        if body:
            contents.insert(0, MarkdownContent(body))
        if not contents:
            return None

        author = None
        avatar = _trusted_media_url(data.get("user_profile_image_url"))
        handle = data.get("user_screen_name")
        if name := data.get("user_name") or handle:
            author = Author(
                str(name),
                avatar=self._download(avatar, ".jpg") if avatar else None,
                profile_url=f"https://x.com/{handle}"
                if isinstance(handle, str) and fullmatch(r"[A-Za-z0-9_]+", handle)
                else None,
            )
        timestamp = data.get("date_epoch")
        return Post(
            platform=self.platform,
            source_id=str(data.get("tweetID") or "") or None,
            author=author,
            timestamp=int(timestamp) if isinstance(timestamp, (int, float)) else None,
            url=url,
            contents=contents,
            like_count=parse_count(data.get("likes")),
            comment_count=parse_count(data.get("replies")),
            share_count=parse_count(data.get("retweets")),
        )

    async def _parse_xdown(self, url: str) -> Post | None:
        """兜底源 XDown：接口返回带下载按钮的 HTML，至少把媒体拿回来。"""
        try:
            status, payload = await self._request(
                "POST",
                _XDOWN_SEARCH_URL,
                data={"q": url, "lang": "zh-cn"},
                headers=_XDOWN_HEADERS,
            )
        except _SourceUnavailable as exc:
            logger.debug(f"XDown 请求失败: {exc}")
            return None
        if status != 200 or not isinstance(payload, dict):
            return None
        html = payload.get("data")
        if payload.get("status") != "ok" or not isinstance(html, str):
            logger.debug("XDown 返回异常，三源均不可用")
            return None
        return self._parse_xdown_html(html, url)

    def _parse_xdown_html(self, html: str, url: str) -> Post | None:
        soup = BeautifulSoup(html, "html.parser")
        cover_url = None
        if isinstance(thumb := soup.find("img"), Tag):
            src = thumb.get("src")
            if isinstance(src, str):
                cover_url = _trusted_media_url(src)

        images: list[str] = []
        shots: list[str] = []
        video_url: str | None = None
        for tag in soup.find_all("a"):
            classes = tag.get("class") or ()
            if not any(name in classes for name in ("tw-button-dl", "abutton")):
                continue
            href = tag.get("href")
            if not isinstance(href, str) or not (media_url := _xdown_media_url(href)):
                continue
            label = tag.get_text(strip=True)
            if "下载 MP4" in label:
                video_url = video_url or media_url
            elif "下载 gif" in label:
                shots.append(media_url)
            elif "下载图片" in label:
                images.append(media_url)

        media: list[ImageContent | VideoContent] = []
        if video_url:
            media.append(
                VideoContent(
                    self._download(video_url, ".mp4"),
                    cover=self._download(cover_url, ".jpg") if cover_url else None,
                )
            )
        for image_url in images:
            media.append(ImageContent(self._download(image_url, ".jpg")))
        for shot_url in shots:
            media.append(
                VideoContent(
                    self._download(shot_url, ".mp4"),
                    animated=True,
                )
            )

        title = ""
        if isinstance(title_tag := soup.find("h3"), Tag):
            title = title_tag.get_text(strip=True)
        contents: list[Content] = (
            [GalleryContent(tuple(media))] if len(media) > 1 else list(media)
        )
        if not contents and not title:
            return None
        return Post(
            platform=self.platform,
            author=Author("无用户名"),
            title=title,
            url=url,
            contents=contents,
        )

    async def _add_comments(self, post: Post, post_id: str) -> None:
        if self.cfg.collection.max_comments <= 0 or post.comment_count == 0:
            return

        payload = await fetch_comment_json(
            self.session,
            f"{_FXTWITTER_CONVERSATION_URL}/{post_id}",
            headers={"Accept": "application/json"},
        )
        match payload:
            case {
                "code": 200,
                "status": {"type": "status", "id": status_id},
                "replies": list(replies),
            } if status_id == post_id:
                pass
            case _:
                return

        for reply in replies:
            match reply:
                case {"type": "status", "replying_to": {"status": parent_id}} if (
                    parent_id == post_id
                ):
                    pass
                case _:
                    continue
            text = reply.get("text")
            text = text.strip() if isinstance(text, str) else ""
            match reply.get("raw_text"):
                case {
                    "text": str(raw),
                    "display_text_range": [int(start), int(end)],
                } if 0 < start <= end and start <= len(raw):
                    # FxTwitter expands URLs in text, so apply only the hidden mention prefix.
                    prefix = raw[:start].rstrip()
                    if fullmatch(r"@[A-Za-z0-9_]+(?:\s+@[A-Za-z0-9_]+)*", prefix):
                        text = sub(rf"^{escape(prefix)}(?=\s|$)\s*", "", text, count=1)
            pictures = tuple(
                content.source
                for content in self._parse_media(reply.get("media"))
                if isinstance(content, ImageContent)
            )
            if not text and not pictures:
                continue
            author = reply.get("author")
            author = author if isinstance(author, dict) else {}
            name = author.get("name") or author.get("screen_name")
            avatar = _trusted_media_url(author.get("avatar_url"))
            post.comments.append(
                Comment(
                    source_id=parse_comment_id(reply.get("id")),
                    author=name if isinstance(name, str) else "无用户名",
                    language_code=lang
                    if isinstance(lang := reply.get("lang"), str)
                    else "",
                    contents=(
                        *((TextContent(text),) if text else ()),
                        *(ImageContent(source) for source in pictures),
                    ),
                    timestamp=parse_comment_count(reply.get("created_timestamp")),
                    like_count=parse_comment_count(reply.get("likes")),
                    reply_count=parse_comment_count(reply.get("replies")),
                    avatar=self._download(avatar, ".jpg") if avatar else None,
                )
            )

    def _build_post(self, post: dict[str, Any], url: str) -> Post:
        author = None
        if isinstance(user := post.get("author"), dict):
            avatar = _trusted_media_url(user.get("avatar_url"))
            user_id = parse_count(user.get("id"))
            handle = user.get("screen_name")
            author = Author(
                user.get("name") or handle or "无用户名",
                avatar=self._download(avatar, ".jpg") if avatar else None,
                source_id=str(user_id) if user_id else None,
                profile_url=f"https://x.com/{handle}"
                if isinstance(handle, str) and fullmatch(r"[A-Za-z0-9_]+", handle)
                else None,
            )

        timestamp = post.get("created_timestamp")
        if type(timestamp) is not int:
            timestamp = None
            if isinstance(created_at := post.get("created_at"), str):
                with suppress(ValueError):
                    timestamp = int(
                        datetime.strptime(
                            created_at, "%a %b %d %H:%M:%S %z %Y"
                        ).timestamp()
                    )

        text = post.get("text")
        media = self._parse_media(post.get("media"))
        contents: list[Content] = (
            [GalleryContent(tuple(media))] if len(media) > 1 else list(media)
        )
        if isinstance(text, str) and (text := text.strip()):
            contents.insert(0, self._parse_body(text, post.get("raw_text")))
        if poll := self._parse_poll(post.get("poll")):
            contents.append(poll)
        return Post(
            platform=self.platform,
            source_id=post.get("id"),
            language_code=lang if isinstance(lang := post.get("lang"), str) else "",
            author=author,
            timestamp=timestamp,
            url=url,
            contents=contents,
            view_count=parse_count(post.get("views")),
            comment_count=parse_count(post.get("replies")),
            like_count=parse_count(post.get("likes")),
            favorite_count=parse_count(post.get("bookmarks")),
            share_count=parse_count(post.get("retweets")),
        )

    @staticmethod
    def _parse_body(text: str, raw_text: object) -> MarkdownContent:
        if not isinstance(raw_text, dict) or not isinstance(
            facets := raw_text.get("facets"), list
        ):
            return MarkdownContent(text)

        links: dict[str, str] = {}
        for facet in facets:
            if not isinstance(facet, dict) or facet.get("type") != "url":
                continue
            url = facet.get("replacement") or facet.get("original")
            if (
                not isinstance(url, str)
                or url in links
                or any(char.isspace() or char == "\\" for char in url)
            ):
                continue
            with suppress(ValueError):
                parts = urlsplit(url)
                if (
                    parts.scheme in {"http", "https"}
                    and parts.hostname
                    and parts.username is None
                    and parts.password is None
                ):
                    display = facet.get("display")
                    label = (
                        " ".join(display.split()) if isinstance(display, str) else ""
                    )
                    target = escape_html(
                        quote(url, safe=":/?#[]@!$&'()*+,;=%"), quote=False
                    )
                    links[url] = f"[{escape_markdown(label or url)}](<{target}>)"
        if not links:
            return MarkdownContent(text)

        # FxTwitter expands URLs in its display text and removes attachment tokens.
        # Only format URLs that survived in that text.
        alternatives = "|".join(
            escape(url) for url in sorted(links, key=len, reverse=True)
        )
        # Match code and existing link destinations first so their syntax stays intact.
        pattern = (
            r"(?m:^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n"
            r"[\s\S]*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z))"
            r"|(?<!`)(?P<ticks>`+)(?!`)[\s\S]*?(?<!`)(?P=ticks)(?!`)"
            rf"|\]\([ \t]*(?:{alternatives})"
            rf"|(?<![A-Za-z0-9_/@%&=#+.<!\[-])(?:{alternatives})"
            r"""(?=$|[\s)\]}'"<>*_~，。；：！？、）】」』]|[.,;:!?]+(?:\s|$))"""
        )
        return MarkdownContent(sub(pattern, lambda m: links.get(m[0], m[0]), text))

    @staticmethod
    def _parse_poll(payload: object) -> PollContent | None:
        if not isinstance(payload, dict) or not isinstance(
            choices := payload.get("choices"), list
        ):
            return None
        options = tuple(
            PollOption(label.strip(), votes=parse_comment_count(choice.get("count")))
            for choice in choices
            if isinstance(choice, dict)
            and isinstance(label := choice.get("label"), str)
            and label.strip()
        )
        if len(options) < 2:
            return None
        ends_at = payload.get("ends_at")
        closed = payload.get("time_left_en") == "Final results"
        if isinstance(ends_at, str):
            with suppress(ValueError):
                end = datetime.fromisoformat(ends_at)
                closed = closed or (end.tzinfo is not None and end <= datetime.now(UTC))
        return PollContent(
            options,
            total_votes=parse_comment_count(payload.get("total_votes")),
            total_voters=parse_comment_count(payload.get("total_voters")),
            closed=closed,
            close_at=ends_at if isinstance(ends_at, str) and ends_at else None,
        )

    def _parse_media(self, media: object) -> list[ImageContent | VideoContent]:
        if not isinstance(media, dict) or not isinstance(
            entries := media.get("all"), list
        ):
            return []

        contents: list[ImageContent | VideoContent] = []
        for entry in entries:
            match entry:
                case {"type": "photo", "url": photo_url}:
                    if url := _trusted_media_url(photo_url):
                        contents.append(
                            ImageContent(
                                self._download(url, ".jpg"),
                                alt=entry.get("altText") or "",
                            )
                        )
                case {"type": "video" | "gif" as kind}:
                    if not (url := self._pick_video_url(entry)):
                        continue
                    source = self._download(url, ".mp4")
                    thumbnail = _trusted_media_url(entry.get("thumbnail_url"))
                    duration = entry.get("duration")
                    contents.append(
                        VideoContent(
                            source,
                            cover=self._download(thumbnail, ".jpg")
                            if thumbnail
                            else None,
                            duration=duration
                            if kind == "video" and isinstance(duration, (float, int))
                            else 0.0,
                            animated=kind == "gif",
                        )
                    )
        return contents

    @staticmethod
    def _pick_video_url(video: dict[str, Any]) -> str | None:
        best_url = None
        best_bitrate = -1
        if isinstance(formats := video.get("formats"), list):
            for variant in formats:
                if not isinstance(variant, dict):
                    continue
                if not (url := _trusted_media_url(variant.get("url"))):
                    continue
                container = variant.get("container")
                if container != "mp4" and (
                    container or not urlsplit(url).path.lower().endswith(".mp4")
                ):
                    continue
                bitrate = variant.get("bitrate")
                bitrate = bitrate if isinstance(bitrate, (float, int)) else 0
                if bitrate > best_bitrate:
                    best_url, best_bitrate = url, bitrate

        if best_url is not None:
            return best_url
        for key in ("url", "transcode_url"):
            url = _trusted_media_url(video.get(key))
            if url and urlsplit(url).path.lower().endswith(".mp4"):
                return url
        return None
