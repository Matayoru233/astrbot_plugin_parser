import asyncio
from collections.abc import Callable
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.models import (
    LoginEvent,
    LoginStatus,
    Platform,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import login as bili_login
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_configured_cookie_accepts_empty_and_malformed_fragments(
    monkeypatch, make_parser_config: Callable[..., PluginConfig]
):
    login = bili_login.BilibiliLogin(
        make_parser_config(
            "bilibili", cookies="SESSDATA = sample==;; invalid; =ignored; bili_jct=x;"
        )
    )
    monkeypatch.setattr(
        bili_login.Credential, "check_valid", AsyncMock(return_value=True)
    )

    credential = await login.credential

    assert credential is not None
    assert credential.sessdata == "sample=="
    assert credential.bili_jct == "x"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "statuses"),
    [
        (
            [
                {"code": bili_login.QR_STATUS_CONFIRM},
                {"code": bili_login.QR_STATUS_CONFIRM},
                {
                    "code": bili_login.QR_STATUS_SUCCESS,
                    "url": "https://example.com/?SESSDATA=test-session",
                },
            ],
            [LoginStatus.SCANNED, LoginStatus.SUCCESS],
        ),
        ([{"code": bili_login.QR_STATUS_EXPIRED}], [LoginStatus.EXPIRED]),
        ([{"code": bili_login.QR_STATUS_SUCCESS}], [LoginStatus.FAILED]),
        ([{"code": bili_login.QR_STATUS_SCAN}] * 30, [LoginStatus.TIMEOUT]),
    ],
    ids=["success", "expired", "missing-credential", "timeout"],
)
async def test_bilibili_login_reports_structured_statuses(
    monkeypatch, make_parser_config: Callable[..., PluginConfig], responses, statuses
):
    config = make_parser_config("bilibili", cookies="SESSDATA=old-session")
    login = bili_login.BilibiliLogin(config)
    service = ParserService(config)
    service._login_flows["bilibili"] = (Platform("bilibili", "Bilibili"), login.run)
    session = AsyncMock()
    session.__aenter__.return_value = session
    response_managers = []
    for payload in [
        {"url": "https://example.com/qr", "qrcode_key": "test-key"},
        *responses,
    ]:
        response = SimpleNamespace(
            json=AsyncMock(return_value={"data": payload}),
            headers=SimpleNamespace(getall=lambda name, default: []),
        )
        response_manager = AsyncMock()
        response_manager.__aenter__.return_value = response
        response_managers.append(response_manager)
    session.get = Mock(side_effect=response_managers)
    monkeypatch.setattr(bili_login, "ClientSession", lambda **kwargs: session)
    monkeypatch.setattr(bili_login, "asyncio", SimpleNamespace(sleep=AsyncMock()))

    updates = [update async for update in service.login("bilibili")]

    assert [update.status for update in updates] == [LoginStatus.QR_READY, *statuses]
    qr_code = updates[0].qr_code
    assert qr_code is not None
    assert qr_code.startswith(b"\x89PNG\r\n\x1a\n")
    assert all(update.qr_code is None for update in updates[1:])
    save_config = config.save_config
    assert isinstance(save_config, Mock)
    if LoginStatus.SUCCESS in statuses:
        save_config.assert_called_once()
        assert config.get_cookies("bilibili") == "SESSDATA=test-session"
    else:
        save_config.assert_not_called()
        assert config.get_cookies("bilibili") == "SESSDATA=old-session"


@pytest.mark.asyncio
async def test_closing_login_stream_releases_qr_lock(
    monkeypatch, make_parser_config: Callable[..., PluginConfig]
):
    login = bili_login.BilibiliLogin(make_parser_config("bilibili"))
    generate_qr = AsyncMock(side_effect=[(b"first", "key1"), (b"second", "key2")])
    monkeypatch.setattr(login, "login_with_qrcode", generate_qr)

    async with aclosing(login.run()) as first:
        update = await anext(first)
        assert isinstance(update, LoginEvent)
        assert update.qr_code == b"first"

    async with aclosing(login.run()) as second:
        update = await asyncio.wait_for(anext(second), timeout=1)

    assert isinstance(update, LoginEvent)
    assert update.status == LoginStatus.QR_READY
    assert update.qr_code == b"second"


@pytest.mark.asyncio
async def test_refresh_cannot_replace_a_new_login(monkeypatch, make_parser_config):
    config = make_parser_config(
        "bilibili", cookies="SESSDATA=old; bili_jct=csrf; ac_time_value=refresh"
    )
    login = bili_login.BilibiliLogin(config)
    refresh_started = asyncio.Event()
    finish_refresh = asyncio.Event()

    async def refresh(credential):
        assert credential.ac_time_value == "refresh"
        refresh_started.set()
        await finish_refresh.wait()
        credential.sessdata = "refreshed-old-session"

    monkeypatch.setattr(
        bili_login.Credential, "check_refresh", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(bili_login.Credential, "refresh", refresh)
    pending = asyncio.ensure_future(login.credential)
    try:
        await asyncio.wait_for(refresh_started.wait(), timeout=1)
        config.set_cookies("bilibili", "SESSDATA=new")
    finally:
        finish_refresh.set()
    credential = await pending
    assert credential is not None
    assert credential.sessdata == "new"
    assert not credential.has_ac_time_value()
    assert config.get_cookies("bilibili") == "SESSDATA=new"
    config.save_config.assert_called_once()
