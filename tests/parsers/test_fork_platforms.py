"""Regression tests for fork platform customizations on v2.4.4."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
from aiohttp import ClientError
from bilibili_api.exceptions import ApiException

from astrbot.core.message.components import File
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    MediaSource,
    Post,
    TextContent,
    Translation,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import (
    BilibiliParser,
    DouyinParser,
    PixivParser,
    XiaoheiheParser,
    XiaohongshuParser,
    XParser,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili import (
    parser as bilibili_parser_mod,
)
from data.plugins.astrbot_plugin_parser.core.parsers.bilibili.parser import (
    BLOCKED_PCDN_DOMAINS,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu import (
    parser as xhs_parser_mod,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.mobile import (
    parse_share_author_uid,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.search import (
    DouyinSearchClient,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.video import (
    RouterData,
    StoryFilteredError,
    VideoData,
)
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    body_text,
    contents_of_type,
)


# ---------------------------------------------------------------------------
# Bilibili: solseed.cn PCDN filter, APP-only opus notice, comment_id_str, -412
# ---------------------------------------------------------------------------


def _app_only_opus_info(*, with_notice: bool = True) -> dict:
    modules: list[dict] = [
        {
            "module_type": "MODULE_TYPE_TITLE",
            "module_title": {"text": "001话 灭霸"},
        },
        {
            "module_type": "MODULE_TYPE_AUTHOR",
            "module_author": {
                "name": "作者甲",
                "face": "https://cdn.example/avatar.jpg",
                "mid": 1248772127,
                "pub_time": "",
                "pub_ts": "1793853901",
            },
        },
        {"module_type": "MODULE_TYPE_ITEM_NULL"},
        {"module_type": "MODULE_TYPE_STAT"},
    ]
    if with_notice:
        modules[2]["module_item_null"] = {
            "icon": "",
            "text": "请跳转至APP内查看完整内容",
        }
    return {
        "item": {
            "id_str": "1267081928654192673",
            "type": 2,
            "basic": {
                "comment_type": 17,
                "comment_id_str": "1267081928654192673",
                "title": "001话 灭霸 - 哔哩哔哩",
                "rid_str": "2157932",
            },
            "modules": modules,
        }
    }


@pytest.mark.asyncio
async def test_bilibili_blocks_solseed_pcdn():
    assert "solseed.cn" in BLOCKED_PCDN_DOMAINS


@pytest.mark.asyncio
async def test_bilibili_app_only_opus_surfaces_notice_and_uses_comment_id_str(
    make_parser, monkeypatch
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    parser.cfg.collection.max_comments = 3
    fake_opus = SimpleNamespace(
        get_info=AsyncMock(return_value=_app_only_opus_info(with_notice=True)),
        get_opus_id=lambda: 1267081928654192673,
    )
    fetch_comments = AsyncMock(return_value=([], None, None))
    monkeypatch.setattr(parser, "_fetch_comments", fetch_comments)

    result = await parser._parse_opus_obj(fake_opus)

    assert result.title == "001话 灭霸"
    assert "请跳转至APP内查看完整内容" in body_text(result)
    assert fetch_comments.await_args.args[0] == 1267081928654192673


@pytest.mark.asyncio
async def test_bilibili_empty_opus_without_notice_raises_unavailable(
    make_parser, monkeypatch
):
    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    fake_opus = SimpleNamespace(
        get_info=AsyncMock(return_value=_app_only_opus_info(with_notice=False)),
        get_opus_id=lambda: 1267081928654192673,
    )
    with pytest.raises(ContentUnavailableError):
        await parser._parse_opus_obj(fake_opus)


@pytest.mark.asyncio
async def test_bilibili_dynamic_risk_control_suggests_sessdata(
    make_parser, monkeypatch
):
    from bilibili_api import dynamic as bilibili_dynamic_mod

    parser = make_parser(
        BilibiliParser, video_quality="_720P", video_codec_list=["AVC"]
    )
    monkeypatch.setattr(
        bilibili_dynamic_mod,
        "Dynamic",
        lambda *_a, **_kw: SimpleNamespace(
            is_article=AsyncMock(return_value=False),
            get_info=AsyncMock(side_effect=ApiException("-412 风控拦截")),
        ),
    )
    with pytest.raises(ParseException, match="SESSDATA"):
        await parser.parse_dynamic(123456)


# ---------------------------------------------------------------------------
# Xiaohongshu: captcha challenge detection & safari17_2_ios curl_cffi fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xiaohongshu_challenge_retries_with_safari_impersonation(
    make_parser, http, response, monkeypatch
):
    parser = make_parser(XiaohongshuParser)
    challenge_html = '<html><a href="/website-login/captcha">安全限制</a></html>'
    real_html = (
        "<script>window.__INITIAL_STATE__="
        '{"note":{"noteDetailMap":{"abc":{"note":{'
        '"noteId":"abc","type":"normal","title":"实测标题","desc":"正文",'
        '"user":{"nickname":"小红书作者","avatar":"https://sns-avatar-qc.xhscdn.com/a.jpg"},'
        '"imageList":[{"urlDefault":"https://sns-webpic-qc.xhscdn.com/1.jpg"}]'
        "}}}}}</script>"
    )
    http.get.side_effect = [response(html=challenge_html)]

    captured: dict = {}

    def fake_cffi_get(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return SimpleNamespace(text=real_html, url=url, status_code=200)

    monkeypatch.setattr(xhs_parser_mod.cffi_requests, "get", fake_cffi_get)

    html = await parser._fetch_page(
        "https://www.xiaohongshu.com/explore/abc", headers={}
    )
    assert html == real_html
    assert captured["url"] == "https://www.xiaohongshu.com/explore/abc"
    assert captured["kwargs"]["impersonate"] == "safari17_2_ios"


@pytest.mark.asyncio
async def test_xiaohongshu_challenge_raises_login_required_when_retry_also_blocked(
    make_parser, http, response, monkeypatch
):
    parser = make_parser(XiaohongshuParser)
    challenge_html = "<html>/website-login/captcha 安全限制</html>"
    http.get.side_effect = [response(html=challenge_html)]
    monkeypatch.setattr(
        xhs_parser_mod.cffi_requests,
        "get",
        lambda url, **kw: SimpleNamespace(
            text=challenge_html,
            url="https://www.xiaohongshu.com/website-login/captcha",
            status_code=200,
        ),
    )

    with pytest.raises(LoginRequiredError):
        await parser._fetch_page("https://www.xiaohongshu.com/explore/abc", headers={})


# ---------------------------------------------------------------------------
# Xiaoheihe: video_send_mode first / all / none
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_count"),
    [("first", 1), ("all", 3), ("none", 0)],
)
async def test_xiaoheihe_game_video_send_mode(
    make_parser, http, response, downloader, mode, expected_count
):
    parser = make_parser(XiaoheiheParser)
    parser.mycfg.video_send_mode = mode
    state = [
        {
            "appid": "sample",
            "name": "Game",
            "video_url": "https://videoheybox.max-c.com/intro.mp4",
        }
    ]
    http.get.side_effect = [
        response(
            html=f'<script id="__NUXT_DATA__">{json.dumps(state)}</script>'
            '<video src="https://videoheybox.max-c.com/v2.mp4"></video>'
            '<video src="https://videoheybox.max-c.com/v3.mp4"></video>'
        )
    ]
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )

    result = await parser.parse(
        *parser.search_url("https://www.xiaoheihe.cn/app/topic/game/steam/sample")
    )
    assert len(contents_of_type(result, VideoContent)) == expected_count


@pytest.mark.asyncio
async def test_xiaoheihe_bbs_video_send_mode_none_skips_video(
    make_parser, http, response, downloader
):
    parser = make_parser(XiaoheiheParser)
    parser.mycfg.video_send_mode = "none"
    http.get.side_effect = [
        response(
            {
                "status": "ok",
                "result": {
                    "link": {
                        "linkid": "99",
                        "title": "Post",
                        "text": [{"type": "text", "text": "Hello"}],
                        "has_video": 1,
                        "video_url": "https://videoheybox.max-c.com/post.mp4",
                    }
                },
            }
        )
    ]
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )

    result = await parser.parse(
        *parser.search_url("https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=99")
    )
    assert contents_of_type(result, VideoContent) == []


# ---------------------------------------------------------------------------
# Pixiv: allow_r18 switch & <=6000 char novel translated .txt attachment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pixiv_allow_r18_permits_restricted_artwork(
    make_parser, monkeypatch, downloader
):
    parser = make_parser(PixivParser)
    parser.mycfg.allow_r18 = True
    monkeypatch.setattr(
        parser.api,
        "get_illust_detail",
        AsyncMock(
            return_value={
                "xRestrict": 1,
                "commentCount": 0,
                "title": "R18 Work",
                "userId": "7",
                "urls": {"regular": "https://i.pximg.net/cover.jpg"},
            }
        ),
    )
    monkeypatch.setattr(
        parser.api, "get_user_detail", AsyncMock(return_value={"name": "Artist"})
    )
    monkeypatch.setattr(
        parser.api,
        "get_pages",
        AsyncMock(return_value=[{"urls": {"original": "https://i.pximg.net/p0.jpg"}}]),
    )

    result = await parser.parse(*parser.search_url(CASES["pixiv"]["illustration"].url))
    assert result.title == "R18 Work"
    assert len(contents_of_type(result, ImageContent)) == 1


@pytest.mark.asyncio
async def test_pixiv_novel_attaches_chinese_txt_when_within_6000_chars(
    make_parser, monkeypatch, tmp_path
):
    parser = make_parser(PixivParser)
    parser.cfg.temp_dir = tmp_path
    service = ParserService(parser.cfg)
    service.translator = SimpleNamespace(
        card_enabled=True,
        target_language="简体中文",
        needs_translation=lambda text, target: True,
        translate_text=AsyncMock(
            return_value=Translation("这是中文译文正文。", source_language="日文")
        ),
    )
    sender = MessageSender(parser.cfg, service, Mock())
    tracked: list[str] = []
    event = SimpleNamespace(track_temporary_local_file=tracked.append)
    post = Post(
        platform=parser.platform,
        title="日本語の小説",
        contents=[TextContent("第一段落[newpage]第二段落")],
        extra={
            "pixiv_novel_id": "12345",
            "pixiv_novel_text": "第一段落[newpage]第二段落",
        },
    )

    file_seg = await sender._prepare_pixiv_novel_translation_txt(event, post)

    assert isinstance(file_seg, File)
    assert file_seg.name == "日本語の小説_中文.txt"
    assert len(tracked) == 1
    written = (tmp_path / tracked[0].rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).read_text(
        encoding="utf-8"
    )
    assert "这是中文译文正文。" in written


@pytest.mark.asyncio
async def test_pixiv_novel_skips_chinese_txt_when_over_6000_chars(
    make_parser, tmp_path
):
    parser = make_parser(PixivParser)
    parser.cfg.temp_dir = tmp_path
    service = ParserService(parser.cfg)
    translate_text = AsyncMock()
    service.translator = SimpleNamespace(
        card_enabled=True,
        target_language="简体中文",
        needs_translation=lambda text, target: True,
        translate_text=translate_text,
    )
    sender = MessageSender(parser.cfg, service, Mock())
    event = SimpleNamespace(track_temporary_local_file=lambda _p: None)
    post = Post(
        platform=parser.platform,
        title="Long Novel",
        contents=[TextContent("あ" * 6001)],
        extra={"pixiv_novel_id": "99", "pixiv_novel_text": "あ" * 6001},
    )

    file_seg = await sender._prepare_pixiv_novel_translation_txt(event, post)
    assert file_seg is None
    translate_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# X: FxTwitter -> vxtwitter -> XDown fallback & direct-first proxy fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_x_falls_back_to_vxtwitter_when_fxtwitter_fails(
    make_parser, http, response, downloader
):
    parser = make_parser(XParser)
    url = CASES["x"]["text"].url
    http.get.side_effect = [
        ClientError("fx down"),
        response(
            {
                "tweetID": "20",
                "text": "Hello from vxtwitter",
                "user_name": "Jack",
                "user_screen_name": "jack",
                "date_epoch": 1142974214,
                "media_extended": [
                    {
                        "type": "image",
                        "url": "https://pbs.twimg.com/media/vx.jpg",
                    }
                ],
            }
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert body_text(result) == "Hello from vxtwitter"
    assert result.author and result.author.name == "Jack"
    assert len(contents_of_type(result, ImageContent)) == 1
    assert http.get.call_args_list[0].kwargs["proxy"] == ""


@pytest.mark.asyncio
async def test_x_falls_back_to_xdown_when_fx_and_vx_both_fail(
    make_parser, http, response, downloader
):
    parser = make_parser(XParser)
    url = CASES["x"]["text"].url
    token_payload = (
        base64.urlsafe_b64encode(
            json.dumps({"url": "https://video.twimg.com/clip.mp4"}).encode()
        )
        .decode()
        .rstrip("=")
    )
    xdown_html = (
        '<h3>XDown Video</h3><img src="https://pbs.twimg.com/thumb.jpg"/>'
        f'<a class="tw-button-dl" href="https://xdown.app/dl?token=a.{token_payload}.c">下载 MP4</a>'
    )
    http.get.side_effect = [
        response(None, status=503),
        response(None, status=502),
    ]
    http.post.side_effect = [response({"status": "ok", "data": xdown_html})]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "XDown Video"
    assert len(contents_of_type(result, VideoContent)) == 1


@pytest.mark.asyncio
async def test_x_direct_first_then_proxy_fallback(make_parser, http, response):
    parser = make_parser(XParser)
    parser.cfg.network.proxy = "http://127.0.0.1:7890"
    parser.cfg.parser.x.use_proxy = True
    url = CASES["x"]["text"].url
    http.get.side_effect = [
        ClientError("direct blocked"),
        response(
            {
                "code": 200,
                "status": {"type": "status", "id": "20", "text": "Via proxy"},
            }
        ),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert body_text(result) == "Via proxy"
    assert [c.kwargs["proxy"] for c in http.get.call_args_list] == [
        "",
        "http://127.0.0.1:7890",
    ]


# ---------------------------------------------------------------------------
# Douyin: story_25_filter -> mobile story API, share author uid, p3 deprioritize
# ---------------------------------------------------------------------------


def test_douyin_parse_share_author_uid():
    url = (
        'https://www.iesdouyin.com/share/video/7400000000000000001/'
        '?activity_info=%7B%22social_author_id%22%3A%22987654321%22%7D'
    )
    assert parse_share_author_uid(url) == "987654321"
    assert parse_share_author_uid("https://www.iesdouyin.com/share/video/1/") is None


def test_douyin_router_data_raises_story_filtered_error():
    raw = json.dumps(
        {
            "loaderData": {
                "video_(id)/page": {
                    "videoInfoRes": {
                        "item_list": [],
                        "filter_list": [
                            {"aweme_id": "123", "filter_reason": "story_25_filter"}
                        ],
                    }
                }
            }
        }
    )
    with pytest.raises(StoryFilteredError):
        _ = msgspec.json.decode(raw, type=RouterData).video_data


@pytest.mark.asyncio
async def test_douyin_story_falls_back_to_mobile_api(make_parser, monkeypatch):
    parser = make_parser(DouyinParser)
    monkeypatch.setattr(parser, "ensure_ttwid", AsyncMock())
    monkeypatch.setattr(
        parser,
        "parse_video",
        AsyncMock(side_effect=StoryFilteredError("story_25_filter")),
    )
    monkeypatch.setattr(parser.mobile_client, "has_login", lambda: True)
    story_item = msgspec.convert(
        {
            "aweme_id": "7400000000000000001",
            "create_time": 1700000000,
            "desc": "限时日常内容",
            "author": {"nickname": "作者乙", "uid": "987654321"},
            "images": [
                {
                    "url_list": ["https://p9-sign.douyinpic.com/story.jpg"],
                    "width": 720,
                    "height": 1280,
                }
            ],
        },
        type=VideoData,
    )
    monkeypatch.setattr(
        parser.mobile_client, "find_story", AsyncMock(return_value=story_item)
    )
    _, searched = parser.search_url(
        "https://www.iesdouyin.com/share/video/7400000000000000001/"
    )

    result = await parser._parse_douyin(searched, author_uid="987654321")

    assert result.title == "限时日常内容"
    assert result.author and result.author.name == "作者乙"
    assert any(isinstance(c, GalleryContent) for c in result.contents)
    assert len(contents_of_type(result, ImageContent)) == 1


@pytest.mark.asyncio
async def test_douyin_story_requires_login_cookie(make_parser, monkeypatch):
    parser = make_parser(DouyinParser)
    monkeypatch.setattr(parser, "ensure_ttwid", AsyncMock())
    monkeypatch.setattr(
        parser,
        "parse_video",
        AsyncMock(side_effect=StoryFilteredError("story_25_filter")),
    )
    monkeypatch.setattr(parser.mobile_client, "has_login", lambda: False)
    _, searched = parser.search_url(
        "https://www.iesdouyin.com/share/video/7400000000000000001/"
    )

    with pytest.raises(LoginRequiredError):
        await parser._parse_douyin(searched, author_uid="987654321")


def test_douyin_search_cover_candidates_deprioritize_p3():
    covers = DouyinSearchClient._cover_candidates(
        {
            "cover": {
                "url_list": [
                    "https://p3-pc-sign.douyinpic.com/a.jpg",
                    "https://p9-pc-sign.douyinpic.com/a.jpg",
                ]
            },
            "origin_cover": {
                "url_list": ["//p11-sign.douyinpic.com/b.jpg"]
            },
        }
    )
    assert covers == (
        "https://p9-pc-sign.douyinpic.com/a.jpg",
        "https://p3-pc-sign.douyinpic.com/a.jpg",
        "https://p11-sign.douyinpic.com/b.jpg",
    )
