"""Exercise Steam parser behavior."""

import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    Platform,
    Post,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import SteamParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    body_text,
    contents_of_type,
)


@pytest.mark.asyncio
async def test_steam_retains_all_store_screenshots_and_trailers(
    make_parser, http, body_response, downloader, ytdlp_downloader
):
    parser = make_parser(SteamParser)
    load = AsyncMock()
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(url, load)
    ytdlp_downloader.download_video_relaxed.return_value = MediaSource(load)
    cover = "https://shared.steamstatic.com/cover.jpg"
    screenshots = [f"https://shared.steamstatic.com/shot{i}.jpg" for i in range(6)]
    first_trailer = "https://video.steamstatic.com/first.mp4"
    first_thumbnail = "https://shared.steamstatic.com/first.jpg"
    hls_trailer = "https://video.steamstatic.com/master.m3u8"
    webm_trailer = "https://video.steamstatic.com/last.webm"
    data = {
        "steam_appid": 12345,
        "name": "Game",
        "header_image": cover,
        "screenshots": [
            {"path_full": "https://example.invalid/screenshot.jpg"},
            *({"path_full": url} for url in screenshots),
        ],
        "movies": [
            {"mp4": {"max": "https://example.invalid/trailer.mp4"}},
            {
                "name": "First trailer",
                "mp4": {
                    "max": "https://example.invalid/trailer.mp4",
                    "480": first_trailer,
                },
                "thumbnail": first_thumbnail,
            },
            {"name": "HLS trailer", "hls_h264": hls_trailer},
            {"name": "Last trailer", "webm": {"max": webm_trailer}},
        ],
    }
    http.get.side_effect = [
        body_response(json.dumps({"12345": {"success": True, "data": data}}))
    ]
    result = await parser.parse(
        *parser.search_url("https://store.steampowered.com/app/12345/Game/")
    )

    assert result.title == "Game"
    assert result.url == "https://store.steampowered.com/app/12345/"
    assert [image.source.url for image in contents_of_type(result, ImageContent)] == [
        cover,
        *screenshots,
    ]
    videos = contents_of_type(result, VideoContent)
    assert [(video.title, video.source.url) for video in videos] == [
        ("First trailer", first_trailer),
        ("HLS trailer", hls_trailer),
        ("Last trailer", webm_trailer),
    ]
    assert videos[0].cover is not None and videos[0].cover.url == first_thumbnail
    ytdlp_downloader.download_video_relaxed.assert_called_once_with(
        hls_trailer, format="bv*[height<=720]+ba/b[height<=720]/b"
    )
    load.assert_not_awaited()
    http.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_profile", [True, False], ids=["profile", "game-icon"])
async def test_steam_card_loads_developer_avatar_or_game_icon(
    make_parser, http, body_response, downloader, has_profile
):
    parser = make_parser(SteamParser)
    url = "https://store.steampowered.com/app/12345/"
    icon = "https://shared.akamai.steamstatic.com/community_assets/images/apps/12345/icon.jpg"
    avatar = "https://avatars.akamai.steamstatic.com/studio.jpg"
    app = {"steam_appid": 12345, "name": "Game", "developers": ["Studio"]}
    profile = "/developer/studio" if has_profile else "/search/?developer=Studio"
    http.get.side_effect = [
        body_response(json.dumps({"12345": {"success": True, "data": app}})),
        body_response(
            f'<div id="developers_list"><a href="{profile}">Studio</a></div>'
            f'<div class="apphub_AppIcon"><img src="{icon}"></div>'
        ),
        *(
            [body_response(f'<img class="curator_avatar" src="{avatar}">')]
            if has_profile
            else []
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.author and result.author.name == "Studio"
    assert result.author.avatar is not None
    downloader.download.assert_not_called()
    path = downloader.download.return_value.path
    assert path is not None
    path.write_bytes(b"avatar")
    assert (
        await result.author.avatar.get_path() == downloader.download.return_value.path
    )
    downloader.download.assert_called_once_with(
        avatar if has_profile else icon, default_suffix=".jpg"
    )


@pytest.mark.asyncio
async def test_steam_search_returns_selectable_games(
    make_parser, http, body_response, downloader
):
    parser = make_parser(SteamParser)
    cover = "https://shared.fastly.steamstatic.com/capsule.jpg"
    rows = (
        '<a class="search_result_row" href="https://store.steampowered.com/app/2358720/黑神话悟空/?snr=1">'
        f'<div class="search_capsule"><img src="{cover}"></div>'
        '<span class="title">黑神话：悟空</span><div class="search_released">2024 年 8 月 19 日</div>'
        '<div class="discount_original_price">¥268.00</div>'
        '<div class="discount_final_price">¥187.60</div></a>'
        '<a class="search_result_row" href="https://store.steampowered.com/bundle/123/">'
        '<span class="title">Bundle</span></a>'
        '<a class="search_result_row" href="https://example.invalid/app/123/">'
        '<span class="title">Off-site</span></a>'
    )
    app = {"steam_appid": 2358720, "name": "黑神话：悟空"}
    http.get.side_effect = [
        body_response(json.dumps({"success": 1, "start": 0, "results_html": rows})),
        body_response(json.dumps({"2358720": {"success": True, "data": app}})),
    ]

    results = await parser.search(" 黑神话 & 游戏 ")

    assert http.get.call_count == 1
    query = parse_qs(urlsplit(http.get.call_args.args[0]).query)
    assert query["term"] == ["黑神话 & 游戏"]
    assert query["category1"] == ["998"]
    assert results == [
        Post(
            Platform("steam", "Steam"),
            contents=None,
            source_id="2358720",
            title="黑神话：悟空",
            url="https://store.steampowered.com/app/2358720/",
            summary="¥187.60 · 2024 年 8 月 19 日",
            cover=ImageContent(downloader.download.return_value),
        )
    ]
    (result,) = results
    downloader.download.assert_called_once_with(cover, default_suffix=".jpg")
    preview = await parser.parse(*parser.search_url(result.url))
    assert preview.title == result.title


@pytest.mark.asyncio
async def test_steam_search_requests_page_offsets_and_keeps_complete_results(
    make_parser, http, body_response
):
    parser = make_parser(SteamParser)
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "success": 1,
                    "start": offset,
                    "results_html": "".join(
                        f'<a class="search_result_row" href="https://store.steampowered.com/app/{app_id}/">'
                        f'<span class="title">Game {app_id}</span></a>'
                        for app_id in range(100 + offset, 113 + offset)
                    ),
                }
            )
        )
        for offset in (48, 60)
    ]

    results = await parser.search("Game", page=5, count=12)
    following_page = await parser.search("Game", page=6, count=12)

    assert [result.source_id for result in results] == [
        str(app_id) for app_id in range(148, 161)
    ]
    assert [result.source_id for result in following_page] == [
        str(app_id) for app_id in range(160, 173)
    ]
    params = [
        parse_qs(urlsplit(request.args[0]).query) for request in http.get.call_args_list
    ]
    assert [(query["start"], query["count"]) for query in params] == [
        (["48"], ["12"]),
        (["60"], ["12"]),
    ]


@pytest.mark.asyncio
async def test_steam_search_stops_at_clamped_last_page(
    make_parser, http, body_response
):
    parser = make_parser(SteamParser)
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "success": 1,
                    "start": 73,
                    "results_html": (
                        '<a class="search_result_row" href="https://store.steampowered.com/app/123/">'
                        '<span class="title">Last game</span></a>'
                    ),
                }
            )
        )
    ]

    assert await parser.search("Game", page=10, count=12) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False], ids=["reviews", "rate-limited"])
async def test_steam_reviews_preserve_store_preview(
    make_parser, http, response, body_response, available
):
    parser = make_parser(SteamParser)
    parser.cfg.collection.max_comments = 1
    url = CASES["steam"]["store"].url
    app_id = parser.search_url(url)[1][1]
    app = {
        "steam_appid": int(app_id),
        "name": "Game",
        "short_description": "Store description",
    }
    http.get.side_effect = [
        body_response(json.dumps({app_id: {"success": True, "data": app}}))
    ]
    reviews = {
        "response": {
            "query_summary": {
                "total_reviews": 42,
                "total_positive": 42,
                "total_negative": 0,
            },
            "reviews": [
                {
                    "recommendationid": "555",
                    "review": "Great game",
                    "language": "schinese",
                    "voted_up": True,
                    "votes_up": 3,
                    "timestamp_created": 1700000000,
                    "developer_response": "Thank you",
                    "timestamp_dev_responded": 1700000001,
                },
                {"review": "Second review"},
            ],
        }
    }
    http.request.side_effect = [
        body_response(json.dumps(reviews)) if available else response(status=429)
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Game"
    assert body_text(result) == "Store description"
    assert http.request.call_count == 1
    assert http.request.call_args.kwargs["params"] == {
        "appid": app_id,
        "filter": 1,
        "languages[0]": "schinese",
        "purchase_type": 0,
        "num_per_page": 1,
    }
    if available:
        assert result.comment_count == 42
        assert result.extra["platform_metrics"]["recommendations"] == {
            "total_positive": 42,
            "total_negative": 0,
            "scope": {"filter": 1, "languages[0]": "schinese", "purchase_type": 0},
        }
        review, second = result.comments
        assert review.source_id == "555"
        assert second.text == "Second review"
        assert (review.author, review.text) == ("Steam 用户", "推荐\nGreat game")
        assert review.language_code == "zh-Hans"
        assert (review.like_count, review.timestamp) == (3, 1700000000)
        (reply,) = review.replies
        assert (reply.text, reply.timestamp) == ("Thank you", 1700000001)
        assert reply.language_code == ""
    else:
        assert result.comments == []
        assert result.comment_count is None
