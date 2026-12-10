"""Implement the Xiaohongshu QR login protocol."""

import json
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from ...config import PluginConfig
from ...login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformBrowserCookieRequired,
    PlatformLoginError,
    PlatformUser,
    PlatformVerificationRequired,
    QRLoginChallenge,
    QRLoginProvider,
    read_login_response_body,
)
from ...login.qr import render_login_qr_png
from ...utils.cookie import (
    cookie_header_from_jar,
    is_safe_cookie_value,
    parse_cookie_header,
)
from ...utils.url import (
    host_matches,
    is_trusted_https_url,
)


class RedBookRequestSigner(Protocol):
    """Define the signing operation used by the Xiaohongshu login requests."""

    def sign(
        self,
        method: str,
        uri: str,
        a1_value: str,
        payload: Mapping[str, object],
    ) -> dict[str, str]:
        """Sign a login request with the official browser cookie.

        Args:
            method: HTTP method.
            uri: Platform API path.
            a1_value: Browser cookie issued by the platform.
            payload: Request parameters.

        Returns:
            Signature and timestamp headers.
        """
        ...


class XhshowRequestSigner:
    """Sign Xiaohongshu web requests using their issued browser cookie."""

    def __init__(self) -> None:
        from xhshow import Xhshow

        self._client: Any = Xhshow()

    def sign(
        self,
        method: str,
        uri: str,
        a1_value: str,
        payload: Mapping[str, object],
    ) -> dict[str, str]:
        """Sign a login request with the official browser cookie.

        Args:
            method: HTTP method.
            uri: Platform API path.
            a1_value: Browser cookie issued by the platform.
            payload: Request parameters.

        Returns:
            Signature and timestamp headers.
        """
        timestamp = time.time()
        method = method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError("unsupported signed request method")
        x_s = self._client.sign_xyw(
            method=method,
            uri=uri,
            a1_value=a1_value,
            payload=dict(payload),
            timestamp=timestamp,
        )
        return {
            "X-S": str(x_s),
            "X-T": str(self._client.get_x_t(timestamp)),
        }


@dataclass(frozen=True)
class _QRSession:
    """Store the identifiers needed to poll a Xiaohongshu QR challenge."""

    qr_id: str
    code: str


class XiaohongshuLoginProvider(QRLoginProvider):
    """Sign in to Xiaohongshu with its browser QR flow."""

    name = "xiaohongshu"
    required_cookies = ("a1", "web_session")
    display_name = "小红书"
    BOOTSTRAP_URL = "https://www.xiaohongshu.com/explore"
    API_ORIGIN = "https://edith.xiaohongshu.com"
    QR_CREATE_URI = "/api/sns/web/v1/login/qrcode/create"
    QR_STATUS_URI = "/api/sns/web/v1/login/qrcode/status"
    QR_CREATE_URL = f"{API_ORIGIN}{QR_CREATE_URI}"
    QR_STATUS_URL = f"{API_ORIGIN}{QR_STATUS_URI}"
    CURRENT_USER_URI = "/api/sns/web/v1/user/selfinfo"
    CURRENT_USER_URL = f"{API_ORIGIN}{CURRENT_USER_URI}"
    QR_EXPIRES_IN_SECONDS = 60
    MAX_RESPONSE_BYTES = 64 * 1024
    MAX_BOOTSTRAP_PREFIX_BYTES = 64 * 1024
    LOGIN_HOST_SUFFIXES = ("xiaohongshu.com",)
    COOKIE_NAMES = ("a1", "web_session")
    RISK_CODES = frozenset({-13020, -13002, 461, 471})
    RISK_HTTP_STATUS_CODES = frozenset({412, 418, 429, 461, 471})
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
    _PLATFORM_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~=-]{1,512}")

    def __init__(
        self,
        config: PluginConfig,
        *,
        client: httpx.AsyncClient | None = None,
        signer: RedBookRequestSigner | None = None,
    ) -> None:
        super().__init__(
            config,
            client=client,
            follow_redirects=False,
            headers={
                "User-Agent": self.USER_AGENT,
                "Origin": "https://www.xiaohongshu.com",
                "Referer": "https://www.xiaohongshu.com/",
            },
        )
        self._signer = signer or XhshowRequestSigner()
        self._sessions: dict[str, _QRSession] = {}
        configured_cookies = dict(parse_cookie_header(config.get_cookies(self.name)))
        configured_a1 = configured_cookies.get("a1", "")
        if not self._a1_cookie() and self._valid_cookie_value(configured_a1):
            self._client.cookies.set(
                "a1",
                configured_a1,
                domain=".xiaohongshu.com",
                path="/",
            )

    async def create_qr_challenge(self) -> QRLoginChallenge:
        """Create a platform QR challenge.

        Returns:
            The challenge, QR image, and lifetime.
        """
        a1_value = await self._ensure_a1_cookie()
        payload = {"qr_type": 1}
        response = await self._signed_payload(
            "POST",
            self.QR_CREATE_URL,
            self.QR_CREATE_URI,
            a1_value,
            payload,
        )
        data = response.get("data")
        if response.get("code") != 0 or not isinstance(data, dict):
            raise PlatformLoginError("小红书暂时无法创建登录二维码，请稍后重试。")

        login_url = str(data.get("url") or "")
        qr_id = str(data.get("qr_id") or data.get("qrId") or "")
        code = str(data.get("code") or "")
        if (
            len(login_url) > 2048
            or not self._is_trusted_https_url(login_url)
            or self._PLATFORM_TOKEN_PATTERN.fullmatch(qr_id) is None
            or self._PLATFORM_TOKEN_PATTERN.fullmatch(code) is None
        ):
            raise PlatformLoginError("小红书返回了无效的二维码登录信息。")

        session_key = secrets.token_urlsafe(32)
        self._sessions[session_key] = _QRSession(qr_id=qr_id, code=code)
        expires_in = self._expires_in_seconds(data)
        return QRLoginChallenge(
            session_key=session_key,
            image_bytes=render_login_qr_png(login_url),
            expires_in_seconds=expires_in,
        )

    async def poll_qr_status(self, session_key: str) -> LoginPollResult:
        """Poll the current QR challenge.

        Args:
            session_key: The challenge identifier.

        Returns:
            The poll state and any confirmed account credentials.
        """
        session = self._sessions.get(session_key)
        if session is None:
            raise PlatformLoginError("小红书登录会话无效，请重新发起登录。")
        a1_value = self._a1_cookie()
        if not a1_value:
            raise PlatformLoginError("小红书登录会话已失效，请重新发起登录。")

        params = {"qr_id": session.qr_id, "code": session.code}
        response = await self._signed_payload(
            "GET",
            self.QR_STATUS_URL,
            self.QR_STATUS_URI,
            a1_value,
            params,
        )
        data = response.get("data")
        if response.get("code") != 0 or not isinstance(data, dict):
            raise PlatformLoginError("小红书登录状态查询失败，请稍后重试。")

        try:
            status = int(str(data.get("code_status", data.get("codeStatus"))))
        except (TypeError, ValueError):
            status = None
        if status == 0:
            return LoginPollResult(LoginPollState.WAITING)
        if status == 1:
            return LoginPollResult(LoginPollState.SCANNED)
        if status == 3:
            self._sessions.pop(session_key, None)
            return LoginPollResult(LoginPollState.EXPIRED)
        if status == 2:
            self._validate_success_url(data)
            cookie_header = self._cookie_header()
            self._sessions.pop(session_key, None)
            if not cookie_header:
                raise PlatformLoginError("小红书登录成功，但响应中缺少有效登录凭据。")
            return LoginPollResult(LoginPollState.SUCCESS, cookie_header)
        raise PlatformLoginError("小红书返回了无法识别的登录状态，请重新发起登录。")

    async def get_current_user(self, cookie_header: str) -> PlatformUser | None:
        configured = dict(parse_cookie_header(cookie_header))
        for name in self.COOKIE_NAMES:
            value = configured.get(name, "")
            if self._valid_cookie_value(value):
                self._client.cookies.set(
                    name,
                    value,
                    domain=".xiaohongshu.com",
                    path="/",
                )
        a1_value = self._a1_cookie()
        if not a1_value:
            return None
        payload = await self._signed_payload(
            "GET",
            self.CURRENT_USER_URL,
            self.CURRENT_USER_URI,
            a1_value,
            {},
        )
        if payload.get("code") != 0:
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        nested = tuple(
            value
            for value in (data.get("basic_info"), data.get("user"))
            if isinstance(value, dict)
        )
        candidates = (data, *nested)
        user_id = next(
            (
                str(item[key]).strip()
                for item in candidates
                for key in ("user_id", "userId", "id", "red_id", "redId")
                if item.get(key)
            ),
            "",
        )
        display_name = next(
            (
                str(item[key]).strip()
                for item in candidates
                for key in ("nickname", "nick_name", "nickName", "name")
                if item.get(key)
            ),
            "",
        )
        if not user_id and not display_name:
            return None
        return PlatformUser(user_id=user_id, display_name=display_name)

    async def aclose(self) -> None:
        """Discard temporary challenges and close the HTTP client."""
        self._sessions.clear()
        await super().aclose()

    async def _ensure_a1_cookie(self) -> str:
        a1_value = self._a1_cookie()
        if a1_value:
            return a1_value
        try:
            async with self._client.stream(
                "GET",
                self.BOOTSTRAP_URL,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("Location", "")
                    if self._is_verification_url(location):
                        raise self._verification_error()
                    raise PlatformLoginError("小红书登录初始化返回了不安全的重定向。")
                if response.status_code in self.RISK_HTTP_STATUS_CODES:
                    raise self._verification_error()
                response.raise_for_status()
                prefix = bytearray()
                async for chunk in response.aiter_bytes():
                    remaining = self.MAX_BOOTSTRAP_PREFIX_BYTES - len(prefix)
                    if remaining <= 0:
                        break
                    prefix.extend(chunk[:remaining])
                    if len(prefix) >= self.MAX_BOOTSTRAP_PREFIX_BYTES:
                        break
        except PlatformLoginError:
            raise
        except httpx.HTTPError as exc:
            raise PlatformLoginError("小红书登录初始化请求失败，请稍后重试。") from exc
        if self._looks_like_verification_page(bytes(prefix)):
            raise self._verification_error()
        a1_value = self._a1_cookie()
        if not a1_value:
            raise PlatformBrowserCookieRequired(
                "小红书二维码登录需要官网在真实浏览器环境设置的 a1，"
                "请在小红书 Cookies 配置中保留 a1 后重试。"
            )
        return a1_value

    async def _signed_payload(
        self,
        method: str,
        url: str,
        uri: str,
        a1_value: str,
        payload: Mapping[str, object],
    ) -> dict:
        try:
            signed_headers = self._signer.sign(method, uri, a1_value, payload)
            kwargs: dict[str, object] = {
                "headers": signed_headers,
                "follow_redirects": False,
            }
            if method == "POST":
                kwargs["content"] = json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                signed_headers = {
                    **signed_headers,
                    "Content-Type": "application/json;charset=UTF-8",
                }
                kwargs["headers"] = signed_headers
            else:
                kwargs["params"] = payload
            content, content_type = await self._read_limited_response(
                method,
                url,
                **kwargs,
            )
            stripped = content.lstrip()
            if "text/html" in content_type or stripped.startswith(b"<"):
                raise self._verification_error()
            response = json.loads(content)
        except PlatformLoginError:
            raise
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise PlatformLoginError("小红书登录服务请求失败，请稍后重试。") from exc
        if not isinstance(response, dict):
            raise PlatformLoginError("小红书登录服务返回了无效响应。")
        if self._requires_verification(response):
            raise self._verification_error()
        return response

    async def _read_limited_response(
        self,
        method: str,
        url: str,
        **kwargs,
    ) -> tuple[bytes, str]:
        async with self._client.stream(method, url, **kwargs) as response:
            if response.is_redirect:
                if self._is_verification_url(response.headers.get("Location", "")):
                    raise self._verification_error()
                raise PlatformLoginError("小红书登录服务返回了不安全的重定向。")
            if response.status_code in self.RISK_HTTP_STATUS_CODES:
                raise self._verification_error()
            response.raise_for_status()
            content = await read_login_response_body(
                response,
                limit=self.MAX_RESPONSE_BYTES,
                platform=self.display_name,
            )
            return content, response.headers.get("Content-Type", "").lower()

    def _a1_cookie(self) -> str:
        for cookie in self._client.cookies.jar:
            domain = str(cookie.domain or "").lstrip(".").lower()
            if (
                cookie.name == "a1"
                and self._is_trusted_cookie_domain(domain)
                and self._valid_cookie_value(cookie.value)
            ):
                return str(cookie.value)
        return ""

    def _cookie_header(self) -> str:
        """Process the platform login response."""
        return cookie_header_from_jar(
            self._client.cookies.jar,
            self.COOKIE_NAMES,
            domain_allowed=self._is_trusted_cookie_domain,
            required_names=self.COOKIE_NAMES,
        )

    @classmethod
    def _validate_success_url(cls, data: dict) -> None:
        for field_name in ("redirect_url", "redirectUrl", "login_url", "loginUrl"):
            value = data.get(field_name)
            if value and not cls._is_trusted_https_url(str(value)):
                raise PlatformLoginError("小红书返回了无效的登录确认信息。")

    @classmethod
    def _requires_verification(cls, payload: object) -> bool:
        if isinstance(payload, dict):
            raw_code = payload.get("code")
            try:
                if int(str(raw_code)) in cls.RISK_CODES:
                    return True
            except (TypeError, ValueError):
                pass
            for name, value in payload.items():
                normalized_name = str(name).lower()
                if value and any(
                    marker in normalized_name
                    for marker in ("captcha", "verify_ticket", "security_check")
                ):
                    return True
                if cls._requires_verification(value):
                    return True
        elif isinstance(payload, list):
            return any(cls._requires_verification(value) for value in payload)
        elif isinstance(payload, str):
            lowered = payload.lower()
            return any(
                marker in lowered
                for marker in (
                    "captcha",
                    "verify-center",
                    "security-check",
                    "人机验证",
                    "安全验证",
                    "设备验证",
                    "风控",
                )
            )
        return False

    @staticmethod
    def _looks_like_verification_page(content: bytes) -> bool:
        lowered = content.lower()
        return any(
            marker in lowered
            for marker in (
                b"/404/security-check",
                b'id="captcha"',
                b"verify-center-container",
            )
        )

    @classmethod
    def _is_verification_url(cls, url: str) -> bool:
        if not url:
            return False
        try:
            path = urlsplit(url).path.lower()
        except ValueError:
            return False
        return any(
            marker in path for marker in ("/404/security-check", "/captcha", "/verify")
        )

    @classmethod
    def _is_trusted_https_url(cls, url: str) -> bool:
        return is_trusted_https_url(url, cls.LOGIN_HOST_SUFFIXES)

    @classmethod
    def _is_trusted_cookie_domain(cls, domain: str) -> bool:
        return host_matches(domain, cls.LOGIN_HOST_SUFFIXES)

    @staticmethod
    def _valid_cookie_value(value: object) -> bool:
        return is_safe_cookie_value(value)

    @classmethod
    def _expires_in_seconds(cls, data: dict) -> int:
        raw_value = data.get("expire", data.get("expires_in"))
        try:
            value = int(str(raw_value))
        except (TypeError, ValueError):
            return cls.QR_EXPIRES_IN_SECONDS
        return min(max(value, 15), cls.QR_EXPIRES_IN_SECONDS)

    @staticmethod
    def _verification_error() -> PlatformVerificationRequired:
        return PlatformVerificationRequired(
            "小红书登录触发了平台人机、设备验证或风控，"
            "当前私聊流程无法继续，请稍后重试或手工配置 Cookies。"
        )
