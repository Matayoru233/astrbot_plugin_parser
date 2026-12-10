"""Verify the QR protocols and their credential boundaries with mocked HTTP responses."""

import json
from contextlib import aclosing
from io import BytesIO
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformBrowserCookieRequired,
    PlatformLoginError,
    PlatformVerificationRequired,
    QRLoginChallenge,
    QRLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import QRLogin
from data.plugins.astrbot_plugin_parser.core.models import LoginStatus, Platform
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.login import (
    DouyinLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.parsers.shipinhao import ShipinhaoParser
from data.plugins.astrbot_plugin_parser.core.parsers.shipinhao.login import (
    YuanbaoLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.parsers.weibo import WeiBoParser
from data.plugins.astrbot_plugin_parser.core.parsers.weibo.login import (
    WeiboLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu import (
    XiaohongshuParser,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu.login import (
    XhshowRequestSigner,
    XiaohongshuLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import ZhihuParser
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu.login import (
    ZhihuLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.parametrize(
    "parser_type",
    [DouyinParser, XiaohongshuParser, WeiBoParser, ZhihuParser, ShipinhaoParser],
)
def test_parser_exposes_qr_login(make_parser, parser_type):
    parser = make_parser(parser_type)
    assert parser.login_flow is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "verification", "browser-cookie", "cancel"]
)
async def test_qr_login_converts_images_and_closes_provider(
    make_parser_config, outcome
):
    close = AsyncMock()
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="JPEG")

    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"

        async def create_qr_challenge(self):
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            assert session_key == "challenge"
            if outcome == "verification":
                raise PlatformVerificationRequired("verification")
            if outcome == "browser-cookie":
                raise PlatformBrowserCookieRequired("browser cookie required")
            return LoginPollResult(LoginPollState.SUCCESS, "z_c0=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

        async def aclose(self):
            await close()
            await super().aclose()

    config = make_parser_config("zhihu", cookies="z_c0=previous")
    parser_service = ParserService(config)
    flow = QRLogin(config, TestProvider)
    parser_service._login_flows["zhihu"] = (Platform("zhihu", "Zhihu"), flow.run)
    async with aclosing(parser_service.login("zhihu")) as events:
        qr = await anext(events)
        assert qr.status is LoginStatus.QR_READY
        qr_code = qr.qr_code
        assert qr_code is not None
        assert qr_code.startswith(b"\x89PNG\r\n\x1a\n")
        if outcome != "cancel":
            result = await anext(events)
            expected = {
                "success": LoginStatus.SUCCESS,
                "verification": LoginStatus.VERIFICATION_REQUIRED,
                "browser-cookie": LoginStatus.BROWSER_COOKIE_REQUIRED,
            }[outcome]
            assert result.status is expected
    close.assert_awaited_once()
    assert config.get_cookies("zhihu") == (
        "z_c0=new" if outcome == "success" else "z_c0=previous"
    )


@pytest.mark.asyncio
async def test_douyin_qr_login_creates_challenge_from_trusted_image_url(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "sso.douyin.com":
            assert request.url.params["need_logo"] == "true"
            assert request.url.params["device_platform"] == "web_app"
            assert request.headers["Origin"] == "https://www.douyin.com"
            assert "application/json" in request.headers["Accept"]
            assert "ttwid=configured-device" in request.headers["Cookie"]
            assert "sessionid" not in request.headers["Cookie"]
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "qrcode": "https://p3-passport.byteimg.com/login.jpg",
                        "token": "one-time-token",
                    }
                },
            )
        assert "Cookie" not in request.headers
        return httpx.Response(
            200,
            request=request,
            headers={"Content-Type": "image/jpeg"},
            content=b"\xff\xd8\xff\xd9",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config(
                "douyin", cookies="ttwid=configured-device; sessionid=must-not-reuse"
            ),
            client=client,
        )
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == "one-time-token"
    assert challenge.image_bytes == b"\xff\xd8\xff\xd9"
    assert challenge.expires_in_seconds == 180


@pytest.mark.asyncio
async def test_douyin_qr_login_collects_only_expected_domain_cookies(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/check_qrconnect/":
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "status": "3",
                        "redirect_url": (
                            "https://sso.douyin.com/login/complete?ticket=hidden"
                        ),
                    }
                },
            )
        if request.url.host == "sso.douyin.com":
            return httpx.Response(
                302,
                request=request,
                headers=[
                    ("Location", "https://www.douyin.com/"),
                    (
                        "Set-Cookie",
                        "sessionid=session-secret; Domain=.douyin.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "ttwid=device-session; Domain=.douyin.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "not_needed=ignore-me; Domain=.douyin.com; Path=/",
                    ),
                ],
            )
        return httpx.Response(200, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("foreign", "must-not-save", domain="example.com")
        provider = DouyinLoginProvider(make_parser_config("douyin"), client=client)
        result = await provider.poll_qr_status("one-time-token")

    assert result.state == LoginPollState.SUCCESS
    assert "sessionid=session-secret" in result.cookie_header
    assert "ttwid=device-session" in result.cookie_header
    assert "not_needed" not in result.cookie_header
    assert "foreign" not in result.cookie_header


@pytest.mark.asyncio
async def test_douyin_qr_login_rejects_untrusted_qr_url_without_leaking_token(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {
                    "qrcode": "https://example.com/steal-login.jpg",
                    "token": "secret-one-time-token",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(PlatformLoginError, match="无效的二维码") as exc_info:
            await provider.create_qr_challenge()

    assert "secret-one-time-token" not in str(exc_info.value)
    assert "example.com" not in str(exc_info.value)


class FakeSigner:
    def __init__(self):
        self.calls = []

    def sign(self, method, uri, a1_value, payload):
        self.calls.append((method, uri, a1_value, dict(payload)))
        return {"X-S": "signed-value", "X-T": "1234567890"}


def set_a1_cookie(client: httpx.AsyncClient) -> None:
    client.cookies.set("a1", "official-anonymous-cookie", domain=".xiaohongshu.com")


def qr_create_response(**overrides) -> dict:
    data = {
        "url": "https://www.xiaohongshu.com/mobile/login/qr",
        "qr_id": "qr-id",
        "code": "one-time-code",
        "expire": 60,
        **overrides,
    }
    return {"code": 0, "data": data}


def test_redbook_xhshow_signer_uses_synchronized_timestamp(monkeypatch):
    monkeypatch.setattr(
        "data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu.login.time.time",
        lambda: 1_700_000_000.123,
    )

    headers = XhshowRequestSigner().sign(
        "POST",
        XiaohongshuLoginProvider.QR_CREATE_URI,
        "official-anonymous-cookie",
        {"qr_type": 1},
    )

    assert headers["X-S"].startswith("XYW_")
    assert headers["X-T"] == "1700000000123"


@pytest.mark.asyncio
async def test_redbook_qr_success_saves_only_whitelisted_platform_cookies(
    make_parser_config,
):
    responses = [
        httpx.Response(200, json=qr_create_response()),
        httpx.Response(
            200,
            headers=[
                (
                    "Set-Cookie",
                    "web_session=session-secret; Domain=.xiaohongshu.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "gid=must-not-save; Domain=.xiaohongshu.com; Path=/",
                ),
            ],
            json={"code": 0, "data": {"code_status": 2}},
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        response = responses.pop(0)
        response.request = request
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        set_a1_cookie(client)
        client.cookies.set(
            "web_session",
            "foreign-secret",
            domain="example.com",
        )
        client.cookies.set("a1", "foreign-a1", domain="example.com")
        client.cookies.set(
            "web_session",
            "invalid;session",
            domain="invalid.xiaohongshu.com",
        )
        client.cookies.set(
            "a1",
            "invalid;a1",
            domain="invalid.xiaohongshu.com",
        )
        provider = XiaohongshuLoginProvider(
            make_parser_config("xiaohongshu"), client=client, signer=FakeSigner()
        )
        challenge = await provider.create_qr_challenge()

        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == (
        "a1=official-anonymous-cookie; web_session=session-secret"
    )
    assert "gid" not in result.cookie_header
    assert "foreign-secret" not in result.cookie_header
    assert "foreign-a1" not in result.cookie_header
    assert "invalid" not in result.cookie_header


def jsonp_response(request: httpx.Request, payload: dict) -> httpx.Response:
    callback = request.url.params["callback"]
    body = f"window.{callback} && {callback}({json.dumps(payload)});"
    return httpx.Response(
        200,
        request=request,
        text=body,
        headers={"Content-Type": "application/javascript"},
    )


@pytest.mark.asyncio
async def test_weibo_qr_login_completes_sso_and_keeps_only_minimal_cookie(
    make_parser_config,
):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/sso/qrcode/image":
            return jsonp_response(
                request,
                {
                    "retcode": 20000000,
                    "data": {
                        "qrid": "one-time-qrid",
                        "image": "//v2.qr.weibo.cn/inf/gen?token=qr-secret",
                    },
                },
            )
        if request.url.host == "v2.qr.weibo.cn":
            assert "cookie" not in request.headers
            return httpx.Response(
                200,
                request=request,
                content=b"\x89PNG\r\n\x1a\nqr-image",
                headers={"Content-Type": "image/png"},
            )
        if request.url.path == "/sso/qrcode/check":
            assert request.url.params["qrid"] == "one-time-qrid"
            return jsonp_response(
                request,
                {
                    "retcode": 20000000,
                    "data": {"alt": "ALT%2Fone.time-secret=="},
                },
            )
        if request.url.path == "/sso/login.php":
            assert request.url.params["entry"] == "qrcodesso"
            assert request.url.params["alt"] == "ALT%2Fone.time-secret=="
            return jsonp_response(
                request,
                {
                    "retcode": "0",
                    "crossDomainUrlList": [
                        "https://passport.weibo.com/sso/crossdomain"
                        "?ticket=ticket-secret"
                    ],
                },
            )
        assert request.url.host == "passport.weibo.com"
        assert request.url.params["action"] == "login"
        return httpx.Response(
            200,
            request=request,
            headers=[
                (
                    "Set-Cookie",
                    "SUB=session-secret; Domain=.weibo.com; Path=/; Secure",
                ),
                (
                    "Set-Cookie",
                    "SUBP=profile-secret; Domain=.weibo.com; Path=/; Secure",
                ),
                (
                    "Set-Cookie",
                    "WBPSESS=page-secret; Domain=.weibo.com; Path=/; Secure",
                ),
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("SUB", "foreign-secret", domain="example.com")
        provider = WeiboLoginProvider(make_parser_config("weibo"), client=client)

        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert challenge.session_key == "one-time-qrid"
    assert challenge.image_bytes.startswith(b"\x89PNG")
    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == "SUB=session-secret"
    assert all(request.url.scheme == "https" for request in requests)


def bootstrap_response(
    request: httpx.Request,
    *,
    browser_id: str = "official-browser-id",
) -> httpx.Response | None:
    """Imitate Zhihu issuing a browser identifier."""
    if request.method != "GET" or request.url.path != "/signin":
        return None
    return httpx.Response(
        200,
        request=request,
        headers={"x-du-bid": browser_id},
        text="<html>signin</html>",
    )


@pytest.mark.asyncio
async def test_zhihu_qr_login_creates_challenge_from_trusted_url(make_parser_config):
    requested_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        bootstrap = bootstrap_response(request)
        if bootstrap is not None:
            return bootstrap
        assert request.method == "POST"
        assert request.url.path == "/api/v3/account/api/login/qrcode"
        assert request.headers["x-du-bid"] == "official-browser-id"
        return httpx.Response(
            200,
            request=request,
            json={
                "token": "one-time-token",
                "link": "https://www.zhihu.com/account/scan/login",
                "expiresAt": 180,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == "one-time-token"
    assert challenge.image_bytes.startswith(b"\x89PNG")
    assert challenge.expires_in_seconds == 180
    assert requested_paths == [
        "/signin",
        "/api/v3/account/api/login/qrcode",
    ]


@pytest.mark.asyncio
async def test_zhihu_qr_login_uses_configured_browser_identifier(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-du-bid"] == "browser-id"
        assert "Cookie" not in request.headers
        if request.method == "GET":
            return httpx.Response(200, json={"status": 1})
        return httpx.Response(
            200,
            json={
                "token": "qr-token",
                "link": "https://www.zhihu.com/account/scan/login",
            },
        )

    config = make_parser_config("zhihu", cookies="x-du-bid=browser-id; z_c0=old")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(config, client=client)
        challenge = await provider.create_qr_challenge()
        assert (
            await provider.poll_qr_status(challenge.session_key)
        ).state == LoginPollState.SCANNED


@pytest.mark.asyncio
async def test_zhihu_qr_login_collects_only_expected_domain_cookies(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/one-time-token/scan_info")
        return httpx.Response(
            200,
            request=request,
            headers=[
                (
                    "Set-Cookie",
                    "z_c0=session-secret; Domain=.zhihu.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "d_c0=device-secret; Domain=.zhihu.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "_xsrf=not-needed; Domain=.zhihu.com; Path=/",
                ),
            ],
            json={"accessToken": "must-not-save"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("z_c0", "foreign-secret", domain="example.com")
        client.cookies.set("foreign", "must-not-save", domain="example.com")
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        result = await provider.poll_qr_status("one-time-token")

    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == "z_c0=session-secret; d_c0=device-secret"
    assert "_xsrf" not in result.cookie_header
    assert "foreign" not in result.cookie_header
    assert "must-not-save" not in result.cookie_header


QR_UUID = "021cBO5n3Vya000m"


QR_IMAGE_URL = f"https://open.weixin.qq.com/connect/qrcode/{QR_UUID}"


QR_IMAGE = b"\x89PNG\r\n\x1a\nmock-png"


def qr_page_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.host != "open.weixin.qq.com":
        return None
    if request.url.path == "/connect/qrconnect":
        return httpx.Response(
            200,
            request=request,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text=(
                '<html><img class="js_qrcode_img web_qrcode_img" '
                f'src="/connect/qrcode/{QR_UUID}"></html>'
            ),
        )
    if request.url.path == f"/connect/qrcode/{QR_UUID}":
        return httpx.Response(
            200,
            request=request,
            headers={"Content-Type": "image/png"},
            content=QR_IMAGE,
        )
    return None


def poll_response(request: httpx.Request, status: int, code: str = ""):
    return httpx.Response(
        200,
        request=request,
        headers={"Content-Type": "application/javascript"},
        content=(f"window.wx_errcode={status};window.wx_code='{code}';").encode(),
    )


@pytest.mark.asyncio
async def test_wechat_qr_login_exchanges_code_for_minimum_yuanbao_credentials(
    make_parser_config,
):
    requested_hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        response = qr_page_response(request)
        if response is not None:
            return response
        if request.url.host == "long.open.weixin.qq.com":
            assert "Cookie" not in request.headers
            return poll_response(request, 405, "wechat-auth-code")
        assert request.url.host == "yuanbao.tencent.com"
        assert request.url.path == "/api/joint/login"
        assert request.method == "POST"
        assert not request.url.query
        assert request.headers["Origin"] == "https://yuanbao.tencent.com"
        assert request.headers["X-Source"] == "web"
        assert json.loads(request.content) == {
            "type": "wx",
            "jsCode": "wechat-auth-code",
            "appid": "wx12b75947931a04ec",
            "apiFeature": "team",
        }
        return httpx.Response(
            200,
            request=request,
            json={
                "code": 0,
                "data": {
                    "userId": "user-secret",
                    "token": "token-secret",
                    "ignored": "must-not-save",
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = YuanbaoLoginProvider(make_parser_config("shipinhao"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert requested_hosts == [
        "open.weixin.qq.com",
        "open.weixin.qq.com",
        "long.open.weixin.qq.com",
        "yuanbao.tencent.com",
    ]
    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == "yb_user_id=user-secret; yb_token=token-secret"
    assert "ignored" not in result.cookie_header
