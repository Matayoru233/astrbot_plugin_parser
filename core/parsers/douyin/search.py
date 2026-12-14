"""Douyin web API access for video search and comments."""

from __future__ import annotations

import asyncio
import json
import secrets
import string
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

from aiohttp import ClientSession

from astrbot.api import logger

from ...exception import ParseException
from ...models import SearchResult
from ...utils.comments import fetch_comment_json
from ...utils.cookie import CookieJar
from .abogus import ABogus


class DouyinSearchClient:
    """Fetch Douyin search results and public comments."""

    SEARCH_API = "https://www.douyin.com/aweme/v1/web/search/item/"
    COMMENTS_API = "https://www.douyin.com/aweme/v1/web/comment/list/"
    MSTOKEN_API = "https://mssdk.bytedance.com/web/common"
    MSTOKEN_SEED = (
        "9cguMjz4GIfQV50B_D49quM-cEyIvWMwWi0gj1bf"
        "-4YprIjt29ZrAxmDb5oIhmzEhwvcmcC4BR_kEZGmXdS1q7Ad3V94izdpXwtxgPPpozVUzQVm7KDrc5H9nfN3pLw="
    )
    MSTOKEN_STR_DATA = (
        "fWOdJTQR3/jwmZqBBsPO6tdNEc1jX7YTwPg0Z8CT+j3HScLFbj2Zm1XQ7/lqgSutntVKLJWaY3Hc/+vc0h+So9N1t6EqiImu5"
        "jKyUa+S4NPy6cNP0x9CUQQgb4+RRihCgsn4QyV8jivEFOsj3N5zFQbzXRyOV+9aG5B5EAnwpn8C70llsWq0zJz1VjN6y2KZiB"
        "ZRyonAHE8feSGpwMDeUTllvq6BG3AQZz7RrORLWNCLEoGzM6bMovYVPRAJipuUML4Hq/568bNb5vqAo0eOFpvTZjQFgbB7f/C"
        "tAYYmnOYlvfrHKBKvb0TX6AjYrw2qmNNEer2ADJosmT5kZeBsogDui8rNiI/OOdX9PVotmcSmHOLRfw1cYXTgwHXr6cJeJveu"
        "ipgwtUj2FNT4YCdZfUGGyRDz5bR5bdBuYiSRteSX12EktobsKPksdhUPGGv99SI1QRVmR0ETdWqnKWOj/7ujFZsNnfCLxNfqx"
        "QYEZEp9/U01CHhWLVrdzlrJ1v+KJH9EA4P1Wo5/2fuBFVdIz2upFqEQ11DJu8LSyD43qpTok+hFG3Moqrr81uPYiyPHnUvTFg"
        "wA/TIE11mTc/pNvYIb8IdbE4UAlsR90eYvPkI+rK9KpYN/l0s9ti9sqTth12VAw8tzCQvhKtxevJRQntU3STeZ3coz9Dg8qkv"
        "aSNFWuBDuyefZBGVSgILFdMy33//l/eTXhQpFrVc9OyxDNsG6cvdFwu7trkAENHU5eQEWkFSXBx9Ml54+fa3LvJBoacfPViyv"
        "zkJworlHcYYTG392L4q6wuMSSpYUconb+0c5mwqnnLP6MvRdm/bBTaY2Q6RfJcCxyLW0xsJMO6fgLUEjAg/dcqGxl6gDjUVRW"
        "bCcG1NAwPCfmYARTuXQYbFc8LO+r6WQTWikO9Q7Cgda78pwH07F8bgJ8zFBbWmyrghilNXENNQkyIzBqOQ1V3w0WXF9+Z3vG3"
        "aBKCjIENqAQM9qnC14WMrQkfCHosGbQyEH0n/5R2AaVTE/ye2oPQBWG1m0Gfcgs/96f6yYrsxbDcSnMvsA+okyd6GfWsdZYTI"
        "K1E97PYHlncFeOjxySjPpfy6wJc4UlArJEBZYmgveo1SZAhmXl3pJY3yJa9CmYImWkhbpwsVkSmG3g11JitJXTGLIfqKXSAhh"
        "+7jg4HTKe+5KNir8xmbBI/DF8O/+diFAlD+BQd3cV0G4mEtCiPEhOvVLKV1pE+fv7nKJh0t38wNVdbs3qHtiQNN7JhY4uWZAo"
        "sMuBXSjpEtoNUndI+o0cjR8XJ8tSFnrAY8XihiRzLMfeisiZxWCvVwIP3kum9MSHXma75cdCQGFBfFRj0jPn1JildrTh2vRgw"
        "G+KeDZ33BJ2VGw9PgRkztZ2l/W5d32jc7H91FftFFhwXil6sA23mr6nNp6CcrO7rOblcm5SzXJ5MA601+WVicC/g3p6A0lAnh"
        "jsm37qP+xGT+cbCFOfjexDYEhnqz0QZm94CCSnilQ9B/HBLhWOddp9GK0SABIk5i3xAH701Xb4HCcgAulvfO5EK0RL2eN4fb+"
        "CccgZQeO1Zzo4qsMHc13UG0saMgBEH8SqYlHz2S0CVHuDY5j1MSV0nsShjM01vIynw6K0T8kmEyNjt1eRGlleJ5lvE8vonJv7"
        "rAeaVRZ06rlYaxrMT6cK3RSHd2liE50Z3ik3xezwWoaY6zBXvCzljyEmqjNFgAPU3gI+N1vi0MsFmwAwFzYqqWdk3jwRoWLp/"
        "/FnawQX0g5T64CnfAe/o2e/8o5/bvz83OsAAwZoR48GZzPu7KCIN9q4GBjyrePNx5Csq2srblifmzSKwF5MP/RLYsk6mEE15j"
        "pCMKOVlHcu0zhJybNP3AKMVllF6pvn+HWvUnLXNkt0A6zsfvjAva/tbLQiiiYi6vtheasIyDz3HpODlI+BCkV6V8lkTt7m8QJ"
        "1IcgTfqjQBummyjYTSwsQji3DdNCnlKYd13ZQa545utqu837FFAzOZQhbnC3bKqeJqO2sE3m7WBUMbRWLflPRqp/PsklN+9jB"
        "PADKxKPl8g6/NZVq8fB1w68D5EJlGExdDhglo4B0aihHhb1u3+zJ2DqkxkPCGBAZ2AcuFIDzD53yS4NssoWb4HJ7YyzPaJro+"
        "tgG9TshWRBtUw8Or3m0OtQtX+rboYn3+GxvD1O8vWInrg5qxnepelRcQzmnor4rHF6ZNhAJZAf18Rjncra00HPJBugY5rD+Ew"
        "nN9+mGQo43b01qBBRYEnxy9JJYuvXxNXxe47/MEPOw6qsxN+dmyIWZSuzkw8K+iBM/anE11yfU4qTFt0veCaVprK6tXaFK0Zh"
        "GXDOYJd70sjIP4UrPhatp8hqIXSJ2cwi70B+TvlDk/o19CA3bH6YxrAAVeag1P9hmNlfJ7NxK3Jp7+Ny1Vd7JHWVF+R6rSJiX"
        "XPfsXi3ZEy0klJAjI51NrDAnzNtgIQf0V8OWeEVv7F8Rsm3/GKnjdNOcDKymi9agZUgtctENWbCXGFnI40NHuVHtBRZeYAYtw"
        "fV7v6U0bP9s7uZGpkp+OETHMv3AyV0MVbZwQvarnjmct4Z3Vma+DvT+Z4VlMVnkC2x2FLt26K3SIMz+KV2XLv5ocEdPFSn1vM"
        "R7zruCWC8XqAG288biHo/soldmb/nlw8o8qlfZj4h296K3hfdFubGIUtqgsrZCrLCkkRC08Cv1ozEX/y6t2YrQepwiNmwDVk5"
        "IufStVvJMj+y2r9TcYLv7UKWXx3P6aySvM2ZHPaZhv+6Z/A/jIMBSvOizn4qG11iK7Oo6JYhxCSMJZsetjsnL4ecSIAufEmoF"
        "lAScWBh6nFArRpVLvkAZ3tej7H2lWFRXIU7x7mdBfGqU82PpM6znKMMZCpEsvHqpkSPSL+Kwz2z1f5wW7BKcKK4kNZ8iveg9V"
        "zY1NNjs91qU8DJpUnGyM04C7KNMpeilEmoOxvyelMQdi85ndOVmigVKmy5JYlODNX744sHpeqmMEK/ux3xY5O406lm7dZlyGP"
        "SMrFWbm4rzqvSEIskP43+9xVP8L84GeHE4RpOHg3qh/shx+/WnT1UhKuKpByHCpLoEo144udpzZswCYSMp58uPrlwdVF31//A"
        "acTRk8dUP3tBlnSQPa1eTpXWFCn7vIiqOTXaRL//YQK+e7ssrgSUnwhuGKJ8aqNDgdsL+haVZnV9g5Qrju643adyNixvYFEp0"
        "uxzOzVkekOMh2FYnFVIL2mJYGpZEXlAIC0zQbb54rSP89j0G7soJ2HcOkD0NmMEWj/7hUdTuMin1lRNde/qmHjwhbhqL8Z9ME"
        "O/YG3iLMgFTgSNQQhyE8AZAAKnehmzjORJfbK+qxyiJ07J843EDduzOoYt9p/YLqyTFmAgpdfK0uYrtAJ47cbl5WWhVXp5/XU"
        "xwWdL7TvQB0Xh6ir1/XBRcsVSDrR7cPE221ThmW1EPzD+SPf2L2gS0WromZqj1PhLgk92YnnR9s7/nLBXZHPKy+fDbJT16Qqa"
        "bFKqAl9G0blyf+R5UGX2kN+iQp4VGXEoH5lXxNNTlgRskzrW7KliQXcac20oimAHUE8Phf+rXXglpmSv4XN3eiwfXwvOaAMVj"
        "MRmRxsKitl5iZnwpcdbsC4jt16g2r/ihlKzLIYju+XZej4dNMlkftEidyNg24IVimJthXY1H15RZ8Hm7mAM/JZrsxiAVI0A49"
        "pWEiUk3cyZcBzq/vVEjHUy4r6IZnKkRvLjqsvqWE95nAGMor+F0GLHWfBCVkuI51EIOknwSB1eTvLgwgRepV4pdy9cdp6iR8T"
        "ZndPVCikflXYVMlMEJ2bJ2c0Swiq57ORJW6vQwnkxtPudpFRc7tNNDzz4LKEznJxAwGi6pBR7/co2IUgRw1ijLFTHWHQJOjgc"
        "7KaduHI0C6a+BJb4Y8IWuIk2u2qCMF1HNKFAUn/J1gTcqtIJcvK5uykpfJFCYc899TmUc8LMKI9nu57m0S44Y2hPPYeW4XSak"
        "Scsg8bJHMkcXk3Tbs9b4eqiD+kHUhTS2BGfsHadR3d5j8lNhBPzA5e+mE=="
    )
    USER_AGENT = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    )
    # Douyin web video search returns unrelated fallback rows when count > 15
    MAX_PAGE_SIZE = 15
    MSTOKEN_TTL_SECONDS = 3600.0
    _MSTOKEN_ALPHABET = string.ascii_letters + string.digits

    def __init__(
        self,
        session_provider: Callable[[], ClientSession],
        cookiejar: CookieJar,
        retry_times: int,
    ) -> None:
        self._session_provider = session_provider
        self.cookiejar = cookiejar
        self.retry_times = max(1, retry_times)
        self._abogus = ABogus(self.USER_AGENT)
        self._cached_ms_token: str = ""
        self._ms_token_expires_at: float = 0.0
        self._search_ids: dict[str, str] = {}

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
        cookie = self.cookiejar.get_cookie_header_for_url(self.SEARCH_API)
        if not cookie:
            logger.warning("Douyin search requires a configured Douyin cookie")
            return []

        cookie_map = self._parse_cookie_map(cookie)
        uifid = cookie_map.get("UIFID") or cookie_map.get("uifid") or ""
        ms_token = await self._resolve_ms_token(cookie_map)
        request_cookie = self._ensure_cookie_value(
            cookie, cookie_map, "msToken", ms_token
        )

        headers = {
            "User-Agent": self.USER_AGENT,
            "Referer": f"https://www.douyin.com/root/search/{quote(keyword)}?type=video",
            "Origin": "https://www.douyin.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cookie": request_cookie,
        }
        if uifid:
            headers["uifid"] = uifid

        page_size = max(1, min(count, self.MAX_PAGE_SIZE))
        params: dict[str, str | int] = {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "search_channel": "aweme_video_web",
            "update_version_code": "170400",
            "pc_client_type": "1",
            "pc_libra_divert": "Mac",
            "support_h265": "1",
            "support_dash": "1",
            "version_code": "170400",
            "version_name": "17.4.0",
            "cookie_enabled": "true",
            "screen_width": "1536",
            "screen_height": "864",
            "browser_language": "zh-CN",
            "browser_platform": "MacIntel",
            "browser_name": "Chrome",
            "browser_version": "136.0.0.0",
            "browser_online": "true",
            "engine_name": "Blink",
            "engine_version": "136.0.0.0",
            "os_name": "Mac OS",
            "os_version": "10.15.7",
            "cpu_core_num": "16",
            "device_memory": "8",
            "platform": "PC",
            "downlink": "10",
            "effective_type": "4g",
            "round_trip_time": "200",
            "pc_search_top_1_params": '{"enable_ai_search_top_1":1}',
            "enable_history": "1",
            "keyword": keyword,
            "search_source": "switch_tab",
            "query_correct_type": "1",
            "is_filter_search": "0",
            "from_group_id": "",
            "disable_rs": "0",
            "offset": str(max(page - 1, 0) * page_size),
            "count": page_size,
            "need_filter_settings": "0",
            "list_type": "single",
        }
        if page > 1 and (search_id := self._search_ids.get(keyword)):
            params["search_id"] = search_id
        if webid := self._extract_webid(cookie):
            params["webid"] = webid
        if uifid:
            params["uifid"] = uifid
        params["msToken"] = ms_token

        for attempt in range(1, self.retry_times + 1):
            try:
                signed_url = self._build_signed_url(params)
                async with self.session.get(
                    signed_url,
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
                    impr_id = str(
                        (data.get("log_pb") or {}).get("impr_id") or ""
                    ).strip()
                    if impr_id:
                        self._remember_search_id(keyword, impr_id)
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

    async def fetch_comments(
        self, work_id: str, *, referer: str, count: int
    ) -> dict[str, Any]:
        """Read the first page of comments for a Douyin work.

        Args:
            work_id: The work's numeric ID.
            referer: Canonical web URL for the work.
            count: Number of comments to request.

        Returns:
            The platform response, or an empty dict if comments are unavailable.
        """
        headers = {
            "User-Agent": self.USER_AGENT,
            "Referer": referer,
            "Origin": "https://www.douyin.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        if cookie := self.cookiejar.get_cookie_header_for_url(self.COMMENTS_API):
            headers["Cookie"] = cookie
        params = {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "aweme_id": work_id,
            "cursor": "0",
            "count": str(count),
            "item_type": "0",
        }
        return await fetch_comment_json(
            self.session,
            self._build_signed_url(params, endpoint=self.COMMENTS_API),
            headers=headers,
        )

    def _build_signed_url(
        self, params: dict[str, str | int], *, endpoint: str = SEARCH_API
    ) -> str:
        query = urlencode(params, doseq=True)
        a_bogus = self._abogus.get_value(query)
        return f"{endpoint}?{query}&a_bogus={quote(a_bogus, safe='')}"

    async def _resolve_ms_token(self, cookie_map: dict[str, str]) -> str:
        if cookie_token := cookie_map.get("msToken", "").strip():
            return cookie_token

        now = time.monotonic()
        if self._cached_ms_token and now < self._ms_token_expires_at:
            return self._cached_ms_token

        fetched = await self._fetch_ms_token()
        if fetched:
            self._cached_ms_token = fetched
            self._ms_token_expires_at = now + self.MSTOKEN_TTL_SECONDS
            return fetched

        return self._generate_fallback_ms_token()

    async def _fetch_ms_token(self) -> str:
        payload = json.dumps(
            {
                "magic": 538969122,
                "version": 1,
                "dataType": 8,
                "strData": self.MSTOKEN_STR_DATA,
                "tspFromClient": int(time.time() * 1000),
                "ulr": 0,
            }
        )
        headers = {
            "User-Agent": self.USER_AGENT,
            "Content-Type": "text/plain;charset=UTF-8",
            "Referer": "https://www.douyin.com/",
        }
        try:
            async with self.session.post(
                self.MSTOKEN_API,
                params={"msToken": self.MSTOKEN_SEED},
                data=payload,
                headers=headers,
            ) as response:
                if resp_headers := getattr(response, "headers", None):
                    getall = getattr(resp_headers, "getall", None)
                    raw_headers = getall("Set-Cookie", []) if callable(getall) else []
                    if isinstance(resp_headers, dict) and "Set-Cookie" in resp_headers:
                        raw_headers = [resp_headers["Set-Cookie"]]
                    if not isinstance(raw_headers, list):
                        raw_headers = []
                    for header in raw_headers:
                        if not isinstance(header, str):
                            continue
                        first_part = header.split(";", 1)[0].strip()
                        name, sep, value = first_part.partition("=")
                        if sep and name == "msToken" and value.strip():
                            return value.strip()
                cookies = getattr(response, "cookies", None)
                if cookies and (morsel := cookies.get("msToken")):
                    raw_value = getattr(morsel, "value", morsel)
                    if isinstance(raw_value, str) and raw_value.strip():
                        return raw_value.strip()
        except Exception as exc:
            logger.debug(
                "Douyin msToken fetch failed, falling back to local token: %s", exc
            )
        return ""

    @classmethod
    def _generate_fallback_ms_token(cls, length: int = 156) -> str:
        return "".join(secrets.choice(cls._MSTOKEN_ALPHABET) for _ in range(length))

    @staticmethod
    def _parse_cookie_map(cookie: str) -> dict[str, str]:
        result: dict[str, str] = {}
        for item in cookie.split(";"):
            name, separator, value = item.strip().partition("=")
            if separator and name:
                result[name] = value
        return result

    @staticmethod
    def _ensure_cookie_value(
        cookie: str, cookie_map: dict[str, str], name: str, value: str
    ) -> str:
        if not value or name in cookie_map:
            return cookie
        suffix = f"{name}={value}"
        return f"{cookie.rstrip('; ')}; {suffix}" if cookie else suffix

    def _remember_search_id(self, keyword: str, search_id: str) -> None:
        if len(self._search_ids) >= 32 and keyword not in self._search_ids:
            oldest_key = next(iter(self._search_ids))
            self._search_ids.pop(oldest_key, None)
        self._search_ids[keyword] = search_id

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

        covers = cls._cover_candidates(video_data)

        return SearchResult(
            platform="douyin",
            item_id=video_id,
            title=str(aweme.get("desc") or "").strip(),
            url=f"https://www.douyin.com/video/{video_id}",
            subtitle=subtitle,
            thumbnail=covers[0] if covers else "",
            thumbnail_fallbacks=covers[1:],
            author=author,
            duration=duration,
            play_count=play_count,
        )

    @staticmethod
    def _cover_candidates(video_data: dict[str, Any]) -> tuple[str, ...]:
        """List cover URLs by use order.

        One cover sits on several CDN nodes. p3-pc-sign returns 403 for many
        links (UA, Referer and Cookie do not help), while p9 returns 200, so p3
        nodes go last and stay as a fallback.
        """
        candidates: list[str] = []
        for key in ("cover", "origin_cover", "dynamic_cover"):
            image = video_data.get(key) or {}
            group: list[str] = []
            for raw in image.get("url_list") or []:
                url = str(raw).strip()
                if not url:
                    continue
                if url.startswith("//"):
                    url = "https:" + url
                if url not in group:
                    group.append(url)
            group.sort(key=lambda url: "//p3-pc-sign." in url)
            for url in group:
                if url not in candidates:
                    candidates.append(url)
        return tuple(candidates[:6])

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
