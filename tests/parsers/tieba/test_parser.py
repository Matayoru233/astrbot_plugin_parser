"""Exercise Tieba parser behavior."""

from datetime import UTC, datetime

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import ParseException
from data.plugins.astrbot_plugin_parser.core.models import (
    CommentThread,
    GalleryContent,
    ImageContent,
    MarkdownContent,
    MediaSource,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import TiebaParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, body_text


@pytest.mark.asyncio
async def test_tieba_uses_config_cookie_and_preserves_first_post(
    make_parser, http, body_response, downloader
):
    parser = make_parser(TiebaParser, cookies="BDUSS=fixture; TIEBA_NEW_PC=1")
    url = "https://tieba.baidu.com/p/12345"
    http.get.side_effect = [
        body_response(
            """<h3 class="core_title_txt">Thread</h3>
            <div class="l_post" data-field='{"author":{"user_name":"Ada"}}'>
              <a class="p_author_face"><img src="https://gss0.bdstatic.com/avatars/author.jpg"></a>
              <div class="d_post_content">Before<img data-original="//imgsrc.baidu.com/a.jpg">
              After<video src="https://video.bdstatic.com/b.mp4"></video>
              <video><source src="https://video.bdstatic.com/c.mp4">
              <source src="https://video.bdstatic.com/c.m3u8"></video></div>
            </div><div class="l_post"><div class="d_post_content">Reply</div></div>
            <li class="l_reply_num"><span class="red">0</span>回复贴，共
              <span class="red">1</span>页</li>
            <script>PageData.pager = {"cur_page":1,"total_page":1};</script>"""
        )
    ]
    result = await parser.parse(*parser.search_url(url))

    assert parser.login_flow and parser.check_login
    assert result.title == "Thread"
    assert result.author and result.author.name == "Ada"
    assert result.author.avatar is downloader.download.return_value
    downloader.download.assert_any_call(
        "https://gss0.bdstatic.com/avatars/author.jpg",
        default_suffix=".jpg",
        headers={"Referer": url},
    )
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        ImageContent,
        MarkdownContent,
        VideoContent,
        VideoContent,
    ]
    assert result.source_id == "12345"
    assert body_text(result) == "Before\nAfter"
    assert [comment.text for comment in result.comments] == ["Reply"]
    assert result.comment_count is None
    assert result.comment_thread is None
    assert http.get.call_args.kwargs["params"] == {"see_lz": "1", "pn": "1"}
    assert (
        http.get.call_args.kwargs["headers"]["Cookie"]
        == "BDUSS=fixture; TIEBA_NEW_PC=0"
    )


@pytest.mark.asyncio
async def test_tieba_parses_image_thread_with_post_and_comment_metadata(
    make_parser, http, body_response, downloader
):
    parser = make_parser(TiebaParser)
    parser.cfg.collection.max_comments = 1
    url = CASES["tieba"]["image_thread"].url
    http.get.side_effect = [
        body_response(
            """<h3 class="core_title_txt">Image thread</h3>
            <a class="card_title_fname">示例吧</a>
            <li class="l_reply_num"><span class="red">39</span>回复贴，共
              <span class="red">1</span>页</li>
            <script>
              PageData.pager = {"cur_page":1,"total_page":1};
              _.Module.use("pb/widget/postList", {firstPost: {"thread_id":11057962847,"agree_num":6}});
            </script>
            <div class="l_post" data-field='{"author":{"user_name":"OP","user_id":42},"content":{"forum_id":17}}'>
              <a class="p_author_name" href="/home/main?id=portrait&amp;fr=pb">OP</a>
              <div class="d_post_content">Caption<img class="BDE_Image" src="https://tiebapic.baidu.com/post.jpg"></div>
              <span class="tail-info">来自 Android客户端</span>
              <span class="tail-info">1楼</span>
              <span class="tail-info">2026-09-27 17:09</span>
            </div>
            <div class="l_post" data-field='{"content":{"post_id":251,"comment_num":2}}'>
              <a class="p_author_face"><img data-tb-lazyload="//gss0.bdstatic.com/avatars/ada.jpg"
                src="https://tb1.bdstatic.com/placeholder.gif"></a>
              <a class="p_author_name">Ada</a>
              <div class="d_post_content">First reply</div>
              <span class="tail-info">来自 Android客户端</span>
              <span class="tail-info">2026-09-27 17:33</span>
            </div>
            <div class="l_post" data-field='{"content":{"post_id":252,"comment_num":0}}'>
              <a class="p_author_face"><img src="https://gss0.bdstatic.com/avatars/lin.jpg"></a>
              <a class="p_author_name">Lin</a>
              <div class="d_post_content">Second reply</div>
            </div>
            <div class="l_post">
              <a class="p_author_face"><img src="https://other.himg.bdimg.com/avatar.jpg"></a>
              <a class="p_author_name">Sam</a>
              <div class="d_post_content">Third reply</div>
            </div>"""
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert http.get.call_args.kwargs["params"] == {"see_lz": "0", "pn": "1"}
    assert [type(item) for item in result.contents] == [MarkdownContent, ImageContent]
    assert body_text(result) == "Caption"
    assert result.author and result.author.source_id == "42"
    assert (
        result.author.profile_url
        == "https://tieba.baidu.com/home/main?id=portrait&fr=pb"
    )
    assert result.timestamp == int(datetime(2026, 9, 27, 9, 9, tzinfo=UTC).timestamp())
    assert result.device == "Android客户端"
    assert result.like_count == 6
    assert result.comment_count == 39
    assert result.comment_thread == CommentThread("thread", result.source_id, "end")
    assert result.extra == {"forum_name": "示例吧", "forum_id": "17"}
    assert [(comment.author, comment.text) for comment in result.comments] == [
        ("Ada", "First reply"),
        ("Lin", "Second reply"),
        ("Sam", "Third reply"),
    ]
    ada, lin, sam = result.comments
    assert ada.source_id == "251"
    assert ada.timestamp == int(datetime(2026, 9, 27, 9, 33, tzinfo=UTC).timestamp())
    assert ada.device == "Android客户端"
    assert ada.reply_count == 2
    assert lin.reply_count == 0
    assert sam.reply_count is None
    assert [comment.avatar is not None for comment in result.comments] == [
        True,
        True,
        False,
    ]
    assert [call.args[0] for call in downloader.download.call_args_list] == [
        "https://tiebapic.baidu.com/post.jpg",
        "https://gss0.bdstatic.com/avatars/ada.jpg",
        "https://gss0.bdstatic.com/avatars/lin.jpg",
    ]


@pytest.mark.asyncio
async def test_tieba_groups_adjacent_uploads_without_moving_inline_images(
    make_parser, http, body_response, downloader, tmp_path
):
    parser = make_parser(TiebaParser)
    url = CASES["tieba"]["wallpaper_gallery"].url
    http.get.side_effect = [
        body_response(
            """<div class="l_post"><div class="d_post_content">Wallpapers<br>
              <img class="BDE_Image" src="http://tiebapic.baidu.com/forum/w%3D580/sign=fixture/a.jpg?tbpicau=fixture"><br>
              <img class="BDE_Image" src="https://tiebapic.baidu.com/b.jpg">
              First caption<img class="BDE_Image" src="https://tiebapic.baidu.com/c.jpg">
              Second caption<img class="BDE_Image" src="https://tiebapic.baidu.com/d.jpg">
              <img class="BDE_Smiley" src="https://tb1.bdstatic.com/smile.gif">
              <img class="BDE_Image" src="https://tiebapic.baidu.com/e.jpg">
            </div></div>"""
        )
    ]
    sources = [
        MediaSource.from_path(tmp_path / name)
        for name in ("a.jpg", "b.jpg", "c.jpg", "d.jpg", "smile.gif", "e.jpg")
    ]
    downloader.download.side_effect = sources

    result = await parser.parse(*parser.search_url(url))

    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        GalleryContent,
        MarkdownContent,
        ImageContent,
        MarkdownContent,
        ImageContent,
        ImageContent,
        ImageContent,
    ]
    gallery = result.contents[1]
    assert [item.source for item in gallery.items] == sources[:2]
    assert downloader.download.call_args_list[0].args[0] == (
        "https://tiebapic.baidu.com/forum/w%3D580/sign=fixture/a.jpg?tbpicau=fixture"
    )
    assert body_text(result) == "Wallpapers\nFirst caption\nSecond caption"


@pytest.mark.asyncio
async def test_tieba_comment_pagination_preserves_first_reply_on_later_pages(
    make_parser, http, body_response
):
    parser = make_parser(TiebaParser)
    parser.cfg.collection.max_comments = 1
    url = CASES["tieba"]["thread"].url
    second_page = """<script>PageData.pager = {"cur_page":2,"total_page":2};</script>
      <li class="l_reply_num"><span class="red">12</span>回复贴，共
        <span class="red">2</span>页</li>
      <div class="l_post" data-field='{"content":{"post_id":250,"post_no":32}}'>
        <div class="d_post_content">Next reply</div>
      </div>"""
    http.get.side_effect = [
        body_response(
            """<script>PageData.pager = {"cur_page":1,"total_page":2};</script>
            <div class="l_post"><div class="d_post_content">First post</div></div>
            <div class="l_post"><div class="d_post_content">First reply</div></div>"""
        ),
        body_response(second_page),
        body_response(second_page),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.comment_thread == CommentThread("thread", "5288403187", "more", 2)
    assert [comment.text for comment in result.comments] == ["First reply"]
    second = await parser.get_comment_page(result.comment_thread, 2)
    assert http.get.call_args.kwargs["params"] == {"see_lz": "0", "pn": "2"}
    assert [(comment.source_id, comment.text) for comment in second.items] == [
        ("250", "Next reply")
    ]
    assert second.total == 12
    assert second.next_position is None
    with pytest.raises(ParseException, match="贴吧返回的评论页码与请求不符"):
        await parser.get_comment_page(result.comment_thread, 3)
