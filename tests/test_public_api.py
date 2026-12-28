"""Test the cross-plugin media parser service."""

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from astrbot.api.star import Context, ServiceUnavailableError
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.service_contract import discover_service_names
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope
from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.exception import SizeLimitException
from data.plugins.astrbot_plugin_parser.core.models import (
    AudioContent,
    Author,
    Comment,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LiveRoomContent,
    MarkdownContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.public_api import MediaParserImpl
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.main import ParserPlugin
from data.plugins.astrbot_plugin_parser.service_protocol import MediaParser


@pytest.mark.asyncio
async def test_plugin_publishes_media_parser_and_reacquires_after_reload(
    plugin_dir: Path,
):
    metadata = yaml.safe_load(
        (plugin_dir / "metadata.yaml").read_text(encoding="utf-8")
    )
    owner = StarMetadata(name=metadata["name"], author=metadata["author"])
    registry = PluginServiceRegistry()
    plugin = object.__new__(ParserPlugin)
    plugin.context = Mock(spec=Context, service=registry)
    service = Mock(spec=ParserService)
    plugin.service = service
    plugin.sender = Mock(spec=MessageSender, renderer=Mock(spec=PostCardRenderer))
    bilibili = Platform("bilibili", "Bilibili")
    zhihu = Platform("zhihu", "Zhihu")
    service.enabled_platforms.return_value = [bilibili, zhihu]
    service.searchable_platforms.return_value = [bilibili]

    assert discover_service_names(plugin_dir) == ["media-parser"]
    assert owner.plugin_id == "饰乐/astrbot_plugin_parser"
    with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
        await plugin.initialize()
        assert not registry.probe(owner.plugin_id, "media-parser")
    service.initialize.assert_awaited_once()

    parser = cast(
        MediaParser, await registry.require(owner.plugin_id, "media-parser", timeout=0)
    )
    assert await parser.list_platforms() == [
        {"name": "bilibili", "display_name": "Bilibili", "supports_search": True},
        {"name": "zhihu", "display_name": "Zhihu", "supports_search": False},
    ]

    registry._remove(owner)
    with pytest.raises(ServiceUnavailableError):
        await parser.list_platforms()
    with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
        await plugin.initialize()
    reloaded = cast(
        MediaParser, await registry.require(owner.plugin_id, "media-parser", timeout=0)
    )
    assert reloaded is not parser
    assert len(await reloaded.list_platforms()) == 2


@pytest.mark.asyncio
async def test_search_and_parse_return_the_same_post_fields():
    cover_url = "https://cdn.example.invalid/cover.jpg"
    load_cover = AsyncMock()
    result = Post(
        Platform("bilibili", "Bilibili"),
        contents=None,
        source_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        author=Author(
            "Creator", source_id="42", profile_url="https://space.bilibili.com/42"
        ),
        updated_at=1700000000,
        tags=("Example",),
        cover=ImageContent(MediaSource.from_url(cover_url, load_cover)),
        duration=0,
        view_count=0,
        like_count=0,
        share_count=12,
    )
    service = Mock(spec=ParserService)
    service.search_with_fallback.return_value = [result]
    service.parse_url.return_value = replace(result, contents=[])
    parser = MediaParserImpl(service)

    (candidate,) = await parser.search(" example ", page=2, limit=3)
    assert json.loads(json.dumps(candidate)) == {
        "platform": {"name": "bilibili", "display_name": "Bilibili"},
        "source_id": "BV1xx411c7mD",
        "url": result.url,
        "title": "Example",
        "summary": "",
        "author": {
            "name": "Creator",
            "source_id": "42",
            "profile_url": "https://space.bilibili.com/42",
            "description": "",
            "avatar": None,
        },
        "timestamp": None,
        "updated_at": 1700000000,
        "tags": ["Example"],
        "cover": {
            "url": cover_url,
            "path": None,
            "filename": None,
            "format": None,
            "size_bytes": None,
            "error": None,
        },
        "contents": None,
        "text": None,
        "duration": 0,
        "view_count": 0,
        "like_count": 0,
        "share_count": 12,
    }
    parsed = await parser.parse(result.url)
    assert parsed == {**candidate, "contents": [], "text": ""}
    load_cover.assert_not_awaited()
    service.search_with_fallback.assert_awaited_once_with(
        "example", platform_name="", page=2, count=3
    )


@pytest.mark.asyncio
async def test_parse_exposes_markdown_through_the_text_contract():
    markdown = "> Quote\n\n~~~python\n    print(42)\n~~~"
    result = Post(
        Platform("cnblogs", "CNBlogs"),
        contents=[TextContent("Introduction"), MarkdownContent(markdown)],
    )
    service = Mock(spec=ParserService)
    service.parse_url.return_value = result

    payload = await MediaParserImpl(service).parse("https://example.invalid/article")

    assert payload["text"] == f"Introduction\n{markdown}"
    assert payload["contents"] == [
        {"kind": "text", "text": "Introduction"},
        {"kind": "markdown", "text": markdown},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name", ["ncm", "qqmusic"])
async def test_parse_rebuilds_default_quality_for_noninteractive_music(
    platform_name: str,
):
    source = MediaSource.from_url(
        f"https://cdn.example.invalid/{platform_name}.mp3", AsyncMock()
    )
    rebuild = AsyncMock(
        return_value=Post(
            Platform(platform_name, platform_name),
            title="Song",
            contents=[AudioContent(source)],
        )
    )
    prompt_post = Post(
        Platform(platform_name, platform_name),
        title="Song",
        extra={"quality_prompt": {"default": "320", "rebuild": rebuild}},
    )
    service = Mock(spec=ParserService)
    service.parse_url.return_value = prompt_post

    result = await MediaParserImpl(service).parse("https://example.invalid/song")

    rebuild.assert_awaited_once_with("320")
    assert result["platform"]["name"] == platform_name
    assert result["contents"][0]["kind"] == "audio"


@pytest.mark.asyncio
async def test_parse_preserves_live_room_fields_and_approximate_counts():
    image = ImageContent(
        MediaSource.from_url("https://example.invalid/live.jpg", AsyncMock())
    )
    service = Mock(spec=ParserService)
    service.parse_url.return_value = Post(
        Platform("sample", "Sample"),
        like_count=17000,
        approximate_counts={"like_count": "17K"},
        contents=[
            LiveRoomContent(
                status="live",
                viewer_count=0,
                categories=("Games",),
                tags=("Speedrun",),
                cover=image,
                keyframe=image,
            )
        ],
    )

    response = await MediaParserImpl(service).parse("https://example.invalid/live")

    assert response["approximate_counts"] == {"like_count": "17K"}
    (room,) = response["contents"]
    assert (room["kind"], room["live_status"], room["viewer_count"]) == (
        "live_room",
        "live",
        0,
    )
    assert room["categories"] == ["Games"]
    assert room["tags"] == ["Speedrun"]
    assert room["cover"] == room["keyframe"]
    assert room["cover"]["url"] == image.source.url


@pytest.mark.asyncio
async def test_parse_exposes_comment_media_replies_and_gallery_soundtrack(
    make_parser_config, monkeypatch, tmp_path
):
    service = ParserService(make_parser_config("bilibili"))
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    image_url = "https://cdn.example.invalid/photo.png"
    audio_url = "https://cdn.example.invalid/soundtrack.mp3"
    image_path = tmp_path / "photo.png"
    image_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    audio_path = tmp_path / "soundtrack.mp3"
    audio_path.write_bytes(b"ID3example")
    load_image = AsyncMock(return_value=image_path)
    load_audio = AsyncMock(return_value=audio_path)
    photo = MediaSource.from_url(image_url, load_image)
    audio = MediaSource.from_url(audio_url, load_audio)
    post = Post(
        Platform("bilibili", "Bilibili"),
        device="iPhone",
        contents=[
            TextContent("Before"),
            GalleryContent(
                (ImageContent(photo),), background_audio=audio, background_start=2.75
            ),
            AudioContent(audio, title="Song", duration=42.5, transcript="Lyrics"),
            TextContent("After"),
        ],
        comments=[
            Comment(
                "Reader",
                source_id="100",
                avatar=photo,
                contents=(TextContent("A comment"), StickerContent(photo, "[wave]")),
                replies=(
                    Comment(
                        "Author",
                        source_id="101",
                        reply_id="100",
                        reply_name="Reader",
                        contents=(ImageContent(photo),),
                    ),
                ),
                pinned=True,
                like_count=2,
                author_replied=True,
            )
        ],
        comment_count=12,
    )
    monkeypatch.setattr(service, "parse_url", AsyncMock(return_value=post))
    parser = MediaParserImpl(service)

    preview = await parser.parse(url)
    assert [item["kind"] for item in preview["contents"]] == [
        "text",
        "image",
        "audio",
        "text",
    ]
    item = preview["contents"][2]
    assert (item["title"], item["duration"], item["transcript"]) == (
        "Song",
        42.5,
        "Lyrics",
    )
    assert preview["text"] == "Before\nAfter"
    load_image.assert_not_awaited()
    load_audio.assert_not_awaited()

    result = await parser.parse(url, download_media=True)
    assert result["device"] == "iPhone"
    (gallery,) = result["galleries"]
    assert (
        gallery["start_index"],
        gallery["item_count"],
        gallery["background_start"],
    ) == (1, 1, 2.75)
    assert gallery["background_audio"]["url"] == audio_url
    assert gallery["background_audio"]["path"] == str(audio_path)
    assert result["comment_count"] == 12
    (comment,) = result["comments"]
    (reply,) = comment["replies"]
    assert (comment["author"], comment["pinned"], comment["like_count"]) == (
        "Reader",
        True,
        2,
    )
    assert comment["author_replied"] is True
    assert comment["contents"][0]["text"] == "A comment"
    assert comment["contents"][1]["text"] == "[wave]"
    assert (reply["author"], reply["reply_name"]) == ("Author", "Reader")
    assert (comment["source_id"], reply["source_id"], reply["reply_id"]) == (
        "100",
        "101",
        "100",
    )
    assert (
        comment["avatar"]
        == comment["contents"][1]["media"]
        == reply["contents"][0]["media"]
        == result["contents"][1]["media"]
    )
    assert comment["avatar"]["path"] == str(image_path)
    load_image.assert_awaited_once_with()
    load_audio.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_parse_loads_shared_assets_once_and_keeps_partial_results(
    make_parser_config: Callable[[str], PluginConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    service = ParserService(make_parser_config("bilibili"))
    url = "https://www.bilibili.com/video/BV1xx411c7mD"
    image_url = "https://example.invalid/cover.png"
    cover_path = tmp_path / "cover.png"
    cover_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    cover_loader = AsyncMock(return_value=cover_path)
    cover = MediaSource.from_url(image_url, cover_loader, filename="Preview.jpg")
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(b"video")
    video_loader = AsyncMock(return_value=video_path)
    denied_loader = AsyncMock(side_effect=SizeLimitException)
    platform = Platform("bilibili", "Bilibili")
    result = Post(
        platform,
        url=url,
        title="Example",
        author=Author("Example author", avatar=cover),
        cover=ImageContent(cover),
        contents=[
            TextContent("First"),
            VideoContent(
                MediaSource(video_loader),
                cover=cover,
                title="Video title",
                duration=90,
                description="Author description",
                ai_summary="Raw summary",
            ),
            PostReferenceContent(
                Post(
                    platform,
                    contents=[
                        ImageContent(cover, dimensions=(16, 9)),
                        PostReferenceContent(
                            Post(platform, contents=[TextContent("Second-level post")]),
                            relation="quote",
                        ),
                        PostReferenceContent(
                            Post(
                                platform,
                                contents=[
                                    VideoContent(MediaSource.from_path(video_path))
                                ],
                                comments=[Comment("Video viewer", source_id="321")],
                            ),
                            relation="embed",
                        ),
                    ],
                ),
                relation="repost",
            ),
            FileContent(
                MediaSource(denied_loader, filename="big.zip"),
                description="Archive contents",
            ),
        ],
    )
    parse_url = AsyncMock(return_value=result)
    monkeypatch.setattr(service, "parse_url", parse_url)
    parser = MediaParserImpl(service)

    preview = await parser.parse(url)
    assert preview["contents"][1].get("media") == {
        "url": None,
        "path": None,
        "filename": None,
        "format": None,
        "size_bytes": None,
        "error": None,
    }
    cover_loader.assert_not_awaited()
    video_loader.assert_not_awaited()
    denied_loader.assert_not_awaited()

    post = await parser.parse(url, platform="bilibili", download_media=True)
    assert json.loads(json.dumps(post)) == post
    assert [item["kind"] for item in post["contents"]] == [
        "text",
        "video",
        "post_reference",
        "file",
    ]
    video, reference, attachment = post["contents"][1:]
    assert post["text"] == "First\nAuthor description\nRaw summary\nArchive contents"
    assert attachment["description"] == "Archive contents"
    assert video["description"] == "Author description"
    assert video["ai_summary"] == "Raw summary"
    assert (video["title"], video["duration"]) == ("Video title", 90)
    video_asset = video.get("media")
    file_asset = attachment.get("media")
    assert video_asset is not None and video_asset["path"] == str(video_path)
    assert file_asset is not None and file_asset["error"] == "limit"
    assert file_asset["filename"] == "big.zip"
    assert post["author"] is not None
    assert reference["relation"] == "repost"
    assert "comments" not in reference["post"]
    original_image, nested, embedded = reference["post"]["contents"]
    assert (original_image["width"], original_image["height"]) == (16, 9)
    assert (nested["kind"], nested["relation"]) == ("post_reference", "quote")
    assert nested["post"]["text"] == "Second-level post"
    assert (embedded["kind"], embedded["relation"]) == ("post_reference", "embed")
    assert embedded["post"]["comments"][0]["source_id"] == "321"
    assert embedded["post"]["contents"][0]["media"]["path"] == str(video_path)
    assert (
        post["author"]["avatar"]
        == post["cover"]
        == original_image["media"]
        == video.get("cover")
        == {
            "url": image_url,
            "path": str(cover_path),
            "filename": "Preview.png",
            "format": "png",
            "size_bytes": 8,
            "error": None,
        }
    )
    parse_url.assert_awaited_with(url, platform_name="bilibili")
    cover_loader.assert_awaited_once()
    video_loader.assert_awaited_once()
    denied_loader.assert_awaited_once()


@pytest.mark.asyncio
async def test_parse_keeps_ordered_image_descriptions_and_structured_links(
    make_parser_config, monkeypatch
):
    service = ParserService(make_parser_config("bilibili"))
    platform = Platform("bilibili", "Bilibili")
    url = "https://www.bilibili.com/read/cv123"
    source = MediaSource.from_url("https://example.invalid/image.jpg", AsyncMock())
    link_url = "https://www.bilibili.com/video/BV1xx411c7mD"
    parsed = Post(
        platform,
        url=url,
        view_count=123,
        contents=[
            TextContent("Before"),
            GalleryContent(
                (ImageContent(source, description="Image caption", alt="Image alt"),)
            ),
            TextContent("After"),
            LinkContent(
                link_url, title="A video", description="Video intro", preview=source
            ),
            VideoContent(
                MediaSource.from_url("https://example.invalid/video.mp4", AsyncMock()),
                view_count=0,
            ),
        ],
    )
    monkeypatch.setattr(service, "parse_url", AsyncMock(return_value=parsed))

    post = await MediaParserImpl(service).parse(url)

    before, image, after, link, video = post["contents"]
    assert post["view_count"] == 123
    assert video["view_count"] == 0
    assert before == {"kind": "text", "text": "Before"}
    assert image == {
        "kind": "image",
        "media": {
            "url": source.url,
            "path": None,
            "filename": None,
            "format": None,
            "size_bytes": None,
            "error": None,
        },
        "description": "Image caption",
        "alt": "Image alt",
    }
    assert after == {"kind": "text", "text": "After"}
    assert link == {
        "kind": "link",
        "url": link_url,
        "title": "A video",
        "description": "Video intro",
        "preview": image["media"],
    }
    assert (
        post["text"]
        == f"Before\nImage caption\nAfter\nA video\nVideo intro\n{link_url}"
    )
