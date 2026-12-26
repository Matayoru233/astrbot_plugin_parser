"""Test Xiaohongshu note parsing."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    StickerContent,
    TextContent,
)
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
    download_calls,
)

EXPLORE = CASES["xiaohongshu"]["explore"]
DISCOVERY_URL = EXPLORE.url.replace("/explore/", "/discovery/item/")


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", [False, True], ids=["explore", "discovery"])
async def test_note_reads_only_the_first_comments_from_the_existing_page(
    make_parser, http, response, downloader, discovery
):
    parser = make_parser(XiaohongshuParser)
    parser.cfg.rules.max_comments = 1
    url = DISCOVERY_URL if discovery else EXPLORE.url
    note = {
        "type": "normal",
        "title": "Sample note",
        "desc": "Note body",
        "user": {"nickName" if discovery else "nickname": "Alice", "avatar": ""},
        "time": 1700000000123,
        "lastUpdateTime": 1700000000123,
        "imageList": [],
        "interactInfo": {"commentCount": "15"},
    }
    avatar_url = "https://sns-avatar-qc.xhscdn.com/avatar/commenter?imageView2/2/w/120"
    user = {"nickname": "Bob", "image": avatar_url}
    comment = (
        {"user": user, "time": 1700000000456, "likeViewCount": "12"}
        if discovery
        else {
            "userInfo": user,
            "createTime": 1700000000456,
            "likeCount": "12",
        }
    )
    picture_url = "https://sns-webpic-qc.xhscdn.com/comment/picture.jpg"
    comments = [
        None,
        {
            **comment,
            "id": "parent",
            "content": "First [完啦R]",
            "ipLocation": "四川",
            "pictures": [{"url": picture_url.removeprefix("https:")}],
            "subCommentCount": "4",
            "subComments": [
                {
                    "user": {"nickname": "Carol"},
                    "content": "A reply",
                    "targetComment": {"id": "parent"},
                }
            ],
        },
        {**comment, "content": "Second"},
    ]
    if discovery:
        state = {
            "noteData": {
                "data": {
                    "noteData": note,
                    "commentData": {"comments": comments, "commentCount": 16},
                }
            }
        }
    else:
        note_id = urlsplit(url).path.rsplit("/", 1)[-1]
        state = {
            "note": {
                "noteDetailMap": {
                    note_id: {"note": note, "comments": {"list": comments}}
                }
            }
        }
    responses = [] if discovery else [response(html="<html></html>")]
    http.get.side_effect = [
        *responses,
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.text == "Note body"
    assert result.comment_count == (16 if discovery else 15)
    source = downloader.download.return_value
    assert result.comments == [
        Comment(
            "Bob",
            "First [完啦R]",
            1700000000,
            12,
            source,
            pictures=(source,),
            body=(result.comments[0].body[0], StickerContent(source, "[完啦R]")),
            replies=(Comment("Carol", "A reply", reply_to="Bob"),),
            reply_count=4,
            location="四川",
        )
    ]
    assert isinstance(part := result.comments[0].body[0], TextContent)
    assert part.text == "First "
    assert {call.args[0] for call in downloader.download.call_args_list} == {
        avatar_url,
        picture_url,
        "https://sticker.sokoko.org/assets/rednote/%E5%AE%8C%E5%95%A6R",
    }
    requests = http.get.call_args_list
    assert len(requests) == (1 if discovery else 2)
    share_request = requests[0]
    share = urlsplit(share_request.args[0])
    assert share.path == urlsplit(DISCOVERY_URL).path
    assert parse_qs(share.query) == {
        "xsec_token": parse_qs(urlsplit(url).query)["xsec_token"],
        "xsec_source": ["pc_share"],
    }
    assert share_request.kwargs["headers"] == parser.SHARE_HEADERS
    if not discovery:
        assert requests[1].args[0] == url


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", [False, True], ids=["explore", "discovery"])
async def test_live_photo_pairs_clip_and_still_in_gallery(
    make_parser, http, response, downloader, discovery
):
    parser = make_parser(XiaohongshuParser)
    photo = "https://ci.xiaohongshu.com/sample"
    clip = "https://sns-video-bd.xhscdn.com/sample.mp4"
    still_key = "url" if discovery else "urlDefault"
    note = {
        "type": "normal",
        "title": "Live gallery",
        "desc": "",
        "user": {"nickName" if discovery else "nickname": "Alice", "avatar": ""},
        "time": 0,
        "lastUpdateTime": 0,
        "imageList": [
            {
                still_key: photo,
                "livePhoto": True,
                "stream": {
                    "h264": [
                        {
                            "masterUrl": clip.replace("https://", "http://"),
                            "backupUrls": ["//sns-video-qc.xhscdn.com/mirror.mp4"],
                        }
                    ]
                },
            },
            {still_key: f"{photo}-still", "livePhoto": True, "stream": {}},
        ],
    }
    if discovery:
        state = {"noteData": {"data": {"noteData": note}}}
    else:
        note_id = urlsplit(EXPLORE.url).path.rsplit("/", 1)[-1]
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
    html = f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"
    http.get.side_effect = (
        [response(html="<html></html>"), response(html=html)]
        if discovery
        else [response(html=html)]
    )
    url = DISCOVERY_URL if discovery else EXPLORE.url
    result = await parser.parse(*parser.search_url(url))

    dynamic, still = result.contents
    assert isinstance(dynamic, LivePhotoContent) and dynamic.url == clip
    assert isinstance(dynamic.preview, ImageContent)
    assert isinstance(still, ImageContent)
    assert download_calls(downloader, ".mp4")[-1].kwargs["backup_urls"] == (
        "https://sns-video-qc.xhscdn.com/mirror.mp4",
    )
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        photo,
        f"{photo}-still",
    ]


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
    http,
    response,
    downloader,
    tmp_path,
    monkeypatch,
):
    parser = make_parser(XiaohongshuParser, **codec_options)
    cover = "https://cdn.example/cover.jpg"
    video_path = tmp_path / f"{expected}.mp4"
    video_path.write_bytes(b"video")
    downloader.download.return_value = MediaSource.from_path(video_path)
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
    responses = []
    if discovery:
        note["user"] = {"nickName": "Alice", "avatar": ""}
        note["imageList"] = [{"url": cover}]
        note.update(time=1700000000123, lastUpdateTime=1700000000123)
        state = {"noteData": {"data": {"noteData": note}}}
        responses.append(response(html="<html></html>"))
    else:
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
    responses.append(
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")
    )
    http.get.side_effect = responses
    url = DISCOVERY_URL if discovery else EXPLORE.url

    result = await parser.parse(*parser.search_url(url))

    assert result.url == url
    assert result.title == "Sample note"
    assert result.text == "Note body"
    assert result.author and result.author.name == "Alice"
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    if kind == "video":
        (video,) = result.video_contents
        assert video.dimensions == (1280, 720)
        assert video.size == 123456
        assert not result.img_contents
        assert await video.get_path() == video_path
        assert download_calls(downloader, ".mp4") == [
            call(f"https://cdn.example/{expected}.mp4", default_suffix=".mp4")
        ]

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
        assert not download_calls(downloader, ".mp4")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("xiaohongshu", "short_com", "short_cn"))
async def test_short_link_redirects_to_discovery_when_explore_has_no_note(
    case: Case, make_parser, http, response, downloader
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
    http.get.side_effect = [
        response(status=302, headers={"Location": DISCOVERY_URL}),
        response(html="<script>window.__INITIAL_STATE__={}</script>"),
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"),
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == DISCOVERY_URL
    assert result.title == "Discovery note"
    assert result.text == "Note body"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(result.img_contents) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (image,)
    assert http.get.call_args_list == [
        call(short_url, headers=parser.ios_headers, allow_redirects=False, proxy=None),
        call(EXPLORE.url, headers=parser.headers, allow_redirects=True),
        call(DISCOVERY_URL, headers=parser.ios_headers, allow_redirects=True),
    ]


@pytest.mark.asyncio
async def test_note_raises_parse_error_when_both_pages_lack_content(
    make_parser, http, response, downloader
):
    parser = make_parser(XiaohongshuParser)
    http.get.side_effect = [
        response(html="<html>Unavailable</html>"),
        response(html="<script>window.__INITIAL_STATE__={}</script>"),
    ]

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(EXPLORE.url))

    assert [request.args[0] for request in http.get.call_args_list] == [
        EXPLORE.url,
        DISCOVERY_URL,
    ]
    assert not download_calls(downloader, ".jpg")
    assert not download_calls(downloader, ".mp4")


class _Page:
    def __init__(self, status: int, body: str, url: str):
        self.status = status
        self._body = body
        self.url = url

    async def text(self) -> str:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_fetch_page_reports_rejected_status():
    """4xx 且不是验证码页时直接报错，不要拿错误页去解析。"""
    parser = object.__new__(XiaohongshuParser)
    parser._session = SimpleNamespace(
        closed=False,
        get=lambda url, **kwargs: _Page(404, "<html>not found</html>", url),
    )

    with pytest.raises(ParseException, match="HTTP 404"):
        await parser._fetch_page(
            "https://www.xiaohongshu.com/explore/x", headers={}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", [False, True], ids=["explore", "discovery"])
async def test_note_cleans_topic_markers(make_parser, http, response, discovery):
    parser = make_parser(XiaohongshuParser)
    note = {
        "type": "normal",
        "title": "Topic note",
        "desc": "今天去 #女仆咖啡厅[话题]# 看演出 #Somi的1周年[话题]# #标签",
        "user": {"nickName" if discovery else "nickname": "Alice", "avatar": ""},
        "time": 1700000000123,
        "lastUpdateTime": 1700000000123,
        "imageList": [],
    }
    if discovery:
        state = {
            "noteData": {
                "data": {
                    "noteData": note,
                    "commentData": {"comments": [], "commentCount": 0},
                }
            }
        }
    else:
        note_id = urlsplit(EXPLORE.url).path.rsplit("/", 1)[-1]
        state = {
            "note": {
                "noteDetailMap": {note_id: {"note": note, "comments": {"list": []}}}
            }
        }
    page = response(
        html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"
    )
    http.get.side_effect = (
        [response(html="<html></html>"), page] if discovery else [page]
    )
    url = DISCOVERY_URL if discovery else EXPLORE.url

    result = await parser.parse(*parser.search_url(url))

    assert result.text == "今天去 #女仆咖啡厅 看演出 #Somi的1周年 #标签"
    assert "[话题]" not in result.text
