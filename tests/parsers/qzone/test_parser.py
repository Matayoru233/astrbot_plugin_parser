"""Test QQ Zone public share parsing."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.qzone import QZoneParser
from data.plugins.astrbot_plugin_parser.core.parsers.qzone.parser import (
    _find_comment_match,
    _merge_comment_tree,
)
from data.plugins.astrbot_plugin_parser.core.parsers.qzone.api import qzone_gtk
from data.plugins.astrbot_plugin_parser.core.parsers.qzone.share_page import (
    extract_post,
)
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    body_text,
    contents_of_type,
    download_calls,
)

SHARE_URL = CASES["qzone"]["public_share"].url


def _comment(author: str, text: str, source_id: str | None = None, **kwargs):
    from data.plugins.astrbot_plugin_parser.core.models import Comment, TextContent

    return Comment(
        author,
        source_id=source_id,
        contents=(TextContent(text),),
        **kwargs,
    )


def test_comment_merge_uses_ids_and_only_unique_content_fallbacks():
    first = _comment("Same", "same", "1")
    second = _comment("Same", "same", "2")
    assert _find_comment_match([first], second) is None

    missing_id = _comment("Same", "same")
    assert _find_comment_match([first], missing_id) == 0
    assert (
        _find_comment_match([missing_id, _comment("Same", "same", "2")], missing_id)
        is None
    )


def test_comment_tree_merge_keeps_replies_and_fills_missing_metadata():
    existing = _comment(
        "Alice",
        "body",
        "10",
        timestamp=None,
        like_count=0,
        reply_count=None,
        replies=(_comment("Bob", "reply", "20"),),
    )
    incoming = _comment(
        "Alice",
        "body",
        "10",
        timestamp=1700000000,
        like_count=3,
        reply_count=2,
        replies=(
            _comment("Bob", "reply", "20"),
            _comment("Carol", "reply two", "21"),
        ),
    )

    merged = _merge_comment_tree(existing, incoming)

    assert (merged.timestamp, merged.like_count, merged.reply_count) == (
        1700000000,
        0,
        2,
    )
    assert [reply.source_id for reply in merged.replies] == ["20", "21"]


def test_share_page_extracts_images_and_video_from_frontpage():
    photo = "https://cdn.example/original.jpg"
    video = "https://cdn.example/video.mp4"
    cover = "https://cdn.example/cover.jpg"
    payload = {
        "data": {
            "cell_pic": {
                "picdata": [
                    {
                        "videoflag": 1,
                        "videodata": {
                            "videourl": video,
                            "videotime": 12000,
                            "coverurl": [{"url": cover}],
                        },
                    },
                    {"picrawurl": photo},
                ],
            },
        },
    }
    html = f"""
        <script>var FrontPage = {{data: {json.dumps(payload)}}};</script>
        <div class="feed" data-hook="info-detail">
            <div class="feed-bd">
                <div class="txt">Public update
                    <a href="https://urlshare.cn/?url=https%3A%2F%2Fexample.com%2Farticle">Read more</a>
                </div>
                <img data-hook="viewPic" data-params="index=0" src="{cover}">
            </div>
        </div>
    """

    post = extract_post(html, SHARE_URL)

    assert post.text == "Public update\nRead more：https://example.com/article"
    assert post.image_urls == [photo]
    assert post.video_url == video
    assert post.video_cover_url == cover
    assert post.video_duration == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "video_first"),
    [("frontpage", False), ("frontpage", True), ("html", False), ("feed", False)],
)
async def test_mixed_post_preserves_media_order(
    source, video_first, make_parser, http, response, downloader
):
    parser = make_parser(QZoneParser)
    photo = "https://cdn.example/photo.jpg"
    video = "https://cdn.example/video.mp4"
    original = "https://example.qpic.cn/original.jpg"
    markup = ""
    if source == "frontpage":
        images = {"picrawurl": photo}
        movie = {"videoflag": 1, "videodata": {"videourl": video}}
        entries = [movie, images] if video_first else [images, movie]
        payload = {"data": {"cell_pic": {"picdata": entries}}}
        markup = f"<script>var FrontPage = {{data: {json.dumps(payload)}}};</script>"
    if source == "html":
        markup = f'<img data-hook="viewPic" src="{photo}"><video src="{video}"></video>'
    responses = [
        response(
            html=f"""
            <div class="feed" data-hook="info-detail" data-params="abc__1700000000">
                <div class="feed-bd"><div class="txt">Public update</div>{markup}</div>
            </div>
            """
        )
    ]
    if source == "feed":
        platform = Mock()
        platform.meta.return_value.name = "aiocqhttp"
        platform.get_client.return_value.get_cookies = AsyncMock(
            return_value={"cookies": "uin=o12345; p_skey=onebot-key"}
        )
        parser.cfg.context = SimpleNamespace(
            platform_manager=SimpleNamespace(platform_insts=[platform])
        )
        responses.append(
            response(
                html=json.dumps(
                    {
                        "data": {
                            "feeds": [
                                {
                                    "time": 1700000000,
                                    "photos": [
                                        {"raw": original},
                                        {"is_video": 1, "videourl": video},
                                    ],
                                }
                            ]
                        }
                    }
                )
            )
        )
        responses.append(response(html='{"code":0}'))
    http.get.side_effect = responses

    result = await parser.parse(*parser.search_url(SHARE_URL))

    text, gallery = result.contents
    assert isinstance(text, TextContent)
    assert isinstance(gallery, GalleryContent)
    assert [type(item) for item in gallery.items] == (
        [VideoContent, ImageContent] if video_first else [ImageContent, VideoContent]
    )
    assert download_calls(downloader, ".jpg")[-1].args == (
        (original if source == "feed" else photo),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_onebot", [False, True])
async def test_public_post_extracts_text_and_photo(
    has_onebot, make_parser, http, response, downloader
):
    parser = make_parser(QZoneParser)
    parser.cfg.collection.max_comments = 0
    photo = "https://cdn.example/photo.jpg"
    original = "https://example.qpic.cn/original.jpg"
    cookies = "uin=o12345; p_skey=onebot-key"
    get_cookies = AsyncMock(return_value={"cookies": cookies})
    platform = Mock()
    platform.meta.return_value.name = "aiocqhttp"
    platform.get_client.return_value.get_cookies = get_cookies
    parser.cfg.context = SimpleNamespace(
        platform_manager=SimpleNamespace(
            platform_insts=[platform] if has_onebot else []
        )
    )
    payload = {"data": {"cell_visitor": {"view_count": 368}}}
    responses = [
        response(
            html=f"""
            <script>var FrontPage = {{data: {json.dumps(payload)}}};</script>
            <div class="feed" data-hook="info-detail" data-params="abc__1700000000">
                <div class="feed-hd"><span class="username">Alice</span></div>
                <div class="feed-bd">
                    <div class="txt">Public update</div>
                    <img data-hook="viewPic" src="{photo}">
                </div>
            </div>
            """
        )
    ]
    if has_onebot:
        responses.append(
            response(
                html=json.dumps(
                    {
                        "data": {
                            "feeds": [
                                {
                                    "time": 1700000000,
                                    "photos": [{"raw": original}],
                                }
                            ]
                        }
                    }
                )
            )
        )
        responses.append(
            response(
                html=json.dumps(
                    {
                        "code": 0,
                        "source_name": "  iPhone &amp; QQ  ",
                        "commentlist": [{"name": "Reader", "content": "Comment"}],
                    }
                )
            )
        )
    http.get.side_effect = responses

    result = await parser.parse(*parser.search_url(SHARE_URL))

    assert result.url == SHARE_URL
    assert result.author and result.author.name == "Alice"
    assert body_text(result) == "Public update"
    assert result.timestamp == 1700000000
    assert result.view_count == 368
    assert result.device == ("iPhone & QQ" if has_onebot else "")
    assert result.comments == []
    assert len(contents_of_type(result, ImageContent)) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (
        (original if has_onebot else photo),
    )
    if has_onebot:
        get_cookies.assert_awaited_once_with(domain="user.qzone.qq.com")
        assert http.get.call_args.kwargs["headers"]["Cookie"] == cookies
    else:
        get_cookies.assert_not_awaited()


@pytest.mark.asyncio
async def test_share_page_without_public_post_raises_parse_error(
    make_parser, http, response
):
    parser = make_parser(QZoneParser)
    http.get.side_effect = [response(html="<html><title>Unavailable</title></html>")]

    with pytest.raises(ParseException):
        await parser.parse(*parser.search_url(SHARE_URL))


@pytest.mark.asyncio
async def test_share_page_comments_are_available_without_onebot(
    make_parser, http, response, downloader
):
    parser = make_parser(QZoneParser)
    parser.cfg.collection.max_comments = 0
    payload = {
        "data": {
            "cell_comment": {
                "iRealCount": 2,
                "comments": [
                    {
                        "commentid": "10",
                        "user": {"nickname": "Alice", "uin": 12345},
                        "content": "First &amp; best [em]e400843[/em]🧐[em]e400869[/em]",
                        "date": 1700000001,
                        "likeNum": 2,
                        "replynum": 1,
                        "isStickTop": True,
                        "replys": [
                            {
                                "replyid": "11",
                                "user": {"nickname": "Bob", "uin": "67890"},
                                "target": {"nickname": "Alice", "uin": 12345},
                                "content": "[em]e400843[/em]🥳[em]bad[/em]",
                            }
                        ],
                    },
                    {"user": {"nickname": "Charlie"}, "content": "Second"},
                ],
            }
        }
    }
    http.get.side_effect = [
        response(
            html=f"""
            <script>var FrontPage = {{data: {json.dumps(payload)}}};</script>
            <div class="feed" data-hook="info-detail">
                <div class="feed-bd"><div class="txt">Public update</div></div>
            </div>
            """
        )
    ]

    result = await parser.parse(*parser.search_url(SHARE_URL))

    assert result.comment_count == 2
    comment, second = result.comments
    assert (second.author, second.text) == ("Charlie", "Second")
    assert (comment.author, comment.text, comment.timestamp) == (
        "Alice",
        "First & best [em]e400843[/em]🧐[em]e400869[/em]",
        1700000001,
    )
    assert comment.like_count == 2
    assert comment.reply_count == 1
    assert comment.source_id == "10"
    assert comment.pinned
    (reply,) = comment.replies
    assert (reply.author, reply.text) == ("Bob", "[em]e400843[/em]🥳[em]bad[/em]")
    assert (reply.source_id, reply.reply_name, reply.reply_id) == ("11", "Alice", None)
    intro, first, emoji, second = comment.contents
    assert isinstance(intro, TextContent) and intro.text == "First & best "
    assert isinstance(first, StickerContent) and first.alt == "[em]e400843[/em]"
    assert isinstance(emoji, TextContent) and emoji.text == "🧐"
    assert isinstance(second, StickerContent) and second.alt == "[em]e400869[/em]"
    repeated, tail = reply.contents
    assert isinstance(repeated, StickerContent) and repeated.source is first.source
    assert isinstance(tail, TextContent) and tail.text == "🥳[em]bad[/em]"
    assert {request.args[0] for request in download_calls(downloader, ".png")} == {
        "https://qzonestyle.gtimg.cn/qzone/em/e400843.png",
        "https://qzonestyle.gtimg.cn/qzone/em/e400869.png",
    }
    assert len(download_calls(downloader, ".png")) == 2
    assert comment.avatar is not None and reply.avatar is not None
    assert [request.args[0] for request in download_calls(downloader, ".jpg")] == [
        "https://q4.qlogo.cn/headimg_dl?dst_uin=12345&spec=640",
        "https://q4.qlogo.cn/headimg_dl?dst_uin=67890&spec=640",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail_result", "canonical_keys"),
    [
        ("comments", False),
        ("comments", True),
        ("partial", False),
        ("timeout", False),
        ("wrong_post", False),
    ],
)
async def test_comments_use_onebot_session_and_keep_public_post(
    make_parser, http, response, detail_result, canonical_keys
):
    parser = make_parser(QZoneParser)
    parser.cfg.collection.max_comments = 1
    cookies = "uin=o12345; p_skey=onebot-key"
    get_cookies = AsyncMock(return_value={"cookies": cookies})
    platform = Mock()
    platform.meta.return_value.name = "aiocqhttp"
    platform.get_client.return_value.get_cookies = get_cookies
    parser.cfg.context = SimpleNamespace(
        platform_manager=SimpleNamespace(platform_insts=[platform])
    )
    query = parse_qs(urlsplit(SHARE_URL).query)
    host_uin = query["u"][0]
    tid = query["i"][0]
    share_url = (
        SHARE_URL.replace("&u=", "&res_uin=").replace("&i=", "&cellid=")
        if canonical_keys
        else SHARE_URL
    )
    photo = "https://cdn.example/photo.jpg"
    reply_content = (
        "@{uin:12345,nick:饰乐,who:1,auto:1}111, 测试二级评论 "
        "@{uin:67890,nick:Alice, Jr.,auto:1}  {keep} [em]e401184[/em]"
    )
    payload = {
        "code": 0,
        "uin": int(host_uin),
        "tid": "another-post" if detail_result == "wrong_post" else tid,
        "source_name": "iPhone",
        "cmtnum": 2,
        "commentlist": [
            {
                "tid": 20,
                "name": "Alice",
                "content": "First &amp; best",
                "create_time": 1700000001,
                "list_3": [
                    {
                        "tid": None if detail_result == "partial" else 21,
                        "name": "Bob",
                        "content": reply_content,
                        "source_name": " Android &amp; QQ ",
                    }
                ],
            },
            {"name": "Charlie", "content": "Second"},
        ],
    }
    public_comments = ""
    if detail_result == "partial":
        preview = {
            "data": {
                "cell_comment": {
                    "iRealCount": 3,
                    "comments": [
                        {"name": "Dora", "content": "Only on the share page"},
                        {
                            "name": "Alice",
                            "content": "First &amp; best",
                            "date": 1700000001,
                            "replys": [
                                {"name": "Eva", "content": "Preview reply"},
                                {
                                    "name": "Bob",
                                    "replyid": "21",
                                    "content": reply_content,
                                },
                            ],
                        },
                    ],
                }
            }
        }
        public_comments = (
            f"<script>var FrontPage = {{data: {json.dumps(preview)}}};</script>"
        )
    http.get.side_effect = [
        response(
            html=f"""
            {public_comments}
            <div class="feed" data-hook="info-detail">
                <div class="feed-bd">
                    <div class="txt">Public update</div>
                    <img data-hook="viewPic" src="{photo}">
                </div>
            </div>
            """
        ),
        response(html='{"code":0,"data":{"feeds":[]}}'),
        TimeoutError()
        if detail_result == "timeout"
        else response(html=f"_Callback({json.dumps(payload)});"),
    ]

    result = await parser.parse(*parser.search_url(share_url))

    get_cookies.assert_awaited_once_with(domain="user.qzone.qq.com")
    detail_request = http.get.call_args
    assert detail_request.args[0].endswith("/emotion_cgi_msgdetail_v6")
    assert detail_request.kwargs["params"] == {
        "uin": host_uin,
        "tid": tid,
        "format": "jsonp",
        "g_tk": qzone_gtk("onebot-key"),
    }
    assert detail_request.kwargs["headers"]["Cookie"] == cookies
    assert body_text(result) == "Public update"
    assert len(contents_of_type(result, ImageContent)) == 1
    assert result.device == (
        "iPhone" if detail_result in {"comments", "partial"} else ""
    )
    if detail_result == "partial":
        assert result.comment_count == 2
        assert [comment.author for comment in result.comments] == [
            "Dora",
            "Alice",
            "Charlie",
        ]
        comment = result.comments[1]
        assert comment.source_id == "20"
        preview_reply, detail_reply = comment.replies
        assert (preview_reply.author, detail_reply.author) == ("Eva", "Bob")
        assert (
            detail_reply.source_id,
            detail_reply.reply_name,
            detail_reply.device,
        ) == (
            "21",
            "饰乐",
            "Android & QQ",
        )
    elif detail_result == "comments":
        assert result.comment_count == 2
        comment, second = result.comments
        assert (second.author, second.text) == ("Charlie", "Second")
        assert (comment.author, comment.text, comment.timestamp) == (
            "Alice",
            "First & best",
            1700000001,
        )
        assert comment.source_id == "20"
        (reply,) = comment.replies
        assert (reply.author, reply.text) == (
            "Bob",
            "@饰乐 111, 测试二级评论 @Alice, Jr. {keep} [em]e401184[/em]",
        )
        assert (reply.source_id, reply.reply_name, reply.reply_id) == (
            "21",
            "饰乐",
            None,
        )
        assert reply.device == "Android & QQ"
        assert isinstance(reply.contents[1], StickerContent)
    else:
        assert result.comments == []
        assert result.comment_count is None
