"""Parse QQ Zone share links and their original post contents."""

from __future__ import annotations

from dataclasses import replace
from html import unescape
from re import Match, compile, search
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientError

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ParseException
from ...models import (
    Author,
    Comment,
    Content,
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ...utils.comments import (
    catalog_comment_body,
    parse_comment_count,
    parse_comment_id,
)
from ...utils.cookie import CookieJar
from ..base import BaseParser, handle
from .api import QZoneApiClient
from .media import upgrade_post_media
from .share_page import extract_post


def _merge_comment_metadata(comment: Comment, other: Comment) -> Comment:
    return replace(
        comment,
        avatar=comment.avatar or other.avatar,
        contents=comment.contents or other.contents,
        source_id=comment.source_id or other.source_id,
        reply_id=comment.reply_id or other.reply_id,
        reply_name=comment.reply_name or other.reply_name,
        pinned=comment.pinned or other.pinned,
        timestamp=(comment.timestamp if comment.timestamp is not None else other.timestamp),
        reply_count=(
            comment.reply_count
            if comment.reply_count is not None
            else other.reply_count
        ),
        like_count=(
            comment.like_count
            if comment.like_count is not None
            else other.like_count
        ),
        device=comment.device or other.device,
    )


def _comment_content_key(comment: Comment) -> tuple[str, str]:
    """Return the stable fallback key used when an endpoint omits IDs."""
    return comment.author, comment.text


def _find_comment_match(
    comments: list[Comment], incoming: Comment
) -> int | None:
    """Find an unambiguous existing comment represented by ``incoming``.

    IDs are authoritative. Content matching is only used when at least one
    side lacks an ID and exactly one compatible candidate exists.
    """
    if incoming.source_id is not None:
        for index, existing in enumerate(comments):
            if existing.source_id == incoming.source_id:
                return index

    key = _comment_content_key(incoming)
    candidates = [
        index
        for index, existing in enumerate(comments)
        if _comment_content_key(existing) == key
        and (existing.source_id is None or incoming.source_id is None)
    ]
    return candidates[0] if len(candidates) == 1 else None


def _merge_comment_tree(existing: Comment, incoming: Comment) -> Comment:
    """Merge one comment and its replies while preserving source order."""
    merged = _merge_comment_metadata(existing, incoming)
    replies = list(existing.replies)
    for incoming_reply in incoming.replies:
        index = _find_comment_match(replies, incoming_reply)
        if index is None:
            replies.append(incoming_reply)
        else:
            replies[index] = _merge_comment_tree(replies[index], incoming_reply)
    return replace(merged, replies=tuple(replies))


class QZoneParser(BaseParser):
    """QQ空间解析器"""

    platform: ClassVar[Platform] = Platform(name="qzone", display_name="QQ空间")
    COMMENT_STICKER_HOST = "qzonestyle.gtimg.cn"
    COMMENT_STICKER_PATTERN = compile(r"\[em\](e[0-9]+)\[/em\]")
    COMMENT_MENTION_PATTERN = compile(
        r"@\{uin:\s*[0-9]+\s*,\s*nick:\s*(?P<nick>[^{}\r\n]+?)"
        r"(?P<flags>(?:\s*,\s*(?:who|auto):\s*[0-9]+)*)\}[ \t]*"
    )
    extract_post = staticmethod(extract_post)

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.headers.update(
            {
                "user-agent": (
                    "Mozilla/5.0 (Linux; Android 13; Mobile) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
                ),
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,*/*;q=0.8"
                ),
            }
        )
        self._qzone_cookie_jar = CookieJar(config, config.parser.qzone, "qzone.qq.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.sticker_downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=(self.COMMENT_STICKER_HOST,)
        )
        self._resources.push_async_callback(self.sticker_downloader.close)

    def _share_headers(self, url: str) -> dict[str, str]:
        headers = self.headers.copy()
        if cookie := self._qzone_cookie_jar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        return headers

    def _media_headers(
        self, api: QZoneApiClient, media_url: str, page_url: str
    ) -> dict[str, str]:
        return (
            {**self.headers, **api.media_headers(media_url, page_url)}
            if api.available
            else self.headers
        )

    @staticmethod
    def _strip_unmatched_closing_delimiters(value: str) -> str:
        pairs = {")": "(", "]": "[", "}": "{"}
        while value and (opening := pairs.get(value[-1])):
            closing = value[-1]
            if value.count(closing) <= value.count(opening):
                break
            value = value[:-1]
        return value

    @handle(
        "h5.qzone.qq.com/ugc/share",
        r"https?://h5\.qzone\.qq\.com/ugc/share/\?[^\s<>\"'，。；！？）】》」』]+",
    )
    @handle(
        "mobile.qzone.qq.com/l",
        r"https?://mobile\.qzone\.qq\.com/l\?[^\s<>\"'，。；！？）】》」』]+",
    )
    async def _parse_share(self, searched: Match[str]):
        url = self._strip_unmatched_closing_delimiters(unescape(searched.group(0)))
        html = await self._fetch_html(url)
        post = self.extract_post(html, url)
        api = QZoneApiClient(self.session, self._qzone_cookie_jar, proxy=self.proxy)
        share = urlsplit(url)
        query = parse_qs(share.query)
        host_uin = query.get("res_uin", [""])[0]
        cell_id = query.get("cellid", [""])[0]
        if share.hostname == "mobile.qzone.qq.com":
            host_uin = host_uin or query.get("u", [""])[0]
            cell_id = cell_id or query.get("i", [""])[0]
        if host_uin:
            await api.load_onebot_cookies(
                getattr(self.cfg, "context", None), self.cfg.network.common_timeout
            )
        post = await upgrade_post_media(
            post, url, api, host_uin=host_uin, cell_id=cell_id
        )

        items: list[ImageContent | VideoContent] = [
            ImageContent(
                self.downloader.download(
                    image_url,
                    default_suffix=".jpg",
                    headers=self._media_headers(api, image_url, url),
                )
            )
            for image_url in post.image_urls
        ]
        if post.video_url:
            images_before_video = {
                ref.url for ref in post.image_refs[: post.video_position]
            }
            items.insert(
                len(images_before_video),
                VideoContent(
                    self.downloader.download(
                        post.video_url,
                        default_suffix=".mp4",
                        headers=self._media_headers(api, post.video_url, url),
                    ),
                    cover=self.downloader.download(
                        post.video_cover_url,
                        default_suffix=".jpg",
                        headers=self._media_headers(api, post.video_cover_url, url),
                    )
                    if post.video_cover_url
                    else None,
                    duration=post.video_duration,
                ),
            )

        contents: list[Content] = (
            [GalleryContent(tuple(items))] if len(items) > 1 else list(items)
        )
        if not post.text and not contents:
            raise ParseException("QQ空间动态没有可解析的内容")

        extra = {}
        text = post.text
        if post.video_unavailable:
            notice = "页面包含视频，但未公开可下载的视频地址"
            if contents:
                extra["info"] = notice
            elif notice not in text:
                text = "\n\n".join(filter(None, (text, notice)))

        author = Author(
            post.author_name,
            avatar=self.downloader.download(post.avatar_url, default_suffix=".jpg")
            if post.avatar_url
            else None,
        )
        sticker_sources: dict[str, MediaSource] = {}
        comments = [
            comment
            for row in post.comment_rows
            if (comment := self._read_comment(row, sticker_sources)) is not None
        ]
        comment_count = post.comment_count
        detail = await api.get_post_detail(host_uin=host_uin, tid=cell_id) or {}
        source = detail.get("source_name")
        device = unescape(source).strip() if isinstance(source, str) else ""
        if self.cfg.collection.max_comments > 0:
            if (total := parse_comment_count(detail.get("cmtnum"))) is not None:
                comment_count = total
            if isinstance(rows := detail.get("commentlist"), list):
                for row in rows:
                    if (comment := self._read_comment(row, sticker_sources)) is None:
                        continue
                    index = _find_comment_match(comments, comment)
                    if index is None:
                        comments.append(comment)
                        continue
                    comments[index] = _merge_comment_tree(comments[index], comment)
        if text:
            contents.insert(0, TextContent(text))
        return Post(
            platform=self.platform,
            author=author,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            extra=extra,
            comments=comments,
            comment_count=comment_count,
            view_count=post.view_count,
            device=device,
        )

    def _read_comment(
        self,
        row: object,
        sticker_sources: dict[str, MediaSource],
        *,
        is_reply: bool = False,
    ) -> Comment | None:
        match row:
            case {"content": str(content)} if text := unescape(content).strip():
                pass
            case _:
                return None
        reply_name = ""
        if is_reply:
            target = row.get("target")
            if isinstance(target, dict) and isinstance(
                nickname := target.get("nickname"), str
            ):
                reply_name = unescape(nickname).strip()
            if (
                not reply_name
                and (mention := self.COMMENT_MENTION_PATTERN.match(text))
                and search(r",\s*auto:\s*1(?:\s*,|\s*$)", mention["flags"])
            ):
                reply_name = mention["nick"].strip()
        text = self.COMMENT_MENTION_PATTERN.sub(
            lambda mention: f"@{mention['nick'].strip()} ", text
        ).strip()
        user = row.get("user")
        user = user if isinstance(user, dict) else {}
        uin = parse_comment_count(user.get("uin")) or parse_comment_count(
            row.get("uin")
        )
        author = user.get("nickname") or row.get("name") or uin
        replies = row.get("replys") or row.get("list_3")
        source = row.get("source_name")
        sticker_urls = {
            match[0]: f"https://{self.COMMENT_STICKER_HOST}/qzone/em/{match[1]}.png"
            for match in self.COMMENT_STICKER_PATTERN.finditer(text)
        }
        return Comment(
            author=unescape(str(author or "QQ空间用户")),
            source_id=parse_comment_id(row.get("replyid" if is_reply else "commentid"))
            or parse_comment_id(row.get("tid")),
            reply_name=reply_name,
            contents=catalog_comment_body(
                text,
                sticker_urls.keys(),
                sticker_urls,
                self.sticker_downloader,
                sticker_sources,
            ),
            timestamp=parse_comment_count(row.get("date") or row.get("create_time")),
            like_count=parse_comment_count(row.get("likeNum")),
            reply_count=parse_comment_count(row.get("replynum")),
            pinned=row.get("isStickTop") in (True, 1, "1"),
            device=unescape(source).strip() if isinstance(source, str) else "",
            avatar=self.downloader.download(
                f"https://q4.qlogo.cn/headimg_dl?dst_uin={uin}&spec=640",
                default_suffix=".jpg",
            )
            if uin
            else None,
            replies=tuple(
                reply
                for child in replies
                if (reply := self._read_comment(child, sticker_sources, is_reply=True))
                is not None
            )
            if not is_reply and isinstance(replies, list)
            else (),
        )

    async def _fetch_html(self, url: str) -> str:
        try:
            request_kwargs = {
                "headers": self._share_headers(url),
                "allow_redirects": True,
            }
            if self.proxy:
                request_kwargs["proxy"] = self.proxy
            async with self.session.get(url, **request_kwargs) as response:
                if response.status >= 400:
                    raise ClientError(f"HTTP {response.status} {response.reason}")
                if set_cookies := response.headers.getall("Set-Cookie", []):
                    self._qzone_cookie_jar.update_from_response(set_cookies)
                return await response.text()
        except (ClientError, TimeoutError) as exc:
            raise ParseException(f"QQ空间分享页请求失败: {exc}") from exc
