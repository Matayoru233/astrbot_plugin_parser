"""Read Douyin story (限时日常) items through the app API.

Douyin's web share page hides 25-hour stories: ``item_list`` stays empty and
``filter_list`` reports ``story_25_filter``. The app endpoint
``/aweme/v1/story/profile/list/`` still returns them, but each request must
carry the mobile signatures (X-Gorgon / X-Argus / X-Ladon) and a logged-in
cookie. The author uid comes from the ``activity_info`` query parameter on the
short-link redirect.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import msgspec
from aiohttp import ClientError, ClientSession

from astrbot.api import logger

from ...exception import ParseException
from ...utils.cookie import CookieJar, parse_cookie_header
from .video import VideoData

MOBILE_API_HOST = "https://aweme.snssdk.com"
MOBILE_API_AID = 1128
MOBILE_API_UA = (
    "com.ss.android.ugc.aweme/380700 (Linux; U; Android 15; zh_CN; "
    "SM-A5560; Build/AP3A.240905.015.A2)"
)
STORY_LIST_PATH = "/aweme/v1/story/profile/list/"
LOGIN_COOKIE_NAMES = ("sessionid", "sessionid_ss")


def parse_share_author_uid(url: str) -> str | None:
    """Read the author uid Douyin attaches to short-link redirects.

    Args:
        url: Redirect target of a ``v.douyin.com`` short link.

    Returns:
        The decimal author uid, or None when the URL carries no valid
        ``activity_info.social_author_id``.
    """
    values = parse_qs(urlparse(url).query).get("activity_info")
    if not values:
        return None
    try:
        info = json.loads(values[0])
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    uid = info.get("social_author_id")
    if isinstance(uid, bool) or not isinstance(uid, (str, int)):
        return None
    uid = str(uid).strip()
    return uid if uid.isascii() and uid.isdigit() else None


@dataclass(frozen=True, slots=True)
class MobileDevice:
    """App device identifiers used in signed requests."""

    device_id: str
    install_id: str
    cdid: str

    @classmethod
    def load(cls, path: Path) -> MobileDevice:
        """Load the device profile, creating and persisting one if missing."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            device = cls(
                device_id=str(data["device_id"]),
                install_id=str(data["install_id"]),
                cdid=str(data["cdid"]),
            )
            if device.device_id and device.install_id and device.cdid:
                return device
        except (OSError, ValueError, KeyError, TypeError):
            pass

        device = cls(
            device_id=str(secrets.randbelow(9 * 10**18) + 10**18),
            install_id=str(secrets.randbelow(9 * 10**18) + 10**18),
            cdid=str(uuid.uuid4()),
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "device_id": device.device_id,
                        "install_id": device.install_id,
                        "cdid": device.cdid,
                    }
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.debug(f"[抖音] 无法保存移动端设备信息，暂用内存设备标识: {exc}")
        return device


class DouyinMobileClient:
    """Fetch story items from Douyin's signed app API."""

    API_HOST = MOBILE_API_HOST
    API_AID = MOBILE_API_AID
    USER_AGENT = MOBILE_API_UA
    STORY_LIST_PATH = STORY_LIST_PATH
    MAX_PAGES = 4

    def __init__(
        self,
        session_provider: Callable[[], ClientSession],
        cookiejar: CookieJar,
        device_path: Path,
    ) -> None:
        self._session_provider = session_provider
        self.cookiejar = cookiejar
        self._device_path = device_path
        self._device: MobileDevice | None = None

    @property
    def session(self) -> ClientSession:
        """Return the parser-owned HTTP session."""
        return self._session_provider()

    @property
    def device(self) -> MobileDevice:
        if self._device is None:
            self._device = MobileDevice.load(self._device_path)
        return self._device

    def _cookie_header(self) -> str:
        return self.cookiejar.cookies_str

    def has_login(self) -> bool:
        """Whether the configured cookies contain a Douyin login session."""
        pairs = parse_cookie_header(self._cookie_header())
        return any(name in LOGIN_COOKIE_NAMES and bool(value) for name, value in pairs)

    def _base_params(self, timestamp: float) -> dict[str, str]:
        device = self.device
        return {
            "os": "android",
            "os_api": "35",
            "os_version": "15",
            "device_platform": "android",
            "device_type": "SM-A5560",
            "device_brand": "samsung",
            "host_abi": "arm64-v8a",
            "resolution": "1080*2400",
            "dpi": "420",
            "language": "zh",
            "region": "CN",
            "sys_region": "CN",
            "locale": "zh_CN",
            "mcc_mnc": "46000",
            "carrier_region": "CN",
            "timezone_name": "Asia/Shanghai",
            "timezone_offset": "28800",
            "ac": "wifi",
            "channel": "channel_aweme",
            "aid": str(self.API_AID),
            "app_name": "aweme",
            "version_code": "380700",
            "version_name": "38.7.0",
            "update_version_code": "380700",
            "device_id": device.device_id,
            "iid": device.install_id,
            "install_id": device.install_id,
            "openudid": hashlib.md5(device.device_id.encode()).hexdigest()[:16],
            "cdid": device.cdid,
            "ssmix": "a",
            "ts": str(int(timestamp)),
            "_rticket": str(int(timestamp * 1000)),
            "app_type": "normal",
        }

    @staticmethod
    def _signer():
        try:
            from .signer import Argus, Ladon, get_xgorgon
        except ImportError as exc:
            raise ParseException(
                "解析抖音限时日常需要 pycryptodome，请先执行 pip install pycryptodome"
            ) from exc
        return Argus, Ladon, get_xgorgon

    def _signed_headers(self, query: str, timestamp: float) -> dict[str, str]:
        Argus, Ladon, get_xgorgon = self._signer()
        cookie = self._cookie_header()
        khronos = int(timestamp)
        return {
            "User-Agent": self.USER_AGENT,
            "Cookie": cookie,
            "X-Gorgon": get_xgorgon(
                params=query, ticket=timestamp, data="", cookie=cookie
            ),
            "X-Khronos": str(khronos),
            "X-Argus": Argus.get_sign(
                queryhash=query, data=None, timestamp=khronos, aid=self.API_AID
            ),
            "X-Ladon": Ladon.encrypt(khronos, "1611921764", self.API_AID),
        }

    async def _signed_get(self, path: str, extra: Mapping[str, str]) -> dict[str, Any]:
        timestamp = time.time()
        params = self._base_params(timestamp)
        params.update(extra)
        query = urlencode(params)
        headers = self._signed_headers(query, timestamp)
        url = f"{self.API_HOST}{path}?{query}"
        logger.debug(f"[抖音] 请求移动端接口: {path}")
        try:
            async with self.session.get(
                url, headers=headers, allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise ParseException(
                        f"抖音移动端接口返回 HTTP {response.status}"
                    )
                payload = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as exc:
            raise ParseException(f"抖音移动端接口请求失败: {exc}") from exc
        if not isinstance(payload, dict):
            raise ParseException("抖音移动端接口返回异常内容")
        return payload

    async def fetch_story_list(self, uid: str, *, offset: int = 0) -> dict[str, Any]:
        """Fetch one page of a user's active stories."""
        payload = await self._signed_get(
            self.STORY_LIST_PATH,
            {
                "to_uid": uid,
                "offset": str(offset),
                "story_ttl": "7",
                "active_data_size": "20",
                "month_data_size": "4",
                "insert_ids": "",
                "delete_ids": "",
            },
        )
        status = payload.get("status_code", 0)
        if status != 0:
            status_msg = str(payload.get("status_msg") or "").strip()
            detail = f"{status} {status_msg}".strip()
            raise ParseException(f"抖音限时日常接口返回 status_code={detail}")
        return payload

    async def find_story(self, uid: str, aweme_id: str) -> VideoData | None:
        """Find one story work in a user's story list.

        Args:
            uid: Author uid from the short-link redirect.
            aweme_id: Work id to locate.

        Returns:
            The normalized work, or None when the user has no such active
            story (expired stories disappear from the list).
        """
        offset = 0
        for _ in range(self.MAX_PAGES):
            payload = await self.fetch_story_list(uid, offset=offset)
            item = _find_aweme(payload, aweme_id)
            if item is not None:
                return _decode_story_item(item)

            active = payload.get("active_data")
            has_more = payload.get("has_more")
            if not isinstance(active, dict):
                break
            if not has_more and not active.get("has_more"):
                break
            next_offset = payload.get("next_offset") or active.get("next_offset")
            try:
                next_offset = int(next_offset or 0)
            except (TypeError, ValueError):
                break
            if next_offset <= offset:
                break
            offset = next_offset
        return None


def _find_aweme(payload: Mapping[str, Any], aweme_id: str) -> dict[str, Any] | None:
    active = payload.get("active_data")
    if isinstance(active, dict):
        item = _find_in_items(active.get("data"), aweme_id)
        if item is not None:
            return item
    month_list = payload.get("month_list")
    if isinstance(month_list, list):
        for month in month_list:
            if isinstance(month, dict):
                item = _find_in_items(month.get("data"), aweme_id)
                if item is not None:
                    return item
    return None


def _find_in_items(items: Any, aweme_id: str) -> dict[str, Any] | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and str(item.get("aweme_id") or "") == aweme_id:
            return item
    return None


def _prefer_viewable_images(item: dict[str, Any]) -> None:
    """Move JPEG/WebP URLs ahead of HEIC so chat clients can render them."""
    images = item.get("images")
    if not isinstance(images, list):
        return
    for image in images:
        if not isinstance(image, dict):
            continue
        urls = image.get("url_list")
        if isinstance(urls, list) and urls:
            image["url_list"] = sorted(
                (url for url in urls if isinstance(url, str) and url),
                key=lambda url: url.split("?", 1)[0].lower().endswith(".heic"),
            )
        video = image.get("video")
        if isinstance(video, dict):
            play_addr = video.get("play_addr")
            url_list = (
                play_addr.get("url_list") if isinstance(play_addr, dict) else None
            )
            if not url_list:
                image.pop("video", None)


def _decode_story_item(item: dict[str, Any]) -> VideoData:
    _prefer_viewable_images(item)
    try:
        return msgspec.convert(item, type=VideoData)
    except (msgspec.DecodeError, TypeError, ValueError) as exc:
        raise ParseException(f"抖音限时日常数据结构异常: {exc}") from exc
