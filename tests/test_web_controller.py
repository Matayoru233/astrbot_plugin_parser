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
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.dashboard.api.files import get_token_file
from astrbot.dashboard.services.file_service import FileService
from data.plugins.astrbot_plugin_parser.core import web_controller
from data.plugins.astrbot_plugin_parser.core.config import ParserConfig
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
    Comment,
    ImageContent,
    LivePhotoContent,
    LoginEvent,
    LoginStatus,
    MediaSource,
    ParseResult,
    Platform,
    SearchResult,
    SendGroup,
    StickerContent,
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
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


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
async def test_platform_config_persists_cookies_and_switches_live(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    defaults = {
        "parsers_template": [
            {"__template_key": "bilibili", "enable": False, "cookies": ""},
            {"__template_key": "github", "enable": True},
        ]
    }
    path = str(tmp_path / "parser_config.json")
    stored = AstrBotConfig(path, default_config=defaults)
    controller.config.parser = ParserConfig(stored["parsers_template"])
    controller.config.save_config = stored.save_config
    service = controller.service
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)
    await service.initialize()
    try:
        with bind_request({"platform": "bilibili", "cookies": "  SESSDATA=sample  "}):
            response = await controller.save_platform_config()
        assert response.status_code == 200
        assert b"SESSDATA" not in response.body
        data = json.loads(bytes(response.body))
        assert data["credential_status"] == "unverified"
        assert data["can_configure_cookies"] is True
        assert data["enabled"] is False

        with bind_request({"platform": "bilibili", "enabled": True}):
            response = await controller.save_platform_config()
        data = json.loads(bytes(response.body))
        assert data["enabled"] and data["supports_search"] and data["can_login"]
        assert [platform.name for platform in service.enabled_platforms()] == [
            "bilibili",
            "github",
        ]
        assert service._match_text("https://www.bilibili.com/video/BV1xx411c7mD")
        saved = AstrBotConfig(path, default_config=defaults)["parsers_template"][0]
        assert saved["enable"] is True
        assert saved["cookies"] == "SESSDATA=sample"

        with bind_request({"platform": "bilibili", "enabled": False}):
            response = await controller.save_platform_config()
        data = json.loads(bytes(response.body))
        assert (
            not data["enabled"]
            and not data["supports_search"]
            and not data["can_login"]
        )
        assert [platform.name for platform in service.enabled_platforms()] == ["github"]
        assert (
            service._match_text("https://www.bilibili.com/video/BV1xx411c7mD") is None
        )
        saved = AstrBotConfig(path, default_config=defaults)["parsers_template"][0]
        assert saved["enable"] is False
        assert saved["cookies"] == "SESSDATA=sample"
    finally:
        await service.terminate()


@pytest.mark.asyncio
async def test_failed_platform_updates_keep_existing_configuration(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    parser = ParserConfig(
        [
            {"__template_key": "bilibili", "enable": True, "cookies": "SESSDATA=old"},
            {"__template_key": "github", "enable": False},
        ]
    )
    controller.config.parser = parser
    save_config = Mock(side_effect=OSError("Disk write failed"))
    monkeypatch.setattr(controller.config, "save_config", save_config)
    service = controller.service
    monkeypatch.setattr(service.renderer, "load_resources", lambda: None)
    await service.initialize()
    try:
        for payload in (
            {"platform": "github", "cookies": "sample=value"},
            {"platform": "__dict__", "enabled": True},
            {"platform": "bilibili", "enabled": 0},
            {"platform": "bilibili", "cookies": "cookie=\ud800"},
        ):
            with bind_request(payload):
                response = await controller.save_platform_config()
            assert response.status_code == 400
        save_config.assert_not_called()

        with bind_request({"platform": "bilibili", "enabled": False}):
            response = await controller.save_platform_config()
        assert response.status_code == 500
        assert parser.bilibili.enable is True
        assert [platform.name for platform in service.enabled_platforms()] == [
            "bilibili"
        ]

        with bind_request({"platform": "bilibili", "cookies": "SESSDATA=new"}):
            response = await controller.save_platform_config()
        assert response.status_code == 500
        assert controller.config.get_cookies("bilibili") == "SESSDATA=old"
    finally:
        await service.terminate()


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
@pytest.mark.parametrize("outcome", ["ready", "too-large", "publish-failed"])
async def test_parse_prefers_combined_live_photo_video(
    controller: WebController,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    outcome: str,
):
    controller.config.max_size = 10
    cover_path = tmp_path / "cover.jpg"
    still_path = tmp_path / "still.jpg"
    combined_path = tmp_path / "combined.mp4"
    split_paths = [tmp_path / f"clip-{index}.mp4" for index in range(2)]
    for path in [cover_path, still_path, combined_path, *split_paths]:
        path.write_bytes(b"media")
    if outcome == "too-large":
        combined_path.write_bytes(b"x" * 11)

    async def register_file(path, **kwargs):
        if outcome == "publish-failed" and Path(path) == combined_path:
            raise OSError("Cannot publish combined video")
        return "preview-token"

    cover = ImageContent(MediaSource.from_path(cover_path))
    still = ImageContent(MediaSource.from_path(still_path))
    clips = [
        LivePhotoContent(MediaSource(AsyncMock(return_value=path)), preview=cover)
        for path in split_paths
    ]
    video = VideoContent(MediaSource.from_path(combined_path), cover=cover)
    parsed = ParseResult(
        Platform("test", "Test"),
        contents=[clips[0], still, clips[1]],
        send_groups=[SendGroup(contents=[*clips], combined_video=video)],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))
    monkeypatch.setattr(
        web_controller.file_token_service, "register_file", register_file
    )

    with bind_request({"text": "https://v.douyin.com/example/"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    payload = json.loads(bytes(response.body))
    assert payload["status"] == "done"
    assert payload["error"] is None
    media = payload["media"]
    indexes = payload["result"]["items"]
    expected = (
        [combined_path, still_path]
        if outcome == "ready"
        else [split_paths[0], still_path, split_paths[1]]
    )
    assert [media[index]["name"] for index in indexes] == [
        path.name for path in expected
    ]
    assert len(media) == (3 if outcome == "ready" else 5)
    cover_index = media[indexes[0]]["cover"]
    assert media[cover_index]["name"] == cover_path.name
    for index, path in zip(indexes, expected, strict=True):
        with bind_request(query=f"id={key}&item={index}"):
            download = await controller.download()
        assert isinstance(download, FileResponse)
        assert download.path == path.resolve()
    assert [clip.path for clip in clips] == (
        [None, None] if outcome == "ready" else split_paths
    )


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
async def test_comment_media_uses_the_job_preview_and_preserves_unavailable_stickers(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    path = tmp_path / "comment.png"
    path.write_bytes(b"comment image")
    avatar_and_picture = MediaSource.from_path(path)
    missing = MediaSource.from_path(tmp_path / "missing.png")
    parsed = ParseResult(
        Platform("bilibili", "Bilibili"),
        text="Post",
        comments=[
            Comment(
                "Reader",
                "Hello [smile]",
                avatar=avatar_and_picture,
                pictures=(avatar_and_picture,),
                body=(TextContent("Hello "), StickerContent(missing, "[smile]")),
                pinned=True,
                replies=(Comment("Author", "Reply", reply_to="Reader"),),
            )
        ],
        comment_count=42,
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))
    monkeypatch.setattr(
        web_controller.file_token_service,
        "register_file",
        AsyncMock(return_value="preview-token"),
    )
    with bind_request({"text": "https://example.org/post"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    payload = json.loads(bytes(response.body))
    assert payload["status"] == "done"
    result = payload["result"]
    assert result["text"] == "Post"
    assert result["items"] == []
    assert result["comment_count"] == 42
    (comment,) = result["comments"]
    assert comment["pinned"] is True
    assert comment["replies"][0]["reply_to"] == "Reader"
    assert comment["replies"][0]["text"] == "Reply"
    assert comment["body"][0] == {"text": "Hello "}
    sticker = comment["body"][1]
    assert sticker["text"] == "[smile]"
    media = payload["media"]
    assert media[sticker["image"]]["status"] == "failed"
    for index in (comment["avatar"], *comment["pictures"]):
        assert media[index]["url"] == "/api/v1/files/tokens/preview-token"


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
async def test_samples_returns_every_case_for_enabled_platforms(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, plugin_dir: Path
):
    controller.config.sample_file = plugin_dir / "tests" / "parsers" / "cases.toml"
    monkeypatch.setattr(
        controller.service,
        "enabled_platforms",
        lambda: [Platform("bilibili", "Bilibili"), Platform("douyin", "Douyin")],
    )

    response = await controller.samples()

    assert response.status_code == 200
    groups = json.loads(bytes(response.body))
    assert [group["name"] for group in groups] == ["bilibili", "douyin"]
    for group in groups:
        assert group["samples"] == [
            {"name": name, "desc": case.desc, "text": case.url}
            for name, case in CASES[group["name"]].items()
        ]


@pytest.mark.asyncio
async def test_samples_handles_invalid_toml(controller: WebController, tmp_path: Path):
    controller.config.sample_file = tmp_path / "cases.toml"
    controller.config.sample_file.write_text("[invalid", encoding="utf-8")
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "expected"),
    [("128", "128"), ("flac", "320"), (None, "320")],
    ids=["chosen", "unknown-falls-back", "no-choice"],
)
async def test_parse_music_link_rebuilds_with_the_chosen_quality(
    controller: WebController,
    monkeypatch: pytest.MonkeyPatch,
    requested,
    expected,
):
    platform = Platform("ncm", "网易云")
    monkeypatch.setattr(controller.service, "enabled_platforms", lambda: [platform])
    calls: list[str] = []

    async def rebuild(quality: str) -> ParseResult:
        calls.append(quality)
        return ParseResult(
            platform, title="Song", text=f"专辑：A\n音质：{quality}"
        )

    prompt = ParseResult(
        platform,
        url="https://music.163.com/#/song?id=1",
        extra={
            "quality_prompt": {
                "title": "Song",
                "options": [("128", "标准 128k"), ("320", "高品质 320k")],
                "default": "320",
                "rebuild": rebuild,
            }
        },
    )
    parse = AsyncMock(return_value=prompt)
    monkeypatch.setattr(controller.service, "parse_url", parse)

    payload = {"text": "https://music.163.com/song?id=1"}
    if requested is not None:
        payload["quality"] = requested
    with bind_request(payload):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    await controller.jobs[key].task

    assert calls == [expected]
    result = controller.jobs[key].result
    assert result["quality"] == {
        "options": [
            {"key": "128", "label": "标准 128k"},
            {"key": "320", "label": "高品质 320k"},
        ],
        "selected": expected,
    }
    assert result["text"] == f"专辑：A\n音质：{expected}"


@pytest.mark.asyncio
async def test_parse_rejects_a_bad_quality_value(controller: WebController):
    with bind_request({"text": "url", "quality": "not a quality!"}):
        response = await controller.parse()

    assert response.status_code == 400
    assert json.loads(bytes(response.body))["message"] == "invalidInput"
