"""Read original media details using OneBot or manually configured cookies."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast
from urllib.parse import urlsplit

import json5
from aiohttp import ClientError, ClientSession

from astrbot.api import logger

from ...utils.cookie import CookieJar

if TYPE_CHECKING:
    from aiocqhttp import CQHttp

    from astrbot.api.star import Context


@dataclass(slots=True, frozen=True)
class QZoneAuth:
    """调用 QQ 空间 CGI 所需的登录态。"""

    uin_cookie: str
    uin: str
    p_skey: str
    gtk: int


@dataclass(slots=True)
class QZoneMediaDetail:
    """浮层接口返回的一项媒体详情。"""

    pic_key: str | None = None
    raw_url: str | None = None
    url: str | None = None
    preview_url: str | None = None
    is_video: bool = False
    video_download_url: str | None = None
    video_play_url: str | None = None
    video_cover_url: str | None = None
    video_duration: float = 0.0

    @property
    def best_image_url(self) -> str | None:
        return self.raw_url or self.url or self.preview_url

    @property
    def best_video_url(self) -> str | None:
        return self.video_download_url or self.video_play_url


def qzone_gtk(p_skey: str) -> int:
    """QQ 空间 hash33/g_tk。"""
    value = 5381
    for char in p_skey:
        value += (value << 5) + ord(char)
    return value & 0x7FFFFFFF


def _raw_uin(value: str) -> str:
    value = str(value or "").strip()
    return value[1:] if value.startswith("o") else value


def _first_string(mapping: dict[str, Any] | None, *keys: str) -> str | None:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _parse_cookie_header(value: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in str(value or "").replace("\r", "").replace("\n", "").split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, cookie_value = item.split("=", 1)
        name = name.strip()
        if name:
            result[name] = cookie_value.strip()
    return result


class QZoneApiClient:
    """只读 QQ 空间媒体详情客户端。"""

    BASE_URL: ClassVar[str] = "https://user.qzone.qq.com"
    FLOATVIEW_URL: ClassVar[str] = (
        f"{BASE_URL}/proxy/domain/photo.qzone.qq.com/"
        "fcgi-bin/cgi_floatview_photo_list_v2"
    )
    PICFEED_URL: ClassVar[str] = (
        f"{BASE_URL}/proxy/domain/ic2.qzone.qq.com/cgi-bin/feeds/"
        "feeds2_html_picfeed_qqtab"
    )

    def __init__(
        self,
        session: ClientSession,
        cookie_jar: CookieJar | None,
        *,
        proxy: str | None = None,
    ) -> None:
        self.session = session
        self.cookie_jar = cookie_jar
        self.proxy = proxy
        self._onebot_cookies: dict[str, str] = {}

    async def load_onebot_cookies(
        self, context: Context | None, timeout: float
    ) -> None:
        """Load credentials for this share from a connected OneBot adapter.

        Args:
            context: Plugin context used to find the OneBot adapters.
            timeout: Maximum total time to spend fetching cookies.
        """
        if context is None:
            return
        try:
            async with asyncio.timeout(timeout):
                for platform in context.platform_manager.platform_insts:
                    if platform.meta().name != "aiocqhttp":
                        continue
                    try:
                        client = cast("CQHttp", platform.get_client())
                        payload = await client.get_cookies(domain="user.qzone.qq.com")
                    except Exception as exc:
                        logger.debug(
                            "OneBot get_cookies failed (%s)", type(exc).__name__
                        )
                        continue
                    if not isinstance(payload, dict):
                        continue
                    cookies = _parse_cookie_header(payload.get("cookies") or "")
                    if self._auth_from_cookies(cookies) is not None:
                        self._onebot_cookies = cookies
                        return
        except TimeoutError:
            logger.debug("OneBot get_cookies timed out")

    @staticmethod
    def _auth_from_cookies(cookies: dict[str, str]) -> QZoneAuth | None:
        p_skey = str(cookies.get("p_skey") or "").strip()
        uin_cookie = str(cookies.get("uin") or cookies.get("p_uin") or "").strip()
        uin = _raw_uin(uin_cookie)
        if not uin.isascii() or not uin.isdecimal() or not p_skey:
            return None
        return QZoneAuth(
            uin_cookie=uin_cookie,
            uin=uin,
            p_skey=p_skey,
            gtk=qzone_gtk(p_skey),
        )

    def auth(self) -> QZoneAuth | None:
        return self._auth_from_cookies(self._cookies())

    @property
    def available(self) -> bool:
        return self.auth() is not None

    def _cookies(self) -> dict[str, str]:
        if self._onebot_cookies:
            return self._onebot_cookies
        return (
            self.cookie_jar.get(domain="user.qzone.qq.com")
            if self.cookie_jar is not None
            else {}
        )

    def api_headers(self, referer: str = f"{BASE_URL}/") -> dict[str, str]:
        headers = {
            "Referer": referer,
            "Origin": self.BASE_URL,
            "Accept": "application/json,text/javascript,*/*;q=0.8",
        }
        if cookies := self._cookies():
            headers["Cookie"] = "; ".join(
                f"{key}={value}" for key, value in cookies.items()
            )
        return headers

    def media_headers(self, url: str, referer: str) -> dict[str, str]:
        headers = self.api_headers(referer)
        headers["Accept"] = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
        target = urlsplit(url)
        hostname = target.hostname or ""
        if target.scheme != "https" or not hostname.endswith(
            (
                ".qzone.qq.com",
                ".photo.qq.com",
                ".photo.store.qq.com",
                ".qpic.cn",
                ".gtimg.cn",
            )
        ):
            headers.pop("Cookie", None)
        return headers

    def _update_cookies(self, response: Any, onebot_cookies: dict[str, str]) -> None:
        values = response.headers.getall("Set-Cookie", [])
        if onebot_cookies:
            for value in values:
                name, _, cookie = value.partition(";")[0].partition("=")
                if name.strip() == "qq_photo_key":
                    onebot_cookies["qq_photo_key"] = cookie.strip()
            return
        if self.cookie_jar is None:
            return
        if values:
            self.cookie_jar.update_from_response(list(values))

    @staticmethod
    def _normalize_duration(value: Any) -> float:
        try:
            duration = float(value or 0)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if duration < 0:
            return 0.0
        if duration > 24 * 60 * 60:
            duration /= 1000
        return duration

    @classmethod
    def _detail_from_photo(cls, photo: dict[str, Any]) -> QZoneMediaDetail:
        video_info = photo.get("video_info")
        if not isinstance(video_info, dict):
            video_info = {}

        is_video = bool(photo.get("is_video"))
        return QZoneMediaDetail(
            pic_key=_first_string(photo, "picKey", "pic_key", "lloc", "id"),
            raw_url=_first_string(photo, "raw", "raw_url", "origin", "origin_url"),
            url=_first_string(photo, "url", "big_url", "large_url"),
            preview_url=_first_string(photo, "pre", "preview", "thumb", "thumb_url"),
            is_video=is_video,
            video_download_url=_first_string(
                video_info, "download_url", "downloadUrl", "raw_url"
            ),
            video_play_url=_first_string(video_info, "video_url", "videoUrl", "url"),
            video_cover_url=(
                _first_string(video_info, "cover_url", "cover", "pic_url")
                or _first_string(photo, "pre", "url")
            ),
            video_duration=cls._normalize_duration(
                video_info.get("duration")
                or video_info.get("video_time")
                or photo.get("videotime")
            ),
        )

    @staticmethod
    async def _read_object_response(response: Any) -> dict[str, Any] | None:
        text = await response.text()
        stripped = text.strip()
        if not stripped:
            return None
        try:
            value = json.loads(stripped)
            return value if isinstance(value, dict) else None
        except (json.JSONDecodeError, TypeError):
            try:
                value = json5.loads(stripped)
                return value if isinstance(value, dict) else None
            except (ValueError, TypeError):
                pass

        left = stripped.find("(")
        right = stripped.rfind(")")
        if left >= 0 and right > left:
            inner = stripped[left + 1 : right].strip()
            try:
                value = json.loads(inner)
                return value if isinstance(value, dict) else None
            except (json.JSONDecodeError, TypeError):
                try:
                    value = json5.loads(inner)
                    return value if isinstance(value, dict) else None
                except (ValueError, TypeError):
                    return None
        return None

    @staticmethod
    def _looks_like_auth_failure(
        payload: dict[str, Any] | None, status: int = 200
    ) -> bool:
        if status in {401, 403}:
            return True
        if not isinstance(payload, dict):
            return True
        message = " ".join(
            str(payload.get(key) or "")
            for key in ("message", "msg", "wording", "error", "em")
        ).lower()
        if any(
            token in message
            for token in (
                "login",
                "not logged",
                "skey",
                "p_skey",
                "cookie",
                "登录",
                "未登录",
                "登陆",
                "凭证",
                "鉴权",
            )
        ):
            return True
        try:
            code = int(payload.get("code", payload.get("ret", 0)) or 0)
        except (TypeError, ValueError):
            code = 0
        # QQ 空间 Web CGI 常见“需要登录/登录态失效”返回值。
        return code == -3000

    def _fallback_after_auth_failure(
        self,
        onebot_cookies: dict[str, str],
        payload: dict[str, Any] | None,
        status: int,
    ) -> bool:
        if not onebot_cookies or not self._looks_like_auth_failure(payload, status):
            return False
        self._onebot_cookies = {}
        return self.available

    async def get_photo_feed(
        self,
        *,
        host_uin: str,
        begintime: int = 0,
    ) -> dict[str, Any] | None:
        """读取照片/视频动态流的一页。"""
        host_uin = _raw_uin(host_uin)
        if not host_uin:
            return None

        for attempt in range(2):
            auth = self.auth()
            if auth is None:
                return None
            onebot_cookies = self._onebot_cookies
            params = {
                "g_tk": auth.gtk,
                "t": int(time.time() * 1000),
                "uin": auth.uin,
                "hostUin": host_uin,
                "fuin": host_uin,
                "appid": 4,
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "begintime": max(0, int(begintime or 0)),
            }
            try:
                async with self.session.get(
                    self.PICFEED_URL,
                    params=params,
                    headers=self.api_headers(f"{self.BASE_URL}/{host_uin}/main"),
                    proxy=self.proxy,
                    allow_redirects=False,
                ) as response:
                    self._update_cookies(response, onebot_cookies)
                    status = response.status
                    if status >= 300:
                        payload = None
                    else:
                        payload = await self._read_object_response(response)
            except asyncio.CancelledError:
                raise
            except (ClientError, ValueError, TypeError):
                return None

            if attempt == 0 and self._fallback_after_auth_failure(
                onebot_cookies, payload, status
            ):
                continue
            return payload
        return None

    @staticmethod
    def find_feed(
        payload: dict[str, Any] | None,
        *,
        cell_id: str = "",
        timestamp: int | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        feeds = data.get("feeds") if isinstance(data, dict) else None
        if not isinstance(feeds, list):
            return None

        normalized_cell = str(cell_id or "").strip()
        target_time = int(timestamp or 0)
        if normalized_cell:
            for feed in feeds:
                if not isinstance(feed, dict):
                    continue
                keys = (
                    feed.get("skey"),
                    feed.get("cellid"),
                    feed.get("tid"),
                    feed.get("id"),
                )
                if any(str(value or "") == normalized_cell for value in keys):
                    return feed
        if target_time:
            for feed in feeds:
                if not isinstance(feed, dict):
                    continue
                try:
                    feed_time = int(feed.get("time") or feed.get("abstime") or 0)
                except (TypeError, ValueError):
                    continue
                if feed_time == target_time:
                    return feed
        return None

    async def get_media_detail(
        self,
        *,
        host_uin: str,
        topic_id: str,
        pic_key: str,
    ) -> QZoneMediaDetail | None:
        """通过 floatview 精确读取单个照片/视频详情。"""
        if not host_uin or not topic_id or not pic_key:
            return None

        payload: dict[str, Any] | None = None
        for attempt in range(2):
            auth = self.auth()
            if auth is None:
                return None
            onebot_cookies = self._onebot_cookies
            params = {
                "g_tk": auth.gtk,
                "topicId": topic_id,
                "picKey": pic_key,
                "cmtNum": 0,
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "uin": auth.uin,
                "hostUin": _raw_uin(host_uin),
                "appid": 4,
                "isFirst": 1,
                "postNum": 18,
            }
            try:
                async with self.session.get(
                    self.FLOATVIEW_URL,
                    params=params,
                    headers=self.api_headers(f"{self.BASE_URL}/{_raw_uin(host_uin)}"),
                    proxy=self.proxy,
                    allow_redirects=False,
                ) as response:
                    self._update_cookies(response, onebot_cookies)
                    status = response.status
                    if status >= 300:
                        payload = None
                    else:
                        payload = await self._read_object_response(response)
            except asyncio.CancelledError:
                raise
            except (ClientError, ValueError, TypeError):
                return None

            if attempt == 0 and self._fallback_after_auth_failure(
                onebot_cookies, payload, status
            ):
                continue
            break

        data = payload.get("data") if isinstance(payload, dict) else None
        photos = data.get("photos") if isinstance(data, dict) else None
        if not isinstance(photos, list) or not photos:
            return None

        matched: dict[str, Any] | None = None
        for photo in photos:
            if not isinstance(photo, dict):
                continue
            candidate = _first_string(photo, "picKey", "pic_key", "lloc", "id")
            if candidate == pic_key:
                matched = photo
                break
        if matched is None:
            valid_photos = [p for p in photos if isinstance(p, dict)]
            if len(valid_photos) == 1:
                matched = valid_photos[0]
        return self._detail_from_photo(matched) if matched else None
