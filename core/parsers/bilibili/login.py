import asyncio
import io
from collections.abc import AsyncGenerator
from contextlib import aclosing

from aiohttp import ClientSession
from bilibili_api import Credential, ResponseCodeException, user
from qrcode import QRCode
from qrcode.constants import ERROR_CORRECT_M

from astrbot.api import logger

from ...config import PluginConfig
from ...models import LoginEvent, LoginStatus
from ...models.login import LoginCredential
from .common import WEB_BASE_URL

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"

# 轮询接口返回的状态码
QR_STATUS_SUCCESS = 0
QR_STATUS_SCAN = 86101
QR_STATUS_CONFIRM = 86090
QR_STATUS_EXPIRED = 86038

QR_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"{WEB_BASE_URL}/",
}

CREDENTIAL_KEYS = ("SESSDATA", "bili_jct", "DedeUserID")
CONFIG_COOKIE_KEYS = (*CREDENTIAL_KEYS, "buvid3", "buvid4", "ac_time_value")


def parse_qr_login_cookies(
    payload: dict, set_cookie_headers: list[str] | None = None
) -> dict[str, str]:
    """从扫码成功的轮询响应中提取登录 Cookies

    旧接口把 Cookies 拼在 `url` 查询参数里, 新接口改为通过 `Set-Cookie` 响应头下发,
    两种格式都解析。
    """
    cookies: dict[str, str] = {}

    # 1) url 查询参数: 部分返回以 `&amp;` 拼接, 参数名会残留 `amp;` 前缀
    query = (payload.get("url") or "").partition("?")[2]
    for chunk in query.split("&"):
        name, _, value = chunk.partition("=")
        name = name.strip().removeprefix("amp;")
        if name in CREDENTIAL_KEYS and value:
            cookies.setdefault(name, value.strip())

    # 2) Set-Cookie 响应头
    for header in set_cookie_headers or []:
        name, _, value = header.partition("=")
        name = name.strip()
        if name in CREDENTIAL_KEYS and value:
            cookies.setdefault(name, value.split(";")[0].strip())

    return cookies


class BilibiliLogin:
    """Run Bilibili QR login and refresh the configured SDK credentials."""

    def __init__(self, config: PluginConfig):
        self.config = config
        self.proxy = config.network.proxy if config.parser.bilibili.use_proxy else None
        self._refresh_lock = asyncio.Lock()
        self._checked_cookies = ""
        self._next_refresh_check = 0.0

    async def run(self) -> AsyncGenerator[LoginEvent | LoginCredential, None]:
        """Generate a QR code and poll Bilibili for account confirmation.

        Yields:
            QR login progress or the confirmed cookie text.
        """
        try:
            qr_code, qr_key = await self.login_with_qrcode()
            yield LoginEvent(LoginStatus.QR_READY, qr_code=qr_code)
            async with aclosing(self.check_qr_state(qr_key)) as updates:
                async for update in updates:
                    yield update
        except Exception as exc:
            logger.warning("Bilibili QR login failed (%s)", type(exc).__name__)
            yield LoginEvent(LoginStatus.FAILED)

    async def login_with_qrcode(self) -> tuple[bytes, str]:
        """Request a challenge and render its QR code.

        Returns:
            The PNG image and the corresponding challenge key.

        Raises:
            ValueError: Bilibili did not return a complete challenge.
        """
        async with ClientSession(headers=QR_HEADERS) as session:
            async with session.get(
                QR_GENERATE_URL, timeout=15, proxy=self.proxy
            ) as response:
                payload = (await response.json() or {}).get("data") or {}

        url = payload.get("url")
        qr_key = payload.get("qrcode_key")
        if not url or not qr_key:
            raise ValueError("Bilibili did not return a QR URL and key")

        qr = QRCode(error_correction=ERROR_CORRECT_M, box_size=10, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        buffer = io.BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buffer)
        return buffer.getvalue(), qr_key

    async def check_qr_state(
        self, qr_key: str
    ) -> AsyncGenerator[LoginEvent | LoginCredential, None]:
        """Poll for the scan result and extract the issued credentials.

        Args:
            qr_key: Challenge issued by Bilibili.

        Yields:
            QR login progress or the confirmed cookie text.
        """
        scan_tip_pending = True

        async with ClientSession(headers=QR_HEADERS) as session:
            for _ in range(30):
                async with session.get(
                    QR_POLL_URL,
                    params={"qrcode_key": qr_key},
                    timeout=15,
                    proxy=self.proxy,
                ) as response:
                    payload = (await response.json() or {}).get("data") or {}
                status = payload.get("code")

                if status == QR_STATUS_SUCCESS:
                    cookies = parse_qr_login_cookies(
                        payload, response.headers.getall("Set-Cookie", [])
                    )
                    if not cookies.get("SESSDATA"):
                        logger.warning("Bilibili QR login did not return SESSDATA")
                        yield LoginEvent(LoginStatus.FAILED)
                        return
                    if refresh_token := payload.get("refresh_token"):
                        cookies["ac_time_value"] = refresh_token
                    yield LoginCredential(
                        "; ".join(f"{name}={value}" for name, value in cookies.items())
                    )
                    return

                if status == QR_STATUS_CONFIRM:
                    if scan_tip_pending:
                        yield LoginEvent(LoginStatus.SCANNED)
                        scan_tip_pending = False
                elif status == QR_STATUS_EXPIRED:
                    yield LoginEvent(LoginStatus.EXPIRED)
                    return
                await asyncio.sleep(2)

        yield LoginEvent(LoginStatus.TIMEOUT)

    @staticmethod
    def read_cookies(raw: str) -> dict[str, str]:
        """Extract the cookie names Bilibili's SDK expects.

        Args:
            raw: The configured Cookie header and optional refresh token.

        Returns:
            Recognized account and device cookies.
        """
        names = {name.casefold(): name for name in CONFIG_COOKIE_KEYS}
        cookies = {}
        raw = raw.strip()
        if raw[:7].casefold() == "cookie:":
            raw = raw[7:].strip()
        for fragment in raw.split(";"):
            name, separator, value = fragment.partition("=")
            key = names.get(name.strip().casefold())
            if separator and key and value.strip():
                cookies[key] = value.strip()
        return cookies

    @property
    async def credential(self) -> Credential | None:
        """Return current request cookies and check refresh when it is due.

        Returns:
            An SDK credential for requests, or None for guest access.
        """
        raw = self.config.get_cookies("bilibili")
        cookies = self.read_cookies(raw)
        if not cookies.get("SESSDATA"):
            return None
        refresh_token = cookies.pop("ac_time_value", None)
        loop = asyncio.get_running_loop()
        if (
            refresh_token
            and cookies.get("bili_jct")
            and not self._refresh_lock.locked()
            and (
                raw != self._checked_cookies or loop.time() >= self._next_refresh_check
            )
        ):
            async with self._refresh_lock:
                self._checked_cookies = raw
                self._next_refresh_check = loop.time() + 300
                refresh_credential = Credential.from_cookies(
                    {**cookies, "ac_time_value": refresh_token}
                )
                refresh_credential.proxy = self.proxy
                try:
                    if await refresh_credential.check_refresh():
                        await refresh_credential.refresh()
                        updated = "; ".join(
                            f"{name}={value}"
                            for name, value in refresh_credential.get_cookies().items()
                            if value and name in CONFIG_COOKIE_KEYS
                        )
                        if self.config.set_cookies("bilibili", updated, expected=raw):
                            self._checked_cookies = updated
                except Exception as exc:
                    logger.warning(
                        "Bilibili credential refresh failed (%s)", type(exc).__name__
                    )
                current = self.config.get_cookies("bilibili")
                if current != raw:
                    cookies = self.read_cookies(current)
                    cookies.pop("ac_time_value", None)
        return Credential.from_cookies(cookies) if cookies.get("SESSDATA") else None

    async def check(self, raw: str) -> bool | None:
        """Check the configured account against Bilibili's account endpoint.

        Args:
            raw: Configured cookie text.

        Returns:
            Whether the account is signed in, or None if the check failed.
        """
        cookies = self.read_cookies(raw)
        if not cookies.get("SESSDATA"):
            return False
        cookies.pop("ac_time_value", None)
        credential = Credential.from_cookies(cookies)
        credential.proxy = self.proxy
        try:
            account = await user.get_self_info(credential)
        except ResponseCodeException as exc:
            return False if exc.code == -101 else None
        return True if account.get("mid") else None
