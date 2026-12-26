"""Test Xiaoheihe post layout, guest access, and QR login."""

import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from yarl import URL

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    LivePhotoContent,
    LoginStatus,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import XiaoheiheParser
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import (
    game as xhh_game,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import login as qr_login
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe.post import (
    parse_body_segments,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["still", "live-photo"])
@pytest.mark.parametrize("route", ["post", "post_share"])
async def test_post_preserves_inline_image_order(
    make_parser, http, response, downloader, live, route
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=True,
    )
    photo = (
        "https://imgheybox1.max-c.com/live/photo.webp"
        if live
        else "https://imgheybox.max-c.com/bbs/photo.jpg"
    )
    clip = "https://imgheybox.max-c.com/live/photo/video.mov"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Sample post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(
                            [
                                {"text": "<p>Before</p>"},
                                {
                                    "type": "img",
                                    "url": f"{photo}?imageMogr2/thumbnail/850x",
                                    "live_url": clip if live else "",
                                },
                                {"text": "<p>After</p>"},
                            ]
                        ),
                    }
                },
            },
        )
    ]
    url = CASES["xiaoheihe"][route].url
    parts = urlsplit(url)
    post_id = parse_qs(parts.query).get("link_id", [parts.path.rsplit("/", 1)[-1]])[0]

    result = await parser.parse(*parser.search_url(url))

    assert result.url == f"https://www.xiaoheihe.cn/app/bbs/link/{post_id}"
    assert result.title == "Sample post"
    assert result.text == ""
    assert result.author and result.author.name == "Alice"
    before, image, after = result.contents
    assert isinstance(before, TextContent) and before.text == "Before"
    if live:
        assert isinstance(image, LivePhotoContent)
        assert image.url == clip
        assert isinstance(image.preview, ImageContent)
    else:
        assert isinstance(image, ImageContent)
    assert isinstance(after, TextContent) and after.text == "After"
    assert result.send_groups[0].contents == result.contents
    assert download_calls(downloader, ".jpg")[-1].args == (photo,)
    assert http.get.call_args.args == ("https://api.xiaoheihe.cn/bbs/app/link/tree",)
    request = http.get.call_args.kwargs
    assert request["params"]["link_id"] == post_id
    assert request["params"]["device_id"] == "test-device"
    assert request["cookies"] == {"x_xhh_tokenid": "Btest-device"}
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_post_card_shows_body_and_keeps_images_outside(
    make_parser, http, response, downloader
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=True,
        card_text_limit=2000,
    )
    parser.cfg.send.render_card = True
    photo = "https://imgheybox.max-c.com/bbs/short.jpg"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Short post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(
                            [
                                {"text": "<p>Short body</p>"},
                                {"type": "img", "url": photo},
                            ]
                        ),
                    }
                },
            }
        )
    ]

    result = await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    assert result.title == "Short post"
    assert result.text == "Short body"
    assert result.card_truncated is False
    assert len(result.contents) == 1
    assert isinstance(result.contents[0], ImageContent)
    assert result.send_groups[0].forward is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mixed_layout", [True, False], ids=["mixed", "images-first"]
)
async def test_long_post_previews_card_and_forwards_full_body(
    make_parser, http, response, downloader, mixed_layout
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        mixed_layout=mixed_layout,
        card_text_limit=2000,
    )
    parser.cfg.send.render_card = True
    early = "https://imgheybox.max-c.com/bbs/early.jpg"
    late = "https://imgheybox.max-c.com/bbs/late.jpg"
    body = [
        {"text": f"<p>{'甲' * 1500}</p>"},
        {"type": "img", "url": early},
        {"text": f"<p>{'乙' * 1500}</p>"},
        {"type": "img", "url": late},
    ]
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Long post",
                        "user": {"username": "Alice"},
                        "text": json.dumps(body),
                    }
                },
            }
        )
    ]

    result = await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    assert "正文共 3002 字" in result.text
    assert result.card_truncated is True
    text_items = [item for item in result.contents if isinstance(item, TextContent)]
    assert "".join(item.text for item in text_items) == "甲" * 1500 + "乙" * 1500
    assert all(len(item.text) <= 1200 for item in text_items)
    assert sum(isinstance(item, ImageContent) for item in result.contents) == 2
    if mixed_layout:
        assert isinstance(result.contents[0], TextContent)
        assert isinstance(result.contents[-1], ImageContent)
    else:
        assert isinstance(result.contents[0], ImageContent)
        assert isinstance(result.contents[-1], TextContent)
    assert result.send_groups[0].forward is True
    assert result.send_groups[0].contents == result.contents


@pytest.mark.asyncio
async def test_post_zero_card_limit_follows_global_limit(
    make_parser, http, response, downloader
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
        show_body_text=True,
        card_text_limit=0,
    )
    parser.cfg.send.render_card = True
    parser.cfg.send.card_text_limit = 2000
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "title": "Long post",
                        "user": {"username": "Alice"},
                        "text": json.dumps([{"text": f"<p>{'甲' * 2100}</p>"}]),
                    }
                },
            }
        )
    ]

    result = await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    assert "正文共 2100 字" in result.text
    assert result.card_truncated is True


@pytest.mark.asyncio
async def test_game_card_shows_description_once(
    make_parser, http, response, monkeypatch
):
    parser = make_parser(XiaoheiheParser, show_body_text=True)
    parser.cfg.send.render_card = True
    monkeypatch.setattr(xhh_game, "extract_game_root", lambda html, appid: {})
    monkeypatch.setattr(xhh_game, "pick_steam_appid", lambda root, appid: 0)
    monkeypatch.setattr(xhh_game, "build_game_title", lambda root: "Game")
    monkeypatch.setattr(
        xhh_game, "build_game_desc", lambda html, root, intro: "Game description"
    )
    monkeypatch.setattr(xhh_game, "extract_game_images", lambda root, html: [])
    monkeypatch.setattr(
        xhh_game,
        "extract_game_videos",
        lambda root, html, video_send_mode="first": [],
    )
    http.get.side_effect = [response(html="<html></html>")]

    result = await parser._parse_game_by_appid("123", "pc")

    assert result.title == "Game"
    assert result.text == "Game description"
    assert not any(isinstance(item, TextContent) for item in result.contents)


@pytest.mark.asyncio
async def test_long_game_description_keeps_video_in_separate_group(
    make_parser, http, response, downloader, monkeypatch
):
    parser = make_parser(
        XiaoheiheParser, show_body_text=True, card_text_limit=2000
    )
    parser.cfg.send.render_card = True
    desc = "丁" * 2100
    monkeypatch.setattr(xhh_game, "extract_game_root", lambda html, appid: {})
    monkeypatch.setattr(xhh_game, "pick_steam_appid", lambda root, appid: 0)
    monkeypatch.setattr(xhh_game, "build_game_title", lambda root: "Game")
    monkeypatch.setattr(
        xhh_game, "build_game_desc", lambda html, root, intro: desc
    )
    monkeypatch.setattr(xhh_game, "extract_game_images", lambda root, html: [])
    monkeypatch.setattr(
        xhh_game,
        "extract_game_videos",
        lambda root, html, video_send_mode="first": [
            ("https://video.max-c.com/game.mp4", None)
        ],
    )
    http.get.side_effect = [response(html="<html></html>")]

    result = await parser._parse_game_by_appid("123", "pc")

    assert result.card_truncated is True
    assert "正文共 2100 字" in result.text
    text_items = [item for item in result.contents if isinstance(item, TextContent)]
    assert "".join(item.text for item in text_items) == desc
    assert all(len(item.text) <= 1200 for item in text_items)
    assert result.send_groups[0].forward is True
    assert isinstance(result.send_groups[1].contents[0], VideoContent)


def test_post_body_images_require_https_cdn():
    safe = "https://imgheybox.max-c.com/bbs/photo.jpg"
    unsafe = "https://media.example.invalid/bbs/photo.jpg"
    blocks = [
        {"type": "img", "url": unsafe},
        {"type": "img", "url": safe.replace("https:", "http:")},
        {"type": "html", "text": f'<img src="{unsafe}"><img src="{safe}">'},
    ]

    assert [segment.value for segment in parse_body_segments(blocks)] == [safe]


@pytest.mark.asyncio
async def test_shared_session_does_not_keep_response_cookies(make_parser_config):
    parser = XiaoheiheParser(make_parser_config("xiaoheihe"))
    url = URL("https://api.xiaoheihe.cn/bbs/app/link/tree")
    try:
        session = parser.session
        session.cookie_jar.update_cookies({"pkey": "account"}, response_url=url)

        assert parser.session is session
        assert not parser.session.cookie_jar.filter_cookies(url)
    finally:
        await parser.close_session()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["top-level", "wrapped"])
async def test_guest_post_resolves_live_photo_and_video(
    make_parser, http, response, downloader, wrapped
):
    parser = make_parser(XiaoheiheParser, show_body_text=True)
    clip_url = "https://imgheybox.max-c.com/live/photo/video.mov"
    video_url = "https://videoheybox.max-c.com/post.mp4"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "linkid": 12345,
                        "title": "Guest post",
                        "poster": {"username": "Alice"},
                        "has_video": 1,
                        "content": [
                            {"type": "html", "text": "<p>Before</p>"},
                            {
                                "type": "img",
                                "url": "https://imgheybox1.max-c.com/live/photo.webp",
                                "live_url": clip_url,
                            },
                            {"type": "text", "text": "After"},
                        ],
                    }
                },
            }
        ),
        response(
            {"status": "ok", "result": {"video_url": video_url}}
            if wrapped
            else {"status": "ok", "video_url": video_url}
        ),
    ]
    url = CASES["xiaoheihe"]["post_share"].url

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Guest post"
    assert result.author and result.author.name == "Alice"
    before, photo, after, video = result.contents
    assert isinstance(before, TextContent) and before.text == "Before"
    assert isinstance(photo, LivePhotoContent) and photo.url == clip_url
    assert isinstance(after, TextContent) and after.text == "After"
    assert result.send_groups[1].contents == [video]
    assert result.extra["video_url"] == video_url
    assert (video_url,) in [call.args for call in download_calls(downloader, ".mp4")]
    assert [call.args[0] for call in http.get.call_args_list] == [
        "https://api.xiaoheihe.cn/bbs/app/link/web/view",
        "https://api.xiaoheihe.cn/bbs/app/api/video/info",
    ]
    view_request, video_request = http.get.call_args_list
    assert (
        view_request.kwargs["params"]["link_id"]
        == parse_qs(urlsplit(url).query)["link_id"][0]
    )
    assert video_request.kwargs["params"]["link_id"] == "12345"
    for call in (view_request, video_request):
        assert not call.kwargs.get("cookies")
        assert all(name.casefold() != "cookie" for name in call.kwargs["headers"])
    http.post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (
            {"status": "failed", "msg": "作者已设置为私密内容，不可查看"},
            ContentUnavailableError,
        ),
        ({"status": "show_captcha"}, VerificationRequiredError),
    ],
)
async def test_guest_post_stops_when_access_is_denied(
    make_parser, http, response, payload, error
):
    parser = make_parser(XiaoheiheParser)
    http.get.side_effect = [response(payload)]

    with pytest.raises(error):
        await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))

    http.get.assert_called_once()
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_private_post_reports_unavailable_with_account_cookies(
    make_parser, http, response
):
    parser = make_parser(
        XiaoheiheParser, cookies="pkey=account; heybox_id=200; x_xhh_tokenid=Bdevice"
    )
    http.get.side_effect = [
        response({"status": "failed", "msg": "作者已设置为私密内容，不可查看"})
    ]

    with pytest.raises(ContentUnavailableError, match="私密内容"):
        await parser.parse(*parser.search_url(CASES["xiaoheihe"]["post"].url))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "expired", "missing-cookie", "rejected"])
async def test_qr_login_updates_parser_cookies(
    make_parser, http, response, monkeypatch, mode
):
    manual_cookie = "pkey=manual; heybox_id=200; x_xhh_tokenid=Bmanual-device"
    parser = make_parser(XiaoheiheParser, cookies=manual_cookie)
    assert parser._cookie_headers == {"cookie": manual_cookie}
    assert await parser._build_request_context(manual_cookie) == {
        "heybox_id": "200",
        "device_id": "manual-device",
        "x_xhh_tokenid": "Bmanual-device",
    }
    assert parser.login_flow is not None
    service = ParserService(parser.cfg)
    service._login_flows["xiaoheihe"] = (parser.platform, parser.login_flow)

    session = MagicMock()
    session.__aenter__.return_value = session
    session.cookie_jar.filter_cookies.return_value = SimpleCookie(
        "pkey=scan-cookie; x_xhh_tokenid=Bscan-device; user_pkey=scan-cookie"
    )
    result: dict[str, object] = {"error": "expired" if mode == "expired" else "ok"}
    if mode in {"success", "rejected"}:
        result["user"] = {"heyboxid": 12345}
        result["cookies"] = {"user_heybox_id": "12345"}
    session.get.side_effect = [
        response({"result": {"qr_url": "https://api.xiaoheihe.cn/?qr=test&app=web"}}),
        response({"result": {"error": "wait"}}),
        response({"result": {"error": "ready"}}),
        response({"result": {"error": "ready"}}),
        response({"result": result}),
    ]
    verification = MagicMock()
    verification.__aenter__.return_value = verification
    verification.get.return_value = response(
        {"bbs_basic_permission": 1} if mode == "success" else {"status": "failed"}
    )
    monkeypatch.setattr(
        qr_login, "ClientSession", Mock(side_effect=[session, verification])
    )
    monkeypatch.setattr(qr_login.asyncio, "sleep", AsyncMock())

    updates = [update async for update in service.login("xiaoheihe")]

    terminal_status = {
        "success": LoginStatus.SUCCESS,
        "expired": LoginStatus.EXPIRED,
        "missing-cookie": LoginStatus.CREDENTIALS_REJECTED,
        "rejected": LoginStatus.CREDENTIALS_REJECTED,
    }
    assert [update.status for update in updates] == [
        LoginStatus.QR_READY,
        LoginStatus.SCANNED,
        terminal_status[mode],
    ]
    qr_code = updates[0].qr_code
    assert qr_code is not None
    assert qr_code.startswith(b"\x89PNG\r\n\x1a\n")
    calls = session.get.call_args_list
    assert calls[0].args[0].endswith(qr_login.QR_PATH)
    for call in calls[1:]:
        assert call.args[0].endswith(qr_login.POLL_PATH)
        assert call.kwargs["params"]["qr"] == "test"
        assert (
            call.kwargs["params"]["device_id"] == calls[0].kwargs["params"]["device_id"]
        )
    if mode in {"success", "rejected"}:
        check = verification.get.call_args
        assert check.args[0].endswith(qr_login.PERMISSIONS_PATH)
        assert check.kwargs["params"]["heybox_id"] == "12345"
        assert check.kwargs["cookies"]["user_pkey"].value == "scan-cookie"
        assert check.kwargs["cookies"]["user_heybox_id"].value == "12345"
    else:
        verification.get.assert_not_called()
    if mode != "success":
        parser.cfg.save_config.assert_not_called()
        assert parser._cookie_headers == {"cookie": manual_cookie}
        return

    parser.cfg.save_config.assert_called_once()
    reloaded = make_parser(XiaoheiheParser, cookies=parser.cfg.get_cookies("xiaoheihe"))
    http.get.side_effect = [
        response({"status": "ok", "result": {"link": {"title": "Post"}}}),
        response({"status": "ok", "result": {"link": {"title": "Post"}}}),
        response({"status": "show_captcha"}),
    ]
    url = CASES["xiaoheihe"]["post"].url
    await parser.parse(*parser.search_url(url))
    request = http.get.call_args.kwargs
    assert request["params"]["heybox_id"] == "12345"
    assert request["params"]["device_id"] == "scan-device"
    assert request["headers"]["cookie"] == parser.cfg.get_cookies("xiaoheihe")

    await reloaded.parse(*reloaded.search_url(url))
    request = http.get.call_args.kwargs
    assert request["params"]["heybox_id"] == "12345"
    assert request["params"]["device_id"] == "scan-device"
    cookies = SimpleCookie(request["headers"]["cookie"])
    assert cookies["pkey"].value == "scan-cookie"
    assert cookies["heybox_id"].value == "12345"
    assert cookies["user_pkey"].value == "scan-cookie"
    assert cookies["user_heybox_id"].value == "12345"
    with pytest.raises(VerificationRequiredError, match="验证码"):
        await reloaded.parse(*reloaded.search_url(url))
