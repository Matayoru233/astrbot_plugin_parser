"""Test Bilibili content parsing."""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlsplit

import pytest
from bilibili_api import favorite_list, live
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
    DownloadException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    CommentThread,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    MediaSource,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import (
    parser as bilibili_module,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    body_text,
    case_params,
    contents_of_type,
    download_calls,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "comments_mode", ["enabled", "disabled", "failure", "paginated", "end"]
)
async def test_video_comments_are_optional_and_keep_the_pinned_reply_first(
    make_parser, monkeypatch, downloader, comments_mode
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 2 if comments_mode != "disabled" else 0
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
        )
        | {"like": 0, "favorite": 12, "share": 6},
        "pubdate": 1700000000,
        "ctime": 1700000000,
    }
    metadata["stat"].update(coin=0, danmaku=7)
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
        "replies": [
            {
                "rpid_str": "4000000000000000001",
                "parent": 1,
                "member": {"uname": "Carol"},
                "content": {"message": "A reply"},
            }
        ],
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
        "up_action": {"reply": False},
    }
    fetch = AsyncMock(
        return_value={
            "cursor": {"all_count": 81},
            "top": {"upper": pinned},
            "top_replies": [{**pinned, "rpid_str": "1"}],
            "replies": [
                {"rpid": 9, "content": None},
                hot,
                {
                    "rpid": 3,
                    "member": {"uname": "Another reader"},
                    "content": {"message": "Also returned"},
                },
            ],
        },
        side_effect=TimeoutError if comments_mode == "failure" else None,
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch)

    if comments_mode == "paginated":
        fetch.return_value["cursor"] = {
            "all_count": 81,
            "is_end": False,
            "pagination_reply": {"next_offset": "page-offset"},
        }
    elif comments_mode == "end":
        fetch.return_value = {"cursor": {"all_count": 0, "is_end": True}, "replies": []}
    result = await parser.parse(*parser.search_url(url))

    assert contents_of_type(result, VideoContent)[0].description == "The post body"
    assert len(contents_of_type(result, VideoContent)) == 1
    assert result.view_count == 3
    assert result.extra["platform_metrics"] == {"coin_count": 0, "danmaku_count": 7}
    assert contents_of_type(result, VideoContent)[0].view_count is None
    if comments_mode in ("enabled", "paginated"):
        assert result.comment_count == 81
        assert (result.like_count, result.favorite_count, result.share_count) == (
            0,
            12,
            6,
        )
        source = downloader.download.return_value
        assert result.comments == [
            Comment(
                "Alice",
                source_id="1",
                contents=(
                    result.comments[0].contents[0],
                    StickerContent(source, "[wave]"),
                ),
                timestamp=1700000000,
                like_count=1,
                avatar=source,
                replies=(
                    Comment(
                        "Carol",
                        source_id="4000000000000000001",
                        reply_id="1",
                        reply_name="Alice",
                        contents=result.comments[0].replies[0].contents,
                    ),
                ),
                reply_count=5,
                pinned=True,
                author_liked=True,
                author_replied=True,
            ),
            Comment(
                "Bob",
                source_id="2",
                contents=(ImageContent(source),),
                timestamp=1700000001,
                like_count=20,
            ),
            Comment(
                "Another reader", source_id="3", contents=result.comments[2].contents
            ),
        ]
        assert result.comments[2].text == "Also returned"
        assert isinstance(part := result.comments[0].contents[0], TextContent)
        assert part.text == "Pinned "
        assert result.comments[0].replies[0].text == "A reply"
        assert {call.args[0] for call in downloader.download.call_args_list} == {
            avatar_url,
            picture_url,
            emote_url,
        }
    else:
        assert result.comments == []
        assert result.comment_count == (0 if comments_mode == "end" else 3)
        downloader.download.assert_not_called()
    expected_state = {
        "enabled": "preview_only",
        "failure": "retry_first",
        "paginated": "more",
        "end": "end",
    }.get(comments_mode)
    assert (
        result.comment_thread.state if result.comment_thread else None
    ) == expected_state
    if comments_mode == "paginated":
        fetch.assert_awaited_once()
        assert result.comment_thread is not None
        assert result.comment_thread.next_position == "page-offset"
        fetch.return_value = {
            "cursor": {"all_count": 81, "is_end": True},
            "replies": [],
        }
        last = await parser.get_comment_page(
            result.comment_thread, result.comment_thread.next_position
        )
        assert last.next_position is None
        assert last.items == ()
        assert fetch.await_args.kwargs["offset"] == "page-offset"
    elif comments_mode == "disabled":
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once_with(
            video.get_aid(),
            CommentResourceType.VIDEO,
            order=OrderType.LIKE,
            credential=video.credential,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("last_page", [2, 0])
async def test_bilibili_continues_by_page_number_when_preview_has_no_offset(
    make_parser, monkeypatch, last_page
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 5
    pinned = {"rpid": 1, "member": {"uname": "Alice"}, "content": {"message": "Pinned"}}
    newer = {"rpid": 2, "member": {"uname": "Bob"}, "content": {"message": "More"}}
    monkeypatch.setattr(
        bilibili_module,
        "get_comments_lazy",
        AsyncMock(
            return_value={
                "cursor": {"is_end": False, "all_count": 5300},
                "replies": [pinned],
            }
        ),
    )
    numbered = AsyncMock(
        side_effect=[
            {"page": {"num": 1}, "replies": [pinned, newer]},
            {"page": {"num": last_page}, "replies": []},
        ]
    )
    monkeypatch.setattr(bilibili_module, "get_comments", numbered)

    comments, total, thread = await parser._fetch_comments(
        42, CommentResourceType.VIDEO
    )
    assert ([comment.source_id for comment in comments], total) == (["1"], 5300)
    assert thread == CommentThread("1", "42", state="more", next_position=1)
    numbered.assert_not_awaited()

    page = await parser.get_comment_page(thread, thread.next_position)
    assert [comment.source_id for comment in page.items] == ["1", "2"]
    assert page.next_position == 2
    last = await parser.get_comment_page(thread, page.next_position)
    assert last.items == ()
    assert last.next_position is None
    assert [request.kwargs["page_index"] for request in numbered.await_args_list] == [
        1,
        2,
    ]


@pytest.mark.asyncio
async def test_bilibili_stops_after_an_upstream_preview(make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 5
    fetch = AsyncMock(
        return_value={
            "cursor": {"is_end": True, "all_count": 737},
            "replies": [{"rpid": 1, "content": {"message": "Preview"}}],
        }
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch)

    comments, total, thread = await parser._fetch_comments(
        42, CommentResourceType.VIDEO
    )

    assert ([comment.text for comment in comments], total) == (["Preview"], 737)
    assert thread == CommentThread("1", "42", state="preview_only")
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_video_summary_belongs_to_the_selected_part(make_parser, monkeypatch):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 0
    video = Video(bvid="BV1xx411c7mD")
    monkeypatch.setattr(video.credential, "has_sessdata", lambda: True)
    monkeypatch.setattr(parser, "_get_video", AsyncMock(return_value=video))
    monkeypatch.setattr(
        Video,
        "get_info",
        AsyncMock(
            return_value={
                "bvid": "BV1xx411c7mD",
                "title": "Video",
                "desc": "Author description",
                "duration": 60,
                "owner": {"mid": 7, "name": "Alice", "face": ""},
                "stat": dict.fromkeys(
                    ["view", "danmaku", "reply", "favorite", "coin", "share", "like"], 0
                ),
                "pubdate": 1700000000,
                "ctime": 1700000000,
                "pages": [
                    {"part": "One", "ctime": 1700000000, "duration": 30},
                    {"part": "Two", "ctime": 1700000000, "duration": 30},
                ],
            }
        ),
    )
    get_cid = AsyncMock(side_effect=[101, 102])
    get_summary = AsyncMock(
        side_effect=[
            {"model_result": None},
            {"model_result": {"summary": "Second part summary"}},
        ]
    )
    monkeypatch.setattr(Video, "get_cid", get_cid)
    monkeypatch.setattr(Video, "get_ai_conclusion", get_summary)

    first = await parser.parse_video(bvid="BV1xx411c7mD")
    second = await parser.parse_video(bvid="BV1xx411c7mD", page_num=2)

    (first_video,) = contents_of_type(first, VideoContent)
    (second_video,) = contents_of_type(second, VideoContent)
    assert first_video.description == second_video.description == "Author description"
    assert first_video.ai_summary == ""
    assert second_video.ai_summary == "Second part summary"
    assert get_cid.await_args_list == [call(0), call(1)]
    assert get_summary.await_args_list == [call(101), call(102)]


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
    parse_video = AsyncMock(return_value=Post(platform=parser.platform))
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
                "live_status": 1,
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
    (preview,) = contents_of_type(result, LiveRoomContent)
    assert preview.status == "live"
    assert preview.categories == ("Gaming", "Strategy")
    assert preview.tags == ("games",)
    assert result.author and result.author.name == "Alice"
    room_id = urlsplit(case.url).path.strip("/")
    assert result.url and result.url.endswith(f"&cid={room_id}")
    assert preview.cover and preview.keyframe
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
    (video,) = contents_of_type(result, VideoContent)
    assert video.duration == 45
    assert video.title == "Part two"
    assert video.dimensions == (1920, 1080)
    assert video.source.url == ""
    assert video.cover is not None

    async with (
        asyncio.timeout(3),
        aclosing(service.load_media(sources=(video.cover, video.source))) as updates,
    ):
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
        assert video.source.url == mobile_url
    elif mode == "mp4":
        get_download_url.assert_not_awaited()
        assert video.source.url == video_url
        fetch_video.assert_awaited_once_with(
            video_url,
            file_name=f"{bvid}-2.mp4",
            backup_urls=(backup_url,),
        )
    else:
        get_download_url.assert_not_awaited()
        fetch_video.assert_not_awaited()
        assert video.source.url == ""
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
    post["modules"]["module_stat"] = {
        "like": {"count": 1},
        "forward": {"count": 0},
    }
    if original == "present":
        parent = dynamic_post(456, text="Original post", kind="DYNAMIC_TYPE_FORWARD")
        parent["modules"]["module_stat"] = {"like": {"count": 15}}
        parent["orig"] = dynamic_post(789, text="Second-level post")
        post["orig"] = parent
    elif original == "deleted":
        post["orig"] = {"type": "DYNAMIC_TYPE_NONE", "visible": False}
    monkeypatch.setattr(Dynamic, "is_article", AsyncMock(return_value=False))
    monkeypatch.setattr(Dynamic, "get_info", AsyncMock(return_value={"item": post}))

    result = await parser.parse(*parser.search_url("https://t.bilibili.com/123"))

    assert body_text(result) == "My comment"
    assert (result.like_count, result.favorite_count, result.share_count) == (
        1,
        None,
        0,
    )
    assert result.url == "https://t.bilibili.com/123"
    if original == "present":
        assert isinstance(reference := result.contents[-1], PostReferenceContent)
        assert body_text(reference.post) == "Original post"
        assert reference.post.like_count == 15
        assert reference.post.url == "https://t.bilibili.com/456"
        first, second = result.iter_referenced_posts()
        assert first is reference.post
        assert body_text(second) == "Second-level post"
        assert second.url == "https://t.bilibili.com/789"
    else:
        assert list(result.iter_referenced_posts()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False], ids=["video", "cover-fallback"])
async def test_video_dynamic_uses_lazy_video_and_keeps_post_metadata(
    available, dynamic_post, make_parser, monkeypatch, downloader, tmp_path
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 1
    fetch_comments = AsyncMock(
        return_value={
            "cursor": {"all_count": 9},
            "replies": [
                {
                    "rpid": 5,
                    "member": {"uname": "Viewer"},
                    "content": {"message": "Video comment"},
                }
            ],
        }
    )
    monkeypatch.setattr(bilibili_module, "get_comments_lazy", fetch_comments)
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
    post["modules"]["module_stat"] = {"comment": {"count": 5}}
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
    destination.write_bytes(b"video")
    video_source = MediaSource.from_path(destination)
    cover_source = downloader.download.return_value
    downloader.download.side_effect = lambda url, **kwargs: (
        cover_source if url == cover else video_source
    )

    result = await parser.parse(
        *parser.search_url("https://www.bilibili.com/dynamic/123")
    )

    assert body_text(result) == "New upload"
    assert result.view_count is None
    assert result.url == "https://t.bilibili.com/123"
    assert result.timestamp == 1700000000
    assert result.comment_count == 5
    assert not result.comments
    assert result.author and result.author.name == "Alice"
    assert result.author.source_id == "7"
    assert result.author.profile_url == "https://space.bilibili.com/7"
    extract.assert_not_awaited()
    if available:
        (reference,) = contents_of_type(result, PostReferenceContent)
        assert reference.relation == "embed"
        (video,) = contents_of_type(reference.post, VideoContent)
        assert video.cover and video.duration == 45
        assert reference.post.view_count == 0
        assert reference.post.comment_count == 9
        assert [comment.text for comment in reference.post.comments] == [
            "Video comment"
        ]
        fetch_comments.assert_awaited_once()
        assert await video.source.get_path() == destination
        extract.assert_awaited_once()
    else:
        (image,) = contents_of_type(result, ImageContent)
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
    parser.cfg.collection.max_comments = 1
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
                        "module_type": "MODULE_TYPE_STAT",
                        "module_stat": {
                            "like": {"count": "22"},
                            "favorite": {"count": 0},
                            "forward": {"count": "3"},
                        },
                    },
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
    assert (result.like_count, result.favorite_count, result.share_count) == (22, 0, 3)
    assert result.url == "https://t.bilibili.com/123"
    leading, image, trailing = result.contents
    assert isinstance(leading, TextContent) and leading.text == "Before the image"
    assert isinstance(trailing, TextContent) and trailing.text == "After the image"
    if live:
        assert isinstance(image, LivePhotoContent) and image.source.url == clip_url
        assert image.preview and image.preview.dimensions == (640, 480)
    else:
        assert isinstance(image, ImageContent) and image.dimensions == (640, 480)
    assert [comment.text for comment in result.comments] == ["A comment"]
    assert fetch_comments.await_args.args == (456, CommentResourceType.ARTICLE)
    get_info.assert_awaited_once()


@pytest.mark.asyncio
async def test_opus_keeps_top_album_as_a_gallery(make_parser, downloader):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    urls = ["https://cdn.example/first.jpg", "https://cdn.example/second.jpg"]
    opus = Mock(spec=Opus)
    opus.get_info = AsyncMock(
        return_value={
            "item": {
                "id_str": "123",
                "type": 0,
                "modules": [
                    {
                        "module_type": "MODULE_TYPE_AUTHOR",
                        "module_author": {
                            "name": "Alice",
                            "face": "",
                            "mid": 7,
                            "pub_time": "",
                            "pub_ts": 1700000000,
                        },
                    },
                    {
                        "module_type": "MODULE_TYPE_TOP",
                        "module_top": {
                            "display": {
                                "album": {"pics": [{"url": url} for url in urls]}
                            }
                        },
                    },
                ],
            }
        }
    )

    result = await parser._parse_opus_obj(opus)

    (gallery,) = result.contents
    assert isinstance(gallery, GalleryContent)
    assert [type(item) for item in gallery.items] == [ImageContent, ImageContent]
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == urls


@pytest.mark.asyncio
async def test_favorite_item_keeps_cover_and_intro_with_its_link(
    make_parser, monkeypatch, downloader
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    fetch = AsyncMock(
        return_value={
            "info": {
                "title": "Favorite videos",
                "cover": "",
                "upper": {"mid": 7, "name": "Alice", "face": ""},
                "ctime": 1700000000,
                "mtime": 1700000000,
                "media_count": 1,
                "intro": "",
            },
            "medias": [
                {
                    "title": "Video",
                    "cover": "https://i0.hdslb.com/cover.jpg",
                    "intro": "Video intro",
                    "link": "bilibili://video/456",
                }
            ],
        }
    )
    monkeypatch.setattr(favorite_list, "get_video_favorite_list_content", fetch)

    result = await parser.parse_favlist(123)

    (item,) = result.contents
    assert isinstance(item, LinkContent)
    assert item.url == "https://bilibili.com/video/av456"
    assert item.title == "Video"
    assert item.description == "Video intro"
    assert item.preview is downloader.download.return_value
    downloader.download.assert_called_once_with(
        "https://i0.hdslb.com/cover.jpg", default_suffix=".jpg"
    )
    fetch.assert_awaited_once_with(123)


@pytest.mark.asyncio
async def test_bilibili_episode_returns_introduction(make_parser, http, response):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    url = "https://www.bilibili.com/bangumi/play/ep812"
    http.get.side_effect = [
        response(
            {
                "code": 0,
                "result": {
                    "season_title": "Season",
                    "evaluate": "Synopsis",
                    "episodes": [{"id": 812, "long_title": "Episode"}],
                },
            }
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.title == "Season"
    assert "Episode" in body_text(result)
    assert not contents_of_type(result, VideoContent)
    assert http.get.call_args.kwargs["params"] == {"ep_id": "812"}
