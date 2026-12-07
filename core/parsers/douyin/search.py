"""Douyin video search API access."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from aiohttp import ClientSession

from astrbot.api import logger

from ...exception import ParseException
from ...models import SearchResult
from ...utils.cookie import CookieJar


class DouyinSearchClient:
    """Search Douyin videos and normalize the returned items."""

    SEARCH_API = "https://www.douyin.com/aweme/v1/web/search/item/"

    def __init__(
        self,
        session_provider: Callable[[], ClientSession],
        cookiejar: CookieJar,
        retry_times: int,
    ) -> None:
        self._session_provider = session_provider
        self.cookiejar = cookiejar
        self.retry_times = max(1, retry_times)

    @property
    def session(self) -> ClientSession:
        """Return the parser-owned HTTP session."""
        return self._session_provider()

    async def search_videos(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search Douyin videos and normalize the result items.

        Args:
            keyword: Text to search for.
            page: One-based result page.
            count: Maximum number of results to return.

        Returns:
            Normalized Douyin video search results.
        """
        cookie = self.cookiejar.cookies_str.strip()
        if not cookie:
            logger.warning("Douyin search requires a configured Douyin cookie")
            return []

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/137.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.douyin.com/search/python?source=switch_tab&type=video",
            "Origin": "https://www.douyin.com",
            "Accept": "application/json, text/plain, */*",
            "Cookie": cookie,
        }
        params: dict[str, str | int] = {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "search_channel": "aweme_video_web",
            "pc_client_type": "1",
            "version_code": "170400",
            "version_name": "17.4.0",
            "cookie_enabled": "true",
            "keyword": keyword,
            "offset": str(max(page - 1, 0) * 10),
            "count": count,
            "sort_type": "0",
        }
        if webid := self._extract_webid(cookie):
            params["webid"] = webid

        for attempt in range(1, self.retry_times + 1):
            try:
                async with self.session.get(
                    self.SEARCH_API,
                    params=params,
                    headers=headers,
                ) as response:
                    response.raise_for_status()
                    data = await response.json()
                if not isinstance(data, dict):
                    raise ValueError("Unexpected Douyin search response")
                if data.get("status_code") == 0:
                    nil_info = data.get("search_nil_info") or {}
                    if nil_info.get("search_nil_type") == "verify_check":
                        raise ParseException(
                            "Douyin search was blocked by a verification check"
                        )
                    rows = data.get("data") or []
                    return [
                        result
                        for row in rows[:count]
                        if isinstance(row, dict)
                        and (result := self._normalize_search_row(row)) is not None
                    ]
                logger.warning(
                    "Douyin search returned status_code=%s status_msg=%s",
                    data.get("status_code"),
                    data.get("status_msg"),
                )
            except ParseException:
                raise
            except Exception as exc:
                logger.warning(
                    "Douyin search failed (%s/%s): %s",
                    attempt,
                    self.retry_times,
                    exc,
                )

            if attempt < self.retry_times:
                await asyncio.sleep(attempt)

        return []

    @staticmethod
    def _extract_webid(cookie: str) -> str:
        for item in cookie.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name == "s_v_web_id" and value.startswith("verify_"):
                return value.removeprefix("verify_")
        return ""

    @classmethod
    def _normalize_search_row(cls, row: dict[str, Any]) -> SearchResult | None:
        aweme = row.get("aweme_info")
        if not isinstance(aweme, dict):
            return None

        video_id = str(aweme.get("aweme_id") or "").strip()
        if not video_id:
            return None

        author_data = aweme.get("author") or {}
        video_data = aweme.get("video") or {}
        stats = aweme.get("statistics") or {}
        author = str(author_data.get("nickname") or "").strip()
        duration = cls._format_duration(video_data.get("duration"))
        play_count = cls._safe_int(stats.get("play_count") or stats.get("digg_count"))
        subtitle = " · ".join(
            value
            for value in (author, duration, cls._format_count(play_count))
            if value
        )

        cover = ""
        for key in ("cover", "origin_cover", "dynamic_cover"):
            image = video_data.get(key) or {}
            url_list = image.get("url_list") or []
            cover = next((str(url).strip() for url in url_list if str(url).strip()), "")
            if cover:
                break
        if cover.startswith("//"):
            cover = "https:" + cover

        return SearchResult(
            platform="douyin",
            item_id=video_id,
            title=str(aweme.get("desc") or "").strip(),
            url=f"https://www.douyin.com/video/{video_id}",
            subtitle=subtitle,
            thumbnail=cover,
            author=author,
            duration=duration,
            play_count=play_count,
        )

    @staticmethod
    def _safe_int(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _format_duration(cls, value: Any) -> str:
        seconds = max(0, cls._safe_int(value) // 1000)
        minutes, remainder = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{remainder:02d}"
        return f"{minutes}:{remainder:02d}"

    @staticmethod
    def _format_count(count: int) -> str:
        if count <= 0:
            return ""
        if count >= 10000:
            return f"{count / 10000:.1f}万播放"
        if count >= 1000:
            return f"{count / 1000:.1f}k播放"
        return f"{count}播放"
