"""Test candidate image rendering for parser search results."""

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MediaSource,
    SearchResult,
)
from data.plugins.astrbot_plugin_parser.core.search_renderer import (
    SearchCandidateRenderer,
    SearchCardTheme,
)


@pytest.mark.asyncio
async def test_render_places_all_candidates_in_numbered_grid(
    make_parser_config,
):
    config = make_parser_config("bilibili")
    config.font_path = (
        Path(__file__).resolve().parents[1] / "resources" / "HYSongYunLangHeiW-1.ttf"
    )
    renderer = SearchCandidateRenderer(config)
    results = [
        SearchResult(
            platform="bilibili",
            item_id=f"BV1xx411c7m{index}",
            title=f"Video {index}",
            url=f"https://www.bilibili.com/video/BV1xx411c7m{index}",
            subtitle="Creator / 3:21 / 12000 plays",
            author="Creator",
            duration="3:21",
            play_count=12000,
        )
        for index in range(4)
    ]

    image_bytes = await renderer.render(results, thumbnail_loader=lambda result: None)

    with Image.open(BytesIO(image_bytes)) as image:
        assert image.format == "JPEG"
        assert image.size == (964, 564)


@pytest.mark.asyncio
async def test_thumbnail_is_loaded_through_parser_media_component(
    make_parser_config, monkeypatch, tmp_path
):
    config = make_parser_config("bilibili")
    config.font_path = (
        Path(__file__).resolve().parents[1] / "resources" / "HYSongYunLangHeiW-1.ttf"
    )
    renderer = SearchCandidateRenderer(config)
    thumbnail = Image.new("RGB", (24, 16), "#ed4637")
    image_buffer = BytesIO()
    thumbnail.save(image_buffer, format="PNG")
    image_bytes = image_buffer.getvalue()
    fitted_images = []
    fit_thumbnail = renderer._fit_thumbnail

    def track_thumbnail(image, width, height, background):
        fitted_images.append(image.copy())
        return fit_thumbnail(image, width, height, background)

    monkeypatch.setattr(renderer, "_fit_thumbnail", track_thumbnail)
    result = SearchResult(
        platform="bilibili",
        item_id="BV1xx411c7mD",
        title="Example",
        url="https://www.bilibili.com/video/BV1xx411c7mD",
        thumbnail="https://i.example/cover.png",
    )

    downloaded = False

    async def load_thumbnail() -> Path:
        nonlocal downloaded
        downloaded = True
        path = tmp_path / "cover.png"
        path.write_bytes(image_bytes)
        return path

    def thumbnail_loader(search_result):
        assert search_result == result
        return ImageContent(
            MediaSource.from_url(search_result.thumbnail, load_thumbnail)
        )

    await renderer.render([result], thumbnail_loader=thumbnail_loader)

    assert fitted_images[0].getpixel((0, 0)) == (237, 70, 55)
    assert downloaded


def test_search_card_theme_can_override_layout():
    theme = SearchCardTheme(card_width=360, cards_per_row=4, title_color="#123456")

    assert theme.card_width == 360
    assert theme.cards_per_row == 4
    assert theme.title_color == "#123456"


def test_candidate_renderer_uses_search_config_columns(make_parser_config):
    config = make_parser_config("bilibili")
    config.search.cards_per_row = 4

    renderer = SearchCandidateRenderer(config)

    assert renderer.theme.cards_per_row == 4
