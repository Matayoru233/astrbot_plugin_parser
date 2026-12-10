"""Verify Tieba's QR poll states and credential handling with mock responses."""

import json

import httpx
import pytest

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
)
from data.plugins.astrbot_plugin_parser.core.parsers.tieba.login import (
    TiebaLoginProvider,
)


def jsonp_response(request: httpx.Request, payload: dict, **kwargs) -> httpx.Response:
    callback = request.url.params["callback"]
    return httpx.Response(
        200,
        request=request,
        text=f"{callback}({json.dumps(payload, ensure_ascii=False)});",
        **kwargs,
    )


def qr_handler(poll_payload: dict, *, confirm_response=None, auth_response=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/api/getqrcode":
            assert request.url.params["tpl"] == "tb"
            assert len(request.url.params["gid"]) == 35
            return jsonp_response(
                request,
                {
                    "errno": 0,
                    "sign": "one-time-sign",
                    "imgurl": "/v2/api/qrcode?sign=one-time-sign",
                },
                headers=[
                    (
                        "Set-Cookie",
                        "BAIDUID=device-secret; Domain=.baidu.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "BIDUPSID=browser-secret; Domain=.baidu.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "PSTM=login-time; Domain=.baidu.com; Path=/",
                    ),
                ],
            )
        if request.url.path == "/v2/api/qrcode":
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Type": "image/png"},
                content=b"\x89PNG\r\n\x1a\nqr-image",
            )
        if request.url.path == "/channel/unicast":
            assert request.url.params["channel_id"] == "one-time-sign"
            return jsonp_response(request, poll_payload)
        if request.url.path == "/v3/login/main/qrbdusslogin":
            assert request.url.params["bduss"] == "one-time-login-token"
            if confirm_response is not None:
                return confirm_response(request)
            return httpx.Response(
                200,
                request=request,
                headers=[
                    (
                        "Set-Cookie",
                        "BDUSS=session-secret; Domain=.baidu.com; Path=/; HttpOnly",
                    ),
                    (
                        "Set-Cookie",
                        "STOKEN=csrf-secret; Domain=passport.baidu.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "UNEXPECTED=ignored; Domain=.baidu.com; Path=/",
                    ),
                ],
            )
        if request.url.path == "/v3/login/api/auth/":
            assert request.url.params["tpl"] == "tb"
            assert request.url.params["jump"] == ""
            assert request.url.params["return_type"] == "3"
            assert request.url.params["u"] == ("https://tieba.baidu.com/index.html")
            if auth_response is not None:
                return auth_response(request)
            return httpx.Response(
                302,
                request=request,
                headers={
                    "Location": (
                        "https://tieba.baidu.com/index.html"
                        "?errmsg=Auth+Login+Success&errno=0&stoken=one-time"
                    )
                },
            )
        if request.url.host == "tieba.baidu.com" and request.url.path == "/index.html":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    (
                        "Set-Cookie",
                        "STOKEN=tieba-secret; Domain=.baidu.com; Path=/",
                    ),
                    (
                        "Set-Cookie",
                        "TIEBA_SID=tieba-session; Domain=.tieba.baidu.com; Path=/",
                    ),
                ],
            )
        return httpx.Response(404, request=request)

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("poll_payload", "expected_state"),
    [
        ({"errno": 1}, LoginPollState.WAITING),
        (
            {"errno": 0, "channel_v": json.dumps({"status": 1})},
            LoginPollState.SCANNED,
        ),
        ({"errno": 2}, LoginPollState.EXPIRED),
        (
            {"errno": 0, "channel_v": json.dumps({"status": 2})},
            LoginPollState.EXPIRED,
        ),
    ],
)
async def test_tieba_qr_login_maps_poll_states(
    make_parser_config, poll_payload, expected_state
):
    handler = qr_handler(poll_payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TiebaLoginProvider(make_parser_config("tieba"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == expected_state


@pytest.mark.asyncio
async def test_tieba_qr_login_saves_only_expected_domain_cookies(make_parser_config):
    handler = qr_handler(
        {
            "errno": 0,
            "channel_v": json.dumps({"status": 0, "v": "one-time-login-token"}),
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("BDUSS", "foreign-secret", domain="example.com")
        provider = TiebaLoginProvider(make_parser_config("tieba"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == (
        "BAIDUID=device-secret; BIDUPSID=browser-secret; PSTM=login-time; "
        "BDUSS=session-secret; STOKEN=tieba-secret; TIEBA_SID=tieba-session"
    )
    assert "foreign-secret" not in result.cookie_header
    assert "UNEXPECTED" not in result.cookie_header
    assert "csrf-secret" not in result.cookie_header


@pytest.mark.asyncio
async def test_tieba_qr_login_rejects_untrusted_success_redirect(make_parser_config):
    def redirect_response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            request=request,
            headers={"Location": "https://example.com/login"},
        )

    handler = qr_handler(
        {
            "errno": 0,
            "channel_v": json.dumps({"status": 0, "v": "one-time-login-token"}),
        },
        confirm_response=redirect_response,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TiebaLoginProvider(make_parser_config("tieba"), client=client)
        challenge = await provider.create_qr_challenge()
        with pytest.raises(PlatformLoginError, match="无效的登录确认"):
            await provider.poll_qr_status(challenge.session_key)
