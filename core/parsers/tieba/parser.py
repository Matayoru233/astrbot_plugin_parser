"""Parse Baidu Tieba threads and provide optional account login."""

import json
import re
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from html import unescape
from itertools import groupby
from typing import ClassVar, TypeGuard
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from bs4 import BeautifulSoup
from bs4.element import Tag

from ...cache import Page, PagePosition
from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader, YtDlpDownloader
from ...exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    CommentThread,
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    VideoContent,
)
from ...utils.article import article_contents
from ...utils.comments import html_comment_content, parse_comment_id
from ...utils.cookie import CookieJar
from ...utils.counts import parse_count
from ...utils.time import parse_duration
from ...utils.url import is_trusted_https_url
from ...utils.webpage import read_page_body
from ..base import BaseParser, handle
from .login import TiebaLoginProvider

_TIEBA_TIMEZONE = timezone(timedelta(hours=8))
_FIRST_POST_DATA = re.compile(r"""(?:^|[,{])\s*["']?firstPost["']?\s*:\s*(?=\{)""")
_PAGER_DATA = re.compile(r"\bPageData\.pager\s*=\s*(?=\{)")


def _clean_text(value: object) -> str:
    """清理贴吧搜索返回的标题、正文和作者文本。

    Args:
        value: 接口返回的原始字段。

    Returns:
        去除 HTML 标签、实体和多余空白后的文本。
    """
    if not isinstance(value, str):
        return ""
    text = (
        BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
        if "<" in value
        else unescape(value)
    )
    return " ".join(text.split())


def _floor_fields(floor: Tag) -> dict:
    raw = floor.get("data-field")
    if isinstance(raw, str):
        with suppress(ValueError, RecursionError):
            fields = json.loads(raw)
            if isinstance(fields, dict):
                return fields
    return {}


def _floor_tail(floor: Tag) -> tuple[int | None, str]:
    timestamp = None
    device = ""
    for tag in floor.select(".tail-info"):
        text = tag.get_text(" ", strip=True)
        if text.startswith("来自"):
            device = text.removeprefix("来自").strip()
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?", text):
            with suppress(ValueError):
                published = datetime.fromisoformat(text).replace(tzinfo=_TIEBA_TIMEZONE)
                timestamp = int(published.timestamp())
    return timestamp, device


def _script_object(page: BeautifulSoup, assignment: re.Pattern[str]) -> dict:
    for script in page.find_all("script", string=assignment):
        source = script.string
        if source is None or (start := assignment.search(source)) is None:
            continue
        with suppress(ValueError, RecursionError):
            value, _ = json.JSONDecoder().raw_decode(source, start.end())
            if isinstance(value, dict):
                return value
    return {}


class TiebaParser(BaseParser):
    """Fetch a thread's first post with its ordered images and video."""

    platform: ClassVar[Platform] = Platform("tieba", "贴吧")
    SEARCH_URL = "https://tieba.baidu.com/mo/q/search/thread"
    MAX_PAGE_SIZE = 50
    MEDIA_DOMAINS = ("baidu.com", "bdimg.com", "bdstatic.com", "bcebos.com")
    MEDIA_HOSTS = (
        "gss0.bdstatic.com",
        "gsp0.bdstatic.com",
        "himg.bdimg.com",
        "imgsa.baidu.com",
        "imgsrc.baidu.com",
        "tb1.bdstatic.com",
        "tb-video.bdstatic.com",
        "tieba-ares.cdn.bcebos.com",
        "tieba.baidu.com",
        "tiebapic.baidu.com",
        "video.bdstatic.com",
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cookies = CookieJar(config, config.parser.tieba, "tieba.baidu.com")
        login = QRLogin(config, TiebaLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=self.MEDIA_HOSTS
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(config, proxy=self.proxy)

    @property
    def session(self) -> ClientSession:
        """Reuse the parsing session without storing response cookies."""
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.common_timeout),
                cookie_jar=DummyCookieJar(),
            )
        return self._session

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """搜索贴吧公开帖子。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码。
            count: 期望返回的条数；接口每页最多返回 50 条。

        Returns:
            按接口顺序去重后的帖子候选列表，候选正文为 None。

        Raises:
            ContentUnavailableError: 搜索请求失败或接口响应无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        try:
            async with self.session.get(
                self.SEARCH_URL,
                params={
                    "word": keyword,
                    "pn": max(page, 1) - 1,
                    "rn": min(count, self.MAX_PAGE_SIZE),
                },
                headers=COMMON_HEADER,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ContentUnavailableError("贴吧搜索暂不可用")
                try:
                    body = await read_page_body(response)
                except ParseException as exc:
                    raise ContentUnavailableError("贴吧搜索数据无效") from exc
        except (ClientError, TimeoutError) as exc:
            raise ContentUnavailableError("贴吧搜索暂不可用") from exc
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise ContentUnavailableError("贴吧搜索数据无效") from exc

        match payload:
            case {"no": 0 | "0", "data": {"post_list": list(rows)}}:
                pass
            case {"no": 0 | "0", "data": {"post_list": None}}:
                return []
            case _:
                raise ContentUnavailableError("贴吧搜索暂不可用")

        results: list[Post] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            post = self._build_search_post(row)
            if (
                post is None
                or (source_id := post.source_id) is None
                or source_id in seen
            ):
                continue
            seen.add(source_id)
            results.append(post)
        return results

    @classmethod
    def _is_media_url(cls, url: object) -> TypeGuard[str]:
        """Check whether a media URL uses a trusted Tieba HTTPS host."""
        return (
            isinstance(url, str)
            and is_trusted_https_url(url, cls.MEDIA_HOSTS)
            and urlsplit(url).hostname in cls.MEDIA_HOSTS
        )

    def _floor_avatar(self, floor: Tag, url: str) -> MediaSource | None:
        """Read the avatar attached to a thread floor's author."""
        image = floor.select_one(".p_author_face img")
        if image is None:
            return None
        for attribute in ("data-tb-lazyload", "src"):
            source = image.get(attribute)
            if not isinstance(source, str) or not source.strip():
                continue
            try:
                avatar_url = urljoin(url, source.strip())
            except ValueError:
                continue
            if self._is_media_url(avatar_url):
                return self.downloader.download(
                    avatar_url, default_suffix=".jpg", headers={"Referer": url}
                )
        return None

    def _build_search_post(self, row: dict) -> Post | None:
        """将单条搜索结果转换为帖子候选。

        Args:
            row: 搜索接口 post_list 中的条目。

        Returns:
            候选条目；帖子 ID 缺失或非法时返回 None。
        """
        raw_id = row.get("tid")
        if isinstance(raw_id, bool):
            return None
        if isinstance(raw_id, int):
            thread_id = str(raw_id)
        elif isinstance(raw_id, str):
            thread_id = raw_id.strip()
        else:
            return None
        if not re.fullmatch(r"[1-9]\d{0,23}", thread_id):
            return None

        url = f"https://tieba.baidu.com/p/{thread_id}"
        title = _clean_text(row.get("title"))
        content = _clean_text(row.get("content"))
        if content in {"视频来自：", "视频来自:"}:
            content = ""
        forum = _clean_text(row.get("forum_name"))
        title = title or content or f"贴吧帖子 {thread_id}"
        summary = content if content and content != title else forum

        author: Author | None = None
        user = row.get("user")
        if isinstance(user, dict):
            name = _clean_text(user.get("show_nickname")) or _clean_text(
                user.get("user_name")
            )
            if name:
                avatar_url = user.get("portraith")
                if not isinstance(avatar_url, str) or not avatar_url:
                    avatar_url = user.get("portrait")
                avatar = (
                    self.downloader.download(
                        avatar_url, default_suffix=".jpg", headers={"Referer": url}
                    )
                    if self._is_media_url(avatar_url)
                    else None
                )
                raw_uid = user.get("user_id")
                author = Author(
                    name,
                    avatar=avatar,
                    source_id=str(raw_uid) if type(raw_uid) in (int, str) else None,
                )

        cover: ImageContent | None = None
        media = row.get("media")
        items = (
            media
            if isinstance(media, list)
            else [media]
            if isinstance(media, dict)
            else []
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            cover_url = ""
            if item.get("type") == "pic":
                for key in ("small_pic", "water_pic", "big_pic"):
                    candidate = item.get(key)
                    if self._is_media_url(candidate):
                        cover_url = candidate
                        break
            elif item.get("type") == "flash":
                candidate = item.get("vpic")
                if self._is_media_url(candidate):
                    cover_url = candidate
            if cover_url:
                cover = ImageContent(
                    self.downloader.download(
                        cover_url, default_suffix=".jpg", headers={"Referer": url}
                    )
                )
                break

        timestamp = parse_count(row.get("create_time"))
        if timestamp is None:
            timestamp = parse_count(row.get("time"))
        duration = parse_duration(row.get("duration"))
        play_count = parse_count(row.get("play_count"))
        return Post(
            platform=self.platform,
            source_id=thread_id,
            url=url,
            title=title,
            summary=summary,
            cover=cover,
            author=author,
            timestamp=timestamp,
            duration=duration if duration and duration > 0 else None,
            view_count=play_count if play_count and play_count > 0 else None,
            like_count=parse_count(row.get("like_num")),
            share_count=parse_count(row.get("share_num")),
            comment_count=parse_count(row.get("post_num")),
            contents=None,
        )

    async def _fetch_thread_page(
        self, thread_id: str, page: int, *, author_only: bool = False
    ) -> BeautifulSoup:
        url = f"https://tieba.baidu.com/p/{thread_id}"
        cookies = self.cookies.get(path=f"/p/{thread_id}")
        cookies["TIEBA_NEW_PC"] = "0"
        headers = {
            **COMMON_HEADER,
            "Cookie": "; ".join(f"{key}={value}" for key, value in cookies.items()),
        }
        async with self.session.get(
            url,
            params={"see_lz": "1" if author_only else "0", "pn": str(page)},
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status in {404, 410}:
                raise ContentUnavailableError("贴吧帖子不存在或已删除")
            if response.status in {401, 403} or 300 <= response.status < 400:
                raise LoginRequiredError("贴吧帖子需要有效登录态")
            response.raise_for_status()
            body = await read_page_body(response)
            html = body.decode(response.charset or "utf-8", errors="replace")

        if any(
            marker in html.casefold()
            for marker in (
                "百度安全验证",
                "bioc_options",
                "请输入验证码",
                "seccaptcha.baidu.com",
            )
        ):
            raise VerificationRequiredError("贴吧要求在官方页面完成验证")
        if any(
            marker in html
            for marker in (
                "该贴已被删除",
                "该帖已被删除",
                "帖子已被删除",
                "您访问的帖子不存在",
                "本吧暂不开放",
            )
        ):
            raise ContentUnavailableError("贴吧帖子不可访问")
        return BeautifulSoup(html, "html.parser")

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Fetch one unfiltered page of Tieba floor replies.

        Args:
            thread: The Tieba thread whose replies were loaded.
            position: The one-based page number, or None for the first page.

        Returns:
            The replies in floor order and their pagination metadata.

        Raises:
            ParseException: The thread, page number, or upstream response is invalid.
        """
        page = 1 if position is None else position
        if thread.kind != "thread" or not re.fullmatch(r"\d{1,24}", thread.source_id):
            raise ParseException("Invalid Tieba comment thread")
        if type(page) is not int or page < 1:
            raise ParseException("Invalid Tieba comment page")
        try:
            soup = await self._fetch_thread_page(thread.source_id, page)
        except (ClientError, TimeoutError) as exc:
            raise ParseException("贴吧评论暂不可用") from exc
        if not soup.select_one(".p_postlist, .l_post"):
            raise ParseException("贴吧页面未返回楼层回复")
        return self._read_comment_page(
            soup, f"https://tieba.baidu.com/p/{thread.source_id}", page
        )

    def _read_comment_page(
        self,
        page: BeautifulSoup,
        url: str,
        page_number: int,
        *,
        author_only: bool = False,
    ) -> Page[Comment]:
        total = None
        total_pages = None
        if not author_only:
            pager = _script_object(page, _PAGER_DATA)
            current = parse_count(pager.get("cur_page"))
            if current is not None and current != page_number:
                raise ParseException("贴吧返回的评论页码与请求不符")
            total_pages = parse_count(pager.get("total_page"))
            if count := page.select_one(".l_reply_num > .red"):
                total = parse_count(count.get_text(strip=True))

        rows = page.select(".l_post")
        if page_number == 1:
            rows = rows[1:]
        comments = []
        for row in rows:
            if (reply := row.select_one(".d_post_content")) is None:
                continue
            contents = html_comment_content(
                str(reply), url, self.MEDIA_DOMAINS, self.downloader
            )
            if not contents:
                continue
            fields = _floor_fields(row).get("content")
            if not isinstance(fields, dict):
                fields = {}
            timestamp, device = _floor_tail(row)
            name = row.select_one(".p_author_name")
            comments.append(
                Comment(
                    author=name.get_text(strip=True) if name else "",
                    avatar=self._floor_avatar(row, url),
                    contents=contents,
                    source_id=parse_comment_id(fields.get("post_id")),
                    timestamp=timestamp,
                    reply_count=parse_count(fields.get("comment_num")),
                    device=device,
                )
            )
        return Page(
            tuple(comments),
            next_position=page_number + 1
            if total_pages is not None and page_number < total_pages
            else None,
            total=total,
            first_page_only=page_number == 1 and bool(comments) and total_pages is None,
        )

    @handle(
        "tieba.baidu.com/p/",
        r"(?<![\w.@/-])(?:https?://)?tieba\.baidu\.com/p/(?P<id>\d{1,24})(?![\w])",
    )
    async def _parse_thread(self, searched: re.Match[str]) -> Post:
        thread_id = searched["id"]
        url = f"https://tieba.baidu.com/p/{thread_id}"
        author_only = self.cfg.collection.max_comments <= 0
        page = await self._fetch_thread_page(thread_id, 1, author_only=author_only)
        title = page.select_one("h1.core_title_txt, h3.core_title_txt")
        first = page.select_one(".l_post")
        body = first.select_one(".d_post_content") if first else None
        if first is None or body is None:
            raise ParseException("贴吧页面未返回首帖正文")

        data = _floor_fields(first)
        author_data = data.get("author")
        author = ""
        author_id = None
        if isinstance(author_data, dict):
            author = next(
                (
                    str(author_data[key])
                    for key in ("user_name", "user_nickname", "name_show")
                    if author_data.get(key)
                ),
                "",
            )
            author_id = parse_comment_id(author_data.get("user_id"))
        profile_url = None
        if name := first.select_one(".p_author_name"):
            author = author or name.get_text(strip=True)
            if isinstance(href := name.get("href"), str):
                with suppress(ValueError):
                    candidate = urljoin(url, href)
                    if is_trusted_https_url(candidate, ("tieba.baidu.com",)):
                        profile = urlsplit(candidate)
                        if (
                            profile.hostname == "tieba.baidu.com"
                            and profile.path == "/home/main"
                        ):
                            profile_url = candidate

        timestamp, device = _floor_tail(first)
        first_post = _script_object(page, _FIRST_POST_DATA)
        like_count = (
            parse_count(first_post.get("agree_num"))
            if str(first_post.get("thread_id")) == thread_id
            else None
        )
        extra = {}
        if forum := page.select_one(".card_title_fname"):
            extra["forum_name"] = forum.get_text(strip=True)
        floor_content = data.get("content")
        if isinstance(floor_content, dict) and (
            forum_id := parse_comment_id(floor_content.get("forum_id"))
        ):
            extra["forum_id"] = forum_id

        seen_videos: set[str] = set()
        uploaded_images: set[int] = set()
        media_headers = {"Referer": url}

        def parse_media(node: Tag) -> ImageContent | VideoContent | str | None:
            if node.name == "img":
                raw_image = (
                    node.get("data-original")
                    or node.get("data-src")
                    or node.get("data-url")
                    or node.get("src")
                )
                media_url = (
                    urljoin(url, raw_image) if isinstance(raw_image, str) else ""
                )
                if media_url.startswith("http://"):
                    media_url = "https://" + media_url.removeprefix("http://")
                if not is_trusted_https_url(media_url, self.MEDIA_DOMAINS):
                    return None
                image = ImageContent(
                    self.downloader.download(
                        media_url, default_suffix=".jpg", headers=media_headers
                    )
                )
                if "BDE_Image" in node.get_attribute_list("class"):
                    uploaded_images.add(id(image))
                return image
            elif node.name in {"a", "embed", "source", "video"}:
                media_url = ""
                attributes = list(node.attrs.values())
                if node.name == "video":
                    attributes.extend(
                        value
                        for source in node.find_all("source")
                        for value in source.attrs.values()
                    )
                for value in attributes:
                    if not isinstance(value, str):
                        continue
                    for candidate in re.findall(
                        r"https?://[^\s\"'<>]+", value.replace("\\/", "/")
                    ):
                        candidate = candidate.rstrip(",);]")
                        if is_trusted_https_url(
                            candidate, self.MEDIA_DOMAINS
                        ) and urlsplit(candidate).path.lower().endswith(
                            (".mp4", ".mov", ".m3u8")
                        ):
                            media_url = candidate
                            break
                    if media_url:
                        break
                if not media_url:
                    return None
                if media_url in seen_videos:
                    return None if node.name == "a" else ""
                source = (
                    self.ytdlp.download(media_url, headers=media_headers)
                    if urlsplit(media_url).path.lower().endswith(".m3u8")
                    else self.downloader.download(
                        media_url, default_suffix=".mp4", headers=media_headers
                    )
                )
                seen_videos.add(media_url)
                return VideoContent(source)
            return None

        article = article_contents(
            body,
            url,
            self.MEDIA_DOMAINS,
            self.downloader,
            markdown=True,
            parse_special=parse_media,
        )
        contents = []
        for uploaded, items in groupby(
            article, key=lambda item: id(item) in uploaded_images
        ):
            run = list(items)
            if uploaded and len(run) > 1:
                contents.append(
                    GalleryContent(
                        tuple(item for item in run if isinstance(item, ImageContent))
                    )
                )
            else:
                contents.extend(run)
        replies = self._read_comment_page(page, url, 1, author_only=author_only)
        return Post(
            platform=self.platform,
            source_id=thread_id,
            url=url,
            title=title.get_text(strip=True) if title else f"贴吧帖子 {thread_id}",
            author=Author(
                author,
                avatar=self._floor_avatar(first, url),
                source_id=author_id,
                profile_url=profile_url,
            )
            if author
            else None,
            timestamp=timestamp,
            device=device,
            like_count=like_count,
            contents=contents,
            comment_count=replies.total,
            comments=list(replies.items),
            comment_thread=CommentThread.from_page("thread", thread_id, replies)
            if not author_only
            else None,
            extra=extra,
        )
