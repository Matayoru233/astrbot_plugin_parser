import asyncio
import json
from collections.abc import Callable
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.models import LoginStatus
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import login as bili_login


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


def test_corrupt_credential_file_is_ignored(make_parser_config):
    login = bili_login.BilibiliLogin(make_parser_config("bilibili"))
    login.credential_file.parent.mkdir(parents=True, exist_ok=True)
    login.credential_file.write_text("{not-json", encoding="utf-8")

    login._load_credential()

    assert login._credential is None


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
    login = bili_login.BilibiliLogin(make_parser_config("bilibili"))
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

    updates = [update async for update in login.run()]

    assert [update.status for update in updates] == [LoginStatus.QR_READY, *statuses]
    qr_code = updates[0].qr_code
    assert qr_code is not None
    assert qr_code.startswith(b"\x89PNG\r\n\x1a\n")
    assert all(update.qr_code is None for update in updates[1:])
    if LoginStatus.SUCCESS in statuses:
        saved = json.loads(login.credential_file.read_text(encoding="utf-8"))
        assert saved["SESSDATA"] == "test-session"
    else:
        assert not login.credential_file.exists()


@pytest.mark.asyncio
async def test_closing_login_stream_releases_qr_lock(
    monkeypatch, make_parser_config: Callable[..., PluginConfig]
):
    login = bili_login.BilibiliLogin(make_parser_config("bilibili"))
    generate_qr = AsyncMock(side_effect=[b"first", b"second"])
    monkeypatch.setattr(login, "login_with_qrcode", generate_qr)

    async with aclosing(login.run()) as first:
        assert (await anext(first)).qr_code == b"first"

    async with aclosing(login.run()) as second:
        update = await asyncio.wait_for(anext(second), timeout=1)

    assert update.status == LoginStatus.QR_READY
    assert update.qr_code == b"second"
