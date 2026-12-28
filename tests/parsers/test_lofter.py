import json

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    MarkdownContent,
    MediaSource,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import LofterParser

_POST_URL = "https://example.lofter.com/post/1a_2b"
_SHORT_URL = "https://s.lofter.com/-s/abc123"


def _detail(**post):
    return {
        "meta": {"status": 200},
        "response": {"posts": [{"post": {"id": 43, "blogId": 26, **post}}]},
    }


def _tag_post(permalink: str, *, blog_name: str = "example", **view):
    return {
        "blogInfo": {"blogName": blog_name, "blogNickName": "作者"},
        "postData": {"postView": {"permalink": permalink, **view}},
    }


@pytest.mark.asyncio
async def test_lofter_tag_search_keeps_the_full_batch_and_opens_the_post(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(LofterParser)
    downloader.download.side_effect = lambda url, **_: MediaSource(
        url=url, path=tmp_path / "image.jpg"
    )
    cover = "https://imglf4.lf127.net/cover.jpg"
    first = _tag_post(
        "1a_2b",
        title="作品标题",
        digest="<p>作品 &amp; 简介</p>",
        firstImage={"orign": cover},
        publishTime=1750000000123,
    )
    http.post.side_effect = [
        body_response(
            json.dumps(
                {
                    "code": 0,
                    "data": {
                        "list": [
                            first,
                            _tag_post("bad"),
                            first,
                            _tag_post("1a_2c", digest="第二篇"),
                        ],
                        "offset": 12,
                    },
                }
            )
        ),
        body_response(json.dumps(_detail(title="作品标题", content="<p>正文</p>"))),
    ]

    assert parser.supports_search
    first_result, second_result = await parser.search("  #插画#  ", count=1)

    assert first_result.source_id == "43"
    assert first_result.url == _POST_URL
    assert first_result.contents is None
    assert first_result.title == "作品标题"
    assert first_result.summary == "作品 & 简介"
    assert first_result.timestamp == 1750000000
    assert first_result.author is not None and first_result.author.name == "作者"
    assert first_result.cover is not None and first_result.cover.source.url == cover
    assert second_result.title == "第二篇"
    assert second_result.url == "https://example.lofter.com/post/1a_2c"
    http.post.assert_called_once()
    assert http.post.call_args.kwargs["data"] == {
        "product": "lofter-android-8.1.20",
        "tag": "插画",
        "type": "total",
        "offset": "0",
    }
    result = await parser.parse(*parser.search_url(first_result.url))
    assert result.source_id == first_result.source_id
    assert result.contents is not None


@pytest.mark.asyncio
async def test_lofter_tag_search_keeps_same_post_id_from_different_blogs(
    make_parser, http, body_response
):
    parser = make_parser(LofterParser)
    http.post.side_effect = [
        body_response(
            json.dumps(
                {
                    "code": 0,
                    "data": {
                        "list": [
                            _tag_post("1a_2b"),
                            _tag_post("1b_2b", blog_name="other"),
                            _tag_post("1a_2b"),
                        ],
                        "offset": 3,
                    },
                }
            )
        ),
        body_response(json.dumps({"code": 0, "data": {"list": [], "offset": 3}})),
    ]

    results = await parser.search("插画", count=2)

    assert [result.url for result in results] == [
        "https://example.lofter.com/post/1a_2b",
        "https://other.lofter.com/post/1b_2b",
    ]
    assert [result.source_id for result in results] == ["43", "43"]


@pytest.mark.asyncio
async def test_lofter_tag_search_follows_the_cursor_and_stops_if_it_stalls(
    make_parser, http, body_response
):
    parser = make_parser(LofterParser)
    http.post.side_effect = [
        body_response(
            json.dumps(
                {"code": 0, "data": {"list": [_tag_post("1a_2b")], "offset": 18}}
            )
        ),
        body_response(
            json.dumps(
                {
                    "code": 0,
                    "data": {
                        "list": [_tag_post("1a_2b"), _tag_post("1a_2c")],
                        "offset": 18,
                    },
                }
            )
        ),
        body_response(
            json.dumps(
                {
                    "code": 0,
                    "data": {
                        "list": [_tag_post("1a_2d"), _tag_post("1a_2e")],
                        "offset": 36,
                    },
                }
            )
        ),
    ]

    results = await parser.search("插画", page=2, count=2)

    assert [result.source_id for result in results] == ["45", "46"]
    assert [call.kwargs["data"]["offset"] for call in http.post.call_args_list] == [
        "0",
        "18",
        "18",
    ]


@pytest.mark.asyncio
async def test_lofter_page_replays_invalid_first_batch_to_reach_next_results(
    make_parser, http, body_response
):
    parser = make_parser(LofterParser)
    invalid = _tag_post("bad")
    first_batch = [invalid, invalid, invalid, _tag_post("1a_2b")]
    second_batch = [_tag_post("1a_2c"), _tag_post("1a_2d")]
    third_batch = [_tag_post("1a_2e"), _tag_post("1a_2f")]
    http.post.side_effect = [
        body_response(json.dumps({"code": 0, "data": {"list": first_batch, "offset": 4}})),
        body_response(json.dumps({"code": 0, "data": {"list": second_batch, "offset": 6}})),
        body_response(json.dumps({"code": 0, "data": {"list": third_batch, "offset": 8}})),
    ]

    results = await parser.search("插画", page=2, count=2)

    assert [result.source_id for result in results] == ["46", "47"]
    assert [call.kwargs["data"]["offset"] for call in http.post.call_args_list] == [
        "0",
        "4",
        "6",
    ]


@pytest.mark.asyncio
async def test_lofter_tag_search_distinguishes_no_results_from_a_malformed_response(
    make_parser, http, body_response
):
    parser = make_parser(LofterParser)
    http.post.side_effect = [
        body_response('{"code":0,"data":null}'),
        body_response('{"code":0,"data":{"list":{}}}'),
    ]

    assert await parser.search("不存在的标签") == []
    with pytest.raises(ParseException, match="搜索结果格式无效"):
        await parser.search("插画")


@pytest.mark.asyncio
async def test_lofter_preserves_article_order_and_keeps_distinct_gallery_photos(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(LofterParser)
    downloader.download.side_effect = lambda url, **_: MediaSource(
        url=url, path=tmp_path / "image.jpg"
    )
    thumbnail = "https://imglf3.lf127.net/thumb.jpg"
    inline = "https://imglf4.lf127.net/inline.jpg?imageView&watermark=1"
    first = "https://imglf4.lf127.net/first.jpg"
    second = "https://imglf5.lf127.net/second.jpg"
    avatar = "https://avaimg.lf127.net/avatar.jpg"
    http.post.side_effect = [
        body_response(
            json.dumps(
                _detail(
                    title="公开作品",
                    blogInfo={
                        "blogName": "example",
                        "blogNickName": "作者",
                        "bigAvaImg": avatar,
                    },
                    publishTime=1750000000123,
                    tagList=["插画", "日常"],
                    postCount={"responseCount": 3, "favoriteCount": 9, "shareCount": 0},
                    content=(
                        f'<p>前文<img src="{thumbnail}?width=300" alt="插图">'
                        '<a href="/about">后文</a></p>'
                    ),
                    photoLinks=json.dumps(
                        [
                            {"small": thumbnail, "orignWithTag": inline},
                            {"orign": first},
                            {
                                "orign": "https://imglf4.lf127.net.example.org/foreign.jpg"
                            },
                            {"orign": second},
                        ]
                    ),
                )
            )
        )
    ]

    result = await parser.parse(
        *parser.search_url("分享：https://www.lofter.com/post/1a_2b?from=share")
    )

    assert result.url == _POST_URL
    assert result.source_id == "43"
    assert result.title == "公开作品"
    assert result.author is not None and result.author.name == "作者"
    assert result.author.avatar is not None and result.author.avatar.url == avatar
    assert result.timestamp == 1750000000
    assert result.tags == ("插画", "日常")
    assert (result.comment_count, result.like_count, result.share_count) == (3, 9, 0)
    before, image, after, gallery = result.contents
    assert isinstance(before, MarkdownContent) and before.text == "前文"
    assert isinstance(image, ImageContent) and image.alt == "插图"
    assert image.source.url == inline
    assert isinstance(after, MarkdownContent)
    assert after.text == "[后文](https://example.lofter.com/about)"
    assert isinstance(gallery, GalleryContent)
    assert [item.source.url for item in gallery.items] == [first, second]
    assert http.post.call_args.kwargs["data"] == {"postid": "43", "targetblogid": "26"}
    http.request.assert_not_called()


@pytest.mark.asyncio
async def test_lofter_video_uses_public_mp4_and_preserves_cover_and_duration(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(LofterParser)
    downloader.download.side_effect = lambda url, **_: MediaSource(
        url=url, path=tmp_path / "media"
    )
    playback = "https://vodm2lzexwq.vod.126.net/video.mp4?authSign=sample%2Bvalue"
    cover = "https://imglf6.lf127.net/cover.jpg"
    http.post.side_effect = [
        body_response(
            json.dumps(
                _detail(
                    embed=json.dumps(
                        {
                            "type": "uservideo",
                            "originUrl": "https://vodm2lzexwq.vod.126.net.example.org/video.mp4",
                            "flashurl": playback,
                            "video_img_url": cover,
                            "duration": 12,
                        }
                    )
                )
            )
        )
    ]

    result = await parser.parse(*parser.search_url(_POST_URL))

    (video,) = result.contents
    assert isinstance(video, VideoContent)
    assert video.source.url == playback
    assert video.cover is not None and video.cover.url == cover
    assert video.duration == result.duration == 12


@pytest.mark.asyncio
async def test_lofter_short_link_keeps_returned_comments_replies_and_stickers(
    make_parser, http, body_response, response
):
    parser = make_parser(LofterParser)
    parser.cfg.collection.max_comments = 1
    parser.cfg.collection.fetch_comment_replies = False
    comment = {
        "id": 10,
        "content": "<p>前[赞]后</p>",
        "publisherBlogInfo": {"blogNickName": "读者"},
        "publishTime": 1750000000999,
        "likeCount": 4,
        "l2Count": 3,
        "ipLocation": "广东",
        "emotes": [{"name": "[赞]", "url": "https://imglf6.lf127.net/like.png"}],
        "l2Comments": [
            {
                "id": 11,
                "content": "谢谢",
                "replyL1CommentId": 10,
                "replyL2CommentId": 0,
                "replyBlogInfo": {"blogNickName": "读者"},
            }
        ],
    }
    http.get.side_effect = [
        response(status=302, headers={"Location": "/-s/next456"}),
        response(status=302, headers={"Location": f"{_POST_URL}?from=share"}),
    ]
    http.post.side_effect = [body_response(json.dumps(_detail(content="<p>正文</p>")))]
    http.request.side_effect = [
        body_response(
            json.dumps(
                {
                    "code": 0,
                    "data": {
                        "hotList": [comment],
                        "list": [comment, {"id": 12, "content": "第二条"}],
                    },
                }
            )
        )
    ]

    result = await parser.parse(*parser.search_url(f"{_SHORT_URL}#share"))

    assert result.url == _POST_URL
    assert result.comment_count is None
    first, second = result.comments
    assert (first.author, first.timestamp, first.like_count, first.location) == (
        "读者",
        1750000000,
        4,
        "广东",
    )
    before, sticker, after = first.contents
    assert isinstance(before, TextContent) and before.text == "前"
    assert isinstance(sticker, StickerContent) and sticker.alt == "[赞]"
    assert isinstance(after, TextContent) and after.text == "后"
    assert first.reply_count == 3
    (reply,) = first.replies
    assert (reply.text, reply.reply_id, reply.reply_name) == ("谢谢", "10", "读者")
    assert second.text == "第二条"
    http.request.assert_called_once()


@pytest.mark.asyncio
async def test_lofter_short_link_rejects_redirects_outside_lofter(
    make_parser, http, response
):
    parser = make_parser(LofterParser)
    http.get.side_effect = [
        response(
            status=302,
            headers={"Location": "https://lofter.com.example.org/post/1a_2b"},
        )
    ]

    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(_SHORT_URL))

    http.get.assert_called_once()
    http.post.assert_not_called()
