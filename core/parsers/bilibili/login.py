import asyncio
import io
import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from uuid import uuid4

from aiohttp import ClientSession
from bilibili_api import Credential
from qrcode import QRCode
from qrcode.constants import ERROR_CORRECT_M

from astrbot.api import logger

from ...config import PluginConfig
from ...models import LoginEvent, LoginStatus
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
    """哔哩哔哩登录类"""

    def __init__(self, config: PluginConfig):
        self.credential_file = config.data_dir / "cookies" / "bilibili_credential.json"
        self.raw_cookies = config.parser.bilibili.cookies
        self.proxy = config.network.proxy if config.parser.bilibili.use_proxy else None
        self._credential: Credential | None = None
        self._qr_key: str | None = None
        self._login_lock = asyncio.Lock()
        self._credential_lock = asyncio.Lock()

    async def run(self) -> AsyncGenerator[LoginEvent, None]:
        """Run the QR login flow with exclusive access to the shared QR key.

        Yields:
            The QR image and subsequent login status updates.
        """
        async with self._login_lock:
            try:
                qr_code = await self.login_with_qrcode()
                yield LoginEvent(LoginStatus.QR_READY, qr_code=qr_code)
                async with aclosing(self.check_qr_state()) as statuses:
                    async for status in statuses:
                        yield LoginEvent(status)
            except Exception:
                logger.exception("Bilibili QR login failed")
                yield LoginEvent(LoginStatus.FAILED)
            finally:
                self._qr_key = None

    def _save_credential(self):
        """存储哔哩哔哩登录凭证"""
        if self._credential is None:
            return
        if not self._credential.has_sessdata():
            logger.warning("哔哩哔哩凭证缺少 SESSDATA, 跳过保存")
            return

        cookies = {
            name: value
            for name, value in self._credential.get_cookies().items()
            if value
        }
        self.credential_file.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：写到一半崩溃不会留下半个 JSON，把下一次登录也带崩。
        temp_file = self.credential_file.with_name(
            f".{self.credential_file.name}.{uuid4().hex}.tmp"
        )
        temp_file.write_text(
            json.dumps(cookies, ensure_ascii=False), encoding="utf-8"
        )
        temp_file.replace(self.credential_file)

    def _load_credential(self):
        """从文件加载哔哩哔哩登录凭证"""
        if not self.credential_file.exists():
            return

        try:
            cookies = json.loads(self.credential_file.read_text(encoding="utf-8"))
            if not isinstance(cookies, dict):
                raise ValueError("credential file is not a JSON object")
            if "SESSDATA" not in cookies and "sessdata" in cookies:
                cookies["SESSDATA"] = cookies["sessdata"]
            if "DedeUserID" not in cookies and "dedeuserid" in cookies:
                cookies["DedeUserID"] = cookies["dedeuserid"]
            credential = Credential.from_cookies(cookies)
        except Exception as exc:
            # 损坏/半写入的文件不能让整个解析器初始化失败；按未登录处理。
            logger.warning(f"哔哩哔哩凭证文件损坏，已忽略: {exc}")
            return
        if credential.has_sessdata():
            self._credential = credential
        else:
            logger.warning(f"哔哩哔哩凭证文件缺少 SESSDATA: {self.credential_file}")

    async def login_with_qrcode(self) -> bytes:
        """通过二维码登录获取哔哩哔哩登录凭证"""
        async with ClientSession(headers=QR_HEADERS) as session:
            async with session.get(
                QR_GENERATE_URL, timeout=15, proxy=self.proxy
            ) as response:
                payload = (await response.json() or {}).get("data") or {}

        url = payload.get("url")
        qr_key = payload.get("qrcode_key")
        if not url or not qr_key:
            raise ValueError("Bilibili did not return a QR URL and key")

        self._qr_key = qr_key
        qr = QRCode(error_correction=ERROR_CORRECT_M, box_size=10, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        buffer = io.BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buffer)
        return buffer.getvalue()

    async def check_qr_state(self) -> AsyncGenerator[LoginStatus, None]:
        """Poll the platform and save the credential after confirmation.

        Yields:
            The scan confirmation and final login status.
        """
        if not self._qr_key:
            yield LoginStatus.FAILED
            return

        scan_tip_pending = True

        async with ClientSession(headers=QR_HEADERS) as session:
            for _ in range(30):
                async with session.get(
                    QR_POLL_URL,
                    params={"qrcode_key": self._qr_key},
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
                        yield LoginStatus.FAILED
                        return
                    logger.debug(
                        "哔哩哔哩扫码登录: SESSDATA 取自 %s",
                        "url 参数"
                        if "SESSDATA=" in (payload.get("url") or "")
                        else "Set-Cookie 响应头",
                    )
                    self._credential = Credential(
                        sessdata=cookies["SESSDATA"],
                        bili_jct=cookies.get("bili_jct", ""),
                        dedeuserid=cookies.get("DedeUserID", ""),
                        ac_time_value=payload.get("refresh_token") or "",
                    )
                    self._save_credential()
                    yield LoginStatus.SUCCESS
                    return

                if status == QR_STATUS_CONFIRM:
                    if scan_tip_pending:
                        yield LoginStatus.SCANNED
                        scan_tip_pending = False
                elif status == QR_STATUS_EXPIRED:
                    yield LoginStatus.EXPIRED
                    return
                await asyncio.sleep(2)

        yield LoginStatus.TIMEOUT

    def _cookies_to_dict(self, cookies_str: str) -> dict[str, str]:
        """Parse a copied Cookie header, skipping malformed fragments.

        Args:
            cookies_str: Semicolon-separated cookie pairs from the configuration.

        Returns:
            Cookie names and values for credential initialization.
        """
        cookies = {}
        for fragment in cookies_str.split(";"):
            name, separator, value = fragment.partition("=")
            name = name.strip()
            if separator and name:
                cookies[name] = value.strip()
        return cookies

    async def _init_credential(self):
        """初始化哔哩哔哩登录凭证"""
        if not self.raw_cookies:
            self._load_credential()
            return

        credential = Credential.from_cookies(self._cookies_to_dict(self.raw_cookies))
        try:
            ck_valid = await credential.check_valid()
        except Exception:
            # 检查接口偶发异常(如 -101), 按未通过处理, 回退到凭证文件
            ck_valid = False
        if ck_valid:
            logger.info(f"`parser_bili_ck` 有效, 保存到 {self.credential_file}")
            self._credential = credential
            self._save_credential()
        else:
            logger.info(f"`parser_bili_ck` 已过期, 尝试从 {self.credential_file} 加载")
            self._load_credential()

    @property
    async def credential(self) -> Credential | None:
        """哔哩哔哩登录凭证"""
        # 串行化初始化/刷新：并发解析时只让一个任务检查并刷新凭据。
        async with self._credential_lock:
            return await self._resolve_credential()

    async def _resolve_credential(self) -> Credential | None:
        if self._credential is None:
            await self._init_credential()
            return self._credential

        if not self._credential.has_sessdata():
            self._load_credential()
            if self._credential is None or not self._credential.has_sessdata():
                logger.warning("哔哩哔哩凭证缺少 SESSDATA, 请重新登录")
                return None

        try:
            cv_valid = await self._credential.check_valid()
        except Exception:
            # 检查接口偶发异常, 按未通过处理
            cv_valid = False
        if not cv_valid:
            # bilibili-api 的 check_valid 对有效凭证也会间歇性返回 False
            # (接口误报), 同一凭证往往仍可正常解析, 告警放行而非直接拦截
            logger.warning(
                "哔哩哔哩凭证 check_valid 未通过(可能为接口误报, 跳过拦截继续使用)"
            )

        try:
            need_refresh = await self._credential.check_refresh()
        except Exception:
            # check_refresh 对失效/被风控凭证会抛 ResponseCodeException(-101),
            # 异常时跳过刷新检查, 不中断解析
            need_refresh = False
        if need_refresh:
            logger.info("哔哩哔哩凭证需要刷新")
            if self._credential.has_ac_time_value() and self._credential.has_bili_jct():
                try:
                    await self._credential.refresh()
                except Exception as e:
                    logger.warning(f"哔哩哔哩凭证刷新失败, 继续使用当前凭证: {e!r}")
                else:
                    logger.info(f"哔哩哔哩凭证刷新成功, 保存到 {self.credential_file}")
                    self._save_credential()
            else:
                logger.warning(
                    "哔哩哔哩凭证刷新需要包含 `SESSDATA`, `ac_time_value` 项"
                )

        return self._credential
