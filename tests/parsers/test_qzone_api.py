"""Test QQ Zone API requests and credentials."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientSession

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.parsers.qzone import api as qzone_api
from data.plugins.astrbot_plugin_parser.core.utils.cookie import CookieJar

if TYPE_CHECKING:
    from astrbot.api.star import Context


def test_qzone_gtk_matches_hash33():
    assert qzone_api.qzone_gtk("abc") == 193485963


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "onebot_response", [{"cookies": "uin=o12345"}, RuntimeError("Disconnected")]
)
async def test_onebot_failure_uses_manual_cookie(
    onebot_response, make_parser_config, http_session
):
    config = make_parser_config("qzone", cookies="uin=o12345; p_skey=manual-key")
    jar = CookieJar(config, config.parser.qzone, domain="qzone.qq.com")
    get_cookies = AsyncMock(side_effect=[onebot_response])
    platform = Mock()
    platform.meta.return_value.name = "aiocqhttp"
    platform.get_client.return_value.get_cookies = get_cookies
    context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[platform])
    )
    client = qzone_api.QZoneApiClient(http_session, jar)

    await client.load_onebot_cookies(cast("Context", context), timeout=1)

    get_cookies.assert_awaited_once_with(domain="user.qzone.qq.com")
    auth = client.auth()
    assert auth is not None
    assert auth.p_skey == "manual-key"


def test_manual_cookie_auth_is_supported(
    make_parser_config: Callable[..., PluginConfig], http_session: ClientSession
):
    config = make_parser_config(
        "qzone", cookies="uin=o12345; p_skey=manual-key; skey=s"
    )
    jar = CookieJar(config, config.parser.qzone, domain="qq.com")
    client = qzone_api.QZoneApiClient(http_session, jar)

    auth = client.auth()

    assert auth is not None
    assert auth.uin == "12345"
    assert auth.uin_cookie == "o12345"
    assert auth.p_skey == "manual-key"
    assert auth.gtk == qzone_api.qzone_gtk("manual-key")


def test_auth_failure_detection_handles_qzone_login_failures():
    assert qzone_api.QZoneApiClient._looks_like_auth_failure({"code": -3000})
    assert qzone_api.QZoneApiClient._looks_like_auth_failure({"message": "请先登录"})
    assert qzone_api.QZoneApiClient._looks_like_auth_failure({}, 401)
    assert not qzone_api.QZoneApiClient._looks_like_auth_failure(
        {"code": 0, "data": {}}
    )


@pytest.mark.asyncio
async def test_object_response_supports_json5_callback(
    response: Callable[..., MagicMock],
):
    reply = response(html="callback({code: 0, data: {name: 'ok'}})")
    payload = await qzone_api.QZoneApiClient._read_object_response(reply)

    assert payload == {"code": 0, "data": {"name": "ok"}}


@pytest.mark.asyncio
async def test_api_retries_with_manual_cookie_after_onebot_login_failure(
    http: Mock,
    http_session: ClientSession,
    response: Callable[..., MagicMock],
    make_parser_config: Callable[..., PluginConfig],
):
    http.get.side_effect = [
        response(html='{"code": -3000, "message": "请先登录"}'),
        response(html='{"code": 0, "data": {"feeds": []}}'),
    ]
    config = make_parser_config(
        "qzone", cookies="uin=o456; p_skey=manual-key; skey=manual-session"
    )
    jar = CookieJar(config, config.parser.qzone, domain="qzone.qq.com")
    client = qzone_api.QZoneApiClient(http_session, jar)
    platform = Mock()
    platform.meta.return_value.name = "aiocqhttp"
    get_cookies = AsyncMock(return_value={"cookies": "uin=o123; p_skey=onebot-key"})
    platform.get_client.return_value.get_cookies = get_cookies
    context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[platform])
    )
    await client.load_onebot_cookies(cast("Context", context), timeout=1)

    payload = await client.get_photo_feed(host_uin="123")

    assert payload is not None
    assert payload["code"] == 0
    get_cookies.assert_awaited_once_with(domain="user.qzone.qq.com")
    assert [
        request.kwargs["params"]["g_tk"] for request in http.get.call_args_list
    ] == [
        qzone_api.qzone_gtk("onebot-key"),
        qzone_api.qzone_gtk("manual-key"),
    ]
    assert [
        request.kwargs["headers"]["Cookie"] for request in http.get.call_args_list
    ] == [
        "uin=o123; p_skey=onebot-key",
        "uin=o456; p_skey=manual-key; skey=manual-session",
    ]
