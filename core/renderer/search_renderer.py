"""Render search candidates with the video search plugin's card layout."""

import asyncio
import html
import re
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger

from ..config import PluginConfig
from ..models import ImageContent, SearchResult


@dataclass(frozen=True, slots=True)
class SearchCardTheme:
    """Visual settings for a search candidate card and its result grid."""

    card_width: int = 300
    card_height: int = 250
    thumbnail_height: int = 168
    margin: int = 16
    cards_per_row: int = 3
    font_size: int = 16
    corner_radius: int = 10
    background_color: str = "#f5f5f5"
    card_color: str = "#ffffff"
    placeholder_color: str = "#e5e5e5"
    thumbnail_background: str = "#000000"
    title_color: str = "#000000"
    subtitle_color: str = "#666666"
    overlay_text_color: str = "#ffffff"
    gradient_height: int = 40
    gradient_max_alpha: int = 180
    jpeg_quality: int = 70
    title_limit: int = 36
    title_line_length: int = 18
    title_left: int = 8
    title_top_gap: int = 8
    author_top_gap: int = 60
    play_count_left: int = 8
    overlay_bottom_gap: int = 20
    duration_right_gap: int = 60
    index_right_gap: int = 30
    index_bottom_gap: int = 20


class SearchCandidateRenderer:
    """Render numbered search results as thumbnail cards."""

    MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024

    def __init__(
        self, config: PluginConfig, theme: SearchCardTheme | None = None
    ) -> None:
        self.cfg = config
        self.theme = theme or SearchCardTheme(cards_per_row=config.search.cards_per_row)
        self._font: ImageFont.FreeTypeFont | None = None

    async def render(
        self,
        results: list[SearchResult],
        *,
        thumbnail_loader: Callable[[SearchResult], ImageContent | None],
    ) -> bytes:
        """Render candidates using the same card measurements and fields as the command plugin.

        Args:
            results: Search results in their displayed and selectable order.
            thumbnail_loader: Creates parser-managed thumbnail media components.

        Returns:
            A JPEG containing the numbered thumbnail cards.
        """
        if not results:
            raise ValueError("Search results are empty")

        covers: dict[int, Image.Image] = {}
        thumbnail_results = [
            (index, result) for index, result in enumerate(results) if result.thumbnail
        ]
        if thumbnail_results:
            semaphore = asyncio.Semaphore(8)

            async def load_cover(index: int, result: SearchResult) -> None:
                try:
                    async with semaphore:
                        media = thumbnail_loader(result)
                        if media is None:
                            return
                        path = await media.get_path()
                        if path.stat().st_size > self.MAX_THUMBNAIL_BYTES:
                            raise ValueError("Thumbnail exceeds the size limit")
                        with Image.open(path) as image:
                            covers[index] = image.convert("RGB")
                except Exception as exc:
                    logger.debug("Failed to load search thumbnail: %s", exc)

            await asyncio.gather(
                *(load_cover(index, result) for index, result in thumbnail_results)
            )

        if self._font is None:
            self._font = ImageFont.truetype(
                str(self.cfg.font_path), self.theme.font_size
            )

        theme = self.theme
        rows: list[Image.Image] = []
        for offset in range(0, len(results), theme.cards_per_row):
            row_results = results[offset : offset + theme.cards_per_row]
            row = Image.new(
                "RGBA",
                (
                    theme.cards_per_row * theme.card_width
                    + (theme.cards_per_row + 1) * theme.margin,
                    theme.card_height + 2 * theme.margin,
                ),
                theme.background_color,
            )
            for column, result in enumerate(row_results):
                card = self._draw_card(
                    result, offset + column + 1, covers.get(offset + column)
                )
                x = theme.margin + column * (theme.card_width + theme.margin)
                row.paste(card, (x, theme.margin), card)
            rows.append(row)

        canvas = Image.new(
            "RGBA",
            (rows[0].width, sum(row.height for row in rows)),
            theme.background_color,
        )
        y_offset = 0
        for row in rows:
            canvas.paste(row, (0, y_offset), row)
            y_offset += row.height

        final_image = Image.new("RGB", canvas.size, theme.background_color)
        final_image.paste(canvas, mask=canvas.getchannel("A"))
        buffer = BytesIO()
        final_image.save(buffer, format="JPEG", quality=theme.jpeg_quality)
        return buffer.getvalue()

    def _draw_card(
        self, result: SearchResult, index: int, cover: Image.Image | None
    ) -> Image.Image:
        theme = self.theme
        font = self._font
        assert font is not None
        card = Image.new(
            "RGBA", (theme.card_width, theme.card_height), theme.card_color
        )
        raw_cover = cover or Image.new(
            "RGB", (theme.card_width, theme.thumbnail_height), theme.placeholder_color
        )
        thumbnail = self._fit_thumbnail(
            raw_cover,
            theme.card_width,
            theme.thumbnail_height,
            theme.thumbnail_background,
        )
        card.paste(thumbnail, (0, 0))

        alpha = Image.new("L", (theme.card_width, theme.gradient_height), 0)
        gradient_draw = ImageDraw.Draw(alpha)
        for y in range(theme.gradient_height):
            value = int(theme.gradient_max_alpha * (y / theme.gradient_height))
            gradient_draw.line([(0, y), (theme.card_width, y)], fill=value)
        overlay = Image.new("RGBA", (theme.card_width, theme.gradient_height), "black")
        overlay.putalpha(alpha)
        card.paste(
            overlay,
            (0, theme.thumbnail_height - theme.gradient_height),
            overlay,
        )

        draw = ImageDraw.Draw(card)
        draw.text(
            (theme.play_count_left, theme.thumbnail_height - theme.overlay_bottom_gap),
            self._format_count(result.play_count),
            font=font,
            fill=theme.overlay_text_color,
        )
        draw.text(
            (
                theme.card_width - theme.duration_right_gap,
                theme.thumbnail_height - theme.overlay_bottom_gap,
            ),
            result.duration or "0:00",
            font=font,
            fill=theme.overlay_text_color,
        )
        title = html.unescape(re.sub(r"<[^>]*>", "", result.title))
        title = (
            title[: theme.title_line_length]
            + "\n"
            + title[theme.title_line_length : theme.title_limit]
            + "..."
            if len(title) > theme.title_limit
            else title[: theme.title_line_length]
            + "\n"
            + title[theme.title_line_length :]
        )
        draw.text(
            (theme.title_left, theme.thumbnail_height + theme.title_top_gap),
            title,
            font=font,
            fill=theme.title_color,
        )
        draw.text(
            (theme.title_left, theme.thumbnail_height + theme.author_top_gap),
            result.author.strip() or "-",
            font=font,
            fill=theme.subtitle_color,
        )
        draw.text(
            (
                theme.card_width - theme.index_right_gap,
                theme.card_height - theme.index_bottom_gap,
            ),
            str(index),
            font=font,
            fill=theme.subtitle_color,
        )

        mask = Image.new("L", card.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, theme.card_width, theme.card_height),
            radius=theme.corner_radius,
            fill=255,
        )
        card.putalpha(mask)
        return card

    @staticmethod
    def _fit_thumbnail(
        image: Image.Image,
        width: int,
        height: int,
        background: str,
    ) -> Image.Image:
        thumbnail = image.convert("RGB").copy()
        thumbnail.thumbnail((width, height), Image.Resampling.LANCZOS)
        fitted = Image.new("RGB", (width, height), background)
        x = (width - thumbnail.width) // 2
        y = (height - thumbnail.height) // 2
        fitted.paste(thumbnail, (x, y))
        return fitted

    @staticmethod
    def _format_count(count: int) -> str:
        if count >= 10000:
            return f"{count / 10000:.1f}" + chr(0x4E07)
        if count >= 1000:
            return f"{count / 1000:.1f}k"
        return str(count)
