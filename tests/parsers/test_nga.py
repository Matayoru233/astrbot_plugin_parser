"""Test NGA thread parsing."""

from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.nga import NGAParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_thread_extracts_author_and_expands_relative_images(
    make_parser, http, response, downloader
):
    parser = make_parser(NGAParser)
    http.get.side_effect = [
        response(
            html="""
            <h1 id="postsubject0">Thread title</h1>
            <a id="postauthor0" href="nuke.php?func=ucp&amp;uid=7">7</a>
            <script>commonui.userInfo.setAll({"7": {"username": "Alice"}})</script>
            <div id="postcontent0">[b]Thread body[/b][img]./2026/photo.jpg[/img]</div>
            """
        )
    ]

    case = CASES["nga"]["thread"]
    result = await parser.parse(*parser.search_url(case.url))

    thread_id = parse_qs(urlsplit(case.url).query)["tid"][0]
    assert result.url == f"https://bbs.nga.cn/read.php?tid={thread_id}"
    assert result.title == "Thread title"
    assert result.author and result.author.name == "Alice"
    assert result.text == "Thread body"
    assert len(result.img_contents) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (
        "https://img.nga.cn/attachments/2026/photo.jpg",
    )
