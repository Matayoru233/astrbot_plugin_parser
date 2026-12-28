"""Exercise WeChatArticle parser behavior."""

from unittest.mock import AsyncMock, call

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    DurationLimitException,
    SizeLimitException,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    MarkdownContent,
    MediaSource,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import WeChatArticleParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    body_text,
    contents_of_type,
    download_calls,
)


@pytest.mark.asyncio
async def test_public_wechat_article_preserves_inline_order(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(WeChatArticleParser)
    url = "https://mp.weixin.qq.com/s/fixture_article"
    image_bytes = b"\x89PNG\r\n\x1a\nimage data"
    image_path = tmp_path / "cover.png"
    image_path.write_bytes(image_bytes)
    load_image = AsyncMock(return_value=image_path)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, load_image
    )
    http.get.side_effect = [
        body_response(
            """<h1 id="activity-name">Article</h1><span id="js_name">Publisher</span>
            <div id="js_content"><p>Paragraph</p><img data-src="https://mmbiz.qpic.cn/cover">
            <p>Continuation</p><iframe src="https://example.invalid/embed">Ignored</iframe>
            <img data-src="https://example.invalid/private"></div>""",
        ),
    ]
    result = await parser.parse(*parser.search_url(url))

    http.get.assert_called_once()
    assert http.get.call_args.args == (url,)
    assert http.get.call_args.kwargs["allow_redirects"] is False
    headers = http.get.call_args.kwargs["headers"]
    assert headers["Referer"] == url
    assert "Chrome/131.0.0.0" in headers["User-Agent"]
    assert headers["Accept"].startswith("text/html,")
    assert headers["Accept-Language"].startswith("zh-CN,")
    assert "Cookie" not in headers
    assert result.title == "Article"
    assert result.author and result.author.name == "Publisher"
    assert result.timestamp is None
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        ImageContent,
        MarkdownContent,
    ]
    assert body_text(result) == "Paragraph\nContinuation"
    (image,) = contents_of_type(result, ImageContent)
    assert image.source.url == "https://mmbiz.qpic.cn/cover"
    assert image.source.path is None
    assert download_calls(downloader, ".jpg") == [
        call(image.source.url, headers={"Referer": url}, default_suffix=".jpg")
    ]
    load_image.assert_not_awaited()
    assert (await image.source.get_path()).read_bytes() == image_bytes


@pytest.mark.asyncio
async def test_wechat_article_reads_body_after_large_script(
    make_parser, http, body_response
):
    parser = make_parser(WeChatArticleParser)
    padding = " " * (4 * 1024 * 1024)
    http.get.side_effect = [
        body_response(f'<script>/*{padding}*/</script><div id="js_content">Body</div>')
    ]

    post = await parser.parse(
        *parser.search_url("https://mp.weixin.qq.com/s/fixture_article")
    )

    assert body_text(post) == "Body"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src", "expected_url"),
    [
        (
            "http://mmbiz.qpic.cn/avatar/0?wx_fmt=png",
            "https://mmbiz.qpic.cn/avatar/0?wx_fmt=png",
        ),
        ("https://mmbiz.qpic.cn.example.invalid/avatar", None),
    ],
)
async def test_wechat_article_reads_avatar_from_trusted_host(
    make_parser, http, body_response, downloader, src, expected_url
):
    parser = make_parser(WeChatArticleParser)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    url = "https://mp.weixin.qq.com/s/fixture_article"
    http.get.side_effect = [
        body_response(
            f'<span id="js_name">Publisher</span><img class="jump_author_avatar" src="{src}">'
            '<div id="js_content">Body</div>'
        )
    ]

    post = await parser.parse(*parser.search_url(url))

    assert post.author and post.author.name == "Publisher"
    if expected_url:
        assert post.author.avatar and post.author.avatar.url == expected_url
        downloader.download.assert_called_once_with(
            expected_url, default_suffix=".jpg", headers={"Referer": url}
        )
    else:
        assert post.author.avatar is None
        downloader.download.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "quality",
        "max_size",
        "max_duration",
        "preview_height",
        "download_height",
        "error",
    ),
    [
        (None, 10_000, 60, 606, 606, None),
        ("480", 10_000, 60, 480, 480, None),
        ("1080", 10_000, 60, 1080, 1080, None),
        ("1080", 5_000, 60, 1080, 606, None),
        ("270", 10_000, 60, 1080, None, ContentUnavailableError),
        ("1080", 1000, 60, 1080, None, SizeLimitException),
        ("1080", 10_000, 5, 1080, None, DurationLimitException),
    ],
)
async def test_wechat_article_keeps_inline_video_and_checks_limits_when_loading(
    make_parser,
    http,
    body_response,
    downloader,
    tmp_path,
    quality,
    max_size,
    max_duration,
    preview_height,
    download_height,
    error,
):
    settings = {} if quality is None else {"video_quality": quality}
    parser = make_parser(WeChatArticleParser, **settings)
    parser.cfg.max_size = max_size
    parser.cfg.max_duration = max_duration
    video_path = tmp_path / "download.mp4"
    video_path.write_bytes(b"video")
    load_video = AsyncMock(return_value=video_path)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, load_video
    )
    http.get.side_effect = [
        body_response(
            r"""
            <h1 id="activity-name">Article</h1>
            <div id="js_content">
                <blockquote><p>Before</p><iframe data-mpvid="wxv_example"></iframe>
                <p>After</p></blockquote>
            </div>
            <script>
            window.cgiDataNew = {
                video_page_infos: [{
                    video_id: 'wxv_example',
                    mp_video_trans_info: [
                        { width: '854' * 1, height: 480, filesize: 2300, duration: 10,
                          url: 'http://mpvideo.qpic.cn/480.mp4?a=1\x26amp;b=2' },
                        { width: 1920, height: 1080, filesize: 7500, duration: 10,
                          url: 'http://mpvideo.qpic.cn/1080.mp4?a=1\x26amp;b=2' },
                        { width: 1080, height: 606, filesize: 5000, duration: 10,
                          url: 'http://mpvideo.qpic.cn/606.mp4?a=1\x26amp;b=2' },
                        { width: 480, height: 270, filesize: 800, duration: 10,
                          url: 'https://mpvideo.qpic.cn.example.invalid/270.mp4' },
                    ],
                }],
            };
            </script>
            """
        )
    ]
    url = "https://mp.weixin.qq.com/s/fixture_article"
    result = await parser.parse(*parser.search_url(url))
    assert "Before" in body_text(result) and "After" in body_text(result)
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        VideoContent,
        MarkdownContent,
    ]
    before, _, after = result.contents
    assert before.text == "> Before"
    assert after.text == "> After"
    (video,) = contents_of_type(result, VideoContent)
    assert video.dimensions and video.dimensions[1] == preview_height
    assert video.duration == 10
    assert video.source.url == f"https://mpvideo.qpic.cn/{preview_height}.mp4?a=1&b=2"
    downloader.download.assert_not_called()
    if error is not None:
        with pytest.raises(error):
            await video.source.get_path()
        downloader.download.assert_not_called()
    else:
        assert await video.source.get_path() == video_path
        assert downloader.download.call_args.args == (
            f"https://mpvideo.qpic.cn/{download_height}.mp4?a=1&b=2",
        )
        assert downloader.download.call_args.kwargs["backup_urls"] == tuple(
            f"https://mpvideo.qpic.cn/{height}.mp4?a=1&b=2"
            for height in (606, 480)
            if height < download_height
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meta_cover", "script_cover", "expected_cover"),
    [
        ("//mmbiz.qpic.cn/og", "https://mmbiz.qpic.cn/js", "og"),
        ("https://example.invalid/cover", "https://mmbiz.qpic.cn/js", "js"),
        ("https://example.invalid/cover", "", None),
        ("https://mmbiz.qpic.cn/inline", "", None),
    ],
)
async def test_wechat_article_cover_and_publish_time(
    make_parser,
    http,
    body_response,
    downloader,
    meta_cover,
    script_cover,
    expected_cover,
):
    parser = make_parser(WeChatArticleParser)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    url = "https://mp.weixin.qq.com/s/fixture_article"
    http.get.side_effect = [
        body_response(
            f"""
            <meta property="og:title" content="Article">
            <meta property="og:image" content="{meta_cover}">
            <script>var msg_cdn_url = '{script_cover}'; var ct = "1700000000";</script>
            <div id="js_content"><p>Before</p><img data-src="https://mmbiz.qpic.cn/inline">
            <p>After</p></div>""",
        )
    ]
    result = await parser.parse(*parser.search_url(url))
    expected_urls = ["https://mmbiz.qpic.cn/inline"]
    if expected_cover:
        expected_urls.insert(0, f"https://mmbiz.qpic.cn/{expected_cover}")
    assert [
        image.source.url for image in contents_of_type(result, ImageContent)
    ] == expected_urls
    assert result.timestamp == 1700000000
    assert body_text(result) == "Before\nAfter"
    assert result.title == "Article"
    http.get.assert_called_once()


@pytest.mark.asyncio
async def test_wechat_article_reads_publisher_avatar(
    make_parser, http, body_response, downloader
):
    parser = make_parser(WeChatArticleParser)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    url = "https://mp.weixin.qq.com/s/fixture_article"
    http.get.side_effect = [
        body_response(
            """
            <h1 id="activity-name">Article</h1><span id="js_name">Publisher</span>
            <img class="jump_author_avatar"
                src="http://mmbiz.qpic.cn/avatar/0?wx_fmt=png">
            <div id="js_content"><p>Body</p></div>
            """
        )
    ]
    result = await parser.parse(*parser.search_url(url))

    assert result.author is not None and result.author.name == "Publisher"
    assert result.author.avatar is not None
    assert result.author.avatar.url == "https://mmbiz.qpic.cn/avatar/0?wx_fmt=png"
    assert download_calls(downloader, ".jpg") == [
        call(
            "https://mmbiz.qpic.cn/avatar/0?wx_fmt=png",
            headers={"Referer": url},
            default_suffix=".jpg",
        )
    ]


@pytest.mark.asyncio
async def test_wechat_picture_post_reads_caption_and_gallery_in_order(
    make_parser, http, body_response, downloader
):
    parser = make_parser(WeChatArticleParser)
    downloader.download.side_effect = lambda url, **_: MediaSource.from_url(
        url, AsyncMock()
    )
    http.get.side_effect = [
        body_response(
            r"""
            <meta property="og:title" content="Gallery">
            <meta property="og:image" content="https://mmbiz.qpic.cn/preview">
            <body class="page_share_common page_share_img">
            <img class="jump_author_avatar" src="//mmbiz.qpic.cn/gallery-avatar">
            <div id="img_list"></div><div id="js_base_container"></div>
            <div id="js_content"></div>
            <script>
            window.cgiDataNew = {
                nick_name: 'Publisher',
                content_noencode: '\x3ca class=\x22wx_topic_link\x22 data-topic=\x221\x22\x3e#Topic\x3c/a\x3e<br>First line\nIt\'s sunny &amp; warm. };',
                create_timestamp: '1700000000' * 1,
                picture_page_info_list: [
                    {
                        cdn_url: 'https://mmbiz.qpic.cn/first?x=1&amp;y=2',
                        width: '1320' * 1,
                        share_cover: {cdn_url: 'https://mmbiz.qpic.cn/thumbnail'},
                    },
                    {cdn_url: 'https://example.invalid/external'},
                    {cdn_url: '//mmbiz.qpic.cn/second'},
                ],
            };
            window.picture_page_info_list = window.cgiDataNew.picture_page_info_list;
            </script>
            </body>
            """
        ),
    ]
    url = CASES["wechat_article"]["picture_post"].url
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Gallery"
    assert result.author and result.author.name == "Publisher"
    assert result.author.avatar and result.author.avatar.url == (
        "https://mmbiz.qpic.cn/gallery-avatar"
    )
    assert result.timestamp == 1700000000
    assert body_text(result) == "#Topic\nFirst line\nIt's sunny & warm. };"
    assert [image.source.url for image in contents_of_type(result, ImageContent)] == [
        "https://mmbiz.qpic.cn/first?x=1&y=2",
        "https://mmbiz.qpic.cn/second",
    ]
    assert [type(item) for item in result.contents] == [
        TextContent,
        GalleryContent,
    ]


@pytest.mark.asyncio
async def test_public_page_rejects_untrusted_redirect(make_parser, http, response):
    parser = make_parser(WeChatArticleParser)
    http.get.side_effect = [
        response(
            status=302, headers={"Location": "https://example.invalid/s/elsewhere"}
        )
    ]
    with pytest.raises(ContentUnavailableError):
        await parser.parse(*parser.search_url("https://mp.weixin.qq.com/s/original"))
    http.get.assert_called_once()


@pytest.mark.asyncio
async def test_wechat_article_reports_verification_redirect(
    make_parser, http, response
):
    parser = make_parser(WeChatArticleParser)
    http.get.side_effect = [
        response(status=302, headers={"Location": "/mp/wappoc_appmsgcaptcha?fixture=1"})
    ]
    with pytest.raises(VerificationRequiredError):
        await parser.parse(*parser.search_url("https://mp.weixin.qq.com/s/original"))
    http.get.assert_called_once()
