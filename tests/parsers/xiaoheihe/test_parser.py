"""Test Xiaoheihe post layout, guest access, and QR login."""

import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image
from yarl import URL

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    LivePhotoContent,
    LoginStatus,
    MarkdownContent,
    MediaSource,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import XiaoheiheParser
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe import login as qr_login
from data.plugins.astrbot_plugin_parser.core.parsers.xiaoheihe.post import (
    parse_body_contents,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    contents_of_type,
    download_calls,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, True], ids=["still", "live-photo"])
@pytest.mark.parametrize("route", ["post", "post_share"])
async def test_post_preserves_inline_image_order(
    make_parser, http, response, downloader, live, route
):
    parser = make_parser(
        XiaoheiheParser,
        cookies="x_xhh_tokenid=Btest-device",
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
                                {"text": "<blockquote>Before</blockquote>"},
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
    assert result.author and result.author.name == "Alice"
    before, image, after = result.contents
    assert isinstance(before, MarkdownContent) and before.text == "> Before"
    if live:
        assert isinstance(image, LivePhotoContent)
        assert image.source.url == clip
        assert isinstance(image.preview, ImageContent)
    else:
        assert isinstance(image, ImageContent)
    assert isinstance(after, MarkdownContent) and after.text == "After"
    assert download_calls(downloader, ".jpg")[-1].args == (photo,)
    assert http.get.call_args.args == ("https://api.xiaoheihe.cn/bbs/app/link/tree",)
    request = http.get.call_args.kwargs
    assert request["params"]["link_id"] == post_id
    assert request["params"]["device_id"] == "test-device"
    assert request["cookies"] == {"x_xhh_tokenid": "Btest-device"}
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_post_requests_limited_comments_and_keeps_the_returned_batch(
    make_parser, http, response, downloader, tmp_path
):
    parser = make_parser(XiaoheiheParser)
    parser.cfg.collection.max_comments = 1
    token = "[cube_滑稽]"
    unknown = "[cube_尚未收录]"
    first = f"First {token} comment {unknown}"
    replies = [token, *(f"Reply {index}" for index in range(5))]
    sheet_url = "https://imgheybox.max-c.com/heybox_web/emoji/cube/cube_emoji_v37.png"
    sheet_path = tmp_path / "sprite.png"
    with Image.new("RGBA", (60, 190)) as sprite:
        sprite.paste((255, 40, 20, 255), (30, 20, 40, 30))
        sprite.save(sheet_path)
    load_sheet = AsyncMock(return_value=sheet_path)
    downloader.download.return_value = MediaSource.from_url(sheet_url, load_sheet)
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {"link": {"title": "Sample post", "text": "Body"}},
            }
        ),
        response(
            {
                "status": "ok",
                "result": {
                    "comment": {
                        "comments": [
                            {
                                "comment": [
                                    {"text": first, "user": {}},
                                    *({"text": text, "user": {}} for text in replies),
                                ]
                            },
                            {"comment": [{"text": "Also returned", "user": {}}]},
                        ]
                    }
                },
            }
        ),
    ]

    url = CASES["xiaoheihe"]["post"].url
    post = await parser.parse(*parser.search_url(url))

    comment, other = post.comments
    assert (comment.text, other.text) == (first, "Also returned")
    assert [reply.text for reply in comment.replies] == replies
    before, sticker, after = comment.contents
    assert isinstance(before, TextContent) and before.text == "First "
    assert (
        isinstance(sticker, StickerContent)
        and sticker.alt == token
        and not sticker.block
    )
    assert isinstance(after, TextContent) and after.text == f" comment {unknown}"
    (reply_sticker,) = comment.replies[0].contents
    assert isinstance(reply_sticker, StickerContent)
    assert reply_sticker.source is sticker.source
    downloader.download.assert_called_once_with(sheet_url, default_suffix=".png")
    load_sheet.assert_not_awaited()
    with Image.open(await sticker.source.get_path()) as tile:
        assert tile.size == (10, 10)
        assert tile.getpixel((0, 0)) == (255, 40, 20, 255)
    load_sheet.assert_awaited_once()
    assert http.get.call_count == 2
    assert http.get.call_args.kwargs["params"]["limit"] == 1
    thread = post.comment_thread
    assert thread.state == "more" and thread.next_position == 2
    http.get.side_effect = [
        response({"status": "ok", "result": {"comment": {"comments": []}}})
    ]
    last = await parser.get_comment_page(thread, thread.next_position)
    assert last.items == () and last.next_position is None
    params = http.get.call_args.kwargs["params"]
    assert (params["page"], params["is_first"], params["limit"]) == (2, 0, 1)


def test_post_body_images_require_https_cdn(downloader):
    safe = "https://imgheybox.max-c.com/bbs/photo.jpg"
    unsafe = "https://media.example.invalid/bbs/photo.jpg"
    blocks = [
        {"type": "img", "url": unsafe},
        {"type": "img", "url": safe.replace("https:", "http:")},
        {"type": "html", "text": f'<img src="{unsafe}"><img src="{safe}">'},
        {"type": "img", "url": f"{safe}?imageMogr2/thumbnail/850x"},
    ]

    contents = parse_body_contents(
        blocks, "https://www.xiaoheihe.cn/app/bbs/link/12345", downloader
    )
    (image,) = contents
    assert isinstance(image, ImageContent)
    downloader.download.assert_called_once_with(safe, default_suffix=".jpg")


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
async def test_game_keeps_all_distinct_videos(make_parser, http, response, downloader):
    parser = make_parser(XiaoheiheParser)
    parser.mycfg.video_send_mode = "all"
    first = "https://videoheybox.max-c.com/intro.mp4"
    second = "https://videoheybox.max-c.com/gameplay.m3u8"
    third = "https://videoheybox.max-c.com/trailer.mp4"
    state = [
        {
            "appid": "sample",
            "name": "Game",
            "video_url": first,
            "score": "9.3",
            "comment_stats": {"score_comment": "123"},
        }
    ]
    http.get.side_effect = [
        response(
            html=f'<script id="__NUXT_DATA__">{json.dumps(state)}</script>'
            f'<video src="{second}"></video><video src="{third}"></video>'
        )
    ]
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    url = "https://www.xiaoheihe.cn/app/topic/game/steam/sample"

    result = await parser.parse(*parser.search_url(url))

    assert "info" not in result.extra
    assert result.extra["platform_metrics"] == {
        "rating": {"value": 9.3, "vote_count": 123}
    }
    assert [video.source.url for video in contents_of_type(result, VideoContent)] == [
        first,
        second,
        third,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True], ids=["top-level", "wrapped"])
async def test_guest_post_resolves_live_photo_and_video(
    make_parser, http, response, downloader, wrapped
):
    parser = make_parser(XiaoheiheParser)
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
    assert "info" not in result.extra
    before, photo, after, video = result.contents
    assert isinstance(before, MarkdownContent) and before.text == "Before"
    assert isinstance(photo, LivePhotoContent) and photo.source.url == clip_url
    assert isinstance(after, TextContent) and after.text == "After"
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
