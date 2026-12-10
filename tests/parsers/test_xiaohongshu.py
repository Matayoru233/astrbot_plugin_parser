"""Test Xiaohongshu note parsing."""

import json
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    LoginRequiredError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu import (
    XiaohongshuParser,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.web_controller import (
    ParseJob,
    WebController,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    case_params,
)

EXPLORE = CASES["xiaohongshu"]["explore"]
DISCOVERY_URL = EXPLORE.url.replace("/explore/", "/discovery/item/")


class FakePage:
    """Minimal stand-in for a curl_cffi response."""

    def __init__(
        self,
        html: str = "",
        *,
        url: str | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.text = html
        self.url = url
        self.status_code = status
        self.headers = headers or {}


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch):
    """Replace the page fetcher with a scripted queue and record calls."""

    def install(parser: XiaohongshuParser, items: list[FakePage]):
        queue = iter(items)
        calls: list[tuple[str, dict[str, str] | None, bool]] = []

        async def fake_fetch(url, *, headers=None, allow_redirects=True):
            calls.append((url, headers, allow_redirects))
            page = next(queue)
            if page.url is None:
                page.url = url
            return page

        monkeypatch.setattr(parser, "_fetch_page", fake_fetch)
        return calls

    return install


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "codec_options", "expected", "discovery"),
    [
        ("normal", {}, None, False),
        ("video", {}, "h264", False),
        ("video", {"video_codec_list": ["HEV", "AVC"]}, "h265", True),
        ("video", {"video_codec_list": ["HEV", "AVC"]}, "h264", False),
    ],
    ids=["image", "default-avc", "discovery-hev", "hev-unavailable"],
)
async def test_note_uses_selected_stream_in_webui_and_chat(
    kind,
    codec_options,
    expected,
    discovery,
    make_parser,
    downloader,
    pages,
    tmp_path,
    monkeypatch,
):
    parser = make_parser(XiaohongshuParser, **codec_options)
    cover = "https://cdn.example/cover.jpg"
    video_path = tmp_path / f"{expected}.mp4"
    video_path.write_bytes(b"video")
    downloader.download_video.return_value = MediaSource.from_path(video_path)
    note_id = urlsplit(EXPLORE.url).path.rstrip("/").rsplit("/", 1)[-1]
    streams = {
        codec: [
            {
                "masterUrl": f"https://cdn.example/{codec}.mp4",
                "width": 1280,
                "height": 720,
                "size": 123456,
            }
        ]
        for codec in ("h264", "h265")
    }
    if codec_options and expected == "h264":
        streams["h265"] = [{}]
    note = {
        "type": kind,
        "title": "Sample note",
        "desc": "Note body",
        "user": {"nickname": "Alice", "avatar": ""},
        "imageList": [{"urlDefault": cover, "width": 800, "height": 600}],
        "video": {"media": {"stream": streams}},
    }
    items: list[FakePage] = []
    if discovery:
        note["user"] = {"nickName": "Alice", "avatar": ""}
        note["imageList"] = [{"url": cover}]
        note.update(time=1700000000123, lastUpdateTime=1700000000123)
        state = {"noteData": {"data": {"noteData": note}}}
        items.append(FakePage("<html></html>"))
    else:
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
    items.append(
        FakePage(f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")
    )
    pages(parser, items)
    url = DISCOVERY_URL if discovery else EXPLORE.url

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample note"
    assert result.text == "Note body"
    assert result.author and result.author.name == "Alice"
    assert downloader.download_img.call_args.args == (cover,)
    if kind == "video":
        (video,) = result.video_contents
        assert video.dimensions == (1280, 720)
        assert video.size == 123456
        assert not result.img_contents
        assert await video.get_path() == video_path
        downloader.download_video.assert_called_once_with(
            f"https://cdn.example/{expected}.mp4"
        )

        parser.cfg._plugin_name = "astrbot_plugin_parser"
        parser.cfg.result_ttl = 60
        service = ParserService(parser.cfg)
        monkeypatch.setattr(service, "parse_url", AsyncMock(return_value=result))
        controller = WebController(Mock(), parser.cfg, service)
        job = ParseJob(owner=None)
        await controller._parse_job(job, url, "xiaohongshu")

        video_item = next(item for item in job.media if item.kind == "video")
        assert video_item.status == "ready"
        assert video_item.path == video_path
        assert video_item.preview_url
    else:
        (image,) = result.img_contents
        assert image.dimensions == (800, 600)
        downloader.download_video.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("xiaohongshu", "short_com", "short_cn"))
async def test_short_link_redirects_to_discovery_when_explore_has_no_note(
    case: Case, make_parser, downloader, pages
):
    parser = make_parser(XiaohongshuParser)
    short_url = case.url.rsplit(maxsplit=1)[-1]
    image = "https://cdn.example/discovery.jpg"
    state = {
        "noteData": {
            "data": {
                "noteData": {
                    "type": "normal",
                    "title": "Discovery note",
                    "desc": "Note body",
                    "user": {"nickName": "Alice", "avatar": ""},
                    "time": 1700000000123,
                    "lastUpdateTime": 1700000000123,
                    "imageList": [{"url": image}],
                }
            }
        }
    }
    calls = pages(
        parser,
        [
            FakePage(status=302, headers={"Location": DISCOVERY_URL}),
            FakePage("<script>window.__INITIAL_STATE__={}</script>"),
            FakePage(f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"),
        ],
    )

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == DISCOVERY_URL
    assert result.title == "Discovery note"
    assert result.text == "Note body"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.img_contents) == 1
    assert downloader.download_img.call_args.args == (image,)
    assert [url for url, _, _ in calls] == [short_url, EXPLORE.url, DISCOVERY_URL]
    # 短链只取重定向，不跟到底
    assert calls[0][2] is False
    assert calls[1][1] is parser.headers
    assert calls[2][1] is parser.ios_headers


@pytest.mark.asyncio
async def test_note_raises_parse_error_when_both_pages_lack_content(
    make_parser, downloader, pages
):
    parser = make_parser(XiaohongshuParser)
    calls = pages(
        parser,
        [
            FakePage("<html>Unavailable</html>"),
            FakePage("<script>window.__INITIAL_STATE__={}</script>"),
        ],
    )

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(EXPLORE.url))

    assert [url for url, _, _ in calls] == [EXPLORE.url, DISCOVERY_URL]
    downloader.download_img.assert_not_called()
    downloader.download_video.assert_not_called()


@pytest.mark.asyncio
async def test_captcha_redirect_reports_login_required(make_parser, downloader, pages):
    """被风控跳到验证码页时提示登录验证，而不是「链接失效」。"""
    parser = make_parser(XiaohongshuParser)
    captcha_url = "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"
    pages(parser, [FakePage("<html>captcha</html>", url=captcha_url)])

    with pytest.raises(LoginRequiredError):
        await parser.parse(*parser.search_url(EXPLORE.url))

    downloader.download_img.assert_not_called()


@pytest.mark.asyncio
async def test_explore_page_with_top_level_note_data_skips_discovery(
    make_parser, downloader, pages
):
    """新版 explore 页面与 discovery 同构，只应请求一次。"""
    parser = make_parser(XiaohongshuParser)
    image = "https://cdn.example/explore.jpg"
    state = {
        "noteData": {
            "data": {
                "noteData": {
                    "type": "normal",
                    "title": "Explore note",
                    "desc": "Body",
                    "user": {"nickName": "Alice", "avatar": ""},
                    "time": 1700000000123,
                    "lastUpdateTime": 1700000000123,
                    "imageList": [{"url": image}],
                }
            }
        }
    }
    calls = pages(
        parser,
        [FakePage(f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")],
    )

    result = await parser.parse(*parser.search_url(EXPLORE.url))

    assert result.title == "Explore note"
    assert [url for url, _, _ in calls] == [EXPLORE.url]
