"""Exercise Hongguo's public series and episode previews offline."""

import json

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ContentUnavailableError
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import HongguoParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import body_text

DETAIL_URL = "https://hongguoduanju.com/detail?series_id=123"
SHORT_URL = "https://novelquickapp.com/s/example/"
AVATAR_URL = "https://p6-novel-sign.byteimg.com/actor.image?x-signature=a%2Fb"
SHARE_PATH = (
    "/hongguo/ug/pages/video-animation-share?video_id=123&vid=456&share_toast_vid=321"
)


@pytest.fixture
def series_page():
    state = {
        "loaderData": {
            "detail_page": {
                "seriesDetail": {
                    "series_id": "123",
                    "series_name": "示例短剧",
                    "series_intro": "短剧简介",
                    "series_cover": "//p1.byteimg.com/cover.jpg",
                    "celebrities": [
                        {
                            "nickname": "小明",
                            "avatar": AVATAR_URL,
                            "celebrity_id": "987",
                        },
                        {"nickname": "小明"},
                        {"nickname": "小雨"},
                    ],
                    "first_visible_time": 1768059102,
                    "vid_list": ["321", "456"],
                }
            }
        }
    }
    return json.dumps(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "episode", "video_id"),
    [
        (DETAIL_URL, 1, "321"),
        ("https://www.hongguoduanju.com/player/123/456?from=share", 2, "456"),
        (
            "看看 https://novelquickapp.com/hongguo/ug/pages/video-detail-share"
            "?video_id=123&amp;vid=456&amp;share_toast_vid=321。",
            2,
            "456",
        ),
    ],
)
async def test_hongguo_previews_selected_episode(
    make_parser, http, body_response, downloader, series_page, url, episode, video_id
):
    parser = make_parser(HongguoParser)
    http.get.side_effect = [
        body_response(
            f'<script id="__MODERN_ROUTER_DATA__" type="application/json">{series_page}</script>'
        )
    ]

    post = await parser.parse(*parser.search_url(url))

    player_url = f"https://hongguoduanju.com/player/123/{video_id}"
    assert post.source_id == video_id
    assert post.url == player_url
    assert post.title == f"示例短剧 第{episode}集"
    assert post.timestamp == 1768059102
    assert post.author and post.author.name == "演员：小明"
    assert post.author.source_id == "987" and post.author.avatar is not None
    downloader.download.assert_any_call(AVATAR_URL, default_suffix=".jpg")
    assert isinstance(post.cover, ImageContent)
    assert body_text(post) == (
        f"第{episode}集 / 共2集\n其他演员：小雨\n短剧简介\n在红果官网观看：<{player_url}>"
    )
    assert post.contents and isinstance(post.contents[1], MarkdownContent)
    assert [call.args[0] for call in http.get.call_args_list] == [DETAIL_URL]


@pytest.mark.asyncio
async def test_hongguo_short_link_keeps_the_shared_episode(
    make_parser, http, response, body_response, series_page
):
    parser = make_parser(HongguoParser)
    http.get.side_effect = [
        response(status=302, headers={"Location": SHARE_PATH}),
        body_response(f"<script>window._ROUTER_DATA = {series_page};</script>"),
    ]

    post = await parser.parse(*parser.search_url(SHORT_URL))

    assert post.source_id == "456"
    assert post.title == "示例短剧 第2集"
    assert [call.args[0] for call in http.get.call_args_list] == [SHORT_URL, DETAIL_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("episode_query", ["&vid=987", ""])
async def test_hongguo_short_link_uses_first_episode_when_share_cannot_select_one(
    make_parser, http, response, body_response, series_page, episode_query
):
    parser = make_parser(HongguoParser)
    series = json.loads(series_page)
    series["loaderData"]["detail_page"]["seriesDetail"]["vid_list"] = [
        "v1_first-episode",
        "v1_second_episode",
    ]
    http.get.side_effect = [
        response(
            status=302,
            headers={
                "Location": f"/hongguo/ug/pages/video-animation-share?video_id=123{episode_query}"
            },
        ),
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(series)};</script>"),
    ]

    post = await parser.parse(
        *parser.search_url(f"点击链接打开👉{SHORT_URL}复制本条消息")
    )

    assert post.title == "示例短剧 第1集"
    assert post.source_id == "v1_first-episode"
    assert post.extra["episode_number"] == 1
    assert post.url == "https://hongguoduanju.com/player/123/v1_first-episode"
    assert body_text(post).splitlines()[:3] == [
        "第1集 / 共2集",
        "其他演员：小雨",
        "短剧简介",
    ]
    assert [call.args[0] for call in http.get.call_args_list] == [SHORT_URL, DETAIL_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("episode", "video_id"), [(1, "v1_first-episode"), (2, "v1_second_episode")]
)
async def test_hongguo_preserves_public_episode_ids_and_series_total(
    make_parser, http, body_response, series_page, episode, video_id
):
    parser = make_parser(HongguoParser)
    series = json.loads(series_page)
    detail = series["loaderData"]["detail_page"]["seriesDetail"]
    detail["vid_list"] = ["v1_first-episode", "v1_second_episode"]
    detail["episode_cnt"] = 50
    detail["series_cover"] = "https://p3-reading-sign.fqnovelpic.com/cover.jpg"
    detail["celebrities"] = []
    http.get.side_effect = [
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(series)};</script>")
    ]
    player_url = f"https://hongguoduanju.com/player/123/{video_id}"
    input_url = DETAIL_URL if episode == 1 else player_url

    post = await parser.parse(*parser.search_url(input_url))

    assert post.source_id == video_id
    assert post.url == player_url
    assert isinstance(post.cover, ImageContent)
    assert post.author is None
    assert body_text(post).splitlines()[0] == f"第{episode}集 / 共50集"


@pytest.mark.asyncio
async def test_hongguo_rejects_a_redirect_outside_platform(make_parser, http, response):
    parser = make_parser(HongguoParser)
    http.get.side_effect = [
        response(
            status=302,
            headers={"Location": "https://novelquickapp.com.invalid/s/example/"},
        )
    ]

    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url(SHORT_URL))

    assert http.get.call_count == 1


@pytest.mark.asyncio
async def test_hongguo_rejects_an_episode_missing_from_the_series(
    make_parser, http, body_response, series_page
):
    parser = make_parser(HongguoParser)
    http.get.side_effect = [
        body_response(f"<script>window._ROUTER_DATA = {series_page};</script>")
    ]

    with pytest.raises(ContentUnavailableError, match="找不到指定分集"):
        await parser.parse(
            *parser.search_url("https://hongguoduanju.com/player/123/999")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["video", "login_required", "clipped", "boolean_duration"]
)
async def test_hongguo_guest_playback_preserves_the_preview(
    make_parser, http, body_response, series_page, outcome
):
    parser = make_parser(HongguoParser)
    series = json.loads(series_page)
    series["loaderData"]["detail_page"]["seriesDetail"]["accessible_episode_cnt"] = 2
    player = {
        "loaderData": {
            "player_(series_id)/(vid)/page": {
                "series_id": "123",
                "vid": "456",
                "publicVideoSeo": {
                    "available": True,
                    "seriesId": "123",
                    "itemId": "456",
                    "durationSeconds": True if outcome == "boolean_duration" else 62.5,
                    "width": 640,
                    "height": 360,
                    "posterUrl": "https://p5.douyinpic.com/episode.jpg",
                },
                "req": {"pcLoginRequired": outcome == "login_required"},
                "episodeSummaries": [
                    {"item_id": "321", "summary": "第一集简介"},
                    {"item_id": "456", "summary": "第二集简介"},
                ],
            }
        }
    }
    http.get.side_effect = [
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(series)};</script>"),
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(player)};</script>"),
    ]
    video_url = "https://v1.qznovelvod.com/fixture.mp4"
    if outcome == "clipped":
        video_url += "?start=0&end=5"
    if outcome in {"video", "clipped"}:
        http.post.side_effect = [
            body_response(
                json.dumps({"main_url": video_url, "base_resp": {"StatusCode": 0}})
            )
        ]

    player_url = "https://hongguoduanju.com/player/123/456"
    post = await parser.parse(*parser.search_url(player_url))

    assert post.title == "示例短剧 第2集"
    assert post.contents
    playback = next(item for item in post.contents if isinstance(item, MarkdownContent))
    assert playback.text == f"在红果官网观看：<{player_url}>"
    assert [call.args[0] for call in http.get.call_args_list] == [
        DETAIL_URL,
        player_url,
    ]
    videos = [item for item in post.contents if isinstance(item, VideoContent)]
    if outcome == "video":
        assert len(videos) == 1 and videos[0].duration == 62.5
        assert videos[0].title == post.title
        assert videos[0].description == "第二集简介"
        assert videos[0].dimensions == (640, 360)
        assert http.post.call_args.kwargs["json"] == {"item_id": "456"}
    else:
        assert not videos
        assert "本集简介：第二集简介" in body_text(post)
    if outcome in {"login_required", "boolean_duration"}:
        http.post.assert_not_called()


@pytest.mark.asyncio
async def test_hongguo_preserves_episode_comments_and_separate_series_metrics(
    make_parser, http, body_response, downloader, series_page
):
    parser = make_parser(HongguoParser)
    series = json.loads(series_page)
    detail_page = series["loaderData"]["detail_page"]
    detail_page["seriesDetail"].update(
        accessible_episode_cnt=2,
        tags=["玄幻", " 穿越 ", "玄幻", None],
        record_number="某剧备案号",
        season_info={"series_group_id": "789"},
    )
    detail_page["seriesSocialInfo"] = {
        "rating": 8.9,
        "rating_count": "4049",
        "series_like_count": "730000",
        "series_favorite_count": "311000",
        "hot_score_data": {"score": 44621563, "text": "4462万热度"},
        "reviews": {
            "total_count": "60",
            "reviews": [
                {"review_id": "11", "user_name": "全剧观众", "content": "全剧评价[赞]"}
            ],
        },
    }
    player = {
        "loaderData": {
            "player_(series_id)/(vid)/page": {
                "series_id": "123",
                "vid": "456",
                "seriesSocialInfo": {"series_favorite_count": "311565"},
                "episodeSocialInfo": {
                    "episode_like_count": "32955",
                    "reviews": {
                        "total_count": "80",
                        "reviews": [
                            {
                                "review_id": "21",
                                "user_name": "分集观众",
                                "user_avatar": AVATAR_URL,
                                "content": "分集[鼓掌]评论[未识别]",
                                "create_time": "1768059102",
                                "digg_count": "0",
                            },
                            {
                                "review_id": "22",
                                "user_name": "另一位观众",
                                "content": "另一条[鼓掌]",
                            },
                            {"review_id": "23", "user_name": "匿名", "content": " "},
                        ],
                    },
                },
            }
        }
    }
    http.get.side_effect = [
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(series)};</script>"),
        body_response(f"<script>window._ROUTER_DATA = {json.dumps(player)};</script>"),
    ]

    post = await parser.parse(
        *parser.search_url("https://hongguoduanju.com/player/123/456")
    )

    assert post.summary == "短剧简介"
    assert post.tags == ("玄幻", "穿越")
    assert post.like_count == 32955 and post.favorite_count == 311565
    assert post.view_count is None and post.share_count is None
    assert post.comment_count == 80
    assert [(item.source_id, item.text) for item in post.comments] == [
        ("21", "分集[鼓掌]评论[未识别]"),
        ("22", "另一条[鼓掌]"),
    ]
    first = post.comments[0]
    prefix, clap, suffix = first.contents
    assert isinstance(prefix, TextContent) and prefix.text == "分集"
    assert isinstance(clap, StickerContent) and clap.alt == "[鼓掌]"
    assert isinstance(suffix, TextContent) and suffix.text == "评论[未识别]"
    repeated_clap = post.comments[1].contents[-1]
    assert (
        isinstance(repeated_clap, StickerContent)
        and repeated_clap.source is clap.source
    )
    assert first.author == "分集观众" and first.avatar is not None
    assert first.timestamp == 1768059102 and first.like_count == 0
    assert post.comment_thread and post.comment_thread.state == "preview_only"
    assert post.extra["record_number"] == "某剧备案号"
    assert post.extra["series_group_id"] == "789"
    assert post.extra["series_like_count"] == 730000
    assert post.extra["series_reviews"]["total_count"] == 60
    (series_review,) = post.extra["series_reviews"]["items"]
    assert series_review.text == "全剧评价[赞]"
    assert isinstance(series_review.contents[-1], StickerContent)
    assert sorted(
        call.args[0].rsplit("/", 1)[-1]
        for call in downloader.download.call_args_list
        if call.kwargs.get("default_suffix") == ".png"
    ) == ["emoji_dr_32.png", "emoji_dr_51.png"]
    assert post.extra["platform_metrics"] == {
        "rating": {"value": 8.9, "vote_count": 4049},
        "heat": {"value": 44621563, "label": "4462万热度"},
    }
    http.post.assert_not_called()
