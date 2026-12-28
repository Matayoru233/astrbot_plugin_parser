"""Render preview cards using bundled assets and local media."""

from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import blitz_py
import pytest
from bs4 import BeautifulSoup
from PIL import Image, ImageChops

from data.plugins.astrbot_plugin_parser.core.models import (
    Author,
    Comment,
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MarkdownContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    Translation,
    VideoContent,
)
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
async def test_comment_card_uses_total_and_draws_inline_sticker_and_reply_picture(
    make_parser_config, plugin_dir: Path, tmp_path: Path, monkeypatch
):
    config = make_parser_config("bilibili")
    config.timezone = timezone(timedelta(hours=8))
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()

    sticker_path = tmp_path / "sticker.png"
    picture_path = tmp_path / "picture.png"
    sticker_color = (200, 25, 75)
    picture_color = (35, 150, 110)
    with Image.new("RGB", (30, 30), sticker_color) as sticker:
        sticker.save(sticker_path)
    with Image.new("RGB", (200, 140), picture_color) as picture:
        picture.save(picture_path)

    result = Post(
        Platform("bilibili", "Bilibili"),
        timestamp=1700000000,
        view_count=45_678,
        device="iPhone & QQ",
        like_count=12_000,
        favorite_count=10_000,
        share_count=10_500,
        approximate_counts={"like_count": "1.2万"},
        extra={
            "info": "Spare metadata",
            "approximate_counts": {"favorite_count": "77+"},
        },
        contents=[
            PostReferenceContent(
                Post(
                    Platform("bilibili", "Bilibili"),
                    contents=[TextContent("Original body")],
                    view_count=0,
                    like_count=9_999,
                    favorite_count=0,
                    approximate_counts={"share_count": "999+"},
                    comment_count=17,
                    device="Quoted device",
                    comments=[Comment("Quoted reader")],
                ),
                relation="repost",
            ),
            TextContent("Final paragraph"),
        ],
        comment_count=1234,
        comments=[
            Comment(
                "Alice",
                source_id="root",
                contents=(
                    TextContent("Before "),
                    StickerContent(MediaSource.from_path(sticker_path), "[wave]"),
                    TextContent(" after"),
                ),
                replies=(
                    Comment(
                        "First reply",
                        contents=(TextContent("First response"),),
                        source_id="first",
                        reply_id="root",
                        reply_name="Alice",
                    ),
                    Comment(
                        "Second reply",
                        contents=(TextContent("Second response"),),
                        reply_id="first",
                        reply_name="Alice",
                    ),
                    Comment(
                        "Bob",
                        like_count=0,
                        reply_count=0,
                        contents=(
                            ImageContent(MediaSource.from_path(sticker_path)),
                            ImageContent(MediaSource.from_path(sticker_path)),
                            ImageContent(MediaSource.from_path(sticker_path)),
                            ImageContent(MediaSource.from_path(picture_path)),
                        ),
                        location="IP 属地: ",
                    ),
                ),
                reply_count=2345,
                like_count=3456,
                location="IP属地：四川",
                device="OnePlus PLU110",
                author_liked=True,
                author_replied=True,
            )
        ],
    )
    rendered_markup = []
    render_png = blitz_py.render_png

    def capture_markup(markup, **options):
        rendered_markup.append(markup)
        return render_png(markup, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture_markup)
    rendered = await renderer.render_card(result)
    assert rendered is not None
    (markup,) = rendered_markup
    assert '<div class="meta">2023-11-15 06:13:20</div>' in markup
    assert '<img class="logo"' in markup
    assert "Bilibili" not in markup
    assert "Spare metadata" not in markup
    assert "77+" not in markup
    assert markup.count('<div class="meta post-stats">') == 2
    assert markup.count('<div class="post-interactions">') == 2
    assert (
        markup.count('<span class="post-interaction post-views" title="浏览量">') == 2
    )
    assert markup.count('<circle cx="12" cy="12" r="3"/>') == 2
    assert markup.count('<span class="post-interaction" title="收藏">') == 2
    assert markup.count('<svg width="22" height="22"') == 8
    assert "<span>0</span>" not in markup
    assert "<span>-</span>" not in markup
    assert markup.count('class="comment-title"') == 2
    document = BeautifulSoup(markup, "html.parser")
    assert document.select_one(".repost .post-device").get_text() == "Quoted device"
    assert document.select_one(".repost .comment .name").get_text() == "Quoted reader"
    ordered = [
        '<section class="repost">',
        "Original body",
        '<span class="post-device">Quoted device</span>',
        "<span>9999</span>",
        "<span>999+</span>",
        "评论区 17",
        "Quoted reader",
        "Final paragraph",
        "<span>4.6w</span>",
        '<span class="post-device">iPhone &amp; QQ</span>',
        "<span>1.2w</span>",
        "<span>1.0w</span>",
        "<span>1.1w</span>",
        "评论区 1234",
    ]
    positions = [markup.index(part) for part in ordered]
    assert positions == sorted(positions)
    assert "1234 条评论" not in markup
    assert "四川 OnePlus PLU110 作者赞过 作者回复过 2345条回复" in markup
    assert '<span class="heart">♡</span>3456' in markup
    assert '<span class="heart">♡</span>0' not in markup
    assert "0条回复" not in markup
    assert "Before " in markup and " after" in markup
    assert markup.count('class="comment reply"') == 3
    assert '<div class="name">First reply</div>' in markup
    assert '<div class="name">Second reply 回复 Alice</div>' in markup
    assert (
        markup.index("First reply") < markup.index("Second reply") < markup.index("Bob")
    )
    assert markup.count('class="comment-picture"') == 4
    with Image.open(rendered.paths[0]) as image:
        pixels = image.convert("RGB").tobytes()
        assert (
            0 <= pixels.find(bytes(sticker_color)) < pixels.find(bytes(picture_color))
        )


@pytest.mark.asyncio
async def test_comment_card_draws_block_sticker_between_text_lines(
    make_parser_config, plugin_dir: Path, tmp_path: Path
):
    config = make_parser_config("douyin")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    sticker_path = tmp_path / "sticker.png"
    sticker_color = (196, 47, 123)
    with Image.new("RGB", (320, 240), sticker_color) as sticker:
        sticker.save(sticker_path)
    picture_path = tmp_path / "attachment.png"
    picture_color = (24, 106, 177)
    with Image.new("RGB", (120, 90), picture_color) as picture:
        picture.save(picture_path)
    result = Post(
        Platform("douyin", "Douyin"),
        comments=[
            Comment(
                "Reader",
                contents=(
                    TextContent("Before"),
                    ImageContent(MediaSource.from_path(picture_path)),
                    StickerContent(
                        MediaSource.from_path(sticker_path),
                        "[图片表情]",
                        block=True,
                    ),
                    TextContent("After"),
                ),
            )
        ],
    )

    rendered = await renderer.render_card(result)
    assert rendered is not None
    with Image.open(rendered.paths[0]) as card:
        pixels = card.convert("RGB")
        boxes = []
        for color in (picture_color, sticker_color):
            red, green, blue = ImageChops.difference(
                pixels, Image.new("RGB", pixels.size, color)
            ).split()
            box = (
                ImageChops.lighter(ImageChops.lighter(red, green), blue)
                .point(lambda value: 0 if value else 255)
                .getbbox()
            )
            assert box is not None
            boxes.append(box)
        picture, sticker = boxes
        left, top, right, bottom = sticker
        assert (right - left, bottom - top) == (160, 120)
        assert picture[3] < top


@pytest.mark.asyncio
@pytest.mark.parametrize("card_width", [400, 800])
async def test_comment_pictures_keep_aspect_ratio_and_wrap_when_narrow(
    make_parser_config,
    plugin_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    card_width: int,
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    monkeypatch.setattr(renderer, "DEFAULT_CARD_WIDTH", card_width)

    colors = [(107, 45, 180), (25, 120, 190), (35, 150, 110), (200, 125, 35)]
    top_mark, bottom_mark = (240, 30, 90), (45, 75, 225)
    sources = []
    for index, (size, color) in enumerate(
        zip([(640, 360), (320, 180), (160, 1280), (70, 40)], colors, strict=True)
    ):
        picture_path = tmp_path / f"picture-{index}.png"
        with Image.new("RGB", size, color) as picture:
            if size == (160, 1280):
                picture.paste(top_mark, (40, 0, 120, 160))
                picture.paste(bottom_mark, (40, 1120, 120, 1280))
            picture.save(picture_path)
        sources.append(MediaSource.from_path(picture_path))

    result = Post(
        Platform("bilibili", "Bilibili"),
        comments=[
            Comment(
                "Alice",
                contents=(ImageContent(sources[0]),),
                replies=(
                    Comment(
                        "Bob",
                        contents=tuple(ImageContent(source) for source in sources[1:]),
                        like_count=5,
                    ),
                ),
            )
        ],
    )
    rendered = await renderer.render_card(result)
    assert rendered is not None
    with Image.open(rendered.paths[0]) as image:
        card = image.convert("RGB")
        boxes = []
        for color in colors:
            difference = ImageChops.difference(card, Image.new("RGB", card.size, color))
            red, green, blue = difference.split()
            channels = ImageChops.lighter(ImageChops.lighter(red, green), blue)
            mask = channels.point(lambda value: 0 if value else 255)
            box = mask.getbbox()
            assert box is not None
            boxes.append(box)

        single, wide, tall, small = boxes
        sizes = [(right - left, bottom - top) for left, top, right, bottom in boxes]
        assert sizes[0] == ((258, 145) if card_width == 400 else (420, 236))
        assert sizes[1][0] == 200 and 112 <= sizes[1][1] <= 113
        assert 22 <= sizes[2][0] <= 23 and 174 <= sizes[2][1] <= 180
        assert sizes[3] == (70, 40)
        assert single[0] < wide[0] and single[3] < wide[1]
        if card_width == 400:
            assert tall[0] == wide[0] and 8 <= tall[1] - wide[3] <= 10
        else:
            assert tall[0] == wide[2] + 8 and 0 <= tall[1] - wide[1] <= 2
        tall_center = (tall[0] + tall[2]) // 2
        assert card.getpixel((tall_center, tall[1] + 5)) == top_mark
        assert card.getpixel((tall_center, tall[3] - 6)) == bottom_mark
        assert small[0] == tall[2] + 8 and abs(small[1] - tall[1]) <= 2
        assert small[3] < card.height


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["cover", "grid", "caption", "live-photo", "mixed"])
async def test_render_card_draws_local_media_and_referenced_post(
    make_parser_config, plugin_dir: Path, tmp_path: Path, layout: str
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    media_path = tmp_path / "purple.png"
    media_color = (132, 26, 188)
    with Image.new("RGB", (180, 100), media_color) as image:
        image.save(media_path)
    source = MediaSource.from_path(media_path)
    platform = Platform("bilibili", "Bilibili")
    original_body = TextContent("Original body")
    result = Post(
        platform,
        author=Author("Sample author"),
        title="Sample title",
        contents=[
            TextContent("Body with a newline.\nSecond paragraph."),
            PostReferenceContent(
                Post(platform, title="Original post", contents=[original_body]),
                relation="repost",
            ),
        ],
        timestamp=1700000000,
    )
    if layout in {"cover", "mixed"}:
        result.contents.append(
            VideoContent(MediaSource.from_path(tmp_path / "unloaded.mp4"), cover=source)
        )
        if layout == "mixed":
            photo_path = tmp_path / "green.png"
            with Image.new("RGB", (180, 100), (25, 165, 67)) as photo:
                photo.save(photo_path)
            result.contents.insert(0, ImageContent(MediaSource.from_path(photo_path)))
            graphic_path = tmp_path / "graphic.png"
            with Image.new("RGB", (180, 100), (20, 100, 205)) as graphic:
                graphic.save(graphic_path)
            result.contents.append(
                ImageContent(MediaSource.from_path(graphic_path), description="Caption")
            )
    elif layout == "grid":
        result.contents.extend(
            [
                ImageContent(MediaSource.from_path(tmp_path / "missing.png")),
                ImageContent(source),
                ImageContent(source),
            ]
        )
    elif layout == "live-photo":
        result.contents.append(
            GalleryContent(
                (
                    LivePhotoContent(
                        MediaSource.from_path(tmp_path / "unloaded.mp4"),
                        preview=ImageContent(source),
                    ),
                )
            )
        )
    else:
        result.contents.append(ImageContent(source, description="Caption", alt="Photo"))

    rendered = await renderer.render_card(result)

    assert rendered is not None
    assert id(original_body) in rendered.content_ids
    (path,) = rendered.paths
    assert path.parent == tmp_path
    with Image.open(path) as image:
        assert image.format == "PNG"
        assert image.width == renderer.DEFAULT_CARD_WIDTH
        assert image.height > 200
        pixels = image.convert("RGB")
        colors = pixels.getcolors(maxcolors=image.width * image.height)
        assert colors is not None
        assert any(color == media_color for _, color in colors)
        if layout == "mixed":
            assert any(color == (20, 100, 205) for _, color in colors)
            raw = pixels.tobytes()
            positions = [
                raw.find(bytes(color))
                for color in ((25, 165, 67), media_color, (20, 100, 205))
            ]
            assert 0 <= positions[0] < positions[1] < positions[2]


@pytest.mark.asyncio
async def test_paginated_reference_keeps_nested_layout_and_reading_order(
    make_parser_config, plugin_dir, monkeypatch
):
    config = make_parser_config("bilibili")
    config.send.card_page_height = 640
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    documents = []
    render_png = blitz_py.render_png

    def capture(document, **options):
        documents.append(document)
        return render_png(document, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture)
    platform = Platform("bilibili", "Bilibili")
    lines = [f"Quoted paragraph {index:02}" for index in range(32)]
    quote = TextContent("\n".join(lines))
    quoted_post = Post(platform, contents=[quote])
    embedded_post = Post(
        platform,
        contents=[
            PostReferenceContent(
                Post(
                    platform,
                    contents=[PostReferenceContent(quoted_post, relation="quote")],
                ),
                relation="quote",
            )
        ],
    )
    post = Post(
        platform,
        contents=[
            TextContent("Before the reference"),
            PostReferenceContent(embedded_post, relation="embed"),
            TextContent("After the reference"),
        ],
    )

    rendered = await renderer.render_card(post)

    assert rendered is not None and id(quote) in rendered.content_ids
    quoted_pages = [
        document for document in documents if "Quoted paragraph" in document
    ]
    assert len(quoted_pages) > 1
    for document in quoted_pages:
        assert document.count('<section class="repost">') == 3
        headings = BeautifulSoup(document, "html.parser").select(".repost > h2")
        assert [heading.get_text() for heading in headings] == ["嵌入作品"]
        assert document.index("Quoted paragraph") < document.index("</section>")
    combined = "".join(documents)
    assert all(combined.count(line) == 1 for line in lines)
    positions = [combined.index(line) for line in lines]
    assert positions == sorted(positions)
    assert combined.index("Before the reference") < combined.index(
        '<section class="repost">'
    )
    assert combined.rindex("</section>") < combined.index("After the reference")
    for path in rendered.paths:
        with Image.open(path) as image:
            assert image.height <= config.send.card_page_height


@pytest.mark.asyncio
@pytest.mark.parametrize("paginate", [False, True])
async def test_markdown_card_keeps_table_intact_when_paginated(
    make_parser_config, plugin_dir, monkeypatch, paginate
):
    config = make_parser_config("cnblogs")
    config.send.card_page_height = 640 if paginate else 6000
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    documents = []
    render_png = blitz_py.render_png

    def capture_markup(markup, **options):
        documents.append(markup)
        return render_png(markup, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture_markup)
    code_lines = [f"    item_{index:02} = left < right\n" for index in range(55)]
    table_rows = tuple((f"row-{index:02}", "merged wording") for index in range(45))
    rows = "\n".join(f"| {left} | {right} |" for left, right in table_rows)
    markdown = MarkdownContent(
        r"Before `\(x_i\)` after."
        "\n\n~~~python\n" + "".join(code_lines) + "~~~"
        f"\n\n| Column | Description |\n| --- | --- |\n{rows}"
    )
    result = Post(
        Platform("cnblogs", "CNBlogs"),
        title="Article",
        contents=[
            TextContent("Introduction"),
            TextContent("Article"),
            markdown,
            TextContent("Conclusion"),
        ],
    )

    rendered = await renderer.render_card(result)

    assert rendered is not None and len(rendered.paths) == len(documents)
    if paginate:
        assert len(rendered.paths) > 1
    else:
        assert len(rendered.paths) == 1
    for path in rendered.paths:
        with Image.open(path) as image:
            assert image.width == renderer.DEFAULT_CARD_WIDTH
    article = "".join(documents)
    assert "<footer>" not in article
    assert '<div class="copy">Article</div>' in article
    assert article.count(r"Before <code>\(x_i\)</code> after.") == 1
    assert id(markdown) in rendered.content_ids
    markers = ["Introduction", *[f"item_{i:02}" for i in range(55)]]
    markers.extend(row[0] for row in table_rows)
    markers.append("Conclusion")
    positions = [article.index(marker) for marker in markers]
    assert positions == sorted(positions)
    assert all(article.count(marker) == 1 for marker in markers)
    assert "    item_00 = left &lt; right" in article
    [table_page] = [
        index for index, entry in enumerate(documents) if "<th>Column</th>" in entry
    ]
    assert "row-00" in documents[table_page] and "row-44" in documents[table_page]
    with Image.open(rendered.paths[table_page]) as image:
        assert (image.height > config.send.card_page_height) is paginate


@pytest.mark.asyncio
@pytest.mark.parametrize("item_count", [1, 14])
async def test_gallery_uses_original_aspect_ratio_for_one_image_and_caps_grid_at_nine(
    make_parser_config, plugin_dir, tmp_path, monkeypatch, item_count
):
    config = make_parser_config("pixiv")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    photo = tmp_path / "photo.png"
    with Image.new("RGB", (64, 48), "green") as picture:
        picture.save(photo)
    loads = [AsyncMock(return_value=photo) for _ in range(item_count)]
    gallery = GalleryContent(tuple(ImageContent(MediaSource(load)) for load in loads))
    documents = []
    tile_sizes = []
    render_png = blitz_py.render_png

    def capture(document, **options):
        documents.append(document)
        if item_count > 1:
            marked = str(document).replace(
                'class="gallery-tile"', 'class="gallery-tile" id="first-tile"', 1
            )
            layout = blitz_py.Template(marked, height=1, **options)
            _, _, width, height = layout.get_box("first-tile")
            tile_sizes.append((width, height))
        return render_png(document, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture)

    rendered = await renderer.render_card(
        Post(Platform("pixiv", "Pixiv"), contents=[gallery])
    )

    assert rendered is not None and len(rendered.paths) == 1
    [document] = documents
    if item_count == 1:
        assert 'class="gallery"' not in document
        assert (
            '<img class="media" src="media-0.png" width="64" height="48">' in document
        )
        loads[0].assert_awaited_once()
    else:
        assert document.count('class="gallery-tile"') == 9
        assert '<span class="gallery-more">+5</span>' in document
        assert [load.await_count for load in loads] == [1] * 9 + [0] * 5
        [(width, height)] = tile_sizes
        assert width > 0 and height == pytest.approx(width, abs=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("comment_count", [1, 2])
async def test_overheight_card_separates_comments_before_splitting_body(
    make_parser_config, plugin_dir, monkeypatch, comment_count
):
    config = make_parser_config("bilibili")
    config.send.card_page_height = 640
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    documents = []
    render_png = blitz_py.render_png

    def capture(document, **options):
        documents.append(document)
        return render_png(document, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture)
    post = Post(
        Platform("bilibili", "Bilibili"),
        title="Article",
        contents=[TextContent("Body\n" * 10)],
        comments=[
            Comment(f"Reader {index}", contents=(TextContent("Comment\n" * 7),))
            for index in range(comment_count)
        ],
    )

    rendered = await renderer.render_card(post)

    assert rendered is not None and len(rendered.paths) == 1 + comment_count
    assert rendered.comment_paths == rendered.paths[1:]
    assert "Body" in documents[0] and "Reader" not in documents[0]
    assert '<h2 class="comment-title">评论区</h2>' in documents[1]
    assert all("<footer>" not in document for document in documents)
    for index, document in enumerate(documents[1:]):
        assert f"Reader {index}" in document and "Body" not in document


def _translation_post():
    quoted = Post(
        Platform("x", "X"),
        contents=[TextContent("Quoted text")],
    )
    comment = Comment(
        "Reader",
        contents=(TextContent("Comment text"),),
        replies=(Comment("Reply", contents=(TextContent("Reply text"),)),),
    )
    post = Post(
        Platform("x", "X"),
        contents=[
            MarkdownContent("Hello world"),
            TextContent("Body text"),
            PostReferenceContent(quoted, relation="quote"),
        ],
        comments=[comment],
    )
    translations = {
        id(post.contents[0]): Translation("你好世界", language_code="en", source_language="英文"),
        id(post.contents[1]): Translation("正文", language_code="en", source_language="英文"),
        id(quoted.contents[0]): Translation("引用内容", language_code="en", source_language="英文"),
        id(comment): Translation("评论内容", language_code="en", source_language="英文"),
        id(comment.replies[0]): Translation("回复内容", language_code="en", source_language="英文"),
    }
    return post, translations


@pytest.mark.asyncio
async def test_card_translation_bilingual_shows_translation_and_original(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("x")
    config.translate.card_mode = "bilingual"
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    post, translations = _translation_post()
    markups = []

    def fake_render(markup, **options):
        markups.append(markup)
        return b"png"

    monkeypatch.setattr(blitz_py, "render_png", fake_render)
    rendered = await renderer.render_card(post, translations=translations)
    assert rendered is not None
    markup = "".join(markups)

    assert "【译自英文】" in markup
    assert "【原文】" in markup
    assert "机器翻译" not in markup
    for original, translated in (
        ("Hello world", "你好世界"),
        ("Body text", "正文"),
        ("Quoted text", "引用内容"),
        ("Comment text", "评论内容"),
        ("Reply text", "回复内容"),
    ):
        assert translated in markup
        assert original in markup
        assert markup.index(translated) < markup.index(original)


@pytest.mark.asyncio
async def test_card_translation_mode_replaces_each_original_text(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("x")
    config.translate.card_mode = "translation"
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    post, translations = _translation_post()
    markups = []

    def fake_render(markup, **options):
        markups.append(markup)
        return b"png"

    monkeypatch.setattr(blitz_py, "render_png", fake_render)
    rendered = await renderer.render_card(post, translations=translations)
    assert rendered is not None
    markup = "".join(markups)

    assert "【译自英文】" in markup
    assert "【原文】" not in markup
    assert "机器翻译" not in markup
    for original, translated in (
        ("Hello world", "你好世界"),
        ("Body text", "正文"),
        ("Quoted text", "引用内容"),
        ("Comment text", "评论内容"),
        ("Reply text", "回复内容"),
    ):
        assert translated in markup
        assert original not in markup


@pytest.mark.asyncio
async def test_card_without_translations_keeps_original_only(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    post, _ = _translation_post()
    markups = []
    monkeypatch.setattr(
        blitz_py,
        "render_png",
        lambda markup, **options: (markups.append(markup), b"png")[1],
    )
    rendered = await renderer.render_card(post)
    assert rendered is not None
    markup = "".join(markups)
    assert "Hello world" in markup
    assert "机器翻译" not in markup
    assert "译自" not in markup
    assert "你好世界" not in markup


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_language", "language_code", "label"),
    [
        ("中文", "zh", "含外文 · 已译"),
        ("繁体中文", "zh-Hant-TW", "译自繁体中文"),
        ("", "und", "译文"),
    ],
)
async def test_card_translation_displays_chinese_source_language_label(
    make_parser_config,
    plugin_dir: Path,
    monkeypatch,
    source_language,
    language_code,
    label,
):
    config = make_parser_config("x")
    config.translate.card_mode = "bilingual"
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    text = TextContent("今天试用了 Cursor 编辑器")
    post = Post(Platform("x", "X"), contents=[text])
    translations = {
        id(text): Translation(
            "今天试用了 Cursor（AI 编辑器）",
            language_code=language_code,
            source_language=source_language,
        )
    }
    markups = []
    monkeypatch.setattr(
        blitz_py,
        "render_png",
        lambda markup, **options: (markups.append(markup), b"png")[1],
    )
    rendered = await renderer.render_card(post, translations=translations)
    assert rendered is not None
    markup = "".join(markups)
    assert f"【{label}】" in markup
    assert "【原文】" in markup
    assert '<div class="copy">今天试用了 Cursor（AI 编辑器）</div>' in markup
    assert '<div class="copy">今天试用了 Cursor 编辑器</div>' in markup


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["", "Original body"])
async def test_card_displays_translation_for_text_that_matches_title(
    make_parser_config, plugin_dir: Path, monkeypatch, title
):
    config = make_parser_config("x")
    config.translate.card_mode = "bilingual"
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    text = TextContent("Original body")
    translation = Translation("译文内容", language_code="en", source_language="英文")
    markups = []
    monkeypatch.setattr(
        blitz_py,
        "render_png",
        lambda markup, **options: (markups.append(markup), b"png")[1],
    )
    rendered = await renderer.render_card(
        Post(Platform("x", "X"), title=title, contents=[text]),
        translations={id(text): translation},
    )
    assert rendered is not None
    markup = "".join(markups)
    if title:
        assert "<h1>译文内容</h1>" in markup
    else:
        assert "【译自英文】" in markup
        assert "【原文】" in markup
        assert '<div class="copy">译文内容</div>' in markup
        assert "Original body" in markup
    assert "border-left" not in markup


@pytest.mark.asyncio
async def test_card_translates_text_grouped_with_inline_sticker(
    make_parser_config, plugin_dir: Path, tmp_path: Path, monkeypatch
):
    config = make_parser_config("x")
    config.translate.card_mode = "bilingual"
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    sticker_path = tmp_path / "sticker.png"
    with Image.new("RGB", (24, 24), (200, 25, 75)) as sticker:
        sticker.save(sticker_path)
    before = TextContent("Hello ")
    sticker = StickerContent(MediaSource.from_path(sticker_path), "[wave]")
    after = TextContent("world")
    post = Post(Platform("x", "X"), contents=[before, sticker, after])
    translations = {
        id(before): Translation("你好 ", language_code="en", source_language="英文"),
        id(after): Translation("世界", language_code="en", source_language="英文"),
    }
    markups = []
    monkeypatch.setattr(
        blitz_py,
        "render_png",
        lambda markup, **options: (markups.append(markup), b"png")[1],
    )
    rendered = await renderer.render_card(post, translations=translations)
    assert rendered is not None
    markup = "".join(markups)
    assert "【译自英文】" in markup
    assert "【原文】" in markup
    assert markup.index("你好 ") < markup.index('class="inline-sticker"')
    assert markup.index('class="inline-sticker"') < markup.index("世界")
    assert "Hello " in markup and "world" in markup
