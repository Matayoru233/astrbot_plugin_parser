"""Test X status parsing through FxTwitter."""

from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    LinkContent,
    PollContent,
    PollOption,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers.x import XParser
from data.plugins.astrbot_plugin_parser.core.public_api import MediaParserImpl
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    Case,
    case_params,
    download_calls,
)


@pytest.mark.asyncio
async def test_status_preserves_link_and_poll_in_the_shared_service(
    make_parser, http, response, monkeypatch
):
    parser = make_parser(XParser)
    url = CASES["x"]["text"].url
    link = "https://example.com/details"
    http.get.side_effect = [
        response(
            {
                "code": 200,
                "status": {
                    "type": "status",
                    "id": url.rsplit("/", 1)[-1],
                    "text": "Choose a date",
                    "raw_text": {
                        "facets": [
                            {"type": "url", "replacement": link, "display": "Details"},
                            {"type": "url", "replacement": link},
                            {"type": "url", "replacement": "javascript:void(0)"},
                        ]
                    },
                    "poll": {
                        "choices": [
                            {"label": "Friday", "count": 9},
                            {"label": "Saturday", "count": 3},
                        ],
                        "total_votes": 12,
                        "ends_at": "2025-10-01T10:30:00Z",
                    },
                },
            }
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    link_content, poll = result.contents
    assert link_content == LinkContent(link, "Details")
    assert isinstance(poll, PollContent) and poll.closed
    assert poll.options == (PollOption("Friday", 9), PollOption("Saturday", 3))
    assert poll.total_votes == 12 and poll.total_voters is None

    service = ParserService(parser.cfg)
    monkeypatch.setitem(service._parsers, parser.platform.name, parser)
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "code": 200,
            "status": {
                "type": "status",
                "id": url.rsplit("/", 1)[-1],
                "text": "Choose a date",
                "poll": {"choices": [{"label": "Friday"}, {"label": "Saturday"}]},
            },
        }
    )
    output = await MediaParserImpl(service).parse(url, platform=parser.platform.name)
    assert output["contents"] == [{"kind": "text", "text": "投票\nFriday\nSaturday"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", case_params("x", "status", "legacy_mobile_status"))
async def test_status_selects_highest_bitrate_trusted_mp4(
    case: Case, make_parser, http, response, downloader
):
    parser = make_parser(XParser)
    url = urlsplit(case.url)._replace(query="", fragment="").geturl()
    post_id = url.rsplit("/", 1)[-1]
    cover = "https://pbs.twimg.com/cover.jpg"
    video = "https://video.twimg.com/high.mp4?tag=14"
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "code": 200,
            "status": {
                "type": "status",
                "id": post_id,
                "text": "Example status",
                "media": {
                    "all": [
                        {
                            "type": "video",
                            "thumbnail_url": cover,
                            "duration": 8.5,
                            "formats": [
                                {
                                    "container": "mp4",
                                    "url": "https://video.twimg.com/low.mp4",
                                    "bitrate": 256000,
                                },
                                {"container": "mp4", "url": video, "bitrate": 832000},
                                {
                                    "container": "m3u8",
                                    "url": "https://video.twimg.com/video.m3u8",
                                    "bitrate": 900000,
                                },
                                {
                                    "container": "mp4",
                                    "url": "https://untrusted.example/high.mp4",
                                    "bitrate": 1000000,
                                },
                            ],
                        }
                    ]
                },
            },
        }
    )

    result = await parser.parse(*parser.search_url(case.url))

    assert http.get.call_args.args == (f"https://api.fxtwitter.com/2/status/{post_id}",)
    assert result.url == url
    assert (result.platform.name, result.platform.display_name) == ("x", "X")
    assert result.text == "Example status"
    assert not result.title
    assert result.video_contents[0].duration == 8.5
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    assert download_calls(downloader, ".mp4")[-1].args == (video,)


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True], ids=["text", "quote"])
async def test_status_handles_text_and_quoted_media(
    make_parser, http, response, downloader, quoted
):
    parser = make_parser(XParser)
    url = CASES["x"]["quote" if quoted else "text"].url
    avatar = "https://pbs.twimg.com/profile_images/author.jpg"
    post = {
        "type": "status",
        "id": url.rsplit("/", 1)[-1],
        "text": "Main & text",
        "created_timestamp": 1142974214,
        "author": {"name": "Author", "screen_name": "author", "avatar_url": avatar},
        "media": {},
    }
    if quoted:
        post["quote"] = {
            "type": "status",
            "id": "42",
            "url": "https://x.com/original/status/42",
            "text": "Original text",
            "author": {"screen_name": "original"},
            "created_at": "Thu Dec 07 18:09:33 +0000 2023",
            "media": {
                "all": [
                    {
                        "type": "photo",
                        "url": "https://pbs.twimg.com/media/quoted.jpg",
                        "altText": "Quoted image",
                    }
                ]
            },
        }
    http.get.side_effect = [response({"code": 200, "status": post})]

    result = await parser.parse(*parser.search_url(url))

    assert result.text == "Main & text"
    assert result.timestamp == 1142974214
    assert result.author and result.author.name == "Author" and result.author.avatar
    assert download_calls(downloader, ".jpg")[0].args == (avatar,)
    if quoted:
        assert result.repost and result.repost.text == "Original text"
        assert result.repost.url == "https://x.com/original/status/42"
        assert result.repost.timestamp == 1701972573
        assert result.repost.author and result.repost.author.name == "original"
        main_text, quote_text, image = result.send_groups[0].contents
        assert isinstance(main_text, TextContent) and "Main & text" in main_text.text
        assert (
            isinstance(quote_text, TextContent) and "Original text" in quote_text.text
        )
        assert isinstance(image, ImageContent) and image.alt == "Quoted image"
        assert image is result.repost.contents[0]
    else:
        assert not result.contents and result.repost is None


@pytest.mark.asyncio
async def test_gif_uses_direct_mp4_when_formats_are_missing(
    make_parser, http, response, downloader, monkeypatch
):
    parser = make_parser(XParser)
    url = "https://x.com/i/web/status/42"
    gif = "https://video.twimg.com/animated.mp4?tag=12"
    http.get.side_effect = None
    http.get.return_value = response(
        {
            "code": 200,
            "status": {
                "type": "status",
                "id": "42",
                "media": {"all": [{"type": "gif", "url": gif}]},
            },
        }
    )

    result = await parser.parse(*parser.search_url(url))

    (clip,) = result.video_contents
    assert clip.animated and clip.format == "mp4"
    assert not result.live_photo_contents
    assert download_calls(downloader, ".mp4")[-1].args == (gif,)

    service = ParserService(parser.cfg)
    monkeypatch.setitem(service._parsers, parser.platform.name, parser)
    payload = await MediaParserImpl(service).parse(url, platform=parser.platform.name)
    assert [item["kind"] for item in payload["contents"]] == ["dynamic"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (401, None, "帖子不存在或不可见"),
        (404, None, "帖子不存在或不可见"),
        (429, None, "FxTwitter 接口限流"),
        (200, {"code": 429}, "FxTwitter 接口限流"),
        (200, {"code": 200, "status": None}, "无效的帖子数据"),
    ],
)
async def test_status_reports_upstream_errors(
    make_parser, http, response, status, payload, message
):
    parser = make_parser(XParser)
    http.get.side_effect = [response(payload, status=status)]

    with pytest.raises(ParseException, match=message):
        await parser.parse(*parser.search_url(CASES["x"]["text"].url))
