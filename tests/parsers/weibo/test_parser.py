"""Test Weibo statuses, reposts, videos, and articles."""

import json
from unittest.mock import call
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ContentUnavailableError
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MarkdownContent,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.weibo import WeiBoParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    body_text,
    case_params,
    contents_of_type,
    download_calls,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["mobile", "desktop", "static-fallback"])
async def test_status_keeps_stills_and_merges_live_metadata_by_photo_id(
    make_parser, http, response, body_response, downloader, mode
):
    parser = make_parser(WeiBoParser)
    url = CASES["weibo"]["status"].url
    bid = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    first = "https://wx1.sinaimg.cn/large/first.jpg"
    second = "https://wx1.sinaimg.cn/large/second.jpg"
    clip = "https://livephoto.us.sinaimg.cn/clip.mov"
    photos = [{"pid": "first", "url": first}, {"pid": "second", "url": second}]
    if mode == "mobile":
        photos[0]["type"] = "pic"
        photos[1].update(type="livephoto", videoSrc=clip)
    responses = [
        response(
            {
                "ok": 1,
                "data": {
                    "user": {"id": 7, "screen_name": "Alice", "profile_image_url": ""},
                    "bid": bid,
                    "text": "",
                    "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                    "pics": photos,
                },
            },
            headers={"Content-Type": "application/json"},
        )
    ]
    if mode != "mobile":
        responses.append(
            body_response(
                json.dumps(
                    {
                        "mblogid": bid if mode == "desktop" else "different",
                        "pic_infos": {"second": {"type": "livephoto", "video": clip}},
                    }
                )
            )
        )
    http.get.side_effect = responses

    result = await parser.parse(*parser.search_url(url))

    (gallery,) = result.contents
    assert isinstance(gallery, GalleryContent)
    still, item = gallery.items
    assert isinstance(still, ImageContent)
    if mode != "static-fallback":
        assert isinstance(item, LivePhotoContent) and item.source.url == clip
        assert isinstance(item.preview, ImageContent)
    else:
        assert isinstance(item, ImageContent)
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        first,
        second,
    ]


@pytest.mark.asyncio
async def test_status_comments_use_live_photo_still_and_keep_embedded_reply(
    make_parser, http, response, body_response, downloader
):
    parser = make_parser(WeiBoParser)
    parser.cfg.collection.max_comments = 1
    url = CASES["weibo"]["status"].url
    still = "https://wx1.sinaimg.cn/large/comment.jpg"
    clip = "https://livephoto.us.sinaimg.cn/comment.mov"
    avatar_hd = "https://wx1.sinaimg.cn/large/avatar.jpg"
    avatar_thumb = "https://wx1.sinaimg.cn/thumb180/avatar.jpg"
    sticker_url = (
        "https://face.t.sinajs.cn/t4/appstyle/expression/ext/normal/sticker.png"
    )
    http.get.side_effect = [
        response(
            {
                "ok": 1,
                "data": {
                    "id": 5234367615996775,
                    "bid": "TestPost",
                    "text": "Original post",
                    "user": {"id": 7, "screen_name": "Author", "profile_image_url": ""},
                    "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                },
            },
            headers={"Content-Type": "application/json"},
        )
    ]
    http.request.side_effect = [
        body_response(
            json.dumps(
                {
                    "data": {
                        "total_number": 3,
                        "data": [
                            {
                                "text_raw": "Hello[smile][smile][unknown]",
                                "text": (
                                    "<b>Hello[smile]</b>"
                                    f'<img alt="[smile]" src="{sticker_url}">'
                                    '<img alt="[unknown]" src="https://example.org/unknown.png">'
                                ),
                                "user": {
                                    "screen_name": "Reader",
                                    "avatar_hd": avatar_hd,
                                    "avatar_large": avatar_hd,
                                    "profile_image_url": avatar_thumb,
                                },
                                "source": " 江苏 ",
                                "isLikedByMblogAuthor": True,
                                "total_number": 19,
                                "pic_infos": {
                                    "photo": {"original": {"url": still}, "video": clip}
                                },
                                "comments": [
                                    {
                                        "text": f'Reply<img alt="[smile]" src="{sticker_url}">',
                                        "source": "广东",
                                        "liked": True,
                                        "user": {"screen_name": "Author"},
                                    }
                                ],
                            },
                            {"text": "Another returned comment"},
                        ],
                    }
                }
            )
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    assert result.comment_count == 3
    comment, second = result.comments
    assert second.text == "Another returned comment"
    assert (comment.author, comment.text) == ("Reader", "Hello[smile][smile][unknown]")
    assert comment.location == "江苏"
    assert comment.author_liked
    assert comment.reply_count == 19
    before, sticker, after, picture = comment.contents
    assert isinstance(before, TextContent) and before.text == "Hello[smile]"
    assert isinstance(sticker, StickerContent) and sticker.alt == "[smile]"
    assert isinstance(after, TextContent) and after.text == "[unknown]"
    assert isinstance(picture, ImageContent)
    assert picture.source is downloader.download.return_value
    (reply,) = comment.replies
    assert reply.text == "Reply[smile]"
    assert reply.location == "广东"
    assert not reply.author_liked
    assert isinstance(reply.contents[1], StickerContent)
    assert reply.contents[1].source is sticker.source
    assert [call.args[0] for call in download_calls(downloader, ".png")] == [
        sticker_url
    ]
    assert download_calls(downloader, ".jpg") == [
        call(still, default_suffix=".jpg"),
        call(avatar_hd, default_suffix=".jpg", backup_urls=(avatar_thumb,)),
    ]


@pytest.mark.asyncio
async def test_status_retains_original_post_and_full_size_image(
    make_parser, http, response, downloader
):
    parser = make_parser(WeiBoParser)
    case = CASES["weibo"]["status"]
    post_id = urlsplit(case.url).path.rstrip("/").rsplit("/", 1)[-1]
    photo = "https://cdn.example/large.jpg"
    video_link = "https://video.weibo.com/show?fid=1034:5234001246355474"
    http.get.side_effect = [
        response(
            {
                "ok": 1,
                "data": {
                    "user": {"id": 7, "screen_name": "Alice", "profile_image_url": ""},
                    "bid": post_id,
                    "text": "First line<br />Second <b>line</b>",
                    "attitudes_count": 3,
                    "reposts_count": "0",
                    "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                    "retweeted_status": {
                        "user": {
                            "id": 8,
                            "screen_name": "Bob",
                            "profile_image_url": "",
                        },
                        "bid": "xyz456",
                        "text": (
                            f'Original post <a href="{video_link}">'
                            '<span class="url-icon"><img src="'
                            "https://h5.sinaimg.cn/upload/2015/09/25/3/"
                            'timeline_card_small_video_default.png"></span>'
                            '<span class="surl-text">Details</span></a>'
                        ),
                        "attitudes_count": "14",
                        "reposts_count": 6,
                        "comments_count": 19,
                        "created_at": "Thu Oct 02 14:39:33 +0800 2025",
                        "pics": [
                            {
                                "url": "https://cdn.example/thumb.jpg",
                                "large": {"url": photo},
                            }
                        ],
                    },
                },
            },
            headers={"Content-Type": "application/json"},
        )
    ]

    result = await parser.parse(*parser.search_url(case.url))

    requested_id = parse_qs(urlsplit(http.get.call_args.kwargs["url"]).query)["id"][0]
    assert requested_id == post_id
    assert result.url == f"https://weibo.com/7/{post_id}"
    assert body_text(result) == "First line\nSecond line"
    assert (result.like_count, result.share_count) == (3, 0)
    assert result.author and result.author.name == "Alice"
    assert isinstance(reference := result.contents[-1], PostReferenceContent)
    assert body_text(reference.post) == f"Original post [Details]({video_link})"
    assert reference.post.comment_count == 19
    assert (reference.post.like_count, reference.post.share_count) == (14, 6)
    assert reference.post.url == "https://weibo.com/8/xyz456"
    assert len(contents_of_type(reference.post, ImageContent)) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (photo,)


@pytest.mark.asyncio
@pytest.mark.parametrize("desktop", [False, True], ids=["mobile", "desktop"])
async def test_long_mixed_status_preserves_media_order_without_duplicates(
    make_parser, http, response, body_response, downloader, desktop
):
    parser = make_parser(WeiBoParser)
    case = CASES["weibo"]["long_mixed_status"]
    bid = case.url.rsplit("/", 1)[-1]
    first, second = (
        f"https://wx1.sinaimg.cn/large/{name}.jpg" for name in ("one", "two")
    )
    video = "https://f.video.weibocdn.com/example.mp4"
    cover = "https://wx1.sinaimg.cn/large/cover.jpg"
    page = {"media_info": {"stream_url_hd": video}, "url_ori": "http://t.cn/cover"}
    data = {
        "id": "5363311569013330",
        "bid": bid,
        "user": {"id": 7, "screen_name": "Author", "profile_image_url": ""},
        "created_at": "Thu Oct 02 14:39:33 +0800 2025",
        "text": "Summary",
        "isLongText": True,
        "page_info": page,
        "pics": [{"pid": "first", "url": first}, {"pid": "last", "url": second}],
        "mix_media_ids": ["first", page["url_ori"], "last"],
    }
    details = {"ok": -100}
    if desktop:
        details = {
            "mblogid": bid,
            "mix_media_info": {
                "items": [
                    {"type": "pic", "data": {"original": {"url": first}}},
                    {"type": "video", "data": {**page, "page_pic": cover}},
                    {"type": "pic", "data": {"original": {"url": second}}},
                ]
            },
        }
    else:
        data["pics"].insert(1, {"type": "video", "videoSrc": video, "url": cover})
    http.get.side_effect = [
        response({"ok": 1, "data": data}, headers={"Content-Type": "application/json"}),
        body_response(json.dumps(details)),
        body_response(
            json.dumps({"ok": 1, "data": {"longTextContent": "Full<br>text"}})
        ),
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert body_text(result) == "Full\ntext"
    summary, gallery = result.contents
    assert isinstance(gallery, GalleryContent)
    assert list(map(type, gallery.items)) == [
        ImageContent,
        VideoContent,
        ImageContent,
    ]
    assert isinstance(summary, TextContent)
    assert summary.text == "Full\ntext"
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        first,
        cover,
        second,
    ]
    assert [call.args[0] for call in download_calls(downloader, ".mp4")] == [video]
    assert http.get.call_args.kwargs["params"] == {"id": data["id"]}


@pytest.mark.asyncio
async def test_repost_keeps_summary_if_long_text_is_unavailable(
    make_parser, http, response, body_response
):
    parser = make_parser(WeiBoParser)
    url = CASES["weibo"]["status"].url
    data = {
        "user": {"id": 7, "screen_name": "Author", "profile_image_url": ""},
        "created_at": "Thu Oct 02 14:39:33 +0800 2025",
    }
    http.get.side_effect = [
        response(
            {
                "ok": 1,
                "data": {
                    **data,
                    "bid": "main",
                    "text": "Main",
                    "retweeted_status": {
                        **data,
                        "bid": "original",
                        "text": "Original preview",
                        "id": 123,
                        "isLongText": True,
                        "retweeted_status": {
                            **data,
                            "bid": "second-level",
                            "id": 456,
                            "text": "Second-level preview",
                            "isLongText": True,
                        },
                    },
                },
            },
            headers={"Content-Type": "application/json"},
        ),
        body_response('{"ok":0,"data":null}'),
    ]
    result = await parser.parse(*parser.search_url(url))
    assert isinstance(reference := result.contents[-1], PostReferenceContent)
    assert body_text(reference.post) == "Original preview"
    (nested,) = reference.post.iter_referenced_posts()
    assert body_text(nested) == "Second-level preview"
    assert http.get.call_count == 2
    assert http.get.call_args.kwargs["params"] == {"id": 123}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "use_quality_list", [True, False], ids=["highest-quality", "stream-fallback"]
)
async def test_fid_video_selects_stream_and_cover(
    use_quality_list, make_parser, http, response, body_response, downloader
):
    parser = make_parser(WeiBoParser)
    parser.cfg.collection.max_comments = 1
    cover = "https://cdn.example/cover.jpg"
    high_quality = "https://cdn.example/video-1080p.mp4"
    fallback = "https://cdn.example/video.mp4"
    urls = {
        "1080p": "//cdn.example/video-1080p.mp4",
        "720p": "//cdn.example/video-720p.mp4",
    }
    http.post.side_effect = [
        response(
            {
                "data": {
                    "Component_Play_Playinfo": {
                        "title": "Sample video",
                        "text": "<b>Video description</b>",
                        "cover_image": "//cdn.example/cover.jpg",
                        "urls": urls if use_quality_list else {},
                        "stream_url": fallback,
                        "reward": {"user": {"name": "Alice"}},
                        "real_date": 1700000000,
                    }
                }
            }
        )
    ]
    case = CASES["weibo"]["video"]
    fid = parse_qs(urlsplit(case.url).query)["fid"][0]
    http.request.side_effect = [
        body_response(
            json.dumps({"data": [{"text": "First comment"}, {"text": "Also returned"}]})
        )
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.title == "Sample video"
    assert contents_of_type(result, VideoContent)[0].description == "Video description"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    assert len(contents_of_type(result, VideoContent)) == 1
    assert http.post.call_args.args == (
        f"https://h5.video.weibo.com/api/component?page=/show/{fid}",
    )
    assert download_calls(downloader, ".mp4")[-1].args == (
        high_quality if use_quality_list else fallback,
    )
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    http.request.assert_called_once()
    assert http.request.call_args.kwargs["params"]["count"] == "1"
    assert [comment.text for comment in result.comments] == [
        "First comment",
        "Also returned",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("weibo", "card_article", "web_article"))
async def test_article_preserves_media_order_and_resolves_plain_comment_stickers(
    case: Case, make_parser, http, response, body_response, downloader
):
    parser = make_parser(WeiBoParser)
    parser.cfg.collection.max_comments = 3
    parts = urlsplit(case.url)
    article_id = parse_qs(parts.query).get(
        "id", [parts.path.rstrip("/").rsplit("/", 1)[-1]]
    )[0]
    canonical_url = f"https://card.weibo.com/article/m/show/id/{article_id}"
    first = "https://cdn.example/first.jpg"
    second = "https://cdn.example/second.jpg"
    tears = "https://face.t.sinajs.cn/t4/appstyle/expression/ext/normal/87/201810_lei_mobile.png"
    doge = "https://face.t.sinajs.cn/t4/appstyle/expression/ext/normal/e6/2018_doge_mobile.png"
    http.get.side_effect = [
        response(
            {
                "code": "100000",
                "msg": "success",
                "data": {
                    "url": canonical_url,
                    "title": "Sample article",
                    "content": (
                        f'<blockquote>First paragraph</blockquote><img src="{first}">'
                        f'<p>Second paragraph</p><img src="{second}" alt="Caption">'
                        '<p><a href="https://example.com/read">Closing paragraph</a></p>'
                    ),
                    "userinfo": {"screen_name": "Alice", "profile_image_url": ""},
                    "create_at_unix": 1700000000,
                },
            }
        ),
        body_response(
            json.dumps(
                [
                    {"phrase": "[泪]", "url": tears},
                    {"phrase": "[doge]", "url": doge},
                    {"phrase": "[未知]", "url": "https://example.org/sticker.png"},
                ]
            )
        ),
    ]
    http.request.side_effect = [
        body_response(
            json.dumps(
                {
                    "data": {
                        "total_number": 2,
                        "comments": [
                            {"text": "[泪][泪][未知][doge][doge]"},
                            {
                                "text": "[泪]",
                                "user_info": {
                                    "avatar_large": "https://wx1.sinaimg.cn/large/article-avatar.jpg",
                                    "profile_image_url": "https://wx1.sinaimg.cn/thumb180/article-avatar.jpg",
                                },
                            },
                        ],
                    },
                }
            )
        ),
    ]

    result = await parser.parse(*parser.search_url(case.url))

    assert result.url == canonical_url
    assert result.title == "Sample article"
    closing = "[Closing paragraph](https://example.com/read)"
    assert body_text(result) == f"> First paragraph\nSecond paragraph\n{closing}"
    assert result.author and result.author.name == "Alice"
    assert result.timestamp == 1700000000
    lead, first_image, middle, second_image, trailing = result.contents
    assert isinstance(lead, MarkdownContent) and lead.text == "> First paragraph"
    assert isinstance(first_image, ImageContent) and first_image.alt == ""
    assert isinstance(middle, MarkdownContent) and middle.text == "Second paragraph"
    assert isinstance(second_image, ImageContent) and second_image.alt == "Caption"
    assert second_image.description == ""
    assert isinstance(trailing, MarkdownContent) and trailing.text == closing
    article_request, catalog_request = http.get.call_args_list
    assert article_request.kwargs["params"] == {"id": article_id}
    assert catalog_request.args == ("https://api.weibo.com/2/emotions.json",)
    assert result.comment_count == 2
    comment, repeated_comment = result.comments
    assert comment.text == "[泪][泪][未知][doge][doge]"
    first_tears, second_tears, unknown, first_doge, second_doge = comment.contents
    assert isinstance(first_tears, StickerContent) and first_tears.alt == "[泪]"
    assert second_tears is first_tears
    assert isinstance(unknown, TextContent) and unknown.text == "[未知]"
    assert isinstance(first_doge, StickerContent) and first_doge.alt == "[doge]"
    assert second_doge is first_doge
    (repeated_tears,) = repeated_comment.contents
    assert isinstance(repeated_tears, StickerContent)
    assert repeated_tears.source is first_tears.source
    assert sorted(
        call.args[0] for call in download_calls(downloader, ".png")
    ) == sorted([tears, doge])
    assert [call.args[0] for call in download_calls(downloader, ".jpg")] == [
        first,
        second,
        "https://wx1.sinaimg.cn/large/article-avatar.jpg",
    ]


@pytest.mark.asyncio
async def test_article_reports_unavailable_without_decoding_error_data(
    make_parser, http, response
):
    parser = make_parser(WeiBoParser)
    http.get.side_effect = [
        response({"code": 100002, "msg": "Invalid article ID", "data": {}})
    ]

    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(CASES["weibo"]["web_article"].url))
