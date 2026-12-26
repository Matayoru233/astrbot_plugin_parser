"""Test Douyin link matching and media parsing."""

import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientError

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    LivePhotoContent,
    MediaSource,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import (
    DouyinParser,
    ProbedVideo,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.mobile import (
    parse_share_author_uid,
)
from data.plugins.astrbot_plugin_parser.core.utils import live_photo as live_photo_utils
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls

STORY_ID = "7723616322908012379"
STORY_AUTHOR_UID = "78103836351"
STORY_SHORT_URL = "https://v.douyin.com/7_fnVCIta3M/"
STORY_SHARE_LOCATION = (
    f"https://www.iesdouyin.com/share/note/{STORY_ID}/"
    "?region=CN&activity_info=%7B%22social_author_id%22%3A%2278103836351%22%7D"
)
STORY_HEIC_URLS = [
    f"https://p96-sign.douyinpic.com/story~tplv-dy-aweme-images-v2:1440:2560:q84.heic?x={i}"
    for i in range(3)
]
STORY_JPEG_URL = (
    "https://p96-sign.douyinpic.com/story~tplv-dy-aweme-images-v2:1440:2560:q84.jpeg"
)


def _story_router_data() -> str:
    state = {
        "loaderData": {
            "note_(id)/page": {
                "videoInfoRes": {
                    "item_list": [],
                    "status_code": 0,
                    "filter_list": [
                        {"aweme_id": STORY_ID, "filter_reason": "story_25_filter"}
                    ],
                }
            }
        }
    }
    return f"<script>window._ROUTER_DATA = {json.dumps(state)}</script>"


def _story_item() -> dict:
    return {
        "aweme_id": STORY_ID,
        "aweme_type": 68,
        "is_story": 1,
        "is_25_story": 1,
        "create_time": 1760000000,
        "desc": "",
        "author": {
            "nickname": "农村张姐233",
            "uid": STORY_AUTHOR_UID,
            "avatar_thumb": {"url_list": ["https://cdn.example/story-avatar.jpg"]},
        },
        "images": [
            {
                "uri": "story-photo",
                "width": 1440,
                "height": 2560,
                "url_list": [*STORY_HEIC_URLS, STORY_JPEG_URL],
            }
        ],
        "music": {
            "play_url": {
                "url_list": ["https://lf9-music-east.douyinstatic.com/story.mp3"]
            },
            "is_restricted": False,
            "mute_share": False,
        },
        "image_album_music_info": {"begin_time": 0, "end_time": 7000},
        "video": {"play_addr": {"url_list": []}, "duration": 0},
    }


@pytest.mark.asyncio
async def test_slides_parse_comments_from_signed_web_request(
    make_parser, http, response, body_response
):
    parser = make_parser(DouyinParser, cookies="sessionid=test")
    parser.cfg.rules.max_comments = 1
    http.get.side_effect = [
        response(
            {
                "aweme_details": [
                    {
                        "desc": "Photo carousel",
                        "create_time": 1700000000,
                        "author": {"nickname": "Alice"},
                    }
                ],
            }
        ),
    ]
    http.request.side_effect = [
        body_response(
            json.dumps(
                {
                    "status_code": 0,
                    "comments": [
                        {"text": "A comment", "user": {"nickname": "Reader"}},
                        {
                            "text": "Past the configured limit",
                            "user": {"nickname": "Other"},
                        },
                    ],
                    "total": 12,
                }
            )
        ),
    ]
    url = CASES["douyin"]["slides"].url
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Photo carousel"
    assert [(comment.author, comment.text) for comment in result.comments] == [
        ("Reader", "A comment")
    ]
    assert result.comment_count == 12
    method, request_url = http.request.call_args.args
    parsed = urlsplit(request_url)
    assert method == "GET"
    assert parsed.netloc == "www.douyin.com"
    assert parsed.path == "/aweme/v1/web/comment/list/"
    query = parse_qs(parsed.query)
    work_id = url.rstrip("/").rsplit("/", 1)[-1]
    assert query["aweme_id"] == [work_id]
    assert query["count"] == ["1"]
    assert query.get("a_bogus")
    headers = http.request.call_args.kwargs["headers"]
    assert headers["Referer"] == f"https://www.douyin.com/note/{work_id}"
    assert headers["Cookie"] == "sessionid=test"


@pytest.mark.asyncio
async def test_slides_extract_static_and_animated_images(
    make_parser, http, response, downloader
):
    parser = make_parser(DouyinParser)
    photo = "https://cdn.example/photo.jpg"
    still = "https://cdn.example/still.jpg"
    animation = "https://cdn.example/animation.mp4"
    music = "https://lf9-music-east.douyinstatic.com/album.mp3"
    avatar = "https://cdn.example/avatar.jpg"
    http.get.side_effect = [
        response(
            {
                "aweme_details": [
                    {
                        "desc": "Photo carousel",
                        "create_time": 1700000000,
                        "music": {"play_url": {"url_list": [music]}},
                        "author": {
                            "nickname": "Alice",
                            "avatar_thumb": {"url_list": [avatar]},
                        },
                        "images": [
                            {
                                "url_list": [photo],
                                "width": 1920,
                                "height": 1080,
                                "alt": "Animated scene",
                                "video": {
                                    "play_addr": {
                                        "url_list": [
                                            animation,
                                            "https://cdn.example/mirror.mp4",
                                        ]
                                    },
                                    "cover": {"url_list": [photo]},
                                    "duration": 2000,
                                },
                            },
                            {"url_list": [still]},
                        ],
                    }
                ]
            }
        )
    ]

    url = CASES["douyin"]["slides"].url
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Photo carousel"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    clip, image = result.contents
    assert isinstance(clip, LivePhotoContent)
    assert clip.preview is not None
    assert clip.preview.dimensions == (1920, 1080)
    assert clip.preview.alt == "Animated scene"
    assert result.img_contents == [image]
    (group,) = result.send_groups
    assert group.contents == [image, clip]
    assert clip.preview.origin in result.iter_media_sources()
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        photo,
        still,
        avatar,
    ]
    assert download_calls(downloader, ".mp4")[-1].args == (animation,)
    assert download_calls(downloader, ".mp4")[-1].kwargs["backup_urls"] == (
        "https://cdn.example/mirror.mp4",
    )
    assert download_calls(downloader, ".mp3")[-1].args == (music,)


@pytest.mark.asyncio
async def test_live_photo_gallery_continues_music_across_clips(
    make_parser, http, response, downloader, tmp_path, monkeypatch
):
    parser = make_parser(DouyinParser)
    music = "https://lf9-music-east.douyinstatic.com/album.mp3"
    first = "https://cdn.example/first.mp4"
    second = "https://cdn.example/second.mp4"
    http.get.side_effect = [
        response(
            status=302,
            headers={
                "Location": "https://www.iesdouyin.com/share/slides/7710425747160619697/"
            },
        ),
        response(
            {
                "aweme_details": [
                    {
                        "desc": "Live photo gallery",
                        "create_time": 1700000000,
                        "author": {"nickname": "Alice"},
                        "image_album_music_info": {"begin_time": 1250},
                        "music": {"play_url": {"url_list": [music]}},
                        "images": [
                            {
                                "video": {
                                    "play_addr": {"url_list": [first]},
                                    "duration": 3019,
                                }
                            },
                            {"url_list": ["https://cdn.example/still.jpg"]},
                            {
                                "video": {
                                    "play_addr": {"url_list": [second]},
                                    "duration": 3042,
                                }
                            },
                        ],
                    }
                ]
            }
        ),
    ]
    downloader.download.side_effect = lambda url, **_: MediaSource.from_path(
        tmp_path / urlsplit(url).path.rsplit("/", 1)[-1]
    )

    async def write_clip(source, output, *, background_audio, background_start):
        output.write_text(str(background_start), encoding="utf-8")

    async def join_clips(sources, output):
        assert [path.name for path in sources] == ["first.mp4", "second.mp4"]
        output.touch()

    monkeypatch.setattr(live_photo_utils, "concatenate_clips", join_clips)
    monkeypatch.setattr(live_photo_utils, "write_mp4_with_aac_lc", write_clip)
    url = CASES["douyin"]["live_photo"].url

    result = await parser.parse(*parser.search_url(url))

    combined = result.send_groups[0].combined_video
    assert combined is not None
    assert (await combined.get_path()).read_text(encoding="utf-8") == "1.25"
    assert [
        float((await clip.get_path()).read_text(encoding="utf-8"))
        for clip in result.live_photo_contents
    ] == [1.25, 4.269]
    assert len(download_calls(downloader, ".mp3")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["matched", "unrelated", "audio-unavailable"])
async def test_note_recovers_clips_without_replacing_share_images(
    make_parser, monkeypatch, http, response, body_response, downloader, tmp_path, mode
):
    parser = make_parser(DouyinParser)
    monkeypatch.setattr(parser, "ensure_ttwid", AsyncMock())
    url = CASES["douyin"]["note"].url
    work_id = urlsplit(url).path.rsplit("/", 1)[-1]
    photo = "https://cdn.example/share.jpg"
    clip = "https://cdn.example/h264.mp4"
    music_url = "https://lf9-music-east.douyinstatic.com/track.mp3"
    item = {
        "desc": "Live photo",
        "author": {"nickname": "Alice"},
        "create_time": 1700000000,
        "images": [{"uri": "photo", "url_list": [photo]}],
    }
    state = {"loaderData": {"note_(id)/page": {"videoInfoRes": {"item_list": [item]}}}}
    detail = {
        **item,
        "aweme_id": "1234" if mode == "unrelated" else work_id,
        "music": {"play_url": {"url_list": [music_url]}},
        "images": [
            {
                "uri": "photo",
                "url_list": ["https://cdn.example/detail.jpg"],
                "video": {
                    "play_addr": {"url_list": ["https://cdn.example/fallback.mp4"]},
                    "play_addr_h264": {"url_list": [clip]},
                },
            }
        ],
    }
    http.get.side_effect = [
        response(html=f"<script>window._ROUTER_DATA = {json.dumps(state)}</script>"),
        body_response(json.dumps({"aweme_detail": detail})),
    ]
    video_path = tmp_path / "clip.mp4"
    if mode == "audio-unavailable":
        downloader.download.side_effect = lambda url, **_: (
            MediaSource(
                AsyncMock(side_effect=ParseException("Audio unavailable")), url=url
            )
            if url == music_url
            else MediaSource.from_path(video_path)
        )

    match = parser.search_url(url)
    result = await parser.parse(*match)

    assert download_calls(downloader, ".jpg")[-1].args == (photo,)
    (media,) = result.contents
    if mode != "unrelated":
        assert isinstance(media, LivePhotoContent)
        assert media.preview is not None
        assert media.url == clip
        assert download_calls(downloader, ".mp3")[-1].args == (music_url,)
        if mode == "audio-unavailable":
            assert await media.get_path() == video_path
    else:
        assert isinstance(media, ImageContent)
        assert not download_calls(downloader, ".mp3")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 1_000_000], ids=["fallback", "probe-success"])
async def test_video_uses_probe_result_or_play_address(
    size, make_parser, monkeypatch, http, response, downloader
):
    parser = make_parser(DouyinParser)
    case = CASES["douyin"]["video"]
    video_id = urlsplit(case.url).path.rstrip("/").rsplit("/", 1)[-1]
    share_url = f"https://www.iesdouyin.com/share/video/{video_id}/"
    play_address = "https://cdn.example/aweme/playwm/?video_id=sample"
    cover = "https://cdn.example/cover.jpg"
    video = {
        "desc": "Sample video",
        "author": {"nickname": "Alice"},
        "create_time": 1700000000,
        "video": {
            "play_addr": {"url_list": [play_address]},
            "cover": {"url_list": [cover]},
            "duration": 12,
        },
    }
    state = {
        "loaderData": {"video_(id)/page": {"videoInfoRes": {"item_list": [video]}}}
    }
    http.get.side_effect = [
        response(html=f"<script>window._ROUTER_DATA = {json.dumps(state)}</script>")
    ]
    monkeypatch.setattr(parser, "ensure_ttwid", AsyncMock())
    probed_url = "https://cdn.example/probed.mp4"
    probe = (
        AsyncMock(return_value=ProbedVideo(probed_url, size, {}))
        if size
        else AsyncMock(side_effect=ParseException("Probe unavailable"))
    )
    monkeypatch.setattr(parser, "probe_video_url", probe)

    result = await parser.parse(*parser.search_url(case.url))

    assert http.get.call_args.args == (share_url,)
    probe.assert_awaited_once_with("sample", share_url)
    assert result.title == "Sample video"
    assert result.author and result.author.name == "Alice"
    (content,) = result.video_contents
    assert content.duration == 12
    assert content.size == size
    assert download_calls(downloader, ".mp4")[-1].args == (
        probed_url if size else "https://cdn.example/aweme/play/?video_id=sample",
    )
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)


def test_configured_ttwid_is_reused_for_share_page(make_parser):
    parser = make_parser(
        DouyinParser, cookies="sessionid=test; ttwid=ttwid_from_config"
    )

    assert parser._has_ttwid() is True
    headers = parser._sync_headers_for_url(
        "https://www.iesdouyin.com/share/video/1234567890123456/"
    )
    assert "ttwid=ttwid_from_config" in headers["Cookie"]


@pytest.mark.asyncio
async def test_ensure_ttwid_does_not_block_when_register_fails(make_parser):
    parser = make_parser(DouyinParser)
    parser._session.post.side_effect = ClientError("register endpoint down")

    await parser.ensure_ttwid()

    assert parser._has_ttwid() is False


@pytest.mark.asyncio
async def test_story_filter_falls_back_to_mobile_api(
    make_parser, http, response, downloader
):
    parser = make_parser(
        DouyinParser, cookies="sessionid=test; ttwid=ttwid_from_config"
    )
    mobile_payload = {
        "status_code": 0,
        "has_more": False,
        "next_offset": 0,
        "active_data": {
            "data": [_story_item()],
            "has_more": False,
            "item_ids": [{"item_id": int(STORY_ID)}],
        },
        "month_list": [],
    }
    http.get.side_effect = [
        response(status=302, headers={"Location": STORY_SHARE_LOCATION}),
        response(html=_story_router_data()),
        response(mobile_payload),
    ]

    result = await parser.parse(*parser.search_url(STORY_SHORT_URL))

    assert result.title == ""
    assert result.author and result.author.name == "农村张姐233"
    assert result.timestamp == 1760000000
    (media,) = result.contents
    assert isinstance(media, ImageContent)
    image_call, avatar_call = download_calls(downloader, ".jpg")
    assert image_call.args == (STORY_JPEG_URL,)
    assert image_call.kwargs["backup_urls"] == tuple(STORY_HEIC_URLS)
    assert avatar_call.args == ("https://cdn.example/story-avatar.jpg",)

    assert len(http.get.call_args_list) == 3
    mobile_call = http.get.call_args_list[2]
    parsed = urlsplit(mobile_call.args[0])
    assert parsed.netloc == "aweme.snssdk.com"
    assert parsed.path == "/aweme/v1/story/profile/list/"
    query = parse_qs(parsed.query)
    assert query["to_uid"] == [STORY_AUTHOR_UID]
    assert query["offset"] == ["0"]
    assert query["story_ttl"] == ["7"]
    headers = mobile_call.kwargs["headers"]
    assert "sessionid=test" in headers["Cookie"]
    assert headers["X-Gorgon"].startswith("0404")
    assert headers["X-Khronos"]
    assert headers["X-Argus"]
    assert headers["X-Ladon"]


@pytest.mark.asyncio
async def test_story_filter_without_short_link_uid_reports_story_hint(
    make_parser, http, response
):
    parser = make_parser(DouyinParser, cookies="ttwid=ttwid_from_config")
    http.get.side_effect = [response(html=_story_router_data())]
    url = f"https://www.iesdouyin.com/share/note/{STORY_ID}/"

    with pytest.raises(ParseException, match="限时日常"):
        await parser.parse(*parser.search_url(url))

    assert http.get.call_count == 1


@pytest.mark.asyncio
async def test_story_fallback_requires_login_cookie(make_parser, http, response):
    parser = make_parser(DouyinParser, cookies="ttwid=ttwid_from_config")
    http.get.side_effect = [
        response(status=302, headers={"Location": STORY_SHARE_LOCATION}),
        response(html=_story_router_data()),
    ]

    with pytest.raises(ParseException, match="登录态"):
        await parser.parse(*parser.search_url(STORY_SHORT_URL))

    assert http.get.call_count == 2


def test_parse_share_author_uid_reads_activity_info():
    assert parse_share_author_uid(STORY_SHARE_LOCATION) == STORY_AUTHOR_UID
    assert (
        parse_share_author_uid(f"https://www.iesdouyin.com/share/note/{STORY_ID}/")
        is None
    )
    assert parse_share_author_uid("https://v.douyin.com/x/?activity_info=bad") is None
    assert (
        parse_share_author_uid(
            "https://v.douyin.com/x/?activity_info=%7B%22social_author_id%22%3A%22abc%22%7D"
        )
        is None
    )


@pytest.mark.asyncio
async def test_mobile_story_lookup_pages_through_results(make_parser, http, response):
    parser = make_parser(
        DouyinParser, cookies="sessionid=test; ttwid=ttwid_from_config"
    )
    http.get.side_effect = [
        response(
            {
                "status_code": 0,
                "has_more": True,
                "next_offset": 20,
                "active_data": {
                    "data": [{"aweme_id": "1111111111111111111"}],
                    "has_more": True,
                },
            }
        ),
        response(
            {
                "status_code": 0,
                "has_more": False,
                "next_offset": 0,
                "active_data": {"data": [_story_item()], "has_more": False},
            }
        ),
    ]

    story = await parser.mobile_client.find_story(STORY_AUTHOR_UID, STORY_ID)

    assert story is not None
    assert story.aweme_id == STORY_ID
    offsets = [
        parse_qs(urlsplit(call.args[0]).query)["offset"][0]
        for call in http.get.call_args_list
    ]
    assert offsets == ["0", "20"]
