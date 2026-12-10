"""Test AllCPP exhibit fallbacks."""

from urllib.parse import urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.allcpp import AllcppParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


@pytest.mark.asyncio
async def test_exhibit_keeps_public_cover_when_gallery_requires_login(
    make_parser, http, response, downloader
):
    parser = make_parser(AllcppParser)
    cover = "https://cdn.example/cover.jpg"
    http.get.side_effect = [
        response(
            html='<h1 class="djs-info-title">Sample exhibit</h1>'
            f'<a class="djs-info-cover" href="{cover}">Preview</a>'
        ),
        response(status=403),
    ]
    case = CASES["allcpp"]["exhibit"]
    url = case.url

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Sample exhibit"
    assert result.url == url
    assert len(result.img_contents) == 1
    assert len(download_calls(downloader, ".jpg")) == 1
    assert download_calls(downloader, ".jpg")[-1].args == (cover,)
    exhibit_id = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".do")
    assert http.get.call_args.kwargs["params"]["id"] == exhibit_id
