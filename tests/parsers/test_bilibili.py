"""Test Bilibili content parsing."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlsplit

import pytest
from bilibili_api import live
from bilibili_api.comment import CommentResourceType, OrderType
from bilibili_api.dynamic import Dynamic
from bilibili_api.opus import Opus
from bilibili_api.video import (
    AudioStreamDownloadURL,
    MP4StreamDownloadURL,
    Video,
    VideoDownloadURLDataDetecter,
    VideoStreamDownloadURL,
)

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    DownloadException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    MediaSource,
    StickerContent,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import (
    parser as bilibili_module,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    case_params,
    download_calls,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("comments_mode", ["enabled", "disabled", "failure"])
async def test_video_comments_are_optional_and_keep_the_pinned_reply_first(
    make_parser, monkeypatch, downloader, comments_mode
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.rules.max_comments = 2 if comments_mode != "disabled" else 0
    url = CASES["bilibili"]["regular_video"].url
    bvid = urlsplit(url).path.rsplit("/", 1)[-1]
    video = Video(bvid=bvid)
    monkeypatch.setattr(parser, "_get_video", AsyncMock(return_value=video))
    metadata = {
        "bvid": bvid,
        "title": "Sample video",
        "desc": "The post body",
        "duration": 60,
        "owner": {"mid": 7, "name": "Alice", "face": ""},
        "stat": dict.fromkeys(
            ["view", "danmaku", "reply", "favorite", "coin", "share", "like"], 3
        ),
        "pubdate": 1700000000,
        "ctime": 1700000000,
    }
    monkeypatch.setattr(Video, "get_info", AsyncMock(return_value=metadata))

    avatar_url = "https://i0.hdslb.com/bfs/face/commenter.jpg"
    emote_url = "https://i0.hdslb.com/bfs/emote/example.png"
    picture_url = "https://i0.hdslb.com/bfs/reply/example.jpg"
    pinned = {
        "rpid": 1,
        "member": {"uname": "Alice", "avatar": avatar_url},
        "content": {
            "message": "Pinned [wave]",
            "emote": {"[wave]": {"url": emote_url}},
        },
        "ctime": 1700000000,
        "like": 1,
        "count": 5,
        "up_action": {"like": True, "reply": True},
        "replies": [{"member": {"uname": "Carol"}, "content": {"message": "A reply"}}],
    }
    hot = {
        "rpid": 2,
        "member": {"uname": "Bob", "avatar": "https://example.org/avatar.jpg"},
        "content": {
            "message": "",
            "pictures": [{"img_src": picture_url.replace("https:", "http:", 1)}],
        },
        "ctime": 1700000001,
        "like": 20,
    }
    fetch = AsyncMock(
        return_value={
            "cursor": {"all_count": 81},
            "top": {"upper": pinned},
            "top_replies": [{**pinned, "rpid_str": "1"}],
            "replies": [{"rpid": 9, "content": None}, hot, {**hot, "rpid": 3}],
        },
        side_effect=TimeoutError if comments_mode == "failure" else None,
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch)

    result = await parser.parse(*parser.search_url(url))

    assert result.text.endswith("The post body")
    assert len(result.video_contents) == 1
    if comments_mode == "enabled":
        assert result.comment_count == 81
        source = downloader.download.return_value
        assert result.comments == [
            Comment(
                "Alice",
                "Pinned [wave]",
                1700000000,
                1,
                source,
                body=(result.comments[0].body[0], StickerContent(source, "[wave]")),
                replies=(Comment("Carol", "A reply"),),
                reply_count=5,
                pinned=True,
                author_liked=True,
            ),
            Comment("Bob", "", 1700000001, 20, pictures=(source,)),
        ]
        assert isinstance(part := result.comments[0].body[0], TextContent)
        assert part.text == "Pinned "
        assert {call.args[0] for call in downloader.download.call_args_list} == {
            avatar_url,
            picture_url,
            emote_url,
        }
    else:
        assert result.comments == []
        assert result.comment_count == 3
        downloader.download.assert_not_called()
    if comments_mode == "disabled":
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once_with(
            video.get_aid(),
            CommentResourceType.VIDEO,
            order=OrderType.LIKE,
            credential=video.credential,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    case_params(
        "bilibili",
        *(
            name
            for name, case in CASES["bilibili"].items()
            if case.expected_part is not None
        ),
    ),
)
async def test_video_input_selects_expected_part(case: Case, make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parts = urlsplit(case.url.split()[0])
    video_id = parse_qs(parts.query).get(
        "bvid", [parts.path.rstrip("/").rsplit("/", 1)[-1]]
    )[0]
    identifiers = (
        {"bvid": video_id} if video_id.startswith("BV") else {"avid": int(video_id[2:])}
    )
    parse_video = AsyncMock(return_value=parser.result())
    monkeypatch.setattr(parser, "parse_video", parse_video)

    await parser.parse(*parser.search_url(case.url))

    parse_video.assert_awaited_once_with(**identifiers, page_num=case.expected_part)


@pytest.mark.asyncio
async def test_live_room_extracts_host_and_preview_images(
    make_parser, monkeypatch, downloader
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    cover = "https://cdn.example/cover.jpg"
    keyframe = "https://cdn.example/keyframe.jpg"
    get_room_info = AsyncMock(
        return_value={
            "room_info": {
                "title": "Live room",
                "cover": cover,
                "keyframe": keyframe,
                "tags": "games",
                "area_name": "Strategy",
                "parent_area_name": "Gaming",
            },
            "anchor_info": {
                "base_info": {"uname": "Alice", "face": "", "gender": ""},
                "live_info": {"level": 1, "level_color": 0, "score": 0},
            },
        }
    )
    monkeypatch.setattr(live.LiveRoom, "get_room_info", get_room_info)

    case = CASES["bilibili"]["live_room"]
    result = await parser.parse(*parser.search_url(case.url))

    assert result.title and "Live room" in result.title
    assert result.text and "Strategy" in result.text
    assert result.author and result.author.name == "Alice"
    room_id = urlsplit(case.url).path.strip("/")
    assert result.url and result.url.endswith(f"&cid={room_id}")
    assert len(result.img_contents) == 2
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        cover,
        keyframe,
    ]
    get_room_info.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("bilibili", "direct_part", "shared_part"))
@pytest.mark.parametrize("mode", ["mp4", "dash", "html5-fallback"])
async def test_bv_url_selects_requested_part(
    case: Case, mode, make_parser, monkeypatch, downloader, tmp_path
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    bvid = urlsplit(case.url).path.rstrip("/").rsplit("/", 1)[-1]
    cover = "https://cdn.example/part-two.jpg"
    video_url = "https://cdn.example/part-two.mp4"
    metadata = {
        "bvid": bvid,
        "title": "Sample series",
        "desc": "",
        "duration": 90,
        "owner": {"mid": 7, "name": "Alice", "face": ""},
        "stat": dict.fromkeys(
            ["view", "danmaku", "reply", "favorite", "coin", "share", "like"], 0
        ),
        "pubdate": 1700000000,
        "ctime": 1700000000,
        "pages": [
            {"part": "Part one", "ctime": 1700000000, "duration": 45},
            {
                "part": "Part two",
                "ctime": 1700000001,
                "duration": 45,
                "first_frame": cover,
                "dimension": {"width": 1920, "height": 1080},
            },
        ],
    }
    monkeypatch.setattr(Video, "get_info", AsyncMock(return_value=metadata))
    backup_url = "https://backup.example/part-two.mp4"
    audio_url = "https://cdn.example/part-two.m4a"
    audio_backup = "https://backup.example/part-two.m4a"
    audio_urls = (audio_url, audio_backup) if mode != "mp4" else ()
    extract = AsyncMock(return_value=((video_url, backup_url), audio_urls))
    monkeypatch.setattr(parser, "extract_download_urls", extract)
    mobile_url = "https://mobile.example/part-two.mp4"
    mobile_backup = "https://mobile-mirror.example/part-two.mp4"
    get_download_url = AsyncMock(
        return_value={
            "format": "mp4720",
            "durl": [{"url": mobile_url, "backup_url": [mobile_backup]}],
        }
    )
    monkeypatch.setattr(Video, "get_download_url", get_download_url)
    destination = tmp_path / "part-two.mp4"
    destination.write_bytes(b"video")
    cover_path = tmp_path / "part-two.jpg"
    cover_path.write_bytes(b"cover")
    cover_source = MediaSource.from_path(cover_path)
    release_video = asyncio.Event()

    async def download(*args, **kwargs):
        await release_video.wait()
        return destination

    fetch_video = AsyncMock(side_effect=download)

    def download_source(url, default_suffix="", **kwargs):
        if default_suffix == ".jpg":
            return cover_source
        return MediaSource(lambda: fetch_video(url, **kwargs))

    downloader.download.side_effect = download_source
    downloader.download_av_and_merge = AsyncMock(
        side_effect=DownloadException() if mode == "html5-fallback" else download
    )
    service = ParserService(parser.cfg)
    monkeypatch.setitem(service._parsers, parser.platform.name, parser)
    result = await service.parse_url(case.url, platform_name=parser.platform.name)
    extract.assert_not_awaited()
    fetch_video.assert_not_awaited()
    downloader.download_av_and_merge.assert_not_awaited()
    assert result.url == f"https://bilibili.com/{bvid}?p=2"
    assert result.title and "Part two" in result.title
    assert result.timestamp == 1700000001
    (video,) = result.video_contents
    assert video.duration == 45
    assert video.title == "Part two"
    assert video.dimensions == (1920, 1080)
    assert video.url == ""

    async with asyncio.timeout(3), aclosing(service.load_media(result)) as updates:
        cover_update = await anext(updates)
        assert cover_update.path == cover_path
        assert cover_update.size_bytes == len(b"cover")
        release_video.set()
        assert (await anext(updates)).path == destination
        assert [update async for update in updates] == []

    assert await video.source.get_path() == destination
    assert extract.call_args.kwargs["page_index"] == 1
    if audio_urls:
        downloader.download_av_and_merge.assert_awaited_once_with(
            video_url,
            audio_url,
            output_path=tmp_path / f"{bvid}-2.mp4",
            video_backups=(backup_url,),
            audio_backups=(audio_backup,),
            check_total_size=True,
        )
    if mode == "html5-fallback":
        get_download_url.assert_awaited_once_with(page_index=1, html5=True)
        fetch_video.assert_awaited_once_with(
            mobile_url,
            file_name=f"{bvid}-2.mp4",
            backup_urls=(mobile_backup,),
        )
        assert video.url == mobile_url
    elif mode == "mp4":
        get_download_url.assert_not_awaited()
        assert video.url == video_url
        fetch_video.assert_awaited_once_with(
            video_url,
            file_name=f"{bvid}-2.mp4",
            backup_urls=(backup_url,),
        )
    else:
        get_download_url.assert_not_awaited()
        fetch_video.assert_not_awaited()
        assert video.url == ""
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)


@pytest.mark.asyncio
async def test_dash_backups_use_raw_playurl_for_each_stream(make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"], block_pcdn=True
    )
    video_url = "https://primary.bilivideo.com/video.m4s"
    audio_url = "https://primary.bilivideo.com/audio.m4s"
    video_backup = "https://backup.bilivideo.com/video.m4s"
    audio_backup = "https://backup.bilivideo.com/audio.m4s"
    payload = {
        "video_info": {
            "dash": {
                "video": [
                    {
                        "baseUrl": video_url,
                        "backupUrl": [
                            "https://peer.mcdn.bilivideo.com/video.m4s",
                            video_backup.replace("https:", "http:"),
                            video_backup,
                        ],
                    }
                ],
                "audio": [{"base_url": audio_url, "backup_url": [audio_backup]}],
            }
        }
    }
    video = SimpleNamespace(get_download_url=AsyncMock(return_value=payload))
    monkeypatch.setattr(
        VideoDownloadURLDataDetecter,
        "detect_best_streams",
        Mock(
            return_value=[
                Mock(
                    spec=VideoStreamDownloadURL,
                    url=video_url,
                    video_quality=parser.video_quality,
                    video_codecs="avc1",
                    backup_url=[],
                ),
                Mock(
                    spec=AudioStreamDownloadURL,
                    url=audio_url,
                    audio_quality=Mock(),
                    backup_url=[],
                ),
            ]
        ),
    )

    assert await parser.extract_download_urls(video) == (
        (video_url, video_backup),
        (audio_url, audio_backup),
    )


@pytest.mark.asyncio
async def test_mp4_backups_use_matching_durl_entry(make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    primary = "https://primary.bilivideo.com/video.mp4"
    backup = "https://backup.bilivideo.com/video.mp4"
    video = SimpleNamespace(
        get_download_url=AsyncMock(
            return_value={
                "durl": [
                    {"url": primary, "backup_url": [backup]},
                    {
                        "url": "https://primary.bilivideo.com/other.mp4",
                        "backup_url": ["wrong"],
                    },
                ]
            }
        )
    )
    monkeypatch.setattr(
        VideoDownloadURLDataDetecter,
        "detect_best_streams",
        Mock(return_value=[MP4StreamDownloadURL(url=primary)]),
    )

    assert await parser.extract_download_urls(video) == ((primary, backup), ())


@pytest.fixture
def dynamic_post():
    def create(identifier, *, text=None, major=None, kind="DYNAMIC_TYPE_WORD"):
        return {
            "id_str": str(identifier),
            "type": kind,
            "visible": True,
            "modules": {
                "module_author": {
                    "name": "Alice",
                    "face": "",
                    "mid": 7,
                    "pub_time": "",
                    "pub_ts": "1700000000",
                },
                "module_dynamic": {
                    "desc": {"text": text} if text is not None else None,
                    "major": major,
                },
            },
        }

    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("original", ["present", "deleted", "absent"])
async def test_dynamic_keeps_body_and_available_original(
    original, dynamic_post, make_parser, monkeypatch
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    post = dynamic_post(
        123,
        text="My comment",
        kind="DYNAMIC_TYPE_WORD" if original == "absent" else "DYNAMIC_TYPE_FORWARD",
    )
    if original == "present":
        post["orig"] = dynamic_post(456, text="Original post")
    elif original == "deleted":
        post["orig"] = {"type": "DYNAMIC_TYPE_NONE", "visible": False}
    monkeypatch.setattr(Dynamic, "is_article", AsyncMock(return_value=False))
    monkeypatch.setattr(Dynamic, "get_info", AsyncMock(return_value={"item": post}))

    result = await parser.parse(*parser.search_url("https://t.bilibili.com/123"))

    assert result.text == "My comment"
    assert result.url == "https://t.bilibili.com/123"
    if original == "present":
        assert result.repost and result.repost.text == "Original post"
        assert result.repost.url == "https://t.bilibili.com/456"
    else:
        assert result.repost is None


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False], ids=["video", "cover-fallback"])
async def test_video_dynamic_uses_lazy_video_and_keeps_post_metadata(
    available, dynamic_post, make_parser, monkeypatch, downloader, tmp_path
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    bvid = "BV1584y167sD"
    cover = "https://cdn.example/cover.jpg"
    post = dynamic_post(
        123,
        text="New upload",
        kind="DYNAMIC_TYPE_AV",
        major={
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {
                "aid": "12345",
                "bvid": bvid,
                "title": "Video title",
                "desc": "Video description",
                "cover": cover,
            },
        },
    )
    monkeypatch.setattr(Dynamic, "is_article", AsyncMock(return_value=False))
    monkeypatch.setattr(Dynamic, "get_info", AsyncMock(return_value={"item": post}))
    get_info = AsyncMock(
        return_value={
            "bvid": bvid,
            "title": "Video title",
            "desc": "Video description",
            "duration": 45,
            "owner": {"mid": 5, "name": "Uploader", "face": ""},
            "stat": dict.fromkeys(
                ["view", "danmaku", "reply", "favorite", "coin", "share", "like"], 0
            ),
            "pubdate": 1600000000,
            "ctime": 1600000000,
            "pic": cover,
        },
        side_effect=None
        if available
        else ConnectionError("Video metadata unavailable"),
    )
    monkeypatch.setattr(Video, "get_info", get_info)
    video_url = "https://cdn.example/video.mp4"
    extract = AsyncMock(return_value=((video_url,), ()))
    monkeypatch.setattr(parser, "extract_download_urls", extract)
    destination = tmp_path / "video.mp4"
    video_source = MediaSource.from_path(destination)
    cover_source = downloader.download.return_value
    downloader.download.side_effect = lambda url, **kwargs: (
        cover_source if url == cover else video_source
    )

    result = await parser.parse(
        *parser.search_url("https://www.bilibili.com/dynamic/123")
    )

    assert result.text == "New upload"
    assert result.url == "https://t.bilibili.com/123"
    assert result.timestamp == 1700000000
    assert result.author and result.author.name == "Alice"
    assert result.send_groups[0].contents == result.contents
    extract.assert_not_awaited()
    if available:
        (video,) = result.video_contents
        assert video.cover and video.duration == 45
        assert await video.get_path() == destination
        extract.assert_awaited_once()
    else:
        (image,) = result.img_contents
        assert image.source is cover_source
        assert download_calls(downloader, ".jpg") == [
            call(cover, default_suffix=".jpg")
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clip_url", "live"),
    [
        (None, False),
        ("https://i0.hdslb.com/bfs/new_dyn/live.mp4", True),
        ("https://example.invalid/live.mp4", False),
    ],
)
async def test_article_dynamic_reuses_opus_content_order(
    make_parser, monkeypatch, clip_url, live
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.rules.max_comments = 1
    fetch_comments = AsyncMock(
        return_value={
            "replies": [
                {
                    "rpid": 2,
                    "member": {"uname": "Reader"},
                    "content": {"message": "A comment"},
                }
            ]
        }
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch_comments)
    monkeypatch.setattr(Dynamic, "is_article", AsyncMock(return_value=True))
    get_info = AsyncMock(
        return_value={
            "item": {
                "id_str": "123",
                "type": 0,
                "basic": {"title": "Article", "rid_str": "456", "comment_type": 12},
                "modules": [
                    {
                        "module_type": "MODULE_TYPE_AUTHOR",
                        "module_author": {
                            "name": "Alice",
                            "face": "",
                            "mid": 7,
                            "pub_time": "",
                            "pub_ts": "1700000000",
                        },
                    },
                    {
                        "module_type": "MODULE_TYPE_CONTENT",
                        "module_content": {
                            "paragraphs": [
                                {
                                    "para_type": 1,
                                    "text": {
                                        "nodes": [
                                            {
                                                "type": "TEXT_NODE_TYPE_WORD",
                                                "word": {"words": "Before the image"},
                                            }
                                        ]
                                    },
                                },
                                {
                                    "para_type": 2,
                                    "pic": {
                                        "style": 1,
                                        "pics": [
                                            {
                                                "url": "https://cdn.example/article.jpg",
                                                "width": 640,
                                                "height": 480,
                                                "live_url": clip_url,
                                            }
                                        ],
                                    },
                                },
                                {
                                    "para_type": 1,
                                    "text": {
                                        "nodes": [
                                            {
                                                "type": "TEXT_NODE_TYPE_WORD",
                                                "word": {"words": "After the image"},
                                            }
                                        ]
                                    },
                                },
                            ]
                        },
                    },
                ],
            }
        }
    )
    monkeypatch.setattr(Opus, "get_info", get_info)

    result = await parser.parse(*parser.search_url("https://t.bilibili.com/123"))

    assert result.title == "Article"
    assert result.url == "https://t.bilibili.com/123"
    assert result.text == "After the image"
    if live:
        (photo,) = result.live_photo_contents
        assert photo.url == clip_url
        assert photo.preview and photo.preview.dimensions == (640, 480)
        assert isinstance(result.contents[0], TextContent)
        assert result.contents[0].text == "Before the image"
    else:
        (image,) = result.graphics_contents
        assert image.text == "Before the image"
        assert image.dimensions == (640, 480)
    assert [comment.text for comment in result.comments] == ["A comment"]
    assert fetch_comments.await_args.args == (456, CommentResourceType.ARTICLE)
    get_info.assert_awaited_once()


def _app_only_opus_info(*, with_notice: bool = True) -> dict:
    modules = [
        {
            "module_type": "MODULE_TYPE_TITLE",
            "module_title": {"text": "001话 灭霸灭霸灭霸灭霸灭霸"},
        },
        {
            "module_type": "MODULE_TYPE_AUTHOR",
            "module_author": {
                "name": "比格谢特bigshet",
                "face": "https://cdn.example/avatar.jpg",
                "mid": 1248772127,
                "pub_time": "",
                "pub_ts": "1793853901",
            },
        },
        {"module_type": "MODULE_TYPE_ITEM_NULL"},
        {"module_type": "MODULE_TYPE_STAT"},
    ]
    if with_notice:
        modules[2]["module_item_null"] = {
            "icon": "",
            "text": "请跳转至APP内查看完整内容",
        }
    return {
        "item": {
            "id_str": "1267081928654192673",
            "type": 2,
            "basic": {
                "comment_type": 17,
                "comment_id_str": "1267081928654192673",
                "title": "001话 灭霸灭霸灭霸灭霸灭霸 - 哔哩哔哩",
                "rid_str": "2157932",
                "is_only_fans": False,
            },
            "modules": modules,
        }
    }


@pytest.mark.asyncio
async def test_opus_item_null_shows_platform_notice_instead_of_title_only_card(
    make_parser, monkeypatch
):
    """APP 内查看的图文动态没有正文，不能只渲染一张只有标题的空卡片。"""
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.rules.max_comments = 1
    fetch_comments = AsyncMock(
        return_value={
            "replies": [
                {
                    "rpid": 2,
                    "member": {"uname": "Reader"},
                    "content": {"message": "A comment"},
                }
            ]
        }
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch_comments)
    monkeypatch.setattr(
        Opus, "get_info", AsyncMock(return_value=_app_only_opus_info())
    )

    result = await parser.parse(
        *parser.search_url("https://m.bilibili.com/opus/1267081928654192673")
    )

    assert result.title == "001话 灭霸灭霸灭霸灭霸灭霸"
    assert result.text == "B站提示：请跳转至APP内查看完整内容，无法解析正文"
    assert result.contents == []
    assert [comment.text for comment in result.comments] == ["A comment"]
    # 新版图文动态的评论 oid 必须用 comment_id_str（opus id），不是 rid_str
    assert fetch_comments.await_args.args == (
        1267081928654192673,
        CommentResourceType.DYNAMIC,
    )


@pytest.mark.asyncio
async def test_opus_without_content_or_notice_raises_unavailable(
    make_parser, monkeypatch
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.rules.max_comments = 0
    monkeypatch.setattr(
        Opus,
        "get_info",
        AsyncMock(return_value=_app_only_opus_info(with_notice=False)),
    )

    with pytest.raises(ContentUnavailableError):
        await parser.parse(
            *parser.search_url("https://www.bilibili.com/opus/1267081928654192673")
        )
