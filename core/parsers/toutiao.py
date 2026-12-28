"""Parse public Toutiao articles, posts and videos."""

import base64
import json
from asyncio import Lock
from binascii import Error as Base64Error
from html import unescape
from re import Match, compile, fullmatch
from time import monotonic
from typing import Any, ClassVar
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

from aiohttp import ClientError
from bs4 import BeautifulSoup
from yarl import URL

from ..cache import Page, PagePosition
from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    CommentThread,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ..utils.article import article_contents
from ..utils.comments import (
    catalog_comment_body,
    comment_media_url,
    fetch_comment_json,
    parse_comment_count,
    parse_comment_id,
)
from ..utils.counts import parse_count
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, fetch_public_page, read_page_body
from .base import BaseParser, handle


def _clean_text(value: object) -> str:
    """Collapse HTML entities and whitespace in a search text field."""
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(value).split())


class ToutiaoParser(BaseParser):
    """Read embedded public content and resolve its published playback URL."""

    platform: ClassVar[Platform] = Platform("toutiao", "今日头条")
    CONTENT_PATH = r"/(?P<kind>article|video|w)/(?P<id>[1-9]\d{0,19})/?"
    PAGE_DOMAINS = ("toutiao.com",)
    IMAGE_DOMAINS = ("toutiaoimg.com", "toutiaostatic.com", "byteimg.com", "pstatp.com")
    COMMENT_AVATAR_HOSTS = ("p3-sign.toutiaoimg.com",)
    COMMENT_STICKER_HOST = "lf-tt-sourcecdn-tos.bytegecko.com"
    COMMENT_STICKER_BASE = (
        f"https://{COMMENT_STICKER_HOST}/obj/byte-gurd-source/1381/"
        "gecko/resource/ugc_emoji/emoticon"
    )
    COMMENT_STICKER_PATTERN = compile(r"\[[^\[\]\r\n]+\]")
    VIDEO_DOMAINS = ("toutiaovod.com", "bytecdn.cn", "pstatp.com")
    SEARCH_URL = "https://m.toutiao.com/search/"
    SEARCH_PAGE_SIZE = 10
    SEARCH_AVATAR_DOMAINS = (*IMAGE_DOMAINS, "byteacctimg.com")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        # Signed CDN URLs break when aiohttp re-encodes their query strings.
        self.downloader = AiohttpDownloader(
            config, proxy=self.proxy, preserve_url_encoding=True
        )
        self._resources.push_async_callback(self.downloader.close)
        self.comment_downloader = AiohttpDownloader(
            config,
            proxy=self.proxy,
            trusted_hosts=(*self.COMMENT_AVATAR_HOSTS, self.COMMENT_STICKER_HOST),
            preserve_url_encoding=True,
        )
        self._resources.push_async_callback(self.comment_downloader.close)
        self._comment_sticker_urls: dict[str, str] = {}
        self._comment_stickers_refresh_at = 0.0
        self._comment_stickers_lock = Lock()

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """搜索今日头条公开图文文章。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码；搜索页固定每页约 10 条。
            count: 期望返回的条数；固定页接口返回整批，不使用该值裁剪。

        Returns:
            按页面顺序去重后的文章候选列表，候选正文为 None。

        Raises:
            ContentUnavailableError: 搜索请求失败或页面数据无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        offset = (max(page, 1) - 1) * self.SEARCH_PAGE_SIZE
        query = urlencode({"keyword": keyword, "pd": "information", "offset": offset})
        try:
            html, _ = await fetch_public_page(
                self.session,
                f"{self.SEARCH_URL}?{query}",
                self.PAGE_DOMAINS,
                headers=MOBILE_PAGE_HEADERS,
            )
        except (ClientError, TimeoutError, ParseException) as exc:
            raise ContentUnavailableError("头条搜索暂不可用") from exc
        payloads = self._search_payloads(html)
        if not payloads and "头条搜索" not in html:
            raise ContentUnavailableError("头条搜索暂不可用")

        results: list[Post] = []
        seen: set[str] = set()
        for payload in payloads:
            post = self._build_search_post(payload)
            if (
                post is None
                or (source_id := post.source_id) is None
                or source_id in seen
            ):
                continue
            seen.add(source_id)
            results.append(post)
        return results

    @staticmethod
    def _search_payloads(html: str) -> list[dict]:
        """Extract the embedded result payloads from a Toutiao search page.

        Args:
            html: Decoded search page HTML.

        Returns:
            Embedded JSON objects in page order.

        Raises:
            ContentUnavailableError: An embedded payload is malformed or not an object.
        """
        marker = ".call(T,{ data: "
        decoder = json.JSONDecoder()
        payloads: list[dict] = []
        position = 0
        while (start := html.find(marker, position)) >= 0:
            position = start + len(marker)
            try:
                value, position = decoder.raw_decode(html, position)
            except (ValueError, RecursionError) as exc:
                raise ContentUnavailableError("头条搜索数据无效") from exc
            if not isinstance(value, dict):
                raise ContentUnavailableError("头条搜索数据无效")
            payloads.append(value)
        return payloads

    def _build_search_post(self, payload: dict) -> Post | None:
        """将单条搜索结果转换为文章候选。

        Args:
            payload: 搜索页内嵌的结果对象。

        Returns:
            候选条目；文章 ID 缺失或非法时返回 None。
        """
        raw_id = payload.get("group_id")
        if isinstance(raw_id, bool):
            return None
        if isinstance(raw_id, int):
            content_id = str(raw_id)
        elif isinstance(raw_id, str):
            content_id = raw_id.strip()
        else:
            return None
        if not fullmatch(r"[1-9]\d{0,19}", content_id):
            return None

        url = f"https://www.toutiao.com/article/{content_id}/"
        title = _clean_text(payload.get("title"))
        summary = _clean_text(payload.get("abstract"))
        if not summary:
            display = payload.get("display")
            if isinstance(display, dict):
                display_summary = display.get("summary")
                if isinstance(display_summary, dict):
                    summary = _clean_text(display_summary.get("text"))
        title = title or summary or f"头条文章 {content_id}"
        if summary == title:
            summary = ""

        author: Author | None = None
        name = _clean_text(payload.get("source")) or _clean_text(
            payload.get("media_name")
        )
        if name:
            avatar_url = payload.get("media_avatar_url")
            avatar = (
                self.downloader.download(
                    avatar_url, default_suffix=".jpg", headers={"Referer": url}
                )
                if isinstance(avatar_url, str)
                and is_trusted_https_url(avatar_url, self.SEARCH_AVATAR_DOMAINS)
                else None
            )
            raw_uid = payload.get("user_id")
            author = Author(
                name,
                avatar=avatar,
                source_id=str(raw_uid) if type(raw_uid) in (int, str) else None,
            )

        cover: ImageContent | None = None
        cover_urls: list[object] = [
            payload.get("image_url"),
            payload.get("large_image_url"),
        ]
        images = payload.get("image_list")
        if isinstance(images, list):
            cover_urls.extend(
                item.get("url") if isinstance(item, dict) else item for item in images
            )
        for cover_url in cover_urls:
            if isinstance(cover_url, str) and is_trusted_https_url(
                cover_url, self.IMAGE_DOMAINS
            ):
                cover = ImageContent(
                    self.downloader.download(
                        cover_url, default_suffix=".jpg", headers={"Referer": url}
                    )
                )
                break

        timestamp = parse_count(payload.get("create_time"))
        if timestamp is None:
            timestamp = parse_count(payload.get("publish_time"))
        read_count = parse_count(payload.get("read_count"))
        share_count = parse_count(payload.get("forward_count"))
        if share_count is None:
            share_count = parse_count(payload.get("repin_count"))
        return Post(
            platform=self.platform,
            source_id=content_id,
            url=url,
            title=title,
            summary=summary,
            cover=cover,
            author=author,
            timestamp=timestamp if timestamp and timestamp > 0 else None,
            view_count=read_count if read_count and read_count > 0 else None,
            like_count=parse_count(payload.get("digg_count")),
            share_count=share_count,
            comment_count=parse_count(payload.get("comment_count")),
            contents=None,
        )

    @handle(
        "toutiao.com/",
        rf"(?<![\w.@/-])https?://(?:(?:www\.|m\.)?toutiao\.com{CONTENT_PATH}"
        r"|m\.toutiao\.com/(?P<short>is/[\w-]{1,64})/?)(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_link(self, searched: Match[str]) -> Post:
        """Resolve the public content URL and assemble the returned article.

        Args:
            searched: The matched content URL or share link.

        Returns:
            The article, post or video available at the canonical URL.
        """
        expected_kind, expected_id, short = searched.group("kind", "id", "short")
        path = short or f"{expected_kind}/{expected_id}"
        html, final_url = await fetch_public_page(
            self.session,
            f"https://m.toutiao.com/{path}/",
            self.PAGE_DOMAINS,
            headers=MOBILE_PAGE_HEADERS,
        )
        page = BeautifulSoup(html, "html.parser")
        final = urlsplit(final_url)
        route = fullmatch(self.CONTENT_PATH, final.path)
        if short and not route:
            canonical = page.select_one(
                'link[rel="canonical"], meta[property="og:url"]'
            )
            href = (
                (canonical.get("href") or canonical.get("content"))
                if canonical
                else None
            )
            if isinstance(href, str) and is_trusted_https_url(href, self.PAGE_DOMAINS):
                route = fullmatch(self.CONTENT_PATH, urlsplit(href).path)
                if route:
                    html, final_url = await fetch_public_page(
                        self.session,
                        f"https://m.toutiao.com/{route['kind']}/{route['id']}/",
                        self.PAGE_DOMAINS,
                        headers=MOBILE_PAGE_HEADERS,
                    )
                    page = BeautifulSoup(html, "html.parser")
                    final_route = fullmatch(self.CONTENT_PATH, urlsplit(final_url).path)
                    if final_route is None or final_route.groups() != route.groups():
                        route = None
        if route is None or (
            expected_id and route.groups() != (expected_kind, expected_id)
        ):
            raise ContentUnavailableError("头条链接未指向可解析的公开内容")
        kind, content_id = route.groups()
        url = f"https://m.toutiao.com/{kind}/{content_id}/"

        state: dict[str, Any] = {}
        for script in page.find_all("script"):
            encoded = (script.string or "").strip()
            if not encoded.lower().startswith("%7b"):
                continue
            decoded = unquote(encoded)
            if '"articleInfo"' not in decoded:
                continue
            try:
                state = json.loads(decoded)
            except json.JSONDecodeError:
                continue
            break
        article = state.get("articleInfo") or {}
        base = ((article.get("thread") or {}).get("threadBase")) or {}
        ids = {
            str(container[key])
            for container in (article, base)
            for key in ("gid", "articleId", "groupId", "itemId")
            if container.get(key)
        }
        if not article or (ids and content_id not in ids):
            raise ContentUnavailableError("头条页面未提供对应的公开正文")

        body = article.get("content") or base.get("richContent")
        contents = article_contents(
            body if isinstance(body, str) else "",
            url,
            self.IMAGE_DOMAINS,
            self.downloader,
            markdown=True,
        )
        if (
            not contents
            and isinstance(text := base.get("content"), str)
            and text.strip()
        ):
            contents = [TextContent(text)]
        if not any(isinstance(item, ImageContent) for item in contents):
            images = next(
                (
                    base[key]
                    for key in (
                        "largeImageList",
                        "originImageList",
                        "ugcCutImageList",
                        "thumbImageList",
                    )
                    if base.get(key)
                ),
                [],
            )
            for image in images:
                urls = [image.get("url"), image.get("webUrl")]
                urls.extend(
                    item.get("url")
                    for item in image.get("urlList") or image.get("url_list") or []
                )
                for candidate in urls:
                    if not isinstance(candidate, str) or not candidate:
                        continue
                    source = urljoin(url, candidate)
                    if is_trusted_https_url(source, self.IMAGE_DOMAINS):
                        contents.append(
                            ImageContent(
                                self.downloader.download(
                                    source,
                                    default_suffix=".jpg",
                                    headers={"Referer": url},
                                )
                            )
                        )
                        break

        title = (
            article.get("title")
            or base.get("title")
            or (state.get("seoTDK") or {}).get("title")
            or ""
        )
        token = article.get("playAuthTokenV2")
        if kind == "video" or (kind == "w" and token):
            contents.append(await self._video(token, content_id, url, article, title))
        if not contents:
            raise ContentUnavailableError("头条内容未返回可用的正文或媒体")
        author = (
            (article.get("mediaUser") or {}).get("screenName")
            or article.get("detailSource")
            or (((base.get("user") or {}).get("info") or {}).get("name"))
        )
        created = str(article.get("publishTime") or base.get("createTime") or "")
        comments, comment_count, comment_thread = await self._initial_comments(
            kind, content_id
        )
        return Post(
            platform=self.platform,
            url=url,
            title=title,
            author=Author(author) if author else None,
            timestamp=int(created) // (1000 if len(created) > 10 else 1)
            if created.isdecimal()
            else None,
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            comment_thread=comment_thread,
        )

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Read one Toutiao comment page by offset."""
        offset = 0 if position is None else position
        if type(offset) is not int or offset < 0:
            raise ParseException("Invalid Toutiao comment offset")

        payload = await fetch_comment_json(
            self.session,
            "https://www.toutiao.com/article/v2/tab_comments/",
            params={
                "aid": 24,
                "app_name": "toutiao_web",
                "group_id": thread.source_id,
                "item_id": thread.source_id,
                "offset": offset,
                "count": self.cfg.collection.max_comments,
            },
            headers={
                **MOBILE_PAGE_HEADERS,
                "Accept": "application/json",
                "Referer": f"https://www.toutiao.com/{thread.kind}/{thread.source_id}/",
            },
        )
        rows = payload.get("data")
        if payload.get("err_no") != 0 or not isinstance(rows, list):
            raise ParseException("Toutiao did not return comment rows")

        comments = []
        sticker_sources: dict[str, MediaSource] = {}
        for entry in rows:
            match entry:
                case {"comment": {"text": str(text)} as row} if text := text.strip():
                    author = row.get("user_name")
                    avatar_url = comment_media_url(
                        row.get("user_profile_image_url"), self.COMMENT_AVATAR_HOSTS
                    )
                    body = ()
                    if tokens := set(self.COMMENT_STICKER_PATTERN.findall(text)):
                        body = catalog_comment_body(
                            text,
                            tokens,
                            await self._get_comment_sticker_urls(),
                            self.comment_downloader,
                            sticker_sources,
                        )
                    comments.append(
                        Comment(
                            author=author if isinstance(author, str) else "",
                            contents=body or (TextContent(text),),
                            source_id=parse_comment_id(row.get("id")),
                            timestamp=parse_comment_count(row.get("create_time")),
                            like_count=parse_comment_count(row.get("digg_count")),
                            avatar=self.comment_downloader.download(
                                avatar_url, default_suffix=".jpg"
                            )
                            if avatar_url
                            else None,
                            reply_count=parse_comment_count(row.get("reply_count")),
                        )
                    )
        return Page(
            tuple(comments),
            next_position=offset + len(rows)
            if rows and payload.get("has_more") not in (0, "0")
            else None,
            total=parse_comment_count(payload.get("total_number")),
        )

    async def _get_comment_sticker_urls(self) -> dict[str, str]:
        async with self._comment_stickers_lock:
            if monotonic() < self._comment_stickers_refresh_at:
                return self._comment_sticker_urls

            payload = await fetch_comment_json(
                self.session, f"{self.COMMENT_STICKER_BASE}/emoticon.conf"
            )
            urls = {}
            if isinstance(rows := payload.get("emoji_mapping"), list):
                for row in rows:
                    match row:
                        case {"value": str(token), "code": code} if (
                            type(code) is int and code > 0
                        ):
                            urls[token] = (
                                f"{self.COMMENT_STICKER_BASE}/emoji_{code}@3x.png"
                            )
            if urls:
                self._comment_sticker_urls = urls
            self._comment_stickers_refresh_at = monotonic() + (3600 if urls else 60)
            return self._comment_sticker_urls

    async def _video(
        self,
        token: str | None,
        content_id: str,
        url: str,
        article: dict[str, Any],
        title: str,
    ) -> VideoContent:
        """Resolve an MP4 using the public playback query embedded in the page.

        Args:
            token: Playback metadata published in the page state.
            content_id: The validated public content identifier.
            url: The canonical page URL.
            article: The decoded article metadata.
            title: The video title.

        Returns:
            A video with lazy download and public cover sources.

        Raises:
            ContentUnavailableError: Playback details are missing or unavailable.
        """
        if not token:
            raise ContentUnavailableError("头条视频未提供公开播放地址")
        try:
            decoded = json.loads(
                base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            )
            query = decoded["GetPlayInfoToken"].replace(r"\u0026", "&")
            if parse_qs(query).get("Action") != ["GetPlayInfo"]:
                raise ValueError("Unexpected playback action")
        except (Base64Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ContentUnavailableError("头条视频播放信息无效") from exc
        # Keep the original encoding of the parameters covered by the signature.
        playback = URL(f"https://vod.bytedanceapi.com/?{query}", encoded=True)
        async with self.session.get(playback, allow_redirects=False) as response:
            if response.status != 200:
                raise ContentUnavailableError("头条视频暂不可播放")
            payload = json.loads(await read_page_body(response))
        variants = (
            ((payload.get("Result") or {}).get("Data") or {}).get("PlayInfoList")
        ) or []
        ranked = sorted(
            variants, key=lambda item: int(item.get("Bitrate") or 0), reverse=True
        )
        sources = tuple(
            dict.fromkeys(
                item["MainPlayUrl"]
                for item in ranked
                if item.get("Format", "mp4").lower() == "mp4"
                and is_trusted_https_url(
                    item.get("MainPlayUrl") or "", self.VIDEO_DOMAINS
                )
            )
        )
        if not sources:
            raise ContentUnavailableError("头条视频未返回可用的公开 MP4")
        cover = article.get("posterUrl") or ""
        return VideoContent(
            self.downloader.download(
                sources[0],
                file_name=f"toutiao_{content_id}.mp4",
                backup_urls=sources[1:],
            ),
            cover=self.downloader.download(
                cover, default_suffix=".jpg", headers={"Referer": url}
            )
            if is_trusted_https_url(cover, self.IMAGE_DOMAINS)
            else None,
            title=title,
        )
