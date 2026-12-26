"""Render cards from parsed results."""

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache, wraps
from io import BytesIO
from itertools import chain, groupby
from math import ceil, floor
from pathlib import Path
from time import time
from typing import ClassVar, ParamSpec, TypeVar

import aiofiles
from apilmoji import Apilmoji, EmojiCDNSource
from apilmoji.core import get_font_height
from apilmoji.helper import UNICODE_EMOJI_SET, NodeType, parse_lines
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

try:
    from pillow_heif import register_heif_opener
except ImportError:  # 可选依赖：缺省时 HEIC 配图只跳过卡片插图
    pass
else:
    register_heif_opener()

from astrbot.api import logger

from ..config import PluginConfig
from ..models import (
    GraphicsContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    MediaSource,
    ParseResult,
    PollContent,
    QuoteContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from ..utils.time import format_friendly_time

P = ParamSpec("P")
T = TypeVar("T")

Color = tuple[int, int, int]
PILImage = Image.Image


def suppress_exception[**P, T](
    func: Callable[P, T],
) -> Callable[P, T | None]:
    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"{func.__name__} failed: {e}")
            return None

    return wrapper


def suppress_exception_async[**P, T](
    func: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T | None]]:
    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"{func.__name__} failed: {e}")
            return None

    return wrapper


@dataclass(eq=False, frozen=True, slots=True)
class FontInfo:
    font: ImageFont.FreeTypeFont
    line_height: int
    pixel_size: int

    def __hash__(self) -> int:
        return hash((id(self.font), self.line_height, self.pixel_size))

    @lru_cache(maxsize=400)
    def get_char_width(self, char: str) -> int:
        return int(self.font.getlength(char))

    def get_char_width_fast(self, char: str) -> int:
        if "\u4e00" <= char <= "\u9fff":
            return self.pixel_size
        else:
            return self.get_char_width(char)

    def get_text_width(self, text: str) -> int:
        if not text:
            return 0

        total_width = 0
        for char in text:
            total_width += self.get_char_width_fast(char)
        return total_width


@dataclass(eq=False, frozen=True, slots=True)
class FontSet:
    _FONT_SIZES = (
        ("name", 28),
        ("title", 30),
        ("text", 24),
        ("extra", 24),
        ("comment_author", 22),
        ("comment_meta", 18),
        ("indicator", 60),
    )

    name_font: FontInfo
    title_font: FontInfo
    text_font: FontInfo
    extra_font: FontInfo
    comment_author_font: FontInfo
    comment_meta_font: FontInfo
    indicator_font: FontInfo

    @classmethod
    def new(cls, font_data: bytes):
        font_infos: dict[str, FontInfo] = {}
        for name, size in cls._FONT_SIZES:
            font = ImageFont.truetype(BytesIO(font_data), size)
            font_infos[f"{name}_font"] = FontInfo(
                font=font,
                line_height=get_font_height(font),
                pixel_size=size,
            )
        return FontSet(**font_infos)


@dataclass(eq=False, frozen=True, slots=True)
class SectionData:
    height: int


@dataclass(eq=False, frozen=True, slots=True)
class HeaderSectionData(SectionData):
    avatar: PILImage | None
    name_lines: list[str]
    time_lines: list[str]
    text_height: int


@dataclass(eq=False, frozen=True, slots=True)
class TitleSectionData(SectionData):
    lines: list[str]
    continued: tuple[bool, ...] | None = None
    """Per line: True when it is a soft wrap of the line before it."""


@dataclass(eq=False, frozen=True, slots=True)
class CoverSectionData(SectionData):
    cover_img: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class TextSectionData(SectionData):
    lines: list[str]
    continued: tuple[bool, ...] | None = None
    """Per line: True when it is a soft wrap of the line before it."""


@dataclass(eq=False, frozen=True, slots=True)
class QuoteSectionData(SectionData):
    lines: list[str]


@dataclass(eq=False, frozen=True, slots=True)
class ExtraSectionData(SectionData):
    lines: list[str]


@dataclass(frozen=True, slots=True)
class CommentRow:
    author: str
    body_lines: list[list[tuple[int, str | PILImage]]]
    likes: str
    likes_offset: int
    avatar: PILImage | None
    pictures: list[PILImage]
    details: list[str]
    pinned: bool
    is_reply: bool
    height: int


@dataclass(eq=False, frozen=True, slots=True)
class CommentsSectionData(SectionData):
    rows: list[CommentRow]
    title: str


@dataclass(eq=False, frozen=True, slots=True)
class RepostSectionData(SectionData):
    scaled_image: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class ImageGridSectionData(SectionData):
    images: list[PILImage]
    cols: int
    rows: int
    has_more: bool
    remaining_count: int


@dataclass(eq=False, frozen=True, slots=True)
class GraphicsSectionData(SectionData):
    text_lines: list[str]
    image: PILImage
    alt_text: str | None = None


@dataclass
class RenderContext:
    result: ParseResult
    card_width: int
    content_width: int
    image: PILImage
    draw: ImageDraw.ImageDraw
    not_repost: bool = True
    y_pos: int = 0


class Renderer:
    """Render parsed results as PNG cards.

    Args:
        config: Plugin configuration for temporary files and emoji assets.
        load_media: Resolve a parsed media source to a usable local file.
    """

    CARD_MARGIN = 28
    """卡片外留白，用于容纳阴影。"""

    CARD_RADIUS = 24
    """卡片圆角半径。"""

    CARD_BACKDROP: ClassVar[Color] = (243, 244, 246)
    """卡片外围底色。"""

    PADDING = 25
    AVATAR_SIZE = 80
    AVATAR_TEXT_GAP = 15
    MAX_COVER_WIDTH = 1000
    MAX_COVER_HEIGHT = 800
    DEFAULT_CARD_WIDTH = 800
    MIN_CARD_WIDTH = 400
    SECTION_SPACING = 15
    NAME_TIME_GAP = 5
    AVATAR_UPSCALE_FACTOR = 2

    MIN_COVER_WIDTH = 300
    MIN_COVER_HEIGHT = 200
    MAX_IMAGE_HEIGHT = 800
    IMAGE_3_GRID_SIZE = 300
    IMAGE_2_GRID_SIZE = 400
    IMAGE_GRID_SPACING = 4
    MAX_IMAGES_DISPLAY = 9
    IMAGE_GRID_COLS = 3

    REPOST_PADDING = 12
    REPOST_SCALE = 0.88
    COMMENTS_PADDING = 22
    COMMENTS_ROW_PADDING = 14
    COMMENTS_LINE_GAP = 6
    COMMENT_META_GAP = 14
    COMMENT_PIN_SIZE = 14
    COMMENT_PIN_GAP = 5
    COMMENT_HEART_SIZE = 14
    COMMENT_HEART_GAP = 5
    COMMENT_AVATAR_SIZE = 36
    COMMENT_REPLY_AVATAR_SIZE = 26
    COMMENT_AVATAR_GAP = 12
    COMMENT_REPLY_INDENT = 48
    COMMENT_REPLY_SPACING = 12
    COMMENT_REPLY_LIMIT = 2
    COMMENT_PICTURE_SIZE = 104
    COMMENT_PICTURE_LIMIT = 3
    COMMENT_PICTURE_GAP = 8
    COMMENT_MEDIA_TIMEOUT = 3

    BG_COLOR: ClassVar[Color] = (255, 255, 255)
    TEXT_COLOR: ClassVar[Color] = (51, 51, 51)
    LINK_COLOR: ClassVar[Color] = (29, 155, 240)
    """#标签、@提及、链接的高亮色（取自 Twitter 主色）"""
    HEADER_COLOR: ClassVar[Color] = (0, 122, 255)
    EXTRA_COLOR: ClassVar[Color] = (136, 136, 136)
    REPOST_BG_COLOR: ClassVar[Color] = (247, 247, 247)
    REPOST_BORDER_COLOR: ClassVar[Color] = (230, 230, 230)
    COMMENTS_DIVIDER_COLOR: ClassVar[Color] = (235, 239, 244)
    COMMENTS_AUTHOR_COLOR: ClassVar[Color] = (51, 65, 85)
    COMMENTS_META_COLOR: ClassVar[Color] = (89, 105, 125)
    COMMENT_HEART_COLOR: ClassVar[Color] = (110, 110, 110)

    _EMOJIS = "parser_emojis"

    _HIGHLIGHT_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        # URL：只允许 ASCII 合法字符，避免把紧随链接后的中文或全角标点一并染蓝；
        # 句末常见的英文标点（.,;:!?）如果后面不再跟 URL 字符也应排除在链接外。
        r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*[A-Za-z0-9\-_~/#\[\]@$&*+=%]"
        r"|https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
        # 话题标签：覆盖各平台写法——
        #   #话题 / #话题#（微博、网易云）/ #话题[话题]#（小红书）
        r"|#[^\s#。，、；：！？（）()【】\[\]《》<>\"“”]+(?:\[话题\])?#?"
        # 提及：允许 emoji、_、.、-、' 等，直到遇到空白或标点
        r"|@[^\s@#。，、；：！？（）()【】\[\]《》<>\"“”]+"
    )
    """需要高亮的片段：链接、话题标签、提及"""

    FALLBACK_FONT_PATHS: ClassVar[tuple[Path, ...]] = (
        # 日文字体排在系统通用字体前：主字体缺的日文汉字（如「恥」）用日文字形补齐，
        # 不要直接掉到 Arial Unicode 的细汉字上，和主字体粗黑体不搭。
        Path("C:/Windows/Fonts/YuGothM.ttc"),
        Path("C:/Windows/Fonts/meiryo.ttc"),
        Path("C:/Windows/Fonts/msgothic.ttc"),
        Path("C:/Windows/Fonts/ARIALUNI.TTF"),
        Path("C:/Windows/Fonts/arialuni.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
    )
    """系统回退字体候选（Windows / Linux / macOS），逐个尝试；缺字优先日文字体。"""

    _fallback_chains: ClassVar[
        dict[int, tuple[tuple[ImageFont.FreeTypeFont, dict[int, str]], ...]]
    ] = {}
    """按字号缓存的回退字体链：(字体, cmap) 列表。"""

    _cmap_cache: ClassVar[dict[Path, dict[int, str]]] = {}
    """按路径缓存的字符表，避免每个字号都重新解析字体文件。"""

    def __init__(
        self,
        config: PluginConfig,
        load_media: Callable[[ParseResult, MediaSource], Awaitable[Path | None]],
    ):
        self.cfg = config
        self._load_media = load_media
        self._main_cmap: dict[int, str] = {}
        self.EMOJI_SOURCE = EmojiCDNSource(
            base_url=self.cfg.emoji_cdn,
            style=self.cfg.emoji_style,
            cache_dir=self.cfg.temp_dir / self._EMOJIS,
        )

    def load_resources(self) -> None:
        """Load the bundled fonts and images before rendering any cards."""
        self._load_fonts()
        self._load_video_button()
        self._load_platform_logos()

    def _load_fonts(self) -> None:
        font_path = self.cfg.font_path
        self.fontset = FontSet.new(font_path.read_bytes())
        logger.debug(f"Loaded font {font_path.name}")
        # Glyph map for fallback: a character missing here goes to another font.
        self._main_cmap = self._read_cmap(font_path)

    def _load_video_button(self) -> None:
        with Image.open(self.cfg.video_button_path) as img:
            self.video_button_image = img.convert("RGBA")
        alpha = self.video_button_image.split()[-1]
        alpha = alpha.point(lambda x: int(x * 0.3))
        self.video_button_image.putalpha(alpha)

    def _load_platform_logos(self) -> None:
        self.platform_logos: dict[str, PILImage] = {}
        for p in self.cfg.logo_dir.rglob("*.png"):
            try:
                with Image.open(p) as img:
                    self.platform_logos[p.stem] = img.convert("RGBA")
            except Exception:
                continue

    async def text(
        self,
        ctx: RenderContext,
        xy: tuple[int, int],
        lines: list[str],
        font: FontInfo,
        fill: Color,
        *,
        highlight: bool = False,
        continued: tuple[bool, ...] | None = None,
    ) -> int:
        """Draw text; with ``highlight`` links, #tags and @mentions get the link color.

        ``continued`` marks soft wraps, so a link split by wrapping stays colored on
        every line of the same paragraph.
        """
        groups = None
        if highlight and any(self._HIGHLIGHT_PATTERN.search(line) for line in lines):
            groups = self._color_groups(lines, continued, fill)
        if groups is None and not self._needs_fallback(lines):
            await Apilmoji.text(
                ctx.image,
                xy,
                lines,
                font.font,
                fill=fill,
                line_height=font.line_height,
                source=self.EMOJI_SOURCE,
            )
        else:
            await self._draw_lines(ctx.image, xy, lines, font, fill, groups)
        return font.line_height * len(lines)

    async def _draw_lines(
        self,
        image: PILImage,
        xy: tuple[int, int],
        lines: list[str],
        font: FontInfo,
        fill: Color,
        groups: list[list[Color]] | None = None,
    ) -> None:
        """Draw lines cell by cell.

        A cell is a run with one color and one font, so links keep their color and
        a character missing from the main font goes to the fallback font. Text and
        emoji cells go through Apilmoji; the cursor advance copies the Apilmoji
        rule: text uses the font width and an emoji takes one font size.
        """
        x, y = xy
        for index, line in enumerate(lines):
            colors = (
                groups[index]
                if groups is not None and index < len(groups)
                else [fill] * len(line)
            )
            cursor = x
            for text, target, color in self._font_cells(line, colors, font):
                if target is font.font:
                    await Apilmoji.text(
                        image,
                        (cursor, y),
                        [text],
                        font.font,
                        fill=color,
                        line_height=font.line_height,
                        source=self.EMOJI_SOURCE,
                    )
                    cursor += self._segment_width(text, font)
                else:
                    ImageDraw.Draw(image).text(
                        (cursor, y), text, font=target, fill=color
                    )
                    cursor += int(target.getlength(text))
            y += font.line_height

    def _font_cells(
        self, line: str, colors: list[Color], font: FontInfo
    ) -> list[tuple[str, ImageFont.FreeTypeFont, Color]]:
        """Split one line into (text, font, color) cells.

        Emoji stay on the main font so Apilmoji draws them. A character the main
        font lacks is looked up across the fallback chain (bundled Noto Sans for
        symbols, then system fonts including Japanese ones for CJK); if no font
        has it, it is skipped, because a box glyph is worse than a gap.
        """
        cells: list[tuple[str, ImageFont.FreeTypeFont, Color]] = []
        chain: tuple[tuple[ImageFont.FreeTypeFont, dict[int, str]], ...] | None = None
        offset = 0
        for node in parse_lines([line])[0]:
            content = node.content
            if node.type is NodeType.EMOJI:
                color = colors[offset] if offset < len(colors) else self.TEXT_COLOR
                cells.append((content, font.font, color))
                offset += len(content)
                continue
            for char in content:
                color = colors[offset] if offset < len(colors) else self.TEXT_COLOR
                offset += 1
                target = font.font
                if self._main_cmap and not char.isspace() and not self._has_glyph(char):
                    if chain is None:
                        chain = self._fallback_chain(font.pixel_size)
                    target = self._fallback_for_char(char, chain)
                    if target is None:
                        continue
                if cells and cells[-1][1] is target and cells[-1][2] == color:
                    cells[-1] = (cells[-1][0] + char, target, color)
                else:
                    cells.append((char, target, color))
        return cells

    def _needs_fallback(self, lines: list[str]) -> bool:
        """Tell whether any visible character is missing from the main font."""
        if not self._main_cmap:
            return False
        for line in lines:
            for char in line:
                if char.isspace() or char in UNICODE_EMOJI_SET:
                    continue
                if not self._has_glyph(char):
                    return True
        return False

    def _has_glyph(self, char: str) -> bool:
        return ord(char) in self._main_cmap

    def _fallback_font_for(self, size: int) -> ImageFont.FreeTypeFont | None:
        """Return the first usable fallback font for this size, if any."""
        chain = self._fallback_chain(size)
        return chain[0][0] if chain else None

    def _fallback_chain(
        self, size: int
    ) -> tuple[tuple[ImageFont.FreeTypeFont, dict[int, str]], ...]:
        """Load and cache the fallback chain for this size as (font, cmap) pairs.

        The bundled Noto Sans comes first (old fork rule: covers Latin extension
        and symbols like ᴖ); system fonts follow in ``FALLBACK_FONT_PATHS``
        order. A missing glyph is drawn with the first font in the chain whose
        cmap contains it.
        """
        if size in self._fallback_chains:
            return self._fallback_chains[size]
        bundled = self.cfg.font_path.parent / "NotoSans-Regular.ttf"
        chain: list[tuple[ImageFont.FreeTypeFont, dict[int, str]]] = []
        for path in (bundled, *self.FALLBACK_FONT_PATHS):
            cmap = self._read_cmap(path)
            if not cmap:
                continue
            try:
                font = ImageFont.truetype(str(path), size)
            except Exception:
                continue
            chain.append((font, cmap))
        self._fallback_chains[size] = tuple(chain)
        if not chain:
            logger.debug("No fallback font is available for missing glyphs")
        return self._fallback_chains[size]

    @staticmethod
    def _fallback_for_char(
        char: str,
        chain: tuple[tuple[ImageFont.FreeTypeFont, dict[int, str]], ...],
    ) -> ImageFont.FreeTypeFont | None:
        for font, cmap in chain:
            if ord(char) in cmap:
                return font
        return None

    @classmethod
    def _read_cmap(cls, path: Path) -> dict[int, str]:
        if path in cls._cmap_cache:
            return cls._cmap_cache[path]
        try:
            from fontTools.ttLib import TTFont

            cmap = TTFont(str(path), fontNumber=0).getBestCmap() or {}
        except Exception:
            cmap = {}
        cls._cmap_cache[path] = cmap
        return cmap

    def _color_groups(
        self,
        lines: list[str],
        continued: tuple[bool, ...] | None,
        fill: Color,
    ) -> list[list[Color]]:
        """Color each line, but match links across the soft wraps of one paragraph.

        A hard newline starts a new paragraph, so a link at the end of one line is
        not glued to the body text of the next one.
        """
        paragraphs: list[list[str]] = []
        for index, line in enumerate(lines):
            is_continuation = (
                index > 0
                and continued is not None
                and index < len(continued)
                and continued[index]
            )
            if is_continuation and paragraphs:
                paragraphs[-1].append(line)
            else:
                paragraphs.append([line])

        groups: list[list[Color]] = []
        for paragraph in paragraphs:
            flat = self._highlight_colors("".join(paragraph), fill)
            offset = 0
            for line in paragraph:
                groups.append(flat[offset : offset + len(line)])
                offset += len(line)
        return groups

    @classmethod
    def _highlight_colors(cls, text: str, fill: Color) -> list[Color]:
        """Give every character of one line its color: link color or body color."""
        colors: list[Color] = [fill] * len(text)
        for match in cls._HIGHLIGHT_PATTERN.finditer(text):
            for index in range(match.start(), match.end()):
                colors[index] = cls.LINK_COLOR
        return colors

    @classmethod
    def _highlight_runs(cls, text: str, fill: Color) -> list[tuple[str, Color]]:
        """Split one line into runs of one color each."""
        if not text:
            return []
        colors = cls._highlight_colors(text, fill)
        runs: list[tuple[str, Color]] = []
        start = 0
        for index in range(1, len(text)):
            if colors[index] != colors[start]:
                runs.append((text[start:index], colors[start]))
                start = index
        runs.append((text[start:], colors[start]))
        return runs

    def _continuation_flags(
        self,
        text: str,
        max_width: int,
        font_info: FontInfo,
        *,
        punctuation_overhang: int | None = None,
    ) -> tuple[bool, ...]:
        """Mark which wrapped lines continue the previous line of the same paragraph."""
        flags: list[bool] = []
        for paragraph in text.splitlines():
            if not paragraph:
                flags.append(False)
                continue
            count = len(
                self._wrap_text(
                    paragraph,
                    max_width,
                    font_info,
                    punctuation_overhang=punctuation_overhang,
                )
            )
            flags.append(False)
            flags.extend([True] * (count - 1))
        return tuple(flags)

    @staticmethod
    def _segment_width(text: str, font: FontInfo) -> int:
        """Measure one run the same way Apilmoji advances the cursor."""
        width = 0
        for node in parse_lines([text])[0]:
            if node.type is NodeType.EMOJI:
                width += font.pixel_size
            else:
                width += int(font.font.getlength(node.content))
        return width

    async def _create_card_image(
        self,
        result: ParseResult,
        not_repost: bool = True,
    ) -> PILImage:
        card_width = self.DEFAULT_CARD_WIDTH
        content_width = card_width - 2 * self.PADDING
        sections = await self._calculate_sections(result, content_width)
        card_height = sum(section.height for section in sections)
        card_height += self.PADDING * 2 + self.SECTION_SPACING * (len(sections) - 1)
        bg_color = self.BG_COLOR if not_repost else self.REPOST_BG_COLOR
        image = Image.new(
            "RGB",
            (card_width, card_height),
            bg_color,
        )
        ctx = RenderContext(
            result=result,
            card_width=card_width,
            content_width=content_width,
            image=image,
            draw=ImageDraw.Draw(image),
            not_repost=not_repost,
            y_pos=self.PADDING,
        )
        await self._draw_sections(ctx, sections)
        return image

    @classmethod
    def _apply_card_style(cls, image: PILImage) -> PILImage:
        """给卡片加圆角与柔和投影，保持 fork 版本的观感。"""
        w, h = image.size
        margin, radius = cls.CARD_MARGIN, cls.CARD_RADIUS
        canvas_w, canvas_h = w + margin * 2, h + margin * 2

        canvas = Image.new("RGBA", (canvas_w, canvas_h), (*cls.CARD_BACKDROP, 255))
        shadow = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            [margin, margin + 6, margin + w, margin + h + 6],
            radius=radius,
            fill=(0, 0, 0, 60),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(10))
        canvas = Image.alpha_composite(canvas, shadow)

        card = image.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, w - 1, h - 1], radius=radius, fill=255
        )
        card.putalpha(mask)
        canvas.paste(card, (margin, margin), card)
        return canvas.convert("RGB")

    async def render_card(self, result: ParseResult) -> Path | None:
        """Render a parsed result as a PNG card in the temporary directory.

        Args:
            result: Parsed content to render.

        Returns:
            The path to the PNG card, or None if rendering fails.
        """
        cache = self.cfg.temp_dir / f"card_{uuid.uuid4().hex}.png"
        try:
            img = await self._create_card_image(result)
            buf = BytesIO()
            await asyncio.to_thread(img.save, buf, format="PNG")

            async with aiofiles.open(cache, "wb") as fp:
                await fp.write(buf.getvalue())
            return cache
        except Exception:
            logger.error(
                f"Failed to render card for result={result}",
            )
            return None

    async def render_card_styled(self, result: ParseResult) -> Path | None:
        """Render a card and apply the fork's rounded frame for chat delivery."""
        path = await self.render_card(result)
        if path is None:
            return None
        try:
            with Image.open(path) as image:
                styled = self._apply_card_style(image.convert("RGB"))
            out = path.with_suffix(".jpg")
            await asyncio.to_thread(
                styled.save, out, format="JPEG", quality=88, optimize=True
            )
            return out
        except Exception:
            logger.exception("Failed to apply card style, using the plain card")
            return path

    @suppress_exception
    def _load_and_resize_cover(
        self,
        cover_path: Path | None,
        content_width: int,
    ) -> PILImage | None:
        if not cover_path or not cover_path.exists():
            return None

        with Image.open(cover_path) as original_img:
            if original_img.mode not in ("RGB", "RGBA"):
                cover_img = original_img.convert("RGB")
            else:
                cover_img = original_img
            target_width = content_width
            if cover_img.width != target_width:
                scale_ratio = target_width / cover_img.width
                new_width = target_width
                new_height = int(cover_img.height * scale_ratio)
                if new_height > self.MAX_COVER_HEIGHT:
                    scale_ratio = self.MAX_COVER_HEIGHT / new_height
                    new_height = self.MAX_COVER_HEIGHT
                    new_width = int(new_width * scale_ratio)

                cover_img = cover_img.resize(
                    (new_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            elif cover_img is original_img:
                cover_img = cover_img.copy()

            return cover_img

    @suppress_exception
    def _load_and_process_avatar(
        self, avatar: Path | None, size: int
    ) -> PILImage | None:
        if not avatar or not avatar.exists():
            return None

        with Image.open(avatar) as original_img:
            if original_img.mode != "RGBA":
                avatar_img = original_img.convert("RGBA")
            else:
                avatar_img = original_img
            scale = self.AVATAR_UPSCALE_FACTOR
            temp_size = size * scale
            avatar_img = avatar_img.resize(
                (temp_size, temp_size),
                Image.Resampling.LANCZOS,
            )
            mask = Image.new("L", (temp_size, temp_size), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, temp_size - 1, temp_size - 1), fill=255)
            output_avatar = Image.new(
                "RGBA",
                (temp_size, temp_size),
                (0, 0, 0, 0),
            )
            output_avatar.paste(avatar_img, (0, 0))
            output_avatar.putalpha(mask)
            output_avatar = output_avatar.resize(
                (size, size),
                Image.Resampling.LANCZOS,
            )

            return output_avatar

    async def _calculate_sections(
        self, result: ParseResult, content_width: int
    ) -> list[SectionData]:
        sections: list[SectionData] = []

        header_section = await self._calculate_header_section(result, content_width)
        if header_section is not None:
            sections.append(header_section)

        if result.title:
            title_lines = self._wrap_text(
                result.title,
                content_width,
                self.fontset.title_font,
            )
            title_height = len(title_lines) * self.fontset.title_font.line_height
            sections.append(
                TitleSectionData(
                    height=title_height,
                    lines=title_lines,
                    continued=self._continuation_flags(
                        result.title,
                        content_width,
                        self.fontset.title_font,
                    ),
                )
            )

        # Text comes before media, matching the fork's card order.
        media_sections: list[SectionData] = []
        photos: list[ImageContent] = []
        has_photos = False
        for item in result.contents:
            if isinstance(item, ImageContent):
                photos.append(item)
                has_photos = True
            elif isinstance(item, LivePhotoContent) and item.preview is not None:
                photos.append(item.preview)
                has_photos = True
            elif isinstance(item, VideoContent) and item.cover is not None:
                photos.append(ImageContent(item.cover))
                has_photos |= item.animated
        if has_photos:
            img_grid_section = await self._calculate_image_grid_section(
                result,
                content_width,
                photos,
            )
            if img_grid_section:
                media_sections.append(img_grid_section)
        elif photos and (
            cover_img := self._load_and_resize_cover(
                await self._load_media(result, photos[0]),
                content_width=content_width,
            )
        ):
            media_sections.append(
                CoverSectionData(height=cover_img.height, cover_img=cover_img)
            )
        for graphics_content in result.graphics_contents:
            graphics_section = await self._calculate_graphics_section(
                result, graphics_content, content_width
            )
            if graphics_section:
                media_sections.append(graphics_section)

        if result.text:
            body = [(False, result.text)]
            if any(isinstance(item, QuoteContent) for item in result.contents):
                body = [
                    (
                        quote,
                        "\n".join(
                            line[1:].removeprefix(" ") if quote else line
                            for line in lines
                        ).strip(),
                    )
                    for quote, lines in groupby(
                        result.text.splitlines(),
                        key=lambda line: line == ">" or line.startswith("> "),
                    )
                ]
            for quote, text in body:
                if not text:
                    continue
                limit = content_width - (15 if quote else 0)
                lines = self._wrap_text(text, limit, self.fontset.text_font)
                section_type = QuoteSectionData if quote else TextSectionData
                extra = (
                    {}
                    if quote
                    else {
                        "continued": self._continuation_flags(
                            text, limit, self.fontset.text_font
                        )
                    }
                )
                sections.append(
                    section_type(
                        height=len(lines) * self.fontset.text_font.line_height,
                        lines=lines,
                        **extra,
                    )
                )

        sections.extend(media_sections)

        for item in result.contents:
            if not isinstance(item, (LinkContent, PollContent)):
                continue
            if isinstance(item, LinkContent) and item.preview is not None:
                graphics = GraphicsContent(item.preview, text=item.plain_text)
                if section := await self._calculate_graphics_section(
                    result, graphics, content_width
                ):
                    sections.append(section)
                    continue
            lines = self._wrap_text(
                item.plain_text, content_width, self.fontset.text_font
            )
            sections.append(
                TextSectionData(
                    height=len(lines) * self.fontset.text_font.line_height,
                    lines=lines,
                    continued=self._continuation_flags(
                        item.plain_text, content_width, self.fontset.text_font
                    ),
                )
            )

        if result.extra_info:
            extra_lines = self._wrap_text(
                result.extra_info,
                content_width,
                self.fontset.extra_font,
            )
            extra_height = len(extra_lines) * self.fontset.extra_font.line_height
            sections.append(ExtraSectionData(height=extra_height, lines=extra_lines))

        if result.repost:
            repost_section = await self._calculate_repost_section(result.repost)
            sections.append(repost_section)

        if result.comments:
            sections.append(
                await self._calculate_comments_section(result, content_width)
            )

        return sections

    async def _calculate_comments_section(
        self, result: ParseResult, content_width: int
    ) -> CommentsSectionData:
        @suppress_exception_async
        async def load_media(source: MediaSource) -> Path | None:
            async with asyncio.timeout(self.COMMENT_MEDIA_TIMEOUT):
                return await self._load_media(result, source)

        comments = []
        for comment in result.comments:
            comments.append((comment, False))
            comments.extend(
                (reply, True) for reply in comment.replies[: self.COMMENT_REPLY_LIMIT]
            )
        sources = dict.fromkeys(
            source
            for comment, _ in comments
            for source in chain(
                (comment.avatar,),
                comment.pictures[: self.COMMENT_PICTURE_LIMIT],
                (
                    part.source
                    for part in comment.body
                    if isinstance(part, StickerContent)
                ),
            )
            if source is not None
        )
        loaded = await asyncio.gather(*(load_media(source) for source in sources))
        paths = dict(zip(sources, loaded, strict=True))
        width = (
            content_width
            - 2 * self.COMMENTS_PADDING
            - self.COMMENT_AVATAR_SIZE
            - self.COMMENT_AVATAR_GAP
        )
        fonts = self.fontset
        meta_font = fonts.comment_meta_font.font
        height = 2 * self.COMMENTS_PADDING + fonts.comment_author_font.line_height
        height += (
            self.COMMENTS_ROW_PADDING
            + 2 * (len(result.comments) - 1) * self.COMMENTS_ROW_PADDING
        )
        rows: list[CommentRow] = []
        now = time()
        for comment, is_reply in comments:
            avatar_size = (
                self.COMMENT_REPLY_AVATAR_SIZE if is_reply else self.COMMENT_AVATAR_SIZE
            )
            row_width = width
            if is_reply:
                row_width -= self.COMMENT_REPLY_INDENT - (
                    self.COMMENT_AVATAR_SIZE - avatar_size
                )
                height += self.COMMENT_REPLY_SPACING
            author = self._fit_comment_author(comment.author, row_width)
            pictures = [
                image
                for source in comment.pictures[: self.COMMENT_PICTURE_LIMIT]
                if (image := self._load_comment_image(paths.get(source))) is not None
            ]
            stickers = {
                part: image
                for part in comment.body
                if isinstance(part, StickerContent)
                if (
                    image := self._load_comment_image(
                        paths.get(part.source), sticker=True
                    )
                )
                is not None
            }
            message = comment.text or (
                "[图片]" if comment.pictures and not pictures else ""
            )
            prefix = f"回复 @{comment.reply_to} " if comment.reply_to else ""
            parts = (
                (TextContent(prefix), *comment.body)
                if comment.body
                else (TextContent(f"{prefix}{message}".rstrip()),)
            )
            body = self._layout_comment_body(parts, row_width, stickers)

            labels = ["置顶"] if comment.pinned else []
            if timestamp := format_friendly_time(
                comment.timestamp, self.cfg.timezone, now=now
            ):
                labels.append(timestamp)
            location = re.sub(
                r"^IP\s*属地\s*[:：]\s*",
                "",
                comment.location.strip(),
                flags=re.IGNORECASE,
            )
            if location:
                labels.append(location)
            if comment.author_liked:
                labels.append("UP主赞过")
            if comment.reply_count:
                labels.append(f"{comment.reply_count:,}条回复")
            details_width = row_width
            if comment.pinned:
                details_width -= self.COMMENT_PIN_SIZE + self.COMMENT_PIN_GAP
            details = self._wrap_text(
                " ".join(labels),
                details_width,
                fonts.comment_meta_font,
                punctuation_overhang=0,
            )
            likes = ""
            likes_offset = 0
            if comment.like_count is not None:
                likes = f"{comment.like_count:,}"
                likes_width = (
                    self.COMMENT_HEART_SIZE
                    + self.COMMENT_HEART_GAP
                    + ceil(meta_font.getlength(likes))
                )
                if details:
                    likes_offset = (
                        ceil(meta_font.getlength(details[-1])) + self.COMMENT_META_GAP
                    )
                if not details or likes_offset + likes_width > details_width:
                    details.append("")
                    likes_offset = 0
            text_height = fonts.comment_author_font.line_height
            for block_height in (
                len(body) * fonts.text_font.line_height,
                self.COMMENT_PICTURE_SIZE if pictures else 0,
                len(details) * fonts.comment_meta_font.line_height,
            ):
                if block_height:
                    text_height += self.COMMENTS_LINE_GAP + block_height
            row_height = max(text_height, avatar_size)
            rows.append(
                CommentRow(
                    author,
                    body,
                    likes,
                    likes_offset,
                    self._load_and_process_avatar(
                        paths.get(comment.avatar), avatar_size
                    )
                    if comment.avatar is not None
                    else None,
                    pictures,
                    details,
                    comment.pinned,
                    is_reply,
                    row_height,
                )
            )
            height += row_height

        title = (
            f"评论 {result.comment_count:,}"
            if result.comment_count is not None
            else "评论"
        )
        return CommentsSectionData(height=height, rows=rows, title=title)

    @suppress_exception
    def _load_comment_image(
        self, path: Path | None, *, sticker: bool = False
    ) -> PILImage | None:
        if path is None:
            return None
        with Image.open(path) as image:
            if sticker:
                size = self.fontset.text_font.pixel_size
                return ImageOps.contain(
                    image.convert("RGBA"),
                    (size, size),
                    Image.Resampling.LANCZOS,
                )
            return ImageOps.fit(
                image.convert("RGBA"),
                (self.COMMENT_PICTURE_SIZE, self.COMMENT_PICTURE_SIZE),
                Image.Resampling.LANCZOS,
            )

    def _layout_comment_body(
        self,
        body: tuple[TextContent | StickerContent, ...],
        width: int,
        stickers: dict[StickerContent, PILImage],
    ) -> list[list[tuple[int, str | PILImage]]]:
        font = self.fontset.text_font
        if not stickers:
            text = "".join(
                part.text if isinstance(part, TextContent) else part.fallback_text
                for part in body
            )
            return [
                [(0, line)]
                for line in self._wrap_text(
                    text, width, font, punctuation_overhang=self.COMMENTS_PADDING - 4
                )
            ]

        paragraphs: list[list[tuple[str | PILImage, int]]] = [[]]
        for part in body:
            if (
                isinstance(part, StickerContent)
                and (image := stickers.get(part)) is not None
            ):
                paragraphs[-1].append((image, font.pixel_size))
                continue
            text = part.text if isinstance(part, TextContent) else part.fallback_text
            for index, segment in enumerate(text.split("\n")):
                if index:
                    paragraphs.append([])
                for node in parse_lines([segment])[0]:
                    if node.type is NodeType.EMOJI:
                        paragraphs[-1].append((node.content, font.pixel_size))
                    else:
                        paragraphs[-1].extend(
                            (char, ceil(font.font.getlength(char)))
                            for char in node.content
                        )
        lines: list[list[tuple[int, str | PILImage]]] = []
        for tokens in paragraphs:
            line: list[tuple[int, str | PILImage]] = []
            x = 0
            for token, advance in tokens:
                if x and x + advance > width:
                    lines.append(line)
                    line = []
                    x = 0
                if (
                    isinstance(token, str)
                    and line
                    and isinstance(previous := line[-1][1], str)
                ):
                    line[-1] = (line[-1][0], previous + token)
                else:
                    line.append((x, token))
                x += advance
            lines.append(line)
        return lines

    def _fit_comment_author(self, author: str, width: int) -> str:
        author = " ".join(author.split())
        font_info = self.fontset.comment_author_font
        font = font_info.font
        nodes = parse_lines([author])[0]
        # Match Apilmoji's width for emoji and keep their sequences intact.
        full_width = ceil(
            sum(
                font_info.pixel_size
                if node.type is NodeType.EMOJI
                else font.getlength(node.content)
                for node in nodes
            )
        )
        if full_width <= width:
            return author

        remaining = width - font.getlength("…")
        if remaining < 0:
            return ""
        pieces: list[tuple[str, float]] = []
        for node in nodes:
            if node.type is NodeType.EMOJI:
                pieces.append((node.content, font_info.pixel_size))
            else:
                pieces.extend((char, font.getlength(char)) for char in node.content)
        visible: list[str] = []
        for piece, advance in pieces:
            if advance > remaining:
                break
            visible.append(piece)
            remaining -= advance
        return "".join(visible).rstrip() + "…"

    @suppress_exception_async
    async def _calculate_graphics_section(
        self, result: ParseResult, graphics_content: GraphicsContent, content_width: int
    ) -> GraphicsSectionData | None:
        img_path = await self._load_media(result, graphics_content)
        if img_path is None:
            return None
        with Image.open(img_path) as original_img:
            if original_img.width > content_width:
                ratio = content_width / original_img.width
                new_height = int(original_img.height * ratio)
                image = original_img.resize(
                    (content_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            else:
                image = original_img.copy()

            text_lines = []
            if graphics_content.text:
                text_lines = self._wrap_text(
                    graphics_content.text,
                    content_width,
                    self.fontset.text_font,
                )

            text_height = (
                len(text_lines) * self.fontset.text_font.line_height
                if text_lines
                else 0
            )
            alt_height = (
                self.fontset.extra_font.line_height if graphics_content.alt else 0
            )
            total_height = text_height + image.height + alt_height
            if text_lines:
                total_height += self.SECTION_SPACING
            if graphics_content.alt:
                total_height += self.SECTION_SPACING

            return GraphicsSectionData(
                height=total_height,
                text_lines=text_lines,
                image=image,
                alt_text=graphics_content.alt,
            )

    async def _calculate_header_section(
        self,
        result: ParseResult,
        content_width: int,
    ) -> HeaderSectionData | None:
        if result.author is None:
            return None
        avatar = result.author.avatar
        avatar_img = self._load_and_process_avatar(
            await self._load_media(result, avatar) if avatar is not None else None,
            self.AVATAR_SIZE,
        )
        text_area_width = content_width - (self.AVATAR_SIZE + self.AVATAR_TEXT_GAP)
        name_lines = self._wrap_text(
            result.author.name,
            text_area_width,
            self.fontset.name_font,
        )

        time_text = result.formatted_datetime()
        time_lines = self._wrap_text(
            time_text,
            text_area_width,
            self.fontset.extra_font,
        )

        text_height = len(name_lines) * self.fontset.name_font.line_height
        if time_lines:
            text_height += (
                self.NAME_TIME_GAP
                + len(time_lines) * self.fontset.extra_font.line_height
            )
        header_height = max(self.AVATAR_SIZE, text_height)

        return HeaderSectionData(
            height=header_height,
            avatar=avatar_img,
            name_lines=name_lines,
            time_lines=time_lines,
            text_height=text_height,
        )

    async def _calculate_repost_section(self, repost: ParseResult) -> RepostSectionData:
        repost_image = await self._create_card_image(repost, False)
        scaled_width = int(repost_image.width * self.REPOST_SCALE)
        scaled_height = int(repost_image.height * self.REPOST_SCALE)
        repost_image_scaled = repost_image.resize(
            (scaled_width, scaled_height),
            Image.Resampling.LANCZOS,
        )

        return RepostSectionData(
            height=scaled_height + self.REPOST_PADDING * 2,
            scaled_image=repost_image_scaled,
        )

    async def _calculate_image_grid_section(
        self, result: ParseResult, content_width: int, photos: list[ImageContent]
    ) -> ImageGridSectionData | None:
        img_contents = photos[: self.MAX_IMAGES_DISPLAY]
        remaining_count = len(photos) - len(img_contents)

        processed_images = []
        img_count = len(img_contents)

        for img_content in img_contents:
            img_path = await self._load_media(result, img_content)
            if img_path is None:
                continue
            img = await self._load_and_process_grid_image(
                img_path, content_width, img_count
            )
            if img is not None:
                processed_images.append(img)

        if not processed_images:
            return None

        image_count = len(processed_images)

        if image_count == 1:
            cols, rows = 1, 1
        elif image_count in (2, 4):
            cols, rows = 2, (image_count + 1) // 2
        else:
            cols = self.IMAGE_GRID_COLS
            rows = (image_count + cols - 1) // cols

        max_img_height = max(img.height for img in processed_images)
        if len(processed_images) == 1:
            grid_height = max_img_height
        else:
            grid_height = self.IMAGE_GRID_SPACING + rows * (
                max_img_height + self.IMAGE_GRID_SPACING
            )

        return ImageGridSectionData(
            height=grid_height,
            images=processed_images,
            cols=cols,
            rows=rows,
            has_more=remaining_count > 0,
            remaining_count=remaining_count,
        )

    @suppress_exception_async
    async def _load_and_process_grid_image(
        self,
        img_path: Path,
        content_width: int,
        img_count: int,
    ) -> PILImage | None:
        if not img_path.exists():
            return None

        with Image.open(img_path) as original_img:
            img = original_img

            if img_count >= 2:
                img = self._crop_to_square(img)

            if img_count == 1:
                max_width = content_width
                max_height = min(self.MAX_IMAGE_HEIGHT, content_width)
                if img.width > max_width or img.height > max_height:
                    ratio = min(max_width / img.width, max_height / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    img = img.copy()
            else:
                if img_count in (2, 4):
                    num_gaps = 3
                    max_size = (content_width - self.IMAGE_GRID_SPACING * num_gaps) // 2
                    max_size = min(max_size, self.IMAGE_2_GRID_SIZE)
                else:
                    num_gaps = self.IMAGE_GRID_COLS + 1
                    max_size = (
                        content_width - self.IMAGE_GRID_SPACING * num_gaps
                    ) // self.IMAGE_GRID_COLS
                    max_size = min(max_size, self.IMAGE_3_GRID_SIZE)

                if img.width > max_size or img.height > max_size:
                    ratio = min(max_size / img.width, max_size / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    img = img.copy()

            return img

    def _crop_to_square(self, img: PILImage) -> PILImage:
        width, height = img.size

        if width == height:
            return img

        if width > height:
            left = (width - height) // 2
            right = left + height
            return img.crop((left, 0, right, height))
        else:
            top = (height - width) // 2
            bottom = top + width
            return img.crop((0, top, width, bottom))

    async def _draw_sections(
        self, ctx: RenderContext, sections: list[SectionData]
    ) -> None:
        for section in sections:
            match section:
                case HeaderSectionData() as header:
                    await self._draw_header(ctx, header)
                case TitleSectionData() as title:
                    await self._draw_title(ctx, title.lines, title.continued)
                case CoverSectionData() as cover:
                    self._draw_cover(ctx, cover.cover_img)
                case TextSectionData() as text:
                    await self._draw_text(ctx, text.lines, text.continued)
                case QuoteSectionData() as quote:
                    ctx.draw.line(
                        (
                            self.PADDING,
                            ctx.y_pos,
                            self.PADDING,
                            ctx.y_pos + quote.height,
                        ),
                        fill=self.EXTRA_COLOR,
                        width=3,
                    )
                    ctx.y_pos += await self.text(
                        ctx,
                        (self.PADDING + 15, ctx.y_pos),
                        quote.lines,
                        self.fontset.text_font,
                        fill=self.TEXT_COLOR,
                    )
                    ctx.y_pos += self.SECTION_SPACING
                case GraphicsSectionData() as graphics:
                    await self._draw_graphics(ctx, graphics)
                case ExtraSectionData() as extra:
                    await self._draw_extra(ctx, extra.lines)
                case CommentsSectionData() as comments:
                    await self._draw_comments(ctx, comments)
                case RepostSectionData() as repost:
                    self._draw_repost(ctx, repost)
                case ImageGridSectionData() as image_grid:
                    self._draw_image_grid(ctx, image_grid)

    def _create_avatar_placeholder(self, size: int) -> PILImage:
        placeholder_bg_color = (230, 230, 230, 255)
        placeholder_fg_color = (200, 200, 200, 255)
        head_ratio = 0.35
        head_radius_ratio = 1 / 6
        shoulder_y_ratio = 0.55
        shoulder_width_ratio = 0.55
        shoulder_height_ratio = 0.6

        placeholder = Image.new(
            "RGBA",
            (size, size),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(placeholder)

        draw.ellipse(
            (0, 0, size - 1, size - 1),
            fill=placeholder_bg_color,
        )

        center_x = size // 2

        head_radius = int(size * head_radius_ratio)
        head_y = int(size * head_ratio)
        draw.ellipse(
            (
                center_x - head_radius,
                head_y - head_radius,
                center_x + head_radius,
                head_y + head_radius,
            ),
            fill=placeholder_fg_color,
        )

        shoulder_y = int(size * shoulder_y_ratio)
        shoulder_width = int(size * shoulder_width_ratio)
        shoulder_height = int(size * shoulder_height_ratio)
        draw.ellipse(
            (
                center_x - shoulder_width // 2,
                shoulder_y,
                center_x + shoulder_width // 2,
                shoulder_y + shoulder_height,
            ),
            fill=placeholder_fg_color,
        )

        mask = Image.new("L", (size, size), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.ellipse((0, 0, size - 1, size - 1), fill=255)

        placeholder.putalpha(mask)
        return placeholder

    async def _draw_header(
        self, ctx: RenderContext, section: HeaderSectionData
    ) -> None:
        x_pos = self.PADDING

        avatar = section.avatar or self._create_avatar_placeholder(self.AVATAR_SIZE)
        ctx.image.paste(avatar, (x_pos, ctx.y_pos), avatar)

        text_x = self.PADDING + self.AVATAR_SIZE + self.AVATAR_TEXT_GAP

        avatar_center = ctx.y_pos + self.AVATAR_SIZE // 2
        text_start_y = avatar_center - section.text_height // 2
        text_y = text_start_y

        text_y += await self.text(
            ctx,
            (text_x, text_y),
            section.name_lines,
            self.fontset.name_font,
            fill=self.HEADER_COLOR,
        )

        if section.time_lines:
            text_y += self.NAME_TIME_GAP
            text_y += await self.text(
                ctx,
                (text_x, text_y),
                section.time_lines,
                self.fontset.extra_font,
                fill=self.EXTRA_COLOR,
            )

        if ctx.not_repost:
            platform_name = ctx.result.platform.name
            if platform_name in self.platform_logos:
                logo_img = self.platform_logos[platform_name]
                logo_x = ctx.image.width - self.PADDING - logo_img.width
                logo_y = ctx.y_pos + (self.AVATAR_SIZE - logo_img.height) // 2
                ctx.image.paste(logo_img, (logo_x, logo_y), logo_img)

        ctx.y_pos += section.height + self.SECTION_SPACING

    async def _draw_title(
        self,
        ctx: RenderContext,
        lines: list[str],
        continued: tuple[bool, ...] | None = None,
    ) -> None:
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.title_font,
            self.TEXT_COLOR,
            highlight=True,
            continued=continued,
        )

        ctx.y_pos += self.SECTION_SPACING

    def _draw_cover(self, ctx: RenderContext, cover_img: PILImage) -> None:
        x_pos = self.PADDING
        ctx.image.paste(cover_img, (x_pos, ctx.y_pos))

        button_size = 128
        button_x = x_pos + (cover_img.width - button_size) // 2
        button_y = ctx.y_pos + (cover_img.height - button_size) // 2
        ctx.image.paste(
            self.video_button_image,
            (button_x, button_y),
            self.video_button_image,
        )

        ctx.y_pos += cover_img.height + self.SECTION_SPACING

    async def _draw_text(
        self,
        ctx: RenderContext,
        lines: list[str],
        continued: tuple[bool, ...] | None = None,
    ) -> None:
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.text_font,
            fill=self.TEXT_COLOR,
            highlight=True,
            continued=continued,
        )
        ctx.y_pos += self.SECTION_SPACING

    async def _draw_graphics(
        self, ctx: RenderContext, section: GraphicsSectionData
    ) -> None:
        if section.text_lines:
            ctx.y_pos += await self.text(
                ctx,
                (self.PADDING, ctx.y_pos),
                section.text_lines,
                self.fontset.text_font,
                fill=self.TEXT_COLOR,
                highlight=True,
            )
            ctx.y_pos += self.SECTION_SPACING

        x_pos = self.PADDING + (ctx.content_width - section.image.width) // 2
        ctx.image.paste(section.image, (x_pos, ctx.y_pos))
        ctx.y_pos += section.image.height

        if section.alt_text:
            ctx.y_pos += self.SECTION_SPACING
            extra_font_info = self.fontset.extra_font
            text_width = extra_font_info.get_text_width(section.alt_text)
            text_x = self.PADDING + (ctx.content_width - text_width) // 2
            ctx.y_pos += await self.text(
                ctx,
                (text_x, ctx.y_pos),
                [section.alt_text],
                self.fontset.extra_font,
                fill=self.EXTRA_COLOR,
            )

        ctx.y_pos += self.SECTION_SPACING

    async def _draw_extra(self, ctx: RenderContext, lines: list[str]) -> None:
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.extra_font,
            fill=self.EXTRA_COLOR,
        )
        ctx.y_pos += self.SECTION_SPACING

    async def _draw_comments(
        self, ctx: RenderContext, section: CommentsSectionData
    ) -> None:
        left = self.PADDING
        right = left + ctx.content_width - 1
        bottom = ctx.y_pos + section.height
        ctx.draw.line(
            (left, ctx.y_pos, right, ctx.y_pos),
            fill=self.COMMENTS_DIVIDER_COLOR,
        )

        x = left + self.COMMENTS_PADDING
        y = ctx.y_pos + self.COMMENTS_PADDING
        fonts = self.fontset
        y += await self.text(
            ctx, (x, y), [section.title], fonts.comment_author_font, self.TEXT_COLOR
        )
        y += self.COMMENTS_ROW_PADDING
        meta_font = fonts.comment_meta_font.font
        ascent, _ = meta_font.getmetrics()
        _, number_top, _, number_bottom = meta_font.getbbox("0", anchor="ls")

        heart = Image.new("L", (32, 32))
        icon = ImageDraw.Draw(heart)
        icon.ellipse((2, 3, 17, 20), fill=255)
        icon.ellipse((14, 3, 29, 20), fill=255)
        icon.polygon(((3, 15), (28, 15), (16, 29)), fill=255)
        heart = ImageChops.subtract(heart, heart.filter(ImageFilter.MinFilter(5)))
        heart = heart.resize(
            (self.COMMENT_HEART_SIZE, self.COMMENT_HEART_SIZE), Image.Resampling.LANCZOS
        )
        heart_y_offset = ascent + floor((number_top + number_bottom - heart.height) / 2)

        pin = Image.new("L", (32, 32))
        pin_draw = ImageDraw.Draw(pin)
        pin_draw.line(
            (
                (19, 3),
                (29, 13),
                (26, 16),
                (23, 13),
                (18, 18),
                (18, 22),
                (16, 24),
                (8, 16),
                (10, 14),
                (14, 14),
                (19, 9),
                (16, 6),
                (19, 3),
            ),
            fill=255,
            width=3,
            joint="curve",
        )
        pin_draw.line(((12, 20), (4, 28)), fill=255, width=3)
        pin = pin.resize(
            (self.COMMENT_PIN_SIZE, self.COMMENT_PIN_SIZE), Image.Resampling.LANCZOS
        )
        pin_y_offset = ascent + floor((number_top + number_bottom - pin.height) / 2)

        placeholder = self._create_avatar_placeholder(self.COMMENT_AVATAR_SIZE)
        reply_placeholder = self._create_avatar_placeholder(
            self.COMMENT_REPLY_AVATAR_SIZE
        )
        for index, row in enumerate(section.rows):
            avatar_x = x + self.COMMENT_REPLY_INDENT if row.is_reply else x
            avatar_size = (
                self.COMMENT_REPLY_AVATAR_SIZE
                if row.is_reply
                else self.COMMENT_AVATAR_SIZE
            )
            text_x = avatar_x + avatar_size + self.COMMENT_AVATAR_GAP
            if row.is_reply:
                y += self.COMMENT_REPLY_SPACING
            elif index:
                y += self.COMMENTS_ROW_PADDING
                ctx.draw.line(
                    (text_x, y, right - self.COMMENTS_PADDING, y),
                    fill=self.COMMENTS_DIVIDER_COLOR,
                )
                y += self.COMMENTS_ROW_PADDING
            row_top = y
            avatar = row.avatar or (reply_placeholder if row.is_reply else placeholder)
            ctx.image.paste(avatar, (avatar_x, row_top), avatar)
            await self.text(
                ctx,
                (text_x, y),
                [row.author],
                fonts.comment_author_font,
                self.COMMENTS_AUTHOR_COLOR,
            )
            body_y = row_top + fonts.comment_author_font.line_height
            if row.body_lines:
                body_y += self.COMMENTS_LINE_GAP
                for line in row.body_lines:
                    for offset, content in line:
                        if isinstance(content, str):
                            await self.text(
                                ctx,
                                (text_x + offset, body_y),
                                [content],
                                fonts.text_font,
                                self.TEXT_COLOR,
                            )
                        else:
                            image_x = (
                                text_x
                                + offset
                                + (fonts.text_font.pixel_size - content.width) // 2
                            )
                            image_y = (
                                body_y
                                + (fonts.text_font.line_height - content.height) // 2
                            )
                            ctx.image.paste(content, (image_x, image_y), content)
                    body_y += fonts.text_font.line_height
            if row.pictures:
                body_y += self.COMMENTS_LINE_GAP
                for picture_index, picture in enumerate(row.pictures):
                    picture_x = text_x + picture_index * (
                        self.COMMENT_PICTURE_SIZE + self.COMMENT_PICTURE_GAP
                    )
                    ctx.image.paste(picture, (picture_x, body_y), picture)
                body_y += self.COMMENT_PICTURE_SIZE
            if row.details:
                footer_y = body_y + self.COMMENTS_LINE_GAP
                footer_x = text_x
                if row.pinned:
                    ctx.image.paste(
                        self.COMMENTS_META_COLOR,
                        (footer_x, footer_y + pin_y_offset),
                        pin,
                    )
                    footer_x += self.COMMENT_PIN_SIZE + self.COMMENT_PIN_GAP
                await self.text(
                    ctx,
                    (footer_x, footer_y),
                    row.details,
                    fonts.comment_meta_font,
                    self.COMMENTS_META_COLOR,
                )
                if row.likes:
                    likes_y = (
                        footer_y
                        + (len(row.details) - 1) * fonts.comment_meta_font.line_height
                    )
                    heart_x = footer_x + row.likes_offset
                    ctx.image.paste(
                        self.COMMENT_HEART_COLOR,
                        (heart_x, likes_y + heart_y_offset),
                        heart,
                    )
                    ctx.draw.text(
                        (
                            heart_x + self.COMMENT_HEART_SIZE + self.COMMENT_HEART_GAP,
                            likes_y + ascent,
                        ),
                        row.likes,
                        font=meta_font,
                        fill=self.COMMENTS_META_COLOR,
                        anchor="ls",
                    )
            y = row_top + row.height
        ctx.y_pos = bottom + self.SECTION_SPACING

    def _draw_repost(self, ctx: RenderContext, section: RepostSectionData) -> None:
        repost_image = section.scaled_image

        repost_x = self.PADDING
        repost_y = ctx.y_pos
        repost_width = ctx.content_width
        repost_height = section.height

        self._draw_rounded_rectangle(
            ctx.image,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BG_COLOR,
            radius=self.CARD_RADIUS,
        )

        self._draw_rounded_rectangle_border(
            ctx.draw,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BORDER_COLOR,
            radius=self.CARD_RADIUS,
            width=1,
        )

        card_x = repost_x + (repost_width - repost_image.width) // 2
        card_y = repost_y + self.REPOST_PADDING

        ctx.image.paste(repost_image, (card_x, card_y))

        ctx.y_pos += repost_height + self.SECTION_SPACING

    def _draw_image_grid(
        self, ctx: RenderContext, section: ImageGridSectionData
    ) -> None:
        images = section.images
        cols = section.cols
        rows = section.rows
        has_more = section.has_more
        remaining_count = section.remaining_count

        if not images:
            return

        available_width = ctx.content_width
        img_spacing = self.IMAGE_GRID_SPACING

        if len(images) == 1:
            max_img_size = available_width
        else:
            num_gaps = cols + 1
            calculated_size = (available_width - img_spacing * num_gaps) // cols
            max_img_size = (
                self.IMAGE_2_GRID_SIZE if cols == 2 else self.IMAGE_3_GRID_SIZE
            )
            max_img_size = min(calculated_size, max_img_size)

        current_y = ctx.y_pos

        for row in range(rows):
            row_start = row * cols
            row_end = min(row_start + cols, len(images))
            row_images = images[row_start:row_end]

            max_height = max(img.height for img in row_images)

            for i, img in enumerate(row_images):
                img_x = self.PADDING + img_spacing + i * (max_img_size + img_spacing)

                img_y = current_y + img_spacing

                y_offset = (max_height - img.height) // 2
                ctx.image.paste(img, (img_x, img_y + y_offset))

                if (
                    has_more
                    and row == rows - 1
                    and i == len(row_images) - 1
                    and len(images) == self.MAX_IMAGES_DISPLAY
                ):
                    self._draw_more_indicator(
                        ctx.image,
                        img_x,
                        img_y,
                        max_img_size,
                        max_height,
                        remaining_count,
                    )

            current_y += img_spacing + max_height

        ctx.y_pos = current_y + img_spacing + self.SECTION_SPACING

    def _draw_more_indicator(
        self,
        image: PILImage,
        img_x: int,
        img_y: int,
        img_width: int,
        img_height: int,
        count: int,
    ):
        draw = ImageDraw.Draw(image)

        overlay = Image.new("RGBA", (img_width, img_height), (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        overlay_draw.rectangle(
            (0, 0, img_width - 1, img_height - 1), fill=(0, 0, 0, 100)
        )

        image.paste(overlay, (img_x, img_y), overlay)

        text = f"+{count}"
        font_info = self.fontset.indicator_font
        text_width = font_info.get_text_width(text)
        text_x = img_x + (img_width - text_width) // 2
        text_y = img_y + (img_height - font_info.line_height) // 2

        draw.text((text_x, text_y), text, fill=(255, 255, 255), font=font_info.font)

    def _draw_rounded_rectangle(
        self,
        image: PILImage,
        bbox: tuple[int, int, int, int],
        fill_color: Color,
        radius: int = 8,
    ):
        x1, y1, x2, y2 = bbox
        draw = ImageDraw.Draw(image)

        draw.rectangle((x1 + radius, y1, x2 - radius, y2), fill=fill_color)
        draw.rectangle((x1, y1 + radius, x2, y2 - radius), fill=fill_color)

        draw.pieslice(
            (x1, y1, x1 + 2 * radius, y1 + 2 * radius), 180, 270, fill=fill_color
        )
        draw.pieslice(
            (x2 - 2 * radius, y1, x2, y1 + 2 * radius), 270, 360, fill=fill_color
        )
        draw.pieslice(
            (x1, y2 - 2 * radius, x1 + 2 * radius, y2), 90, 180, fill=fill_color
        )
        draw.pieslice(
            (x2 - 2 * radius, y2 - 2 * radius, x2, y2), 0, 90, fill=fill_color
        )

    def _draw_rounded_rectangle_border(
        self,
        draw: ImageDraw.ImageDraw,
        bbox: tuple[int, int, int, int],
        border_color: Color,
        radius: int = 8,
        width: int = 1,
    ):
        x1, y1, x2, y2 = bbox

        draw.rectangle((x1 + radius, y1, x2 - radius, y1 + width), fill=border_color)
        draw.rectangle((x1 + radius, y2 - width, x2 - radius, y2), fill=border_color)
        draw.rectangle((x1, y1 + radius, x1 + width, y2 - radius), fill=border_color)
        draw.rectangle((x2 - width, y1 + radius, x2, y2 - radius), fill=border_color)

        draw.arc(
            (x1, y1, x1 + 2 * radius, y1 + 2 * radius),
            180,
            270,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x2 - 2 * radius, y1, x2, y1 + 2 * radius),
            270,
            360,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x1, y2 - 2 * radius, x1 + 2 * radius, y2),
            90,
            180,
            fill=border_color,
            width=width,
        )
        draw.arc(
            (x2 - 2 * radius, y2 - 2 * radius, x2, y2),
            0,
            90,
            fill=border_color,
            width=width,
        )

    def _wrap_text(
        self,
        text: str | None,
        max_width: int,
        font_info: FontInfo,
        *,
        punctuation_overhang: int | None = None,
    ) -> list[str]:
        if not text:
            return []

        lines: list[str] = []
        paragraphs = text.splitlines()

        def is_punctuation(char: str) -> bool:
            return char in (
                "\uff0c\u3002\uff01\uff1f\uff1b\uff1a\u3001\uff09\u3011\u300b"
                "\u3009\u300d\u300f\u3015\u3017\u3019\u301b\u2026\u2014\u00b7"
                ",.;:!?)]}"
            )

        for paragraph in paragraphs:
            if not paragraph:
                lines.append("")
                continue

            current_line = ""
            current_line_width = 0
            remaining_text = paragraph

            while remaining_text:
                next_char = remaining_text[0]
                char_width = font_info.get_char_width_fast(next_char)
                if not current_line:
                    current_line = next_char
                    current_line_width = char_width
                    remaining_text = remaining_text[1:]
                    continue

                test_width = current_line_width + char_width
                if is_punctuation(next_char) and (
                    punctuation_overhang is None
                    or test_width <= max_width + punctuation_overhang
                ):
                    current_line += next_char
                    current_line_width = test_width
                    remaining_text = remaining_text[1:]
                    continue

                if test_width <= max_width:
                    current_line += next_char
                    current_line_width = test_width
                    remaining_text = remaining_text[1:]
                else:
                    lines.append(current_line)
                    current_line = next_char
                    current_line_width = char_width
                    remaining_text = remaining_text[1:]

            if current_line:
                lines.append(current_line)

        return lines
