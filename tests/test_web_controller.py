"""Exercise the parser view's request, job, and media behavior."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from starlette.datastructures import Headers, QueryParams
from starlette.responses import FileResponse, StreamingResponse

from astrbot.api.star import Context
from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.dashboard.api.files import get_token_file
from astrbot.dashboard.services.file_service import FileService
from data.plugins.astrbot_plugin_parser.core import web_controller
from data.plugins.astrbot_plugin_parser.core.downloaders import AiohttpDownloader
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    SizeLimitException,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    ImageContent,
    LoginEvent,
    LoginStatus,
    MediaSource,
    ParseResult,
    Platform,
    SearchResult,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils.media_files import (
    generate_file_name,
)
from data.plugins.astrbot_plugin_parser.core.web_controller import (
    ParseJob,
    WebController,
)


def bind_request(payload: object = None, *, query: str = "", username: str = "owner"):
    """Bind request data through the same proxy used by the plugin view.

    Args:
        payload: JSON body returned by the underlying request.
        query: URL query string.
        username: Authenticated user owning the request.

    Returns:
        Context manager binding the request for the current task.
    """
    request = Mock(
        method="GET" if payload is None else "POST",
        headers=Headers(),
        cookies={},
        client=None,
        query_params=QueryParams(query),
        json=AsyncMock(return_value=payload),
    )
    return bind_request_context(PluginRequest(request, username=username))


@pytest.fixture
def controller(make_parser_config) -> WebController:
    config = make_parser_config("bilibili")
    config._plugin_name = "astrbot_plugin_parser"
    return WebController(Mock(spec=Context), config, ParserService(config))


@pytest.mark.asyncio
async def test_parse_publishes_shared_media_for_the_job_owner(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    shared_path = tmp_path / "cover.png"
    shared_path.write_bytes(b"cover")
    large_path = tmp_path / "large.mp4"
    large_path.write_bytes(b"too large")
    controller.config.max_size = 5
    load = AsyncMock(return_value=shared_path)
    shared = MediaSource(load)
    platform = Platform("bilibili", "Bilibili")
    parsed = ParseResult(
        platform,
        title="Example",
        author=Author("Creator", avatar=ImageContent(shared)),
        contents=[
            TextContent("Caption"),
            VideoContent(MediaSource.from_path(large_path), cover=shared),
        ],
        repost=ParseResult(
            platform, contents=[ImageContent(shared, dimensions=(16, 9), alt="Cover")]
        ),
    )
    parse = AsyncMock(return_value=parsed)
    register = AsyncMock(return_value="preview-token")
    monkeypatch.setattr(controller.service, "parse_url", parse)
    monkeypatch.setattr(controller.service, "enabled_platforms", lambda: [platform])
    monkeypatch.setattr(web_controller.file_token_service, "register_file", register)

    with bind_request({"text": "  video URL  ", "platform": "bilibili"}):
        response = await controller.parse()
    assert response.status_code == 200
    key = json.loads(bytes(response.body))["id"]
    job = controller.jobs[key]
    assert job.task is not None
    await job.task
    parse.assert_awaited_once_with("video URL", platform_name="bilibili")
    load.assert_awaited_once()
    assert register.await_count == 3

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    assert response.status_code == 200
    result = json.loads(bytes(response.body))
    assert result["status"] == "done"
    assert result["error"] is None
    assert result["result"]["author"] == {"name": "Creator", "avatar": 0}
    assert result["result"]["items"] == [1, 3]
    assert result["result"]["repost"]["items"] == [4]
    avatar, caption, cover, video, repost = result["media"]
    assert avatar["url"] == cover["url"] == repost["url"]
    assert avatar["url"] == "/api/v1/files/tokens/preview-token"
    assert avatar["size_bytes"] == 5
    assert (caption["status"], caption["text"]) == ("ready", "Caption")
    assert (video["status"], video["error"], video["cover"]) == ("failed", "limit", 2)
    assert (repost["width"], repost["height"], repost["alt"]) == (16, 9, "Cover")

    with bind_request(query=f"id={key}&item=2"):
        download = await controller.download()
    assert isinstance(download, FileResponse)
    assert download.path == shared_path.resolve()
    assert download.filename == "cover.png"

    with bind_request(query=f"id={key}&item=3"):
        unavailable = await controller.download()
    assert unavailable.status_code == 404
    assert json.loads(bytes(unavailable.body))["message"] == "mediaUnavailable"

    with bind_request(query=f"id={key}&item=2", username="other-user"):
        denied_result = await controller.result()
        denied_download = await controller.download()
    assert denied_result.status_code == denied_download.status_code == 404
    assert json.loads(bytes(denied_download.body))["message"] == "expiredResult"


@pytest.mark.asyncio
async def test_parse_previews_cover_from_renamed_image_cache(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cover_url = "https://p1.byteimg.com/cover.image"
    old_path = tmp_path / generate_file_name(cover_url)
    cover_path = old_path.with_suffix(".png")
    Image.new("RGB", (1, 1)).save(old_path, format="PNG")
    original_bytes = old_path.read_bytes()
    downloader = AiohttpDownloader(controller.config)
    monkeypatch.setattr(
        downloader, "_download_once", AsyncMock(side_effect=AssertionError)
    )
    parsed = ParseResult(
        Platform("fanqie", "Fanqie"),
        contents=[ImageContent(downloader.download(cover_url, default_suffix=".jpg"))],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))

    with bind_request({"text": "https://fanqienovel.com/page/12345"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}&item=0"):
        response = await controller.result()
        download = await controller.download()
    [cover] = json.loads(bytes(response.body))["media"]
    assert cover["status"] == "ready"
    assert cover["url"].startswith("/api/v1/files/tokens/")
    token = cover["url"].rsplit("/", 1)[-1]
    preview = await get_token_file(token, FileService())
    assert Path(preview.path) == cover_path.resolve()
    assert preview.headers["content-type"] == "image/png"
    assert isinstance(download, FileResponse)
    assert download.path == cover_path.resolve()
    assert await downloader.download(cover_url, default_suffix=".jpg") == cover_path
    assert list(tmp_path.iterdir()) == [cover_path]
    assert cover_path.read_bytes() == original_bytes


@pytest.mark.asyncio
async def test_parse_refuses_to_publish_media_outside_temp_dir(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    outside_path = tmp_path / "outside.png"
    outside_path.write_bytes(b"image")
    controller.config.temp_dir = tmp_path / "cache"
    controller.config.temp_dir.mkdir()
    parsed = ParseResult(
        Platform("bilibili", "Bilibili"),
        contents=[ImageContent(MediaSource.from_path(outside_path))],
    )
    register = AsyncMock()
    monkeypatch.setattr(web_controller.file_token_service, "register_file", register)
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))

    with bind_request({"text": "video URL"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}&item=0"):
        response = await controller.result()
        unavailable = await controller.download()
    [item] = json.loads(bytes(response.body))["media"]
    assert (item["status"], item["error"], item["url"]) == (
        "failed",
        "mediaUnavailable",
        None,
    )
    assert unavailable.status_code == 404
    register.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (UnsupportedLinkError("link"), "unsupported"),
        (SizeLimitException(), "limit"),
        (TimeoutError(), "timeout"),
        (LoginRequiredError("credentials"), "loginRequired"),
        (VerificationRequiredError("challenge"), "verificationRequired"),
        (ContentUnavailableError("missing"), "contentUnavailable"),
        (ParseException("parse error"), "parseFailed"),
        (RuntimeError("internal details"), "parseFailed"),
    ],
)
async def test_parse_failure_reports_public_error(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, failure, message
):
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(side_effect=failure))
    with bind_request({"text": "video URL"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    assert json.loads(bytes(response.body)) == {
        "status": "failed",
        "result": None,
        "error": message,
        "media": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ([], "invalidInput"),
        ({"text": ""}, "invalidInput"),
        ({"text": "x" * 8001}, "invalidInput"),
        ({"text": "video URL", "platform": "disabled"}, "unsupported"),
    ],
)
async def test_parse_rejects_invalid_requests(
    controller: WebController, payload, message
):
    with bind_request(payload):
        response = await controller.parse()
    assert response.status_code == 400
    assert json.loads(bytes(response.body))["message"] == message
    assert not controller.jobs


@pytest.mark.asyncio
async def test_job_limit_expiration_and_shutdown(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(web_controller, "monotonic", lambda: 100)
    controller.jobs["expired"] = ParseJob(owner="owner", status="done", expires=90)
    for index in range(4):
        controller.jobs[str(index)] = ParseJob(owner="owner")
    with bind_request(query="id=expired"):
        expired = await controller.result()
    assert expired.status_code == 404

    with bind_request({"text": "video URL"}):
        busy = await controller.parse()
    assert busy.status_code == 429
    assert json.loads(bytes(busy.body))["message"] == "busy"
    assert "expired" not in controller.jobs

    started = asyncio.Event()

    async def parse_url(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(controller.service, "parse_url", parse_url)
    del controller.jobs["0"]
    try:
        with bind_request({"text": "video URL"}):
            accepted = await controller.parse()
        assert accepted.status_code == 200
        task = controller.jobs[json.loads(bytes(accepted.body))["id"]].task
        assert task is not None
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        await controller.close()
    assert task.cancelled()
    assert not controller.jobs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "status", "message"),
    [
        ({"platform": "bilibili", "keyword": " "}, 400, "invalidInput"),
        (
            {"platform": "bilibili", "keyword": "query", "page": True},
            400,
            "invalidInput",
        ),
        ({"platform": "disabled", "keyword": "query"}, 400, "unsupported"),
        ({"platform": "bilibili", "keyword": " query ", "page": 2}, 200, None),
        ({"platform": "bilibili", "keyword": "error"}, 502, "requestFailed"),
    ],
)
async def test_search_validation_and_serialization(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, payload, status, message
):
    candidate = SearchResult(
        "bilibili", "example", "Sample", "https://example.invalid/v"
    )
    search = AsyncMock(
        side_effect=RuntimeError("upstream unavailable") if status == 502 else None,
        return_value=[candidate],
    )
    monkeypatch.setattr(controller.service, "search", search)
    monkeypatch.setattr(
        controller.service,
        "searchable_platforms",
        lambda: [Platform("bilibili", "Bilibili")],
    )
    with bind_request(payload):
        response = await controller.search()

    assert response.status_code == status
    if status == 200:
        assert json.loads(bytes(response.body)) == [candidate.to_dict()]
        search.assert_awaited_once_with("bilibili", "query", page=2, count=12)
    else:
        assert json.loads(bytes(response.body))["message"] == message
        if status == 400:
            search.assert_not_awaited()


@pytest.mark.asyncio
async def test_samples_filters_hidden_rejected_and_disabled_entries(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    sample_file = tmp_path / "cases.toml"
    sample_file.write_text(
        '[bilibili.visible]\nurl = "https://example.invalid/show"\ndesc = "Visible"\n'
        "[bilibili.hidden]\nwebui = false\n"
        "[bilibili.rejected]\nreject = true\n"
        '[disabled.visible]\nurl = "https://example.invalid/disabled"\ndesc = "Disabled"\n',
        encoding="utf-8",
    )
    controller.config.sample_file = sample_file
    monkeypatch.setattr(
        controller.service,
        "enabled_platforms",
        lambda: [Platform("bilibili", "Bilibili")],
    )

    response = await controller.samples()

    assert response.status_code == 200
    assert json.loads(bytes(response.body)) == [
        {
            "name": "bilibili",
            "display_name": "Bilibili",
            "samples": [
                {
                    "name": "visible",
                    "desc": "Visible",
                    "text": "https://example.invalid/show",
                }
            ],
        }
    ]

    sample_file.write_text("[invalid", encoding="utf-8")
    invalid = await controller.samples()
    assert invalid.status_code == 500
    assert json.loads(bytes(invalid.body))["message"] == "requestFailed"


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_login_stream_encodes_qr_and_closes_flow(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, fails: bool
):
    closed = asyncio.Event()

    async def login(platform: str):
        assert platform == "bilibili"
        try:
            yield LoginEvent(LoginStatus.QR_READY, b"qr")
            if fails:
                raise RuntimeError("internal login error")
            yield LoginEvent(LoginStatus.SUCCESS)
        finally:
            closed.set()

    monkeypatch.setattr(controller.service, "login", login)
    monkeypatch.setattr(
        controller.service,
        "find_login_platforms",
        lambda: [Platform("bilibili", "Bilibili")],
    )
    with bind_request(query="platform=bilibili"):
        response = await controller.login()
    with bind_request(query="platform=disabled"):
        unavailable = await controller.login()

    assert unavailable.status_code == 404
    assert json.loads(bytes(unavailable.body))["message"] == "loginUnavailable"
    assert isinstance(response, StreamingResponse)
    assert response.media_type == "text/event-stream"
    assert [event async for event in response.body_iterator] == [
        'data: {"status": "qr_ready", "qr": "cXI="}\n\n',
        'data: {"status":"failed"}\n\n' if fails else 'data: {"status": "success"}\n\n',
    ]
    assert closed.is_set()
