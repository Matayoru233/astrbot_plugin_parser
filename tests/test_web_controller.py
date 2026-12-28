"""Exercise the parser view's request, job, and media behavior."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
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
from data.plugins.astrbot_plugin_parser.core.cache import Page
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
    CommentThread,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    LoginEvent,
    LoginStatus,
    MarkdownContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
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
    shared = MediaSource(load, filename="Display cover.png")
    post_cover = ImageContent(shared, dimensions=(16, 9), alt="Cover")
    platform = Platform("bilibili", "Bilibili")
    parsed = Post(
        platform,
        title="Example",
        like_count=0,
        device="iPhone",
        author=Author("Creator", avatar=shared),
        cover=post_cover,
        contents=[
            TextContent("Caption"),
            VideoContent(
                MediaSource.from_path(large_path),
                cover=shared,
                description="Author description",
                ai_summary="Raw summary",
            ),
            PostReferenceContent(
                Post(
                    platform,
                    cover=post_cover,
                    like_count=12000,
                    approximate_counts={
                        "like_count": "1.2万",
                        "share_count": "999+",
                    },
                    contents=[
                        post_cover,
                        PostReferenceContent(
                            Post(
                                platform, contents=[TextContent("Second-level quote")]
                            ),
                            relation="quote",
                        ),
                    ],
                ),
                relation="quote",
            ),
        ],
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
    assert register.await_count == 4

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    assert response.status_code == 200
    result = json.loads(bytes(response.body))
    assert result["status"] == "done"
    assert result["error"] is None
    assert result["result"]["author"] == {
        "name": "Creator",
        "avatar": 0,
        "source_id": None,
        "profile_url": None,
    }
    assert result["result"]["cover"] == 8
    assert result["result"]["items"] == [1, 3, 7]
    avatar, caption, cover, video, repost, nested_body, nested, reference, original = (
        result["media"]
    )
    assert (reference["kind"], reference["relation"]) == ("post_reference", "quote")
    assert reference["post"]["cover"] == 4
    assert reference["post"]["items"] == [4, 6]
    assert (nested["kind"], nested["relation"]) == ("post_reference", "quote")
    assert nested["post"]["items"] == [5]
    assert nested_body["text"] == "Second-level quote"
    assert reference["post"]["like_count"] == 12000
    assert reference["post"]["share_count"] is None
    assert reference["post"]["approximate_counts"] == {
        "like_count": "1.2万",
        "share_count": "999+",
    }
    assert result["result"]["like_count"] == 0
    assert result["result"]["device"] == "iPhone"
    assert result["result"]["approximate_counts"] == {}
    assert avatar["url"] == cover["url"] == original["url"] == repost["url"]
    assert avatar["url"] == "/api/v1/files/tokens/preview-token"
    assert avatar["size_bytes"] == 5
    assert (caption["status"], caption["text"]) == ("ready", "Caption")
    assert (caption["kind"], caption["name"], caption["url"]) == ("text", None, None)
    assert (video["status"], video["error"], video["cover"]) == ("failed", "limit", 2)
    assert video["description"] == "Author description"
    assert video["ai_summary"] == "Raw summary"
    assert (repost["width"], repost["height"], repost["alt"]) == (16, 9, "Cover")

    with bind_request(query=f"id={key}&item=2"):
        download = await controller.download()
    assert isinstance(download, FileResponse)
    assert download.path == shared_path.resolve()
    assert download.filename == "Display cover.png"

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
async def test_shared_file_can_download_when_one_preview_fails(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    path = tmp_path / "shared.png"
    path.write_bytes(b"cover")
    load = AsyncMock(return_value=path)
    source = MediaSource(load, filename=path.name)
    post = Post(
        Platform("bilibili", "Bilibili"),
        contents=[ImageContent(source), ImageContent(source)],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    publishing = asyncio.Event()
    finish = asyncio.Event()

    async def register_preview(*_args, **_kwargs):
        if not publishing.is_set():
            publishing.set()
            await finish.wait()
            raise OSError("Preview token unavailable")
        return "abcd"

    monkeypatch.setattr(
        web_controller.file_token_service, "register_file", register_preview
    )
    with bind_request({"text": "video URL"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None

    try:
        await asyncio.wait_for(publishing.wait(), timeout=2)
        with bind_request(query=f"id={key}"):
            response = await controller.result()
        pending = json.loads(bytes(response.body))
        assert pending["status"] == "media"
        assert pending["result"]["items"] == [0, 1]
        assert [item["status"] for item in pending["media"]] == ["pending", "pending"]
    finally:
        finish.set()
        await task

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    payload = json.loads(bytes(response.body))
    assert payload["status"] == "done"
    failed, ready = payload["media"]
    assert failed["status"] == ready["status"] == "ready"
    assert (failed["preview_status"], failed["url"]) == ("failed", None)
    assert (ready["preview_status"], ready["url"]) == (
        "ready",
        "/api/v1/files/tokens/abcd",
    )
    for index in range(2):
        with bind_request(query=f"id={key}&item={index}"):
            download = await controller.download()
        assert isinstance(download, FileResponse)
        assert download.path == path.resolve()
    load.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_preview_publishes_images_at_the_room_position(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"cover")
    result = Post(
        Platform("bilibili", "Bilibili"),
        contents=[
            TextContent("Before"),
            LiveRoomContent(
                status="live",
                viewer_count=0,
                cover=ImageContent(MediaSource.from_path(cover_path)),
                keyframe=ImageContent(MediaSource.from_path(tmp_path / "missing.png")),
            ),
            TextContent("After"),
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=result))
    monkeypatch.setattr(
        web_controller.file_token_service,
        "register_file",
        AsyncMock(return_value="cover"),
    )

    job = ParseJob(owner=None)
    await controller._parse_job(job, "https://live.bilibili.com/123", "bilibili")

    assert job.result is not None
    before, room_index, after = job.result["items"]
    assert job.items[before].to_payload()["text"] == "Before"
    assert job.items[after].to_payload()["text"] == "After"
    preview = job.items[room_index].to_payload()
    assert (preview["kind"], preview["live_status"], preview["viewer_count"]) == (
        "live_room",
        "live",
        0,
    )
    assert (
        job.items[preview["cover"]].to_payload()["url"] == "/api/v1/files/tokens/cover"
    )
    assert job.items[preview["keyframe"]].to_payload()["status"] == "failed"


@pytest.mark.asyncio
async def test_parse_serializes_image_description_and_link_preview(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    path = tmp_path / "preview.png"
    path.write_bytes(b"image")
    source = MediaSource.from_path(path)
    platform = Platform("bilibili", "Bilibili")
    link_url = "https://www.bilibili.com/video/BV1xx411c7mD"
    result = Post(
        platform,
        author=Author(
            "Creator", source_id="42", profile_url="https://space.bilibili.com/42"
        ),
        updated_at=1700000000,
        tags=("Example",),
        view_count=0,
        like_count=0,
        favorite_count=12_345,
        contents=[
            ImageContent(source, description="Caption", alt="Alternative text"),
            FileContent(source, description="File description"),
            LinkContent(link_url, title="A video", description="Intro", preview=source),
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=result))
    monkeypatch.setattr(
        web_controller.file_token_service,
        "register_file",
        AsyncMock(return_value="abcd"),
    )

    job = ParseJob(owner=None)
    await controller._parse_job(job, link_url, platform.name)

    assert job.result is not None
    assert (job.result["updated_at"], job.result["tags"], job.result["view_count"]) == (
        1700000000,
        ["Example"],
        0,
    )
    assert job.result["author"]["source_id"] == "42"
    assert job.result["author"]["profile_url"] == "https://space.bilibili.com/42"
    assert job.result["like_count"] == 0
    assert job.result["favorite_count"] == 12_345
    assert job.result["share_count"] is None
    image_index, file_index, link_index = job.result["items"]
    image = job.items[image_index].to_payload()
    assert (image["kind"], image["description"], image["alt"]) == (
        "image",
        "Caption",
        "Alternative text",
    )
    file_item = job.items[file_index].to_payload()
    assert (file_item["kind"], file_item["description"]) == ("file", "File description")
    assert file_item["status"] == image["status"] == "ready"
    assert file_item["preview_status"] == "unavailable"
    assert file_item["url"] is None
    link = job.items[link_index].to_payload()
    assert (link["kind"], link["link_url"], link["title"], link["description"]) == (
        "link",
        link_url,
        "A video",
        "Intro",
    )
    preview = job.items[link["cover"]].to_payload()
    assert preview["kind"] == "image"
    assert preview["url"] == image["url"] == "/api/v1/files/tokens/abcd"
    assert list(job.assets) == [source]
    assert all(
        job.items[index].asset is job.assets[source]
        for index in (image_index, file_index, link["cover"])
    )


@pytest.mark.asyncio
async def test_parse_serializes_markdown_for_the_panel(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    platform = Platform("cnblogs", "CNBlogs")
    markdown = (
        r"Before `\(z_i\)` after. <strong>Literal</strong>"
        "\n\n~~~python\nif a < b:\n    print(a)\n~~~"
        "\n\n| Option | Notes |\n| --- | --- |\n| A | B |"
    )
    parsed = Post(platform, contents=[MarkdownContent(markdown), TextContent("After")])
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))
    monkeypatch.setattr(controller.service, "enabled_platforms", lambda: [platform])

    with bind_request({"text": "article URL", "platform": "cnblogs"}):
        response = await controller.parse()
    job_id = json.loads(bytes(response.body))["id"]
    task = controller.jobs[job_id].task
    assert task is not None
    await task
    with bind_request(query=f"id={job_id}"):
        response = await controller.result()

    payload = json.loads(bytes(response.body))
    assert payload["result"]["items"] == [0, 1]
    article, after = payload["media"]
    assert article["kind"] == "markdown"
    assert article["text"] == markdown
    assert "&lt;strong&gt;Literal&lt;/strong&gt;" in article["html"]
    assert r"<code>\(z_i\)</code>" in article["html"]
    assert (
        '<pre><code class="language-python">if a &lt; b:\n    print(a)\n'
        in article["html"]
    )
    assert "<th>Option</th>" in article["html"]
    assert "<td>B</td>" in article["html"]
    assert after["kind"] == "text" and after["text"] == "After"


@pytest.mark.asyncio
async def test_web_previews_original_live_photo_gallery_in_order(
    controller: WebController,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    controller.config.max_size = 10
    cover_path = tmp_path / "cover.jpg"
    still_path = tmp_path / "still.jpg"
    music_path = tmp_path / "soundtrack.mp3"
    split_paths = [tmp_path / f"clip-{index}.mp4" for index in range(2)]
    for path in [cover_path, still_path, music_path, *split_paths]:
        path.write_bytes(b"media")

    cover = ImageContent(MediaSource.from_path(cover_path))
    still = ImageContent(MediaSource.from_path(still_path))
    clips = [
        LivePhotoContent(
            MediaSource(AsyncMock(return_value=path)), preview=cover, duration=duration
        )
        for path, duration in zip(split_paths, (2.5, 0.0), strict=True)
    ]
    parsed = Post(
        Platform("test", "Test"),
        cover=still,
        contents=[
            TextContent("Before"),
            GalleryContent(
                (clips[0], still, clips[1]),
                background_audio=MediaSource.from_path(music_path),
                background_start=1.25,
            ),
            TextContent("Between"),
            GalleryContent((cover,)),
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))
    monkeypatch.setattr(
        web_controller.file_token_service,
        "register_file",
        AsyncMock(return_value="preview-token"),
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
    post = payload["result"]
    before, gallery, between, silent_gallery = (media[index] for index in post["items"])
    assert (before["text"], between["text"]) == ("Before", "Between")
    assert gallery["kind"] == silent_gallery["kind"] == "gallery"
    assert silent_gallery["soundtrack"] is None
    assert [media[index]["name"] for index in silent_gallery["items"]] == [
        cover_path.name
    ]
    soundtrack = media[gallery["soundtrack"]]
    assert soundtrack["kind"] == "audio"
    assert soundtrack["name"] == music_path.name
    assert soundtrack["url"] == "/api/v1/files/tokens/preview-token"
    assert gallery["background_start"] == 1.25
    indexes = gallery["items"]
    expected = [split_paths[0], still_path, split_paths[1]]
    assert [media[index]["name"] for index in indexes] == [
        path.name for path in expected
    ]
    assert post["cover"] == indexes[1]
    assert [media[index]["duration"] for index in indexes] == [2.5, None, None]
    cover_index = media[indexes[0]]["cover"]
    assert media[cover_index]["name"] == cover_path.name
    for index, path in zip(indexes, expected, strict=True):
        with bind_request(query=f"id={key}&item={index}"):
            download = await controller.download()
        assert isinstance(download, FileResponse)
        assert download.path == path.resolve()
    assert [clip.source.path for clip in clips] == split_paths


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
    parsed = Post(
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
    parsed = Post(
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
    now = datetime(2026, 12, 18, 12, tzinfo=UTC).timestamp()
    posted = int(datetime(2026, 11, 30, 9, 32, tzinfo=UTC).timestamp())
    monkeypatch.setattr(web_controller, "time", lambda: now)
    path = tmp_path / "comment.png"
    path.write_bytes(b"comment image")
    avatar_and_picture = MediaSource.from_path(path)
    missing = MediaSource.from_path(tmp_path / "missing.png")
    parsed = Post(
        Platform("bilibili", "Bilibili"),
        contents=[TextContent("Post")],
        comments=[
            Comment(
                "Reader",
                timestamp=posted,
                avatar=avatar_and_picture,
                contents=(
                    TextContent("Hello "),
                    ImageContent(avatar_and_picture),
                    StickerContent(missing, "[smile]"),
                ),
                pinned=True,
                device="OnePlus PLU110",
                reply_count=12,
                author_liked=True,
                author_replied=True,
                replies=(
                    Comment(
                        "Author",
                        contents=(TextContent("Reply"),),
                        timestamp=int(now) - 180,
                        reply_name="Reader",
                    ),
                ),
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
    (body,) = result["items"]
    assert payload["media"][body]["text"] == "Post"
    assert "text" not in result
    assert result["comment_count"] == 42
    (comment,) = result["comments"]
    assert comment["pinned"] is True
    assert comment["timestamp"] == posted
    assert comment["timestamp_display"] == "11-30"
    assert comment["device"] == "OnePlus PLU110"
    assert comment["reply_count"] == 12
    assert comment["author_liked"] and comment["author_replied"]
    assert comment["replies"][0]["reply_name"] == "Reader"
    assert comment["replies"][0]["reply_count"] is None
    assert comment["replies"][0]["device"] == ""
    assert comment["replies"][0]["contents"] == [{"text": "Reply"}]
    assert comment["replies"][0]["replies"] == []
    assert comment["replies"][0]["timestamp_display"] == [3, "minute"]
    text, picture, sticker = comment["contents"]
    assert text == {"text": "Hello "}
    assert picture.keys() == {"media"}
    assert sticker["text"] == "[smile]"
    media = payload["media"]
    assert media[sticker["media"]]["status"] == "failed"
    assert media[sticker["media"]]["preview_status"] == "failed"
    for index in (comment["avatar"], picture["media"]):
        assert media[index]["url"] == "/api/v1/files/tokens/preview-token"


@pytest.mark.asyncio
async def test_webp_comment_sticker_has_preview_without_system_mime_mapping(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    path = tmp_path / "sticker.webp"
    Image.new("RGB", (1, 1)).save(path, format="WEBP")
    unknown_path = tmp_path / "unrecognized.image"
    unknown_path.write_bytes(b"unrecognized media")
    monkeypatch.setattr(web_controller, "guess_type", lambda _: (None, None))
    token_text = "[捂脸]"
    sticker_source = MediaSource.from_path(path)
    parsed = Post(
        Platform("kuaishou", "Kuaishou"),
        comments=[
            Comment(
                "Reader",
                contents=(
                    StickerContent(sticker_source, token_text),
                    TextContent(" again "),
                    StickerContent(sticker_source, token_text, block=True),
                    ImageContent(MediaSource.from_path(unknown_path)),
                ),
            )
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=parsed))

    with bind_request({"text": "https://example.org/post"}):
        response = await controller.parse()
    key = json.loads(bytes(response.body))["id"]
    task = controller.jobs[key].task
    assert task is not None
    await task

    with bind_request(query=f"id={key}"):
        response = await controller.result()
    payload = json.loads(bytes(response.body))
    (comment,) = payload["result"]["comments"]
    sticker, text, repeated, picture_part = comment["contents"]
    assert text == {"text": " again "}
    assert sticker["text"] == token_text
    assert sticker["layout"] == "inline"
    assert repeated["layout"] == "block"
    assert repeated["media"] == sticker["media"]
    media = payload["media"][sticker["media"]]
    assert media["status"] == "ready"
    assert media["preview_status"] == "ready"
    assert media["url"].startswith("/api/v1/files/tokens/")
    preview = await get_token_file(media["url"].rsplit("/", 1)[-1], FileService())
    assert Path(preview.path) == path.resolve()
    picture_index = picture_part["media"]
    picture = payload["media"][picture_index]
    assert (picture["status"], picture["preview_status"], picture["url"]) == (
        "ready",
        "unavailable",
        None,
    )
    with bind_request(query=f"id={key}&item={picture_index}"):
        download = await controller.download()
    assert download.path == unknown_path.resolve()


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
        "translation_on_demand": False,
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
    controller.config.collection.search_count = 4
    candidate = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        source_id="example",
        title="Sample",
        url="https://example.invalid/v",
        author=Author("Author"),
        summary="Summary",
        duration=201,
        view_count=12000,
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
        result = json.loads(bytes(response.body))
        (item,) = result["items"]
        assert result["next_page"] == 3
        assert item["candidate_id"]
        assert item["contents"] is None
        assert item["text"] is None
        assert (item["platform"], item["source_id"], item["url"]) == (
            {"name": "bilibili", "display_name": "Bilibili"},
            "example",
            candidate.url,
        )
        assert item["summary"] == "Summary"
        assert (item["author"], item["duration"], item["view_count"]) == (
            {
                "name": "Author",
                "description": "",
                "avatar": None,
                "source_id": None,
                "profile_url": None,
            },
            201,
            12000,
        )
        search.assert_awaited_once_with("bilibili", "query", page=2, count=4)
    else:
        assert json.loads(bytes(response.body))["message"] == message
        if status == 400:
            search.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_images_load_on_demand_for_the_search_owner(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    controller.config.collection.search_count = 3
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (2, 2)).save(cover)
    avatar = tmp_path / "avatar.png"
    Image.new("RGB", (3, 3)).save(avatar)
    load_cover = AsyncMock(return_value=cover)
    load_avatar = AsyncMock(return_value=avatar)
    load_missing = AsyncMock(side_effect=FileNotFoundError)
    candidate = Post(
        Platform("weibo", "Weibo"),
        contents=None,
        source_id="123",
        title="Sample post",
        url="https://m.weibo.cn/detail/123",
        author=Author("Author", avatar=MediaSource(load_avatar)),
        cover=ImageContent(
            MediaSource.from_url(
                "https://wx1.sinaimg.cn/thumb150/sample.jpg", load_cover
            )
        ),
    )
    unavailable = Post(
        Platform("weibo", "Weibo"),
        contents=None,
        source_id="456",
        title="Unavailable cover",
        url="https://m.weibo.cn/detail/456",
        cover=ImageContent(MediaSource(load_missing)),
    )
    no_cover = Post(
        Platform("weibo", "Weibo"),
        contents=None,
        source_id="789",
        title="No cover",
        url="https://m.weibo.cn/detail/789",
    )
    extra = Post(
        candidate.platform,
        contents=None,
        source_id="999",
        title="Fourth candidate in the platform page",
        url="https://m.weibo.cn/detail/999",
    )
    results = [candidate, unavailable, no_cover, extra]
    monkeypatch.setattr(
        controller.service, "searchable_platforms", lambda: [Platform("weibo", "微博")]
    )
    search = AsyncMock(return_value=results)
    monkeypatch.setattr(controller.service, "search", search)

    with bind_request({"platform": "weibo", "keyword": "query"}):
        response = await controller.search()

    assert response.status_code == 200
    page = json.loads(bytes(response.body))
    result, missing, plain, fourth = page["items"]
    assert page["next_page"] == 2
    assert fourth["url"] == extra.url
    search.assert_awaited_once_with("weibo", "query", page=1, count=3)
    assert len(results) == 4
    assert [entry.post for entry in controller._search_candidates.values()] == results
    key = result["candidate_id"]
    assert result["cover"]["url"] is None
    assert result["author"]["avatar"]["url"] is None
    assert missing["url"] == unavailable.url
    assert plain["candidate_id"]
    assert plain["cover"] is None
    assert plain["duration"] is None
    assert plain["view_count"] is None
    load_cover.assert_not_called()
    load_missing.assert_not_called()

    with bind_request(query=f"id={key}", username="other"):
        assert (await controller.search_thumbnail()).status_code == 404
    with bind_request(query=f"id={key}&kind=avatar", username="other"):
        assert (await controller.search_thumbnail()).status_code == 404
    load_cover.assert_not_called()
    load_avatar.assert_not_called()

    with bind_request(query=f"id={key}"):
        response = await controller.search_thumbnail()
    load_cover.assert_awaited_once_with()
    assert response.status_code == 200
    published = json.loads(bytes(response.body))
    assert published["status"] == "ready"
    assert published["url"].startswith("/api/v1/files/tokens/")
    token = published["url"].rsplit("/", 1)[-1]
    preview = await get_token_file(token, FileService())
    assert Path(preview.path) == cover.resolve()
    assert preview.headers["content-type"] == "image/jpeg"
    load_avatar.assert_not_called()

    with bind_request(query=f"id={key}&kind=avatar"):
        response = await controller.search_thumbnail()
    assert response.status_code == 200
    load_avatar.assert_awaited_once_with()
    token = json.loads(bytes(response.body))["url"].rsplit("/", 1)[-1]
    preview = await get_token_file(token, FileService())
    assert Path(preview.path) == avatar.resolve()

    with bind_request(query=f"id={missing['candidate_id']}"):
        response = await controller.search_thumbnail()
    assert response.status_code == 404
    assert json.loads(bytes(response.body))["message"] == "mediaUnavailable"
    load_missing.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_comment_preview_reports_its_limit_without_offering_a_next_page(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    controller.config.collection.max_comments = 5
    post = Post(
        Platform("bilibili", "Bilibili"),
        comments=[Comment("Author", contents=(TextContent("Preview"),))],
        comment_count=737,
        comment_thread=CommentThread("1", "42", state="preview_only"),
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    job = ParseJob(owner="owner")

    await controller._parse_job(job, "video URL")

    assert job.result["comments"][0]["contents"] == [{"text": "Preview"}]
    assert job.result["comment_state"] == "commentPreviewOnly"
    assert job.result["comment_cursor"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "position", "can_load"),
    [("end", None, False), ("retry_first", None, True), ("more", 0, True)],
)
async def test_initial_comment_state_controls_whether_webui_can_load(
    controller: WebController,
    monkeypatch: pytest.MonkeyPatch,
    state,
    position,
    can_load,
):
    controller.config.collection.max_comments = 5
    thread = CommentThread("video", "42", state=state, next_position=position)
    post = Post(Platform("bilibili", "Bilibili"), comment_thread=thread)
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    load = AsyncMock(return_value=Page(()))
    monkeypatch.setattr(controller.service, "get_comment_page", load)
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job

    await controller._parse_job(job, "video URL")

    cursor = job.result["comment_cursor"]
    if not can_load:
        assert cursor is None and not job.comment_cursors
        return
    assert cursor
    with bind_request(query=f"id=post&cursor={cursor}"):
        assert (await controller.comments()).status_code == 200
    load.assert_awaited_once_with("bilibili", thread, position)


@pytest.mark.asyncio
async def test_comment_pages_are_private_retryable_and_keep_the_next_position(
    controller: WebController, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    controller.config.collection.max_comments = 1
    thread = CommentThread("video", "42", state="more", next_position="first-offset")
    inline = Comment("Pinned", source_id="1", contents=(TextContent("First"),))
    image = tmp_path / "reply.png"
    Image.new("RGB", (1, 1)).save(image)
    reply = Comment(
        "Reply author",
        contents=(TextContent("Reply"), ImageContent(MediaSource.from_path(image))),
    )
    new = Comment(
        "Viewer", source_id="2", contents=(TextContent("Second"),), replies=(reply,)
    )
    buffered = Comment("Viewer", source_id="3", contents=(TextContent("Buffered"),))
    post = Post(
        Platform("bilibili", "Bilibili"),
        comments=[inline, buffered],
        comment_thread=thread,
    )
    parse = AsyncMock(return_value=post)
    load = AsyncMock(
        side_effect=[
            TimeoutError,
            Page((inline,), next_position="offset"),
            Page((inline, new), total=3),
        ]
    )
    monkeypatch.setattr(controller.service, "parse_url", parse)
    monkeypatch.setattr(controller.service, "get_comment_page", load)
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "video URL")
    assert job.result["comment_preview_limit"] == 1
    assert [comment["source_id"] for comment in job.result["comments"]] == ["1", "3"]
    load.assert_not_awaited()
    cursor = job.result["comment_cursor"]
    assert cursor
    query = f"id=post&cursor={cursor}"

    with bind_request(query=query, username="other"):
        assert (await controller.comments()).status_code == 404
    controller.jobs["other-post"] = ParseJob(owner="owner")
    with bind_request(query=f"id=other-post&cursor={cursor}"):
        assert (await controller.comments()).status_code == 400
    load.assert_not_awaited()
    with bind_request(query=query):
        assert (await controller.comments()).status_code == 502
        first = json.loads(bytes((await controller.comments()).body))
        assert first["comments"] == []
        assert first["next_cursor"]
        assert json.loads(bytes((await controller.comments()).body)) == first
    load.assert_awaited_with("bilibili", thread, "first-offset")
    assert load.await_count == 2

    with bind_request(query=f"id=post&cursor={first['next_cursor']}"):
        response, replay = await asyncio.gather(
            controller.comments(), controller.comments()
        )
    final = json.loads(bytes(response.body))
    assert json.loads(bytes(replay.body)) == final
    assert [item["source_id"] for item in final["comments"]] == ["2"]
    reply = final["comments"][0]["replies"][0]
    assert reply["contents"][0] == {"text": "Reply"}
    media_index = reply["contents"][1]["media"]
    assert final["media"][media_index]["status"] == "ready"
    assert final["comment_count"] == 3
    assert final["next_cursor"] is None
    with bind_request(query=query):
        assert (await controller.comments()).status_code == 400
    load.assert_awaited_with("bilibili", thread, "offset")
    assert load.await_count == 3


@pytest.mark.asyncio
async def test_comment_scroll_stops_when_upstream_repeats_a_batch(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    controller.config.collection.max_comments = 1
    thread = CommentThread("article", "42", state="more", next_position=2)
    post = Post(Platform("csdn", "CSDN"), comment_thread=thread)
    batch = (Comment("Reader", contents=(TextContent("Another comment"),)),)
    load = AsyncMock(
        side_effect=[Page(batch, next_position=3), Page(batch, next_position=4)]
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    monkeypatch.setattr(controller.service, "get_comment_page", load)
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "article URL")
    cursor = job.result["comment_cursor"]

    with bind_request(query=f"id=post&cursor={cursor}"):
        second = json.loads(bytes((await controller.comments()).body))
    with bind_request(query=f"id=post&cursor={second['next_cursor']}"):
        assert (await controller.comments()).status_code == 502

    load.assert_awaited_with("csdn", thread, 3)


@pytest.mark.asyncio
async def test_selected_search_post_fills_missing_parse_metadata(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    platform = Platform("bilibili", "Bilibili")
    candidate = Post(
        platform,
        title="Search title",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        author=Author("Search creator"),
        contents=None,
        duration=0,
        view_count=0,
    )
    parsed = Post(platform, title="Parsed title", contents=[TextContent("Parsed body")])
    parse_url = AsyncMock(return_value=parsed)
    monkeypatch.setattr(controller.service, "parse_url", parse_url)
    monkeypatch.setattr(controller.service, "searchable_platforms", lambda: [platform])
    monkeypatch.setattr(controller.service, "enabled_platforms", lambda: [platform])
    monkeypatch.setattr(
        controller.service, "search", AsyncMock(return_value=[candidate])
    )
    with bind_request({"platform": platform.name, "keyword": "query"}):
        response = await controller.search()
    (item,) = json.loads(bytes(response.body))["items"]
    assert item["duration"] == 0
    assert item["view_count"] == 0

    payload = {
        "text": candidate.url,
        "platform": platform.name,
        "candidate_id": item["candidate_id"],
    }
    with bind_request(payload):
        response = await controller.parse()
    job = controller.jobs[json.loads(bytes(response.body))["id"]]
    await job.task
    parse_url.assert_awaited_once_with(candidate.url, platform_name=platform.name)
    assert job.result["title"] == "Parsed title"
    assert job.result["author"]["name"] == "Search creator"
    assert job.items[0].to_payload()["text"] == "Parsed body"

    with bind_request(payload, username="other"):
        response = await controller.parse()
    other_job = controller.jobs[json.loads(bytes(response.body))["id"]]
    await other_job.task
    assert other_job.result["author"] is None


@pytest.mark.asyncio
async def test_expired_search_candidate_falls_back_to_url_parse(
    controller: WebController, monkeypatch: pytest.MonkeyPatch
):
    platform = Platform("bilibili", "Bilibili")
    candidate = Post(
        platform,
        title="Search title",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        contents=None,
    )
    parsed = Post(platform, title="Parsed title", contents=[TextContent("Parsed body")])
    parse_url = AsyncMock(return_value=parsed)
    parse_search_result = AsyncMock()
    monkeypatch.setattr(controller.service, "parse_url", parse_url)
    monkeypatch.setattr(controller.service, "parse_search_result", parse_search_result)
    monkeypatch.setattr(controller.service, "searchable_platforms", lambda: [platform])
    monkeypatch.setattr(controller.service, "enabled_platforms", lambda: [platform])
    monkeypatch.setattr(
        controller.service, "search", AsyncMock(return_value=[candidate])
    )
    clock = [100.0]
    monkeypatch.setattr(web_controller, "monotonic", lambda: clock[0])

    with bind_request({"platform": platform.name, "keyword": "query"}):
        response = await controller.search()
    (item,) = json.loads(bytes(response.body))["items"]
    key = item["candidate_id"]
    clock[0] += controller.config.result_ttl + 1

    with bind_request(query=f"id={key}"):
        thumbnail = await controller.search_thumbnail()
    assert thumbnail.status_code == 404
    assert json.loads(bytes(thumbnail.body))["message"] == "expiredResult"

    payload = {
        "text": candidate.url,
        "platform": platform.name,
        "candidate_id": key,
    }
    with bind_request(payload):
        response = await controller.parse()
    job = controller.jobs[json.loads(bytes(response.body))["id"]]
    await job.task

    parse_search_result.assert_not_awaited()
    parse_url.assert_awaited_once_with(candidate.url, platform_name=platform.name)
    assert job.result["title"] == "Parsed title"
    assert job.items[0].to_payload()["text"] == "Parsed body"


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


class _TranslationProvider:
    def __init__(self, text: str = '{"language_code":"en","text":"你好世界"}') -> None:
        self.text = text
        self.calls: list[dict[str, object]] = []

    async def text_chat(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        return SimpleNamespace(completion_text=self.text)

    def meta(self) -> SimpleNamespace:
        return SimpleNamespace(id="fake-translation", provider_type="chat_completion")


@pytest.mark.asyncio
async def test_web_comment_batch_preserves_partial_translations_and_reuses_cache(
    controller, monkeypatch
):
    controller.config.translate.enable = True
    provider = _TranslationProvider(
        '{"0":{"language_code":"en","text":"谢谢"},'
        '"1":{"text":"缺少语言"},'
        '"99":{"language_code":"en","text":"不属于本次请求"}}'
    )
    translator = controller.service.translator
    monkeypatch.setattr(translator, "_get_provider", AsyncMock(return_value=provider))
    post = Post(
        Platform("x", "X"),
        contents=[TextContent("Post body")],
        comments=[
            Comment(
                "Reader",
                contents=(TextContent("Thanks for sharing"),),
                language_code="en",
                replies=(
                    Comment(
                        "Reply",
                        contents=(TextContent("Good news to me"),),
                        language_code="en",
                    ),
                ),
            )
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "https://x.com/a/status/1")
    assert job.result is not None
    body_key = job.items[job.result["items"][0]].fields["translation_key"]
    comment = job.result["comments"][0]
    first = comment["translation_key"]
    second = comment["replies"][0]["translation_key"]
    request = {"id": "post", "keys": [first, second, body_key], "comments": True}
    with bind_request(request, username="other-user"):
        assert (await controller.translate()).status_code == 404
    with bind_request(request, username="owner"):
        response = await controller.translate()
    assert response.status_code == 200
    expected = {first: {"text": "谢谢", "language_code": "en"}}
    assert json.loads(bytes(response.body)) == {"translations": expected}
    assert len(provider.calls) == 1
    assert json.loads(str(provider.calls[0]["prompt"])) == {
        "0": "Thanks for sharing",
        "1": "Good news to me",
    }

    controller.config.translate.max_input_chars = 20
    with bind_request(request, username="owner"):
        response = await controller.translate()
    assert json.loads(bytes(response.body)) == {
        "translations": expected,
        "too_large": True,
    }
    assert len(provider.calls) == 1

    controller.config.translate.max_input_chars = len('{"0":"Good news to me"}')
    provider.text = '{"0":{"language_code":"en","text":"好消息"}}'
    with bind_request(request, username="owner"):
        response = await controller.translate()
    expected[second] = {"text": "好消息", "language_code": "en"}
    assert json.loads(bytes(response.body)) == {"translations": expected}
    assert len(provider.calls) == 2
    assert json.loads(str(provider.calls[1]["prompt"])) == {"0": "Good news to me"}

    with bind_request(request, username="owner"):
        response = await controller.translate()
    assert json.loads(bytes(response.body)) == {"translations": expected}
    assert len(provider.calls) == 2


@pytest.mark.asyncio
async def test_web_translate_registered_text_and_reuses_cache(controller, monkeypatch):
    controller.config.translate.enable = True
    controller.config.translate.card_auto = False
    provider = _TranslationProvider()
    monkeypatch.setattr(
        controller.service.translator,
        "_get_provider",
        AsyncMock(return_value=provider),
    )
    post = Post(
        Platform("x", "X"),
        contents=[MarkdownContent("Hello world")],
        comments=[
            Comment("Reader", contents=(TextContent("Comment text"),)),
            Comment(
                "Same language",
                contents=(TextContent("好的"),),
                replies=(Comment("Reply", contents=(TextContent("謝謝"),)),),
            ),
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "https://x.com/a/status/1")
    assert job.result is not None
    result = job.result
    text_index = result["items"][0]
    text_key = job.items[text_index].fields["translation_key"]
    comment_key = result["comments"][0]["translation_key"]
    assert isinstance(text_key, str) and text_key
    assert isinstance(comment_key, str) and comment_key

    with bind_request(query="id=post", username="owner"):
        response = await controller.result()
    payload = json.loads(bytes(response.body))
    assert payload["translation_on_demand"] is True
    assert payload["media"][text_index]["translation_key"] == text_key
    assert payload["result"]["comments"][0]["translation_key"] == comment_key
    same_language = payload["result"]["comments"][1]
    assert same_language["translation_key"] is None
    assert same_language["replies"][0]["translation_key"] is None

    with bind_request({"id": "post", "keys": [text_key]}, username="owner"):
        response = await controller.translate()
    assert response.status_code == 200
    entry = json.loads(bytes(response.body))["translations"][text_key]
    assert entry["text"] == "你好世界"
    assert entry["language_code"] == "en"
    assert "html" in entry
    assert len(provider.calls) == 1
    assert set(provider.calls[0]) == {"prompt", "system_prompt"}
    assert provider.calls[0]["prompt"] == "Hello world"

    with bind_request({"id": "post", "keys": [text_key]}, username="owner"):
        response = await controller.translate()
    assert response.status_code == 200
    assert len(provider.calls) == 1

    with bind_request({"id": "post", "keys": [comment_key]}, username="owner"):
        response = await controller.translate()
    assert response.status_code == 200
    entry = json.loads(bytes(response.body))["translations"][comment_key]
    assert entry["text"] == "你好世界"
    assert "html" not in entry
    assert len(provider.calls) == 2


@pytest.mark.asyncio
async def test_web_comment_translation_ignores_sticker_alt_tokens(
    controller, monkeypatch
):
    controller.config.translate.enable = True
    sticker = MediaSource.from_path(Path("sticker.webp"))
    post = Post(
        Platform("kuaishou", "Kuaishou"),
        comments=[
            Comment(
                "中文贴图",
                contents=(
                    TextContent("哈哈 "),
                    StickerContent(sticker, "[Poppin Party表情包_微笑]"),
                    TextContent(" 太好笑了"),
                ),
            ),
            Comment(
                "纯贴图",
                contents=(StickerContent(sticker, "[Poppin Party表情包_微笑]"),),
            ),
            Comment(
                "English sticker",
                contents=(
                    TextContent("So funny "),
                    StickerContent(sticker, "[Poppin Party表情包_笑]"),
                ),
            ),
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "https://example.org/post")

    assert job.result is not None
    comments = job.result["comments"]
    assert comments[0]["translation_key"] is None
    assert comments[1]["translation_key"] is None
    key = comments[2]["translation_key"]
    assert isinstance(key, str) and key
    assert job.translation_sources[key].text == "So funny "


@pytest.mark.asyncio
async def test_web_parse_returns_busy_when_job_slots_are_not_evictable(controller):
    controller.jobs = {
        f"job-{index}": ParseJob(owner="owner", status="done")
        for index in range(64)
    }
    with bind_request({"text": "https://example.org/post"}, username="owner"):
        response = await controller.parse()

    assert response.status_code == 429


@pytest.mark.asyncio
async def test_web_translate_guards_disabled_owner_and_unregistered_text(
    controller, monkeypatch
):
    provider = _TranslationProvider()
    monkeypatch.setattr(
        controller.service.translator,
        "_get_provider",
        AsyncMock(return_value=provider),
    )
    post = Post(Platform("x", "X"), contents=[TextContent("Hello world")])
    other_post = Post(Platform("x", "X"), contents=[TextContent("Different text")])
    monkeypatch.setattr(
        controller.service, "parse_url", AsyncMock(side_effect=[post, post, other_post])
    )
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "video URL")
    assert job.items[0].fields.get("translation_key") is None

    with bind_request({"id": "post", "keys": ["anything"]}, username="owner"):
        assert (await controller.translate()).status_code == 403
    assert provider.calls == []

    controller.config.translate.enable = True
    enabled = ParseJob(owner="owner")
    controller.jobs["enabled"] = enabled
    await controller._parse_job(enabled, "video URL")
    key = enabled.items[0].fields["translation_key"]
    assert isinstance(key, str) and key

    with bind_request({"id": "missing", "keys": [key]}, username="owner"):
        assert (await controller.translate()).status_code == 404
    with bind_request({"id": "enabled", "keys": [key]}, username="intruder"):
        assert (await controller.translate()).status_code == 404

    invalid_payloads = [
        [],
        {"id": "enabled"},
        {"id": "enabled", "keys": []},
        {"id": "enabled", "keys": "short"},
        {"id": "enabled", "keys": ["x" * 65]},
        {"id": "enabled", "keys": [f"k{index}" for index in range(65)]},
        {"id": "enabled", "keys": ["unknown"]},
    ]
    for payload in invalid_payloads:
        with bind_request(payload, username="owner"):
            assert (await controller.translate()).status_code == 400
    assert provider.calls == []

    other = ParseJob(owner="owner")
    controller.jobs["other"] = other
    await controller._parse_job(other, "video URL")
    other_key = other.items[0].fields["translation_key"]
    with bind_request({"id": "enabled", "keys": [other_key]}, username="owner"):
        assert (await controller.translate()).status_code == 400
    assert provider.calls == []


@pytest.mark.asyncio
async def test_web_registers_chinese_text_for_non_chinese_target(
    controller, monkeypatch
):
    controller.config.translate.enable = True
    controller.config.translate.target_language = "EN-gb"
    provider = _TranslationProvider(
        '{"language_code":"zh-Hant-TW","text":"Hello world"}'
    )
    monkeypatch.setattr(
        controller.service.translator,
        "_get_provider",
        AsyncMock(return_value=provider),
    )
    post = Post(
        Platform("x", "X"),
        language_code="zh-Hant-TW",
        contents=[TextContent("這是中文內容")],
        comments=[
            Comment("Reader", contents=(TextContent("Lovely!"),), language_code="en-GB")
        ],
    )
    monkeypatch.setattr(controller.service, "parse_url", AsyncMock(return_value=post))
    job = ParseJob(owner="owner")
    controller.jobs["post"] = job
    await controller._parse_job(job, "video URL")
    key = job.items[0].fields["translation_key"]
    assert isinstance(key, str) and key
    assert job.result is not None
    assert job.result["comments"][0]["translation_key"] is None

    with bind_request({"id": "post", "keys": [key]}, username="owner"):
        response = await controller.translate()
    assert response.status_code == 200
    entry = json.loads(bytes(response.body))["translations"][key]
    assert entry["text"] == "Hello world"
    assert entry["language_code"] == "zh-Hant-TW"
    system_prompt = provider.calls[0]["system_prompt"]
    assert isinstance(system_prompt, str)
    assert "翻译为 en-GB，" in system_prompt
