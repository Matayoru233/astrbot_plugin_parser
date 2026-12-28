"""Parse the main post of a public V2EX topic."""

import json
from datetime import UTC, datetime
from html import unescape
from re import Match, fullmatch
from typing import ClassVar
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import Author, Platform, Post, TextContent
from ..utils.article import article_contents
from ..utils.counts import parse_count
from ..utils.webpage import fetch_public_page
from .base import BaseParser, handle


def _clean_text(value: object) -> str:
    """清理 SoV2EX 返回的标题和正文文本。

    Args:
        value: 接口返回的原始字段。

    Returns:
        去除 HTML 实体并折叠空白后的文本。
    """
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(value).split())


def _parse_timestamp(value: object) -> int | None:
    """把 SoV2EX 的 ISO 时间转换为 Unix 时间戳。

    Args:
        value: 接口返回的创建时间。

    Returns:
        以秒为单位的时间戳；无法解析时返回 None。
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return parse_count(value)
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    try:
        created = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return int(created.timestamp())
    except (ValueError, OverflowError, OSError):
        return parse_count(text)


class V2EXParser(BaseParser):
    """Read publicly visible topics through the V2EX topics API."""

    platform: ClassVar[Platform] = Platform("v2ex", "V2EX")
    SEARCH_URL = "https://www.sov2ex.com/api/search"
    MAX_PAGE_SIZE = 50
    MAX_SUMMARY_LENGTH = 200

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @property
    def session(self) -> ClientSession:
        """复用解析会话，不保存响应 Cookie。"""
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
        """搜索 V2EX 公开主题。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码。
            count: 期望返回的条数；接口每页最多返回 50 条。

        Returns:
            按 SoV2EX 返回顺序排列的公开主题候选。

        Raises:
            ContentUnavailableError: 搜索请求失败或响应无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        page = max(page, 1)
        size = min(count, self.MAX_PAGE_SIZE)
        query = urlencode(
            {
                "q": keyword,
                "from": (page - 1) * size,
                "size": size,
            }
        )
        try:
            raw, _ = await fetch_public_page(
                self.session,
                f"{self.SEARCH_URL}?{query}",
                ("sov2ex.com",),
                headers={"Accept": "application/json"},
            )
        except (ClientError, TimeoutError, ParseException) as exc:
            raise ContentUnavailableError("V2EX 搜索暂不可用") from exc
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ContentUnavailableError("V2EX 搜索数据无效") from exc
        if not isinstance(payload, dict) or not isinstance(
            hits := payload.get("hits"), list
        ):
            raise ContentUnavailableError("V2EX 搜索数据无效")

        results: dict[str, Post] = {}
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            source = hit.get("_source")
            if not isinstance(source, dict):
                continue
            thread_id = source.get("id")
            if thread_id in (None, ""):
                thread_id = hit.get("_id")
            if isinstance(thread_id, bool) or not isinstance(thread_id, (int, str)):
                continue
            thread_id = str(thread_id).strip()
            if thread_id in results or not fullmatch(r"[1-9]\d{0,18}", thread_id):
                continue
            title = _clean_text(source.get("title"))
            if not title:
                continue
            summary = _clean_text(source.get("content"))
            if summary == title:
                summary = ""
            elif len(summary) > self.MAX_SUMMARY_LENGTH:
                summary = summary[: self.MAX_SUMMARY_LENGTH].rstrip() + "…"
            author = source.get("member")
            results[thread_id] = Post(
                platform=self.platform,
                contents=None,
                source_id=thread_id,
                title=title,
                url=f"https://www.v2ex.com/t/{thread_id}",
                author=Author(author.strip())
                if isinstance(author, str) and author.strip()
                else None,
                summary=summary,
                timestamp=_parse_timestamp(source.get("created")),
                comment_count=parse_count(source.get("replies")),
            )
        return list(results.values())

    @handle(
        "v2ex.com/t/",
        r"(?<![\w.@/-])https?://(?:www\.)?v2ex\.com/t/([1-9]\d{0,18})/?"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_topic(self, searched: Match[str]) -> Post:
        """Fetch the topic and preserve the order of its text and images.

        Args:
            searched: The matched V2EX topic URL.

        Returns:
            The initial topic post and its metadata.
        """
        topic_id = searched[1]
        url = f"https://www.v2ex.com/t/{topic_id}"
        raw, _ = await fetch_public_page(
            self.session,
            f"https://www.v2ex.com/api/topics/show.json?id={topic_id}",
            ("v2ex.com",),
        )
        payload = json.loads(raw)
        topic = payload[0] if isinstance(payload, list) and payload else {}
        if str(topic.get("id")) != topic_id or not (title := topic.get("title")):
            raise ContentUnavailableError("V2EX 主题不存在或无法公开访问")
        contents = []
        if isinstance(body := topic.get("content_rendered"), str) and body.strip():
            contents = article_contents(
                body,
                url,
                ("v2ex.co", "v2ex.com", "imgur.com"),
                self.downloader,
                markdown=True,
                preserve_links=True,
            )
        if (
            not contents
            and isinstance(text := topic.get("content"), str)
            and text.strip()
        ):
            contents = [TextContent(text)]
        author = (topic.get("member") or {}).get("username")
        return Post(
            platform=self.platform,
            source_id=topic_id,
            url=url,
            title=title,
            author=Author(author) if author else None,
            timestamp=topic.get("created"),
            contents=contents,
        )
