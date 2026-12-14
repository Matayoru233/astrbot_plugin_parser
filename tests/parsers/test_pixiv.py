"""Test Pixiv illustrations, novels, and the manga page limit."""

from unittest.mock import AsyncMock, call
from urllib.parse import parse_qs, urlsplit

import pytest

from data.plugins.astrbot_plugin_parser.core.models import FileContent, ImageContent
from data.plugins.astrbot_plugin_parser.core.parsers import PixivParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, download_calls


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
    file_group = next(
        group
        for group in result.send_groups
        if any(isinstance(item, FileContent) for item in group.contents)
    )
    (file,) = [item for item in file_group.contents if isinstance(item, FileContent)]
    assert isinstance(file, FileContent)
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
    assert [request.args[0] for request in download_calls(downloader, ".jpg")] == [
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

    assert download_calls(downloader, ".jpg") == [call(cover, default_suffix=".jpg")]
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
    assert not download_calls(downloader, ".jpg")


def test_allow_r18_flag_bypasses_filter(make_parser):
    parser = make_parser(PixivParser, allow_r18=True)

    assert parser._nsfw_action(1) is None
    assert parser._nsfw_action(2) is None


def test_allow_r18_default_still_blocks(make_parser):
    parser = make_parser(PixivParser)

    assert parser._nsfw_action(1) == "ignore"


@pytest.mark.asyncio
async def test_novel_translation_makes_two_cards(make_parser, monkeypatch):
    parser = make_parser(PixivParser)
    monkeypatch.setattr(
        parser.api,
        "get_novel_detail",
        AsyncMock(
            return_value={
                "xRestrict": 0,
                "title": "Sample novel",
                "userId": "7",
                "content": "Chapter one",
                "description": "A short intro",
            }
        ),
    )
    monkeypatch.setattr(
        parser.api, "get_user_detail", AsyncMock(return_value={"name": "Alice"})
    )
    monkeypatch.setattr(
        parser, "_translate", AsyncMock(return_value=("一段简介", "en", "英文"))
    )

    result = await parser.parse(*parser.search_url(CASES["pixiv"]["novel"].url))

    cards = [group.card for group in result.send_groups if group.card is not None]
    assert [card.title for card in cards] == [
        "[原文] Sample novel",
        "[译文] Sample novel",
    ]
    assert cards[0].text == "简介: A short intro"
    assert cards[1].text == "【英文】\n一段简介"
