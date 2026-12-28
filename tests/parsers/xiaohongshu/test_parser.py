"""Test Xiaohongshu note parsing."""

import json
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import parse_qs, urlsplit

import blitz_py
import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu import (
    XiaohongshuParser,
)
from data.plugins.astrbot_plugin_parser.core.public_api import serialize_post
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.web_controller import (
    ParseJob,
    WebController,
    WebItem,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    body_text,
    case_params,
    contents_of_type,
    download_calls,
)

EXPLORE = CASES["xiaohongshu"]["explore"]
DISCOVERY_URL = EXPLORE.url.replace("/explore/", "/discovery/item/")


@pytest.mark.asyncio
@pytest.mark.parametrize("video", [False, True], ids=["explore", "discovery-video"])
async def test_note_topics_keep_inline_links_and_plain_fallback(
    video, make_parser, http, response, monkeypatch, plugin_dir
):
    parser = make_parser(XiaohongshuParser)
    parser.cfg.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    parser.cfg.logo_dir = plugin_dir / "views" / "parser" / "logos"
    topic_id = "6a1234567890abcdef123456"
    note = {
        "type": "video" if video else "normal",
        "title": "Example note",
        "desc": "正文 *原样* <例>\n#好物分享[话题]##睡眠[话题]# #未知[话题]# #护肤[话题]#",
        "time": 0,
        "user": {"nickName" if video else "nickname": "Alice", "avatar": ""},
        "tagList": [
            {"name": "好物分享", "id": topic_id, "type": "topic"},
            {"name": "睡眠"},
            {"name": "护肤", "url": "https://example.invalid/topic"},
        ],
    }
    if video:
        note["video"] = {
            "media": {
                "stream": {"h264": [{"masterUrl": "https://cdn.example/video.mp4"}]}
            }
        }
        state = {"noteData": {"data": {"noteData": note}}}
    else:
        note_id = urlsplit(EXPLORE.url).path.rsplit("/", 1)[-1]
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
    http.get.side_effect = [
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")
    ]

    if video:
        result = await parser.parse_discovery(DISCOVERY_URL)
    else:
        result = await parser.parse_explore(EXPLORE.url, note_id)

    (body,) = result.contents
    view = WebItem.from_content(body)
    expected_plain = "正文 *原样* <例>\n#好物分享#睡眠 #未知[话题]# #护肤"
    if video:
        assert isinstance(body, VideoContent) and body.description == expected_plain
        html = view.fields["description_html"]
    else:
        assert isinstance(body, TextContent) and body.text == expected_plain
        assert view.kind == "markdown" and view.fields["text"] == expected_plain
        assert serialize_post(result, {})["text"] == expected_plain
        html = view.fields["html"]
    assert result.tags == ("好物分享", "睡眠", "护肤")
    link = f'<a href="https://www.xiaohongshu.com/page/topics/{topic_id}">#好物分享</a>'
    assert link in html
    assert '<a href="#">#睡眠</a>' in html
    assert '<a href="#">#护肤</a>' in html
    assert html.count("<a ") == 3
    assert "<br" in html and "*原样* &lt;例&gt;" in html
    assert "#未知[话题]#" in html

    documents = []
    render_png = blitz_py.render_png

    def capture(document, **options):
        documents.append(document)
        return render_png(document, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture)
    renderer = PostCardRenderer(parser.cfg, ParserService(parser.cfg))
    assert await renderer.render_card(result)
    (document,) = documents
    assert document.count(link) == 1
    assert document.count("#好物分享") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", [False, True], ids=["explore", "discovery"])
@pytest.mark.parametrize(
    ("counts", "expected", "approximate"),
    [
        (("42", "0", "7"), (42, 0, 7), {}),
        (
            ("17K", "1.6万", "6,044"),
            (17_000, 16_000, 6_044),
            {"like_count": "17K", "favorite_count": "1.6万"},
        ),
        (
            ("1.2万+", "0", "999+"),
            (None, 0, None),
            {"like_count": "1.2万+", "share_count": "999+"},
        ),
    ],
    ids=["digits", "formatted", "lower-bound"],
)
async def test_note_keeps_comments_from_the_existing_page(
    make_parser, http, response, downloader, discovery, counts, expected, approximate
):
    parser = make_parser(XiaohongshuParser)
    parser.cfg.collection.max_comments = 0
    url = DISCOVERY_URL if discovery else EXPLORE.url
    note = {
        "type": "normal",
        "title": "Sample note",
        "desc": "Note body",
        "user": {
            "nickName" if discovery else "nickname": "Alice",
            "avatar": "",
            "userId": "6375ddf3000000000201a275",
        },
        "time": 1700000000123,
        "lastUpdateTime": 1700000400123,
        "tagList": [{"name": "Travel"}, {"name": "Nature"}],
        "imageList": [],
        "interactInfo": {
            "commentCount": "15",
            "likedCount": counts[0],
            "collectedCount": counts[1],
            "shareCount": counts[2],
        },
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

    assert body_text(result) == "Note body"
    assert (result.timestamp, result.updated_at) == (1700000000, 1700000400)
    assert result.tags == ("Travel", "Nature")
    assert result.author.source_id == "6375ddf3000000000201a275"
    assert (
        result.author.profile_url
        == "https://www.xiaohongshu.com/user/profile/6375ddf3000000000201a275"
    )
    assert result.comment_count == (16 if discovery else 15)
    assert (result.like_count, result.favorite_count, result.share_count) == expected
    assert result.approximate_counts == approximate
    source = downloader.download.return_value
    assert result.comments == [
        Comment(
            "Bob",
            source_id="parent",
            contents=(
                result.comments[0].contents[0],
                StickerContent(source, "[完啦R]"),
                ImageContent(source),
            ),
            timestamp=1700000000,
            like_count=12,
            avatar=source,
            replies=(
                Comment(
                    "Carol",
                    contents=result.comments[0].replies[0].contents,
                    reply_id="parent",
                    reply_name="Bob",
                ),
            ),
            reply_count=4,
            location="四川",
        ),
        Comment(
            "Bob",
            contents=result.comments[1].contents,
            timestamp=1700000000,
            like_count=12,
            avatar=source,
        ),
    ]
    assert isinstance(part := result.comments[0].contents[0], TextContent)
    assert part.text == "First "
    assert result.comments[1].text == "Second"
    assert result.comments[0].replies[0].text == "A reply"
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
                "fileId": "sample-file-id",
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
        [response(html=html)]
        if discovery
        else [response(html="<html></html>"), response(html=html)]
    )
    url = DISCOVERY_URL if discovery else EXPLORE.url
    result = await parser.parse(*parser.search_url(url))

    (gallery,) = result.contents
    assert isinstance(gallery, GalleryContent)
    dynamic, still = gallery.items
    assert isinstance(dynamic, LivePhotoContent) and dynamic.source.url == clip
    assert isinstance(dynamic.preview, ImageContent)
    assert isinstance(still, ImageContent)
    assert download_calls(downloader, ".mp4")[-1].kwargs["backup_urls"] == (
        "https://sns-video-qc.xhscdn.com/mirror.mp4",
    )
    assert download_calls(downloader, ".jpg") == [
        call(
            "https://ci.xiaohongshu.com/sample-file-id?imageView2/2/w/2160/format/jpg",
            backup_urls=(photo,),
            default_suffix=".jpg",
        ),
        call(f"{photo}-still", backup_urls=(), default_suffix=".jpg"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "codec_options", "expected", "discovery", "original"),
    [
        ("normal", {}, None, False, False),
        ("video", {}, "h264", False, False),
        ("video", {"video_codec_list": ["HEV", "AVC"]}, "h265", True, False),
        ("video", {"video_codec_list": ["HEV", "AVC"]}, "h264", False, False),
        ("video", {}, "h264", True, True),
    ],
    ids=["image", "default-avc", "discovery-hev", "hev-unavailable", "original-video"],
)
async def test_note_uses_selected_stream_in_webui_and_chat(
    kind,
    codec_options,
    expected,
    discovery,
    original,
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
    if original:
        note["video"]["consumer"] = {"originVideoKey": "video/original.mp4"}
    responses = []
    if discovery:
        note["user"] = {"nickName": "Alice", "avatar": ""}
        note["imageList"] = [{"url": cover}]
        note.update(time=1700000000123, lastUpdateTime=1700000000123)
        state = {"noteData": {"data": {"noteData": note}}}
    else:
        state = {"note": {"noteDetailMap": {note_id: {"note": note}}}}
        responses.append(response(html="<html></html>"))
    responses.append(
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>")
    )
    http.get.side_effect = responses
    url = DISCOVERY_URL if discovery else EXPLORE.url

    result = await parser.parse(*parser.search_url(url))

    assert result.url
    assert urlsplit(result.url).path == urlsplit(url).path
    assert result.title == "Sample note"
    assert result.author and result.author.name == "Alice"
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    if kind == "video":
        (video,) = contents_of_type(result, VideoContent)
        assert video.description == "Note body"
        assert video.dimensions == (None if original else (1280, 720))
        assert video.source.size_bytes is None
        assert not contents_of_type(result, ImageContent)
        assert await video.source.get_path() == video_path
        stream_url = f"https://cdn.example/{expected}.mp4"
        (download,) = download_calls(downloader, ".mp4")
        if original:
            assert download.args == (
                "https://sns-video-hw.xhscdn.com/video/original.mp4",
            )
            assert download.kwargs["backup_urls"] == (
                "https://sns-video-bd.xhscdn.com/video/original.mp4",
                stream_url,
            )
        else:
            assert download.args == (stream_url,)
            assert download.kwargs["backup_urls"] == ()

        parser.cfg._plugin_name = "astrbot_plugin_parser"
        parser.cfg.result_ttl = 60
        service = ParserService(parser.cfg)
        monkeypatch.setattr(service, "parse_url", AsyncMock(return_value=result))
        controller = WebController(Mock(), parser.cfg, service)
        job = ParseJob(owner=None)
        await controller._parse_job(job, url, "xiaohongshu")

        video_item = next(item for item in job.items if item.kind == "video")
        assert video_item.to_payload()["status"] == "ready"
        assert video_item.asset is not None and video_item.asset.path == video_path
        assert video_item.preview_url
    else:
        (image,) = contents_of_type(result, ImageContent)
        assert body_text(result) == "Note body"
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
        response(html="<html></html>"),
        response(html="<script>window.__INITIAL_STATE__={}</script>"),
        response(html=f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"),
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == DISCOVERY_URL
    assert result.title == "Discovery note"
    assert body_text(result) == "Note body"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(contents_of_type(result, ImageContent)) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (image,)
    assert http.get.call_args_list == [
        call(short_url, headers=parser.ios_headers, allow_redirects=False, proxy=None),
        call(
            DISCOVERY_URL.replace("xsec_source=app_share", "xsec_source=pc_share"),
            headers=parser.SHARE_HEADERS,
            allow_redirects=True,
        ),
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
        response(html="<html>Unavailable</html>"),
        response(html="<script>window.__INITIAL_STATE__={}</script>"),
    ]

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(EXPLORE.url))

    assert [request.args[0] for request in http.get.call_args_list] == [
        DISCOVERY_URL.replace("xsec_source=app_share", "xsec_source=pc_share"),
        EXPLORE.url,
        DISCOVERY_URL,
    ]
    assert not download_calls(downloader, ".jpg")
    assert not download_calls(downloader, ".mp4")
