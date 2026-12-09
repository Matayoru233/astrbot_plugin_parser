"""Test Pixiv illustrations, novels, and the manga page limit."""

from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import FileContent, ImageContent
from data.plugins.astrbot_plugin_parser.core.parsers import PixivParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES


def test_localized_artwork_url_is_recognized():
    patterns = [
        pattern for keyword, pattern in PixivParser._key_patterns
        if keyword == "pixiv.net"
    ]

    assert any(
        pattern.search("https://www.pixiv.net/en/artworks/123456") is not None
        for pattern in patterns
    )


@pytest.mark.asyncio
async def test_novel_sends_cleaned_text_file(make_parser, monkeypatch):
    parser = make_parser(PixivParser)
    get_novel = AsyncMock(
        return_value={
            "xRestrict": 0,
            "title": "Sample novel",
            "userId": "7",
            "content": "Chapter one[newpage]Chapter two",
        }
    )
    monkeypatch.setattr(parser.api, "get_novel_detail", get_novel)
    monkeypatch.setattr(
        parser.api, "get_user_detail", AsyncMock(return_value={"name": "Alice"})
    )
    case = CASES["pixiv"]["novel"]
    url = case.url

    result = await parser.parse(*parser.search_url(url))

    get_novel.assert_awaited_once_with(parse_qs(urlsplit(url).query)["id"][0])
    assert result.url == url
    assert result.title == "Sample novel"
    assert result.author and result.author.name == "Alice"
    # 本分支小说先发卡片（原文 / 译文），文件单独一组，这里按类型取
    files = [
        content
        for group in result.send_groups
        for content in group.contents
        if isinstance(content, FileContent)
    ]
    (file,) = files
    assert file.path and file.path.name == file.name
    assert file.url == ""
    assert (await file.get_path()).read_text(encoding="utf-8") == (
        "Chapter one\n\n---\n\nChapter two"
    )


@pytest.mark.asyncio
async def test_illustration_returns_original_image(
    make_parser, monkeypatch, downloader
):
    parser = make_parser(PixivParser)
    cover = "https://i.pximg.net/cover.jpg"
    original = "https://i.pximg.net/original.jpg"
    monkeypatch.setattr(
        parser.api,
        "get_illust_detail",
        AsyncMock(
            return_value={
                "xRestrict": 0,
                "title": "Sample illustration",
                "userId": "7",
                "urls": {"regular": cover},
            }
        ),
    )
    monkeypatch.setattr(
        parser.api, "get_user_detail", AsyncMock(return_value={"name": "Alice"})
    )
    get_pages = AsyncMock(
        return_value=[
            {"urls": {"original": original}, "width": 640, "height": 480},
        ]
    )
    monkeypatch.setattr(parser.api, "get_pages", get_pages)
    url = CASES["pixiv"]["illustration"].url

    result = await parser.parse(*parser.search_url(url))

    get_pages.assert_awaited_once_with(urlsplit(url).path.rsplit("/", 1)[-1])
    assert result.title == "Sample illustration"
    assert result.author and result.author.name == "Alice"
    (image,) = result.send_groups[0].contents
    assert isinstance(image, ImageContent)
    assert image.dimensions == (640, 480)
    assert [request.args[0] for request in downloader.download_img.call_args_list] == [
        cover,
        original,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_page", [0, 1, 2], ids=["unlimited", "over-limit", "at-limit"]
)
async def test_manga_honors_page_limit(max_page, make_parser, monkeypatch, downloader):
    parser = make_parser(PixivParser, max_page=max_page)
    cover = "https://i.pximg.net/manga-cover.jpg"
    monkeypatch.setattr(
        parser.api,
        "get_illust_detail",
        AsyncMock(
            return_value={
                "xRestrict": 0,
                "illustType": 1,
                "pageCount": 2,
                "title": "Sample manga",
                "userId": "7",
                "urls": {"regular": cover},
            }
        ),
    )
    monkeypatch.setattr(
        parser.api, "get_user_detail", AsyncMock(return_value={"name": "Alice"})
    )
    get_pages = AsyncMock(
        return_value=[
            {"urls": {"original": f"https://i.pximg.net/page-{index}.jpg"}}
            for index in range(2)
        ]
    )
    monkeypatch.setattr(parser.api, "get_pages", get_pages)

    result = await parser.parse(*parser.search_url("pixivid 123"))

    downloader.download_img.assert_called_once_with(cover)
    assert result.title == "Sample manga"
    (attachment,) = result.send_groups[0].contents
    if max_page == 1:
        get_pages.assert_not_awaited()
        assert attachment is result.img_contents[0]
    else:
        get_pages.assert_awaited_once_with("123")
        assert isinstance(attachment, FileContent)
        assert attachment.name == "pixiv_123.pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", [1, 2, None], ids=["r18", "r18g", "unknown"])
async def test_restricted_illustration_skips_media(
    restriction, make_parser, monkeypatch, downloader
):
    parser = make_parser(PixivParser)
    monkeypatch.setattr(
        parser.api,
        "get_illust_detail",
        AsyncMock(return_value={"xRestrict": restriction}),
    )
    get_pages = AsyncMock()
    monkeypatch.setattr(parser.api, "get_pages", get_pages)

    url = CASES["pixiv"]["illustration"].url
    result = await parser.parse(*parser.search_url(url))

    assert not result.contents
    assert result.extra_info and "R18" in result.extra_info
    get_pages.assert_not_awaited()
    downloader.download_img.assert_not_called()
