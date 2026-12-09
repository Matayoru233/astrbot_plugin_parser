import asyncio
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache, wraps
from io import BytesIO
from pathlib import Path
from typing import ClassVar, ParamSpec, TypeVar

import aiofiles
import aiohttp
from apilmoji.core import get_font_height, get_font_size
from apilmoji.helper import NodeType, contains_emoji, parse_lines
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from fontTools.ttLib import TTFont as FontToolsTTFont
except ImportError:  # fonttools 未安装时降级，只影响字形回退，不影响渲染
    FontToolsTTFont = None

from astrbot.api import logger

from .config import PluginConfig
from .models import GraphicsContent, MediaSource, ParseResult

# 定义类型变量
P = ParamSpec("P")
T = TypeVar("T")

Color = tuple[int, int, int]
PILImage = Image.Image


def suppress_exception(
    func: Callable[P, T],
) -> Callable[P, T | None]:
    """装饰器：捕获所有异常并返回 None"""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"函数 {func.__name__} 执行失败: {e}")
            return None

    return wrapper


def suppress_exception_async(
    func: Callable[P, Awaitable[T]],
) -> Callable[P, Awaitable[T | None]]:
    """装饰器：捕获所有异常并返回 None"""

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            logger.debug(f"函数 {func.__name__} 执行失败: {e}")
            return None

    return wrapper


@dataclass(eq=False, frozen=True, slots=True)
class FontInfo:
    """字体信息数据类"""

    font: ImageFont.FreeTypeFont
    line_height: int
    cjk_width: int

    def __hash__(self) -> int:
        """实现哈希方法以支持 @lru_cache"""
        return hash((id(self.font), self.line_height, self.cjk_width))

    @lru_cache(maxsize=400)
    def get_char_width(self, char: str) -> int:
        """获取字符宽度，使用缓存优化"""
        # bbox = self.font.getbbox(char)
        # width = int(bbox[2] - bbox[0])
        # return width
        return int(self.font.getlength(char))

    def get_char_width_fast(self, char: str) -> int:
        """快速获取单个字符宽度"""
        if "\u4e00" <= char <= "\u9fff":
            return self.cjk_width
        else:
            return self.get_char_width(char)

    def get_text_width(self, text: str) -> int:
        """计算文本宽度，使用预计算的字符宽度优化性能

        Args:
            text: 要计算宽度的文本

        Returns:
            文本宽度（像素）
        """
        if not text:
            return 0

        total_width = 0
        for char in text:
            total_width += self.get_char_width_fast(char)
        return total_width


@dataclass(eq=False, frozen=True, slots=True)
class FontSet:
    """字体集数据类"""

    _FONT_SIZES = (
        ("name", 28),
        ("title", 30),
        ("text", 24),
        ("extra", 24),
        ("indicator", 60),
    )
    """字体大小"""

    name_font: FontInfo
    title_font: FontInfo
    text_font: FontInfo
    extra_font: FontInfo
    indicator_font: FontInfo

    @classmethod
    def new(cls, font_data: bytes):
        font_infos: dict[str, FontInfo] = {}
        for name, size in cls._FONT_SIZES:
            font = ImageFont.truetype(BytesIO(font_data), size)
            font_infos[f"{name}_font"] = FontInfo(
                font=font,
                line_height=get_font_height(font),
                cjk_width=size,
            )
        return FontSet(**font_infos)


@dataclass(eq=False, frozen=True, slots=True)
class SectionData:
    """基础部分数据类"""

    height: int


@dataclass(frozen=True, slots=True)
class TextLine:
    """折行后的单行文本，记录是否由段落内软折行产生。"""

    content: str
    wrapped_from_prev: bool = False


@dataclass(eq=False, frozen=True, slots=True)
class HeaderSectionData(SectionData):
    """Header 部分数据"""

    avatar: PILImage | None
    name_lines: list[TextLine]
    time_lines: list[TextLine]
    text_height: int


@dataclass(eq=False, frozen=True, slots=True)
class TitleSectionData(SectionData):
    """标题部分数据"""

    lines: list[TextLine]


@dataclass(eq=False, frozen=True, slots=True)
class CoverSectionData(SectionData):
    """封面部分数据"""

    cover_img: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class TextSectionData(SectionData):
    """文本部分数据"""

    lines: list[TextLine]


@dataclass(eq=False, frozen=True, slots=True)
class ExtraSectionData(SectionData):
    """额外信息部分数据"""

    lines: list[TextLine]


@dataclass(eq=False, frozen=True, slots=True)
class RepostSectionData(SectionData):
    """转发部分数据"""

    scaled_image: PILImage


@dataclass(eq=False, frozen=True, slots=True)
class ImageGridSectionData(SectionData):
    """图片网格部分数据"""

    images: list[PILImage]
    cols: int
    rows: int
    has_more: bool
    remaining_count: int


@dataclass(eq=False, frozen=True, slots=True)
class GraphicsSectionData(SectionData):
    """图文内容部分数据"""

    text_lines: list[TextLine]
    image: PILImage
    alt_text: str | None = None


@dataclass
class RenderContext:
    """渲染上下文，存储渲染过程中的状态信息"""

    result: ParseResult
    """解析结果"""
    card_width: int
    """卡片宽度"""
    content_width: int
    """内容宽度"""
    image: PILImage
    """当前图像"""
    draw: ImageDraw.ImageDraw
    """绘图对象"""
    not_repost: bool = True
    """是否为非转发内容"""
    y_pos: int = 0
    """当前绘制位置（绘制阶段使用）"""


class Renderer:
    """统一的渲染器，将解析结果转换为消息"""

    # 卡片配置常量
    PADDING = 25
    """内边距"""
    AVATAR_SIZE = 80
    """头像大小"""
    AVATAR_TEXT_GAP = 15
    """头像和文字之间的间距"""
    MAX_COVER_WIDTH = 1000
    """封面最大宽度"""
    MAX_COVER_HEIGHT = 800
    """封面最大高度"""
    DEFAULT_CARD_WIDTH = 800
    """默认卡片宽度"""
    MIN_CARD_WIDTH = 400
    """最小卡片宽度"""
    SECTION_SPACING = 15
    """部分间距"""
    NAME_TIME_GAP = 5
    """名称和时间之间的间距"""
    AVATAR_UPSCALE_FACTOR = 2
    """头像圆形框超采样倍数"""

    # 图片处理配置
    MIN_COVER_WIDTH = 300
    """最小封面宽度"""
    MIN_COVER_HEIGHT = 200
    """最小封面高度"""
    MAX_IMAGE_HEIGHT = 800
    """图片最大高度限制"""
    MAX_CARD_HEIGHT = 20000
    """卡片最大高度：超过后 JPEG 尺寸和 RGBA 画布内存都会失控"""
    MAX_CARD_PIXELS = 16_000_000
    """卡片最大像素数：约 800x20000，限制圆角/阴影阶段的峰值内存"""
    IMAGE_3_GRID_SIZE = 300
    """图片3列网格最大尺寸"""
    IMAGE_2_GRID_SIZE = 400
    """图片2列网格最大尺寸"""
    IMAGE_GRID_SPACING = 4
    """图片网格间距"""
    MAX_IMAGES_DISPLAY = 9
    """最大显示图片数量"""
    IMAGE_GRID_COLS = 3
    """图片网格列数"""

    # 转发内容配置
    REPOST_PADDING = 12
    """转发内容内边距"""
    REPOST_SCALE = 0.88
    """转发缩放比例"""

    # 颜色配置
    BG_COLOR: ClassVar[Color] = (255, 255, 255)
    """背景色"""
    TEXT_COLOR: ClassVar[Color] = (51, 51, 51)
    LINK_COLOR: ClassVar[Color] = (29, 155, 240)
    """#标签、@提及、链接的高亮色（取自 Twitter 主色）"""

    _HIGHLIGHT_PATTERN: ClassVar[re.Pattern[str]] = re.compile(
        # URL：只允许 ASCII 合法 URL 字符，避免把紧随链接后的中文或全角标点一并染蓝；
        # 句末常见的英文标点（.,;:!?）如果后面不再跟 URL 字符也应排除在链接外。
        r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*[A-Za-z0-9\-_~/#\[\]@$&*+=%]"
        r"|https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
        # 话题标签：覆盖各平台写法——
        #   #话题 / #话题#（微博、网易云）/ #话题[话题]#（小红书）
        # 允许常见符号（+ & / . - ' ’ 等，如 #Poppin'Party），直到遇到空白或句末标点；
        # 末尾闭合 #（如果有）一并包含。
        r"|#[^\s#。，、；：！？（）()【】\[\]《》<>\"“”]+(?:\[话题\])?#?"
        # 提及：覆盖各平台昵称（允许 emoji、_、.、-、' 等，直到遇到空白或标点）。
        r"|@[^\s@#。，、；：！？（）()【】\[\]《》<>\"“”]+"
    )
    """需要高亮的片段：链接、话题标签、提及"""
    """文本色"""
    HEADER_COLOR: ClassVar[Color] = (0, 122, 255)
    """标题色"""
    EXTRA_COLOR: ClassVar[Color] = (136, 136, 136)
    """额外信息色"""
    REPOST_BG_COLOR: ClassVar[Color] = (247, 247, 247)
    """转发背景色"""
    REPOST_BORDER_COLOR: ClassVar[Color] = (230, 230, 230)
    """转发边框色"""

    # 资源名称
    _EMOJIS = "emojis"
    _RESOURCES = "resources"
    _LOGOS = "logos"
    EMOJI_TIMEOUT = 6.0
    """单张 emoji 的单次下载超时；失败后不阻塞整张卡片"""
    EMOJI_FAILURE_TTL = 3600
    """失败标记有效期，避免同一批 emoji 每张卡片都重复等超时"""
    _BUTTON_FILENAME = "media_button.png"
    _FONT_FILENAME = "HYSongYunLangHeiW-1.ttf"

    """回退字体：主字体缺字形时使用（如 ✧ ₊ ∘ 等装饰符号）"""

    _fallback_fonts: ClassVar[dict[int, ImageFont.FreeTypeFont]] = {}
    _fallback_cmap: ClassVar[dict[int, str]] = {}
    """按字号缓存回退字体"""

    _main_cmap: ClassVar[dict] = {}
    """主字体的字符表，用于判断是否需要回退"""

    # 路径配置
    RESOURCES_DIR: ClassVar[Path] = Path(__file__).parent / _RESOURCES
    """资源目录"""
    LOGOS_DIR: ClassVar[Path] = RESOURCES_DIR / _LOGOS
    """各平台LOGO目录"""
    DEFAULT_FONT_PATH: ClassVar[Path] = RESOURCES_DIR / _FONT_FILENAME
    """默认字体路径"""
    DEFAULT_VIDEO_BUTTON_PATH: ClassVar[Path] = RESOURCES_DIR / _BUTTON_FILENAME

    # 回退字体链：先插件自带的 Noto Sans（覆盖 ᴖ 等音标扩展字符），
    # 再退到系统字体（覆盖更杂的符号）。
    SYMBOL_FONT_PATH: ClassVar[Path] = RESOURCES_DIR / "NotoSans-Regular.ttf"
    FALLBACK_FONT_PATHS: ClassVar[tuple[Path, ...]] = (
        Path("C:/Windows/Fonts/ARIALUNI.TTF"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
    )
    """系统回退字体候选：Windows / Linux(Docker) / macOS，逐个尝试，都不可用则放弃回退"""

    resources_ready: ClassVar[bool] = False
    """卡片渲染资源是否就绪；字体缺失时降级为「不渲染卡片」，不影响解析与发送"""

    def __init__(self, config: PluginConfig, load_media=None):
        self.cfg = config
        # service 传入统一的媒体加载回调；渲染器必须走这条路径，
        # 才能复用大小上限、并发限制、超时和插件卸载时的取消。
        self._load_media = load_media
        # 本次卡片是否有配图加载失败。发送器据此决定卡外是否补发配文。
        self.card_media_failed = False

    async def _resolve_media(
        self, result: ParseResult, source: MediaSource | None
    ) -> Path | None:
        """Resolve one media source for a card without failing the whole card."""
        if source is None:
            return None
        try:
            if self._load_media is not None:
                return await self._load_media(result, source)
            return await source.get_path()
        except Exception as exc:
            logger.debug(f"卡片媒体加载失败，跳过该项: {exc}")
            return None

    @staticmethod
    def _cover_source(result: ParseResult) -> MediaSource | None:
        """Match ParseResult.cover_path but return the source for shared loading."""
        for content in result.video_contents:
            if content.cover is not None:
                return content.cover
        images = result.img_contents
        return images[0] if images else None

    @classmethod
    def load_resources(cls):
        """加载卡片渲染资源。

        字体与视频按钮缺失时（打包漏带资源、路径不对）直接抛异常会让插件整体
        初始化失败，这里降级为「不渲染卡片」：解析、下载、发送照常工作。
        """
        try:
            cls._load_fonts()
            cls._load_video_button()
        except Exception as exc:
            cls.resources_ready = False
            logger.error(f"卡片渲染资源加载失败，将跳过卡片渲染: {exc!r}")
            return
        cls._load_platform_logos()
        cls.resources_ready = True

    @classmethod
    def _load_fonts(cls):
        """预加载自定义字体"""

        font_path = cls.DEFAULT_FONT_PATH
        # 创建 FontSet 对象
        cls.fontset = FontSet.new(font_path.read_bytes())
        logger.debug(f"加载字体「{font_path.name}」成功")

        # 读取主字体的字符表，绘制时据此决定是否切换到回退字体
        try:
            cls._main_cmap = FontToolsTTFont(
                str(font_path), fontNumber=0
            ).getBestCmap() or {}
        except Exception as exc:
            cls._main_cmap = {}
            logger.warning(f"读取主字体字符表失败，将不做字形回退: {exc}")

    @classmethod
    def _has_glyph(cls, char: str) -> bool:
        """主字体是否包含该字符的字形"""
        if not cls._main_cmap:
            return True
        return ord(char) in cls._main_cmap

    @classmethod
    def _fallback_font_for(cls, size: int) -> ImageFont.FreeTypeFont | None:
        """获取指定字号的回退字体（懒加载 + 缓存）。

        优先使用插件自带的 Noto Sans（覆盖 ᴖ 这类音标扩展字符），
        加载失败时退回系统 Arial Unicode。
        """
        if size in cls._fallback_fonts:
            return cls._fallback_fonts[size]
        for path in (cls.SYMBOL_FONT_PATH, *cls.FALLBACK_FONT_PATHS):
            try:
                font = ImageFont.truetype(str(path), size)
                cls._fallback_fonts[size] = font
                cls._fallback_cmap = cls._read_cmap(path)
                return font
            except Exception:
                continue
        logger.warning("加载回退字体失败（Noto Sans 与 Arial Unicode 均不可用）")
        return None

    @staticmethod
    def _read_cmap(path: Path) -> dict[int, str]:
        try:
            from fontTools.ttLib import TTFont as _TTFont

            return _TTFont(str(path), fontNumber=0).getBestCmap() or {}
        except Exception:
            return {}

    @classmethod
    def _fallback_has_glyph(cls, char: str) -> bool:
        """回退字体是否含该字符（主字体缺字形时才查询）"""
        cmap = cls._fallback_cmap
        return bool(cmap) and ord(char) in cmap

    @classmethod
    def _load_video_button(cls):
        """预加载视频按钮"""
        with Image.open(cls.DEFAULT_VIDEO_BUTTON_PATH) as img:
            cls.video_button_image: PILImage = img.convert("RGBA")

        # 设置透明度为 30%
        alpha = cls.video_button_image.split()[-1]  # 获取 alpha 通道
        alpha = alpha.point(lambda x: int(x * 0.3))  # 将透明度设置为 30%
        cls.video_button_image.putalpha(alpha)

    @classmethod
    def _load_platform_logos(cls) -> None:
        cls.platform_logos = {}
        for p in cls.LOGOS_DIR.rglob("*.png"):
            try:
                with Image.open(p) as img:
                    cls.platform_logos[p.stem] = img.convert("RGBA")
            except Exception:
                continue

    async def text(
        self,
        ctx: RenderContext,
        xy: tuple[int, int],
        lines: list[TextLine] | list[str],
        font: FontInfo,
        fill: Color,
        *,
        highlight: bool = True,
    ) -> int:
        """绘制文本；主字体缺字形时逐字符切换到回退字体"""
        await self._draw_text_with_fallback(
            ctx.image, xy, lines, font, fill, highlight=highlight
        )
        return font.line_height * len(lines)

    @classmethod
    def _draw_mixed_line(
        cls,
        draw: ImageDraw.ImageDraw,
        x: int,
        y: int,
        text: str,
        main_font: ImageFont.FreeTypeFont,
        fallback: ImageFont.FreeTypeFont | None,
        fill: Color,
        colors: list[Color] | None = None,
    ) -> int:
        """分段绘制一行：按「字形覆盖」和「颜色」切分，连续同段合并成一次 draw。

        - 主字体缺字形时切换到回退字体
        - colors 为每个字符的颜色；不传则按 #标签 / @提及 / 链接自动高亮
        """
        if colors is None:
            colors = cls._highlight_colors(text, fill)

        cur = x
        buf = ""
        buf_font = main_font
        buf_color = colors[0] if colors else fill

        for i, ch in enumerate(text):
            if cls._has_glyph(ch):
                font = main_font
            elif fallback is not None and cls._fallback_has_glyph(ch):
                font = fallback
            elif ch.isspace():
                font = main_font
            else:
                # 两个字体都没有该字符的字形，直接跳过不画，
                # 否则 Pillow 会画出方块（豆腐块）。
                # 不推进 cur，避免残留空白导致缩进。
                continue
            color = colors[i]
            if font is not buf_font or color != buf_color:
                if buf:
                    draw.text((cur, y), buf, font=buf_font, fill=buf_color)
                    cur += int(buf_font.getlength(buf))
                buf, buf_font, buf_color = ch, font, color
            else:
                buf += ch

        if buf:
            draw.text((cur, y), buf, font=buf_font, fill=buf_color)
            cur += int(buf_font.getlength(buf))
        return cur

    @classmethod
    def _highlight_colors(cls, text: str, fill: Color) -> list[Color]:
        """为整段原始文本的每个字符分配颜色（折行前计算，不受折行/emoji 拆分影响）。"""
        colors: list[Color] = [fill] * len(text)
        for match in cls._HIGHLIGHT_PATTERN.finditer(text):
            for i in range(match.start(), match.end()):
                colors[i] = cls.LINK_COLOR
        return colors

    @classmethod
    def _build_line_colors(
        cls,
        lines: list[TextLine] | list[str],
        fill: Color,
        highlight: bool,
    ) -> list[list[Color]]:
        """按原始段落边界拼接软折行片段计算高亮，再按每行长度切回对应颜色表。

        硬换行（原始文本中的 ``\\n``）会作为分隔保留，只有同一段内因宽度不足
        产生的软折行（``wrapped_from_prev=True``）才会拼回同一段参与匹配，
        避免把硬换行上一行末尾的链接/标签与下一行正文粘连染蓝。
        """
        normalized: list[TextLine] = [
            line if isinstance(line, TextLine) else TextLine(line)
            for line in lines
        ]
        if not highlight or not normalized:
            return [[fill] * len(line.content) for line in normalized]

        paragraphs: list[list[str]] = []
        for line in normalized:
            if line.wrapped_from_prev and paragraphs:
                paragraphs[-1].append(line.content)
            else:
                paragraphs.append([line.content])

        result: list[list[Color]] = []
        for para_lines in paragraphs:
            joined = "".join(para_lines)
            flat_colors = cls._highlight_colors(joined, fill)
            offset = 0
            for content in para_lines:
                end = offset + len(content)
                result.append(flat_colors[offset:end])
                offset = end
        return result

    # 不可见控制字符：字体里没有字形，直接绘制会变成方块
    _INVISIBLE_CHARS = str.maketrans(
        {
            "\u200b": None,  # 零宽空格
            "\u200c": None,  # 零宽非连接符
            "\u200d": None,  # 零宽连接符
            "\u2060": None,  # 词连接符
            "\ufeff": None,  # BOM / 零宽不换行空格
            "\u00ad": None,  # 软连字符
            "\u00a0": " ",   # 不换行空格 → 普通空格
            "\u3000": " ",   # 全角空格 → 普通空格
            "\t": " ",       # 制表符：字体无字形，会画成方块
            "\r": None,      # 回车
            "\v": None,      # 垂直制表
            "\f": None,      # 换页
            "\x00": None,    # 空字节
        }
    )

    @classmethod
    def _strip_invisible(cls, text: str) -> str:
        """移除不可见字符，避免渲染成方块"""
        return text.translate(cls._INVISIBLE_CHARS)

    async def _draw_text_with_fallback(
        self,
        image: PILImage,
        xy: tuple[int, int],
        lines: list[TextLine] | list[str] | str,
        font_info: FontInfo,
        fill: Color,
        *,
        highlight: bool = True,
    ) -> None:
        x, y = xy
        draw = ImageDraw.Draw(image)
        line_height = font_info.line_height
        main_font = font_info.font
        size = getattr(main_font, "size", 24) or 24
        fallback = self._fallback_font_for(int(size))

        if isinstance(lines, str):
            raw_lines = [TextLine(line) for line in lines.splitlines()]
        else:
            raw_lines = [
                line if isinstance(line, TextLine) else TextLine(line)
                for line in lines
            ]
        text_lines = [
            TextLine(self._strip_invisible(line.content), line.wrapped_from_prev)
            for line in raw_lines
        ]
        plain_lines = [line.content for line in text_lines]

        line_colors_list = self._build_line_colors(text_lines, fill, highlight)

        if not contains_emoji(plain_lines) or fallback is None:
            for line_text, colors in zip(plain_lines, line_colors_list):
                self._draw_mixed_line(
                    draw, x, y, line_text, main_font, fallback, fill, colors
                )
                y += line_height
            return

        # 含 emoji：emoji 走 CDN 贴图，普通文本按字形覆盖情况绘制；
        # 颜色表已在折行前基于原始段落算好，按 node 字符长度同步切片即可。
        nodes_lst = parse_lines(plain_lines)
        emj_set = {
            node.content
            for nodes in nodes_lst
            for node in nodes
            if node.type is NodeType.EMOJI
        }
        font_size = int(get_font_size(main_font))
        emj_map = await self._fetch_emoji_images(emj_set, font_size)
        y_diff = int((line_height - font_size) / 2)

        for nodes, line_colors in zip(nodes_lst, line_colors_list):
            cur = x
            pos = 0
            for node in nodes:
                node_len = len(node.content)
                node_colors = line_colors[pos : pos + node_len]
                pos += node_len
                if node.type is NodeType.EMOJI:
                    if emj_img := emj_map.get(node.content):
                        image.paste(emj_img, (cur + 1, y + y_diff), emj_img)
                    else:
                        char = node.content[0]
                        font = main_font if self._has_glyph(char) else fallback
                        draw.text((cur, y), char, font=font, fill=fill)
                    cur += font_size
                else:
                    cur = self._draw_mixed_line(
                        draw, cur, y, node.content, main_font, fallback, fill, node_colors
                    )
            y += line_height

    def _emoji_cache_dir(self, style: str) -> Path:
        """emoji 运行时缓存目录：新下载的图标写这里。

        插件自带的 emoji 位于 RESOURCES_DIR（随插件分发，可能只读），
        运行时新下载的一律写进 cache_dir，避免污染源码目录或触发 PermissionError。
        """
        return self.cfg.temp_dir / self._EMOJIS / style

    async def _fetch_emoji_images(
        self, emojis: set[str], size: int
    ) -> dict[str, PILImage]:
        """下载并缩放 emoji 图标。

        不使用 apilmoji 自带的 EmojiCDNSource：它内部用 httpx 创建客户端，
        不接受代理参数，而 emoji CDN 在国内需要代理才能访问。
        """
        if not emojis:
            return {}

        style = (self.cfg.emoji_style or "facebook").lower()
        bundled_dir = self.RESOURCES_DIR / self._EMOJIS / style
        cache_dir = self._emoji_cache_dir(style)
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        # 复用同一个 ClientSession，避免并发下载时每个 emoji 各建一个连接池
        async with aiohttp.ClientSession() as session:
            async def load_one(emoji: str) -> tuple[str, PILImage | None]:
                # 先查插件自带目录，再查运行时缓存
                for base in (bundled_dir, cache_dir):
                    candidate = base / f"{emoji}.png"
                    if candidate.exists():
                        return emoji, self._resize_emoji(candidate, size=size)

                path = cache_dir / f"{emoji}.png"
                failed_marker = cache_dir / f"{emoji}.missing"
                if failed_marker.exists():
                    try:
                        age = time.time() - failed_marker.stat().st_mtime
                    except OSError:
                        age = self.EMOJI_FAILURE_TTL + 1
                    if age < self.EMOJI_FAILURE_TTL:
                        return emoji, None

                url = f"{self.cfg.emoji_cdn}/{emoji}?style={style}"
                # emoji CDN 在国内可能很慢；单张最多等 2 次 6 秒，
                # 失败后写短期标记，下一张卡片不再为同一个 emoji 反复等超时。
                for attempt in range(2):
                    try:
                        async with session.get(
                            url,
                            proxy=self.cfg.network.proxy or None,
                            timeout=aiohttp.ClientTimeout(total=self.EMOJI_TIMEOUT),
                        ) as resp:
                            if resp.status != 200:
                                logger.debug(
                                    f"emoji 下载失败 {emoji}: HTTP {resp.status}"
                                )
                                if attempt == 0:
                                    continue
                                with suppress(OSError):
                                    failed_marker.touch()
                                return emoji, None
                            path.write_bytes(await resp.read())
                            with suppress(OSError):
                                failed_marker.unlink(missing_ok=True)
                            break
                    except Exception as exc:
                        logger.debug(f"emoji 下载异常 {emoji}: {exc!r}")
                        if attempt == 0:
                            await asyncio.sleep(0.3)
                            continue
                        with suppress(OSError):
                            failed_marker.touch()
                        return emoji, None
                return emoji, self._resize_emoji(path, size=size)

            results = await asyncio.gather(*(load_one(e) for e in emojis))
        return {emoji: img for emoji, img in results if img is not None}

    @staticmethod
    def _resize_emoji(path: Path, *, size: int) -> PILImage | None:
        """把下载到本地的 emoji 文件缩放成字体大小（与 apilmoji 行为一致）"""
        try:
            with Image.open(path).convert("RGBA") as emoji_img:
                emoji_size = int(size) - 2
                aspect_ratio = emoji_img.height / emoji_img.width
                return emoji_img.resize(
                    (emoji_size, int(emoji_size * aspect_ratio)),
                    Image.Resampling.LANCZOS,
                )
        except Exception:
            path.unlink(missing_ok=True)
            return None

    async def _create_card_image(
        self,
        result: ParseResult,
        not_repost: bool = True,
    ) -> PILImage:
        """创建卡片图片（用于递归调用）

        Args:
            result: 解析结果
            not_repost: 是否为非转发内容，转发内容为 False

        Returns:
            PIL Image 对象
        """
        # 计算必要参数
        card_width = self.DEFAULT_CARD_WIDTH
        content_width = card_width - 2 * self.PADDING

        # 计算各部分内容的高度
        sections = await self._calculate_sections(result, content_width)

        # 计算总高度
        card_height = sum(section.height for section in sections)
        card_height += self.PADDING * 2 + self.SECTION_SPACING * (len(sections) - 1)

        # 先限制尺寸再创建画布，避免超长卡片在圆角/阴影阶段同时持有
        # 多张同尺寸 RGBA 画布，内存峰值达到 GB 级。
        if (
            card_height > self.MAX_CARD_HEIGHT
            or card_width * card_height > self.MAX_CARD_PIXELS
        ):
            raise ValueError(
                f"卡片尺寸过大（{card_width}x{card_height}），跳过渲染"
            )

        # 创建画布
        bg_color = self.BG_COLOR if not_repost else self.REPOST_BG_COLOR
        image = Image.new(
            "RGB",
            (card_width, card_height),
            bg_color,
        )

        # 创建完整的渲染上下文
        ctx = RenderContext(
            result=result,
            card_width=card_width,
            content_width=content_width,
            image=image,
            draw=ImageDraw.Draw(image),
            not_repost=not_repost,
            y_pos=self.PADDING,  # 以 padding 作为起始
        )
        # 绘制各部分内容
        await self._draw_sections(ctx, sections)
        return image

    CARD_MARGIN = 28
    """卡片外留白，用于容纳阴影"""

    CARD_RADIUS = 24
    """卡片圆角半径"""

    CARD_BACKDROP: ClassVar[Color] = (243, 244, 246)
    """卡片外围底色"""

    @classmethod
    def _apply_card_style(cls, image: PILImage) -> PILImage:
        """给卡片加圆角与柔和投影，贴近常见社交卡片观感。"""
        w, h = image.size
        margin, radius = cls.CARD_MARGIN, cls.CARD_RADIUS
        canvas_w, canvas_h = w + margin * 2, h + margin * 2

        canvas = Image.new("RGBA", (canvas_w, canvas_h), (*cls.CARD_BACKDROP, 255))

        # 阴影：向下偏移后高斯模糊
        shadow = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            [margin, margin + 6, margin + w, margin + h + 6],
            radius=radius,
            fill=(0, 0, 0, 60),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(10))
        canvas = Image.alpha_composite(canvas, shadow)

        # 卡片主体：圆角遮罩后贴到画布
        card = image.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, w - 1, h - 1], radius=radius, fill=255
        )
        card.putalpha(mask)
        canvas.paste(card, (margin, margin), card)

        return canvas.convert("RGB")

    async def render_card(self, result: ParseResult) -> Path | None:
        """渲染卡片并落盘，失败返回 None"""
        if not self.resources_ready:
            logger.debug("卡片渲染资源未就绪，跳过卡片")
            return None
        self.card_media_failed = False
        cache = self.cfg.temp_dir / f"card_{uuid.uuid4().hex}.jpg"
        try:
            img = await self._create_card_image(result)
            img = self._apply_card_style(img)
            buf = BytesIO()
            # 用 JPEG 而非 PNG：长文卡片 PNG 动辄 500KB+，
            # 部分 OneBot 实现会因体积过大拒绝上传（ApiNotAvailable）。
            await asyncio.to_thread(
                img.save, buf, format="JPEG", quality=88, optimize=True
            )

            async with aiofiles.open(cache, "wb") as fp:
                await fp.write(buf.getvalue())
            return cache
        except Exception:
            title = (result.title or "")[:80]
            logger.exception(
                f"卡片渲染失败: platform={result.platform.name}, title={title!r}"
            )
            try:
                await asyncio.to_thread(cache.unlink, missing_ok=True)
            except OSError as exc:
                logger.warning(f"Failed to remove {cache}: {exc}")
            return None

    @suppress_exception
    def _load_and_resize_cover(
        self,
        cover_path: Path | None,
        content_width: int,
    ) -> PILImage | None:
        """加载并调整封面尺寸

        Args:
            cover_path: 封面路径
            content_width: 内容区域宽度, 封面会缩放到此宽度以确保左右padding一致
        """
        if not cover_path or not cover_path.exists():
            return None

        with Image.open(cover_path) as original_img:
            # 转换为 RGB 模式以确保兼容性
            if original_img.mode not in ("RGB", "RGBA"):
                cover_img = original_img.convert("RGB")
            else:
                cover_img = original_img

            # 封面宽度应该等于内容区域宽度，以确保左右padding一致
            target_width = content_width

            # 计算缩放比例（保持宽高比）
            if cover_img.width != target_width:
                scale_ratio = target_width / cover_img.width
                new_width = target_width
                new_height = int(cover_img.height * scale_ratio)

                # 检查高度是否超过最大限制
                if new_height > self.MAX_COVER_HEIGHT:
                    # 如果高度超限，按高度重新计算
                    scale_ratio = self.MAX_COVER_HEIGHT / new_height
                    new_height = self.MAX_COVER_HEIGHT
                    new_width = int(new_width * scale_ratio)

                cover_img = cover_img.resize(
                    (new_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            elif cover_img is original_img:
                # 如果没有做任何转换，需要 copy 一份，因为原图会在 with 结束时关闭
                cover_img = cover_img.copy()

            return cover_img

    @suppress_exception
    def _load_and_process_avatar(self, avatar: Path | None) -> PILImage | None:
        """加载并处理头像（圆形裁剪，带抗锯齿）"""
        if not avatar or not avatar.exists():
            return None

        with Image.open(avatar) as original_img:
            # 转换为 RGBA 模式（用于更好的抗锯齿效果）
            if original_img.mode != "RGBA":
                avatar_img = original_img.convert("RGBA")
            else:
                avatar_img = original_img

            # 使用超采样技术提高质量：先放大到指定倍数
            scale = self.AVATAR_UPSCALE_FACTOR
            temp_size = self.AVATAR_SIZE * scale
            avatar_img = avatar_img.resize(
                (temp_size, temp_size),
                Image.Resampling.LANCZOS,
            )

            # 创建高分辨率圆形遮罩（带抗锯齿）
            mask = Image.new("L", (temp_size, temp_size), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, temp_size - 1, temp_size - 1), fill=255)

            # 应用遮罩
            output_avatar = Image.new(
                "RGBA",
                (temp_size, temp_size),
                (0, 0, 0, 0),
            )
            output_avatar.paste(avatar_img, (0, 0))
            output_avatar.putalpha(mask)

            # 缩小到目标尺寸（抗锯齿缩放）
            output_avatar = output_avatar.resize(
                (self.AVATAR_SIZE, self.AVATAR_SIZE),
                Image.Resampling.LANCZOS,
            )

            return output_avatar

    async def _calculate_sections(
        self, result: ParseResult, content_width: int
    ) -> list[SectionData]:
        """计算各部分内容的高度和数据"""
        sections: list[SectionData] = []

        # 1. Header 部分
        header_section = await self._calculate_header_section(result, content_width)
        if header_section is not None:
            sections.append(header_section)

        # 2. 标题部分
        if result.title:
            title_lines = self._wrap_text(
                result.title,
                content_width,
                self.fontset.title_font,
            )
            title_height = len(title_lines) * self.fontset.title_font.line_height
            sections.append(TitleSectionData(height=title_height, lines=title_lines))

        # 3. 正文与配图。Twitter 正文在前（更像推文原始排版），
        # 其余平台保持封面在前，避免影响既有样式。
        text_section: SectionData | None = None
        if result.text:
            text_lines = self._wrap_text(
                result.text,
                content_width,
                self.fontset.text_font,
            )
            text_height = len(text_lines) * self.fontset.text_font.line_height
            text_section = TextSectionData(height=text_height, lines=text_lines)

        media_sections: list[SectionData] = []
        img_contents = result.img_contents
        # 多张图片时用网格展示全部缩略图；单张或仅视频时才用封面
        if len(img_contents) > 1:
            img_grid_section = await self._calculate_image_grid_section(
                result,
                content_width,
            )
            if img_grid_section:
                media_sections.append(img_grid_section)
        elif cover_img := self._load_and_resize_cover(
            await self._resolve_media(result, self._cover_source(result)),
            content_width=content_width,
        ):
            media_sections.append(
                CoverSectionData(height=cover_img.height, cover_img=cover_img)
            )
        elif img_contents:
            img_grid_section = await self._calculate_image_grid_section(
                result,
                content_width,
            )
            if img_grid_section:
                media_sections.append(img_grid_section)
        elif result.graphics_contents:
            for graphics_content in result.graphics_contents:
                graphics_section = await self._calculate_graphics_section(
                    result,
                    graphics_content,
                    content_width,
                )
                if graphics_section:
                    media_sections.append(graphics_section)

        # 正文统一放在配图之前，与微博/推特等平台的原始排版一致
        if text_section is not None:
            sections.append(text_section)
        sections.extend(media_sections)

        # 6. 额外信息
        if result.extra_info:
            extra_lines = self._wrap_text(
                result.extra_info,
                content_width,
                self.fontset.extra_font,
            )
            extra_height = len(extra_lines) * self.fontset.extra_font.line_height
            sections.append(ExtraSectionData(height=extra_height, lines=extra_lines))

        # 7. 转发内容
        if result.repost:
            repost_section = await self._calculate_repost_section(result.repost)
            sections.append(repost_section)

        return sections

    @suppress_exception_async
    async def _calculate_graphics_section(
        self,
        result: ParseResult,
        graphics_content: GraphicsContent,
        content_width: int,
    ) -> GraphicsSectionData | None:
        """计算图文内容部分的高度和内容"""
        # 加载图片；失败时只跳过这一张，不影响整张卡片
        img_path = await self._resolve_media(result, graphics_content)
        if img_path is None:
            self.card_media_failed = True
            return None
        with Image.open(img_path) as original_img:
            # 调整图片尺寸以适应内容宽度
            if original_img.width > content_width:
                ratio = content_width / original_img.width
                new_height = int(original_img.height * ratio)
                image = original_img.resize(
                    (content_width, new_height),
                    Image.Resampling.LANCZOS,
                )
            else:
                # 如果不需要缩放，copy 一份
                image = original_img.copy()

            # 处理文本内容
            text_lines = []
            if graphics_content.text:
                text_lines = self._wrap_text(
                    graphics_content.text,
                    content_width,
                    self.fontset.text_font,
                )

            # 计算总高度：文本高度 + 图片高度 + alt文本高度 + 间距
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
                total_height += self.SECTION_SPACING  # 文本和图片之间的间距
            if graphics_content.alt:
                total_height += self.SECTION_SPACING  # 图片和alt文本之间的间距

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
        """计算 header 部分的高度和内容"""
        if result.author is None:
            return None

        # 加载头像。头像下载可能失败（部分 CDN 需要特定 Referer/UA），
        # 此时应降级为无头像，不能让整个卡片渲染失败。
        avatar_path = await self._resolve_media(result, result.author.avatar)
        avatar_img = self._load_and_process_avatar(avatar_path)

        # 计算文字区域宽度（始终预留头像空间）
        text_area_width = content_width - (self.AVATAR_SIZE + self.AVATAR_TEXT_GAP)

        # 发布者名称
        name_lines = self._wrap_text(
            result.author.name,
            text_area_width,
            self.fontset.name_font,
        )

        # 副标题行：Twitter 只显示 @ID（时间移到卡片底部），其余平台显示时间
        meta_parts: list[str] = []
        is_twitter = result.platform.name == "x"
        if result.author.description and is_twitter:
            meta_parts.append(result.author.description)
        if not is_twitter and (time_text := result.formatted_datetime()):
            meta_parts.append(time_text)
        time_lines = self._wrap_text(
            " · ".join(meta_parts),
            text_area_width,
            self.fontset.extra_font,
        )

        # 计算 header 高度（取头像和文字中较大者）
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
        """计算转发内容的高度和内容（递归调用绘制方法）"""
        repost_image = await self._create_card_image(repost, False)
        # 缩放图片
        scaled_width = int(repost_image.width * self.REPOST_SCALE)
        scaled_height = int(repost_image.height * self.REPOST_SCALE)
        repost_image_scaled = repost_image.resize(
            (scaled_width, scaled_height),
            Image.Resampling.LANCZOS,
        )

        return RepostSectionData(
            height=scaled_height + self.REPOST_PADDING * 2,  # 加上转发容器的内边距
            scaled_image=repost_image_scaled,
        )

    async def _calculate_image_grid_section(
        self, result: ParseResult, content_width: int
    ) -> ImageGridSectionData | None:
        """计算图片网格部分的高度和内容"""
        if not result.img_contents:
            return None

        # 检查是否有超过最大显示数量的图片
        total_images = len(result.img_contents)
        has_more = total_images > self.MAX_IMAGES_DISPLAY

        # 如果超过最大显示数量，处理前N张，最后一张显示+N效果
        if has_more:
            img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
            remaining_count = total_images - self.MAX_IMAGES_DISPLAY
        else:
            img_contents = result.img_contents[: self.MAX_IMAGES_DISPLAY]
            remaining_count = 0

        resolved_paths: list[Path] = []
        for img_content in img_contents:
            img_path = await self._resolve_media(result, img_content)
            if img_path is None:
                # 单张图下载/超限失败只跳过这一张，不能让整个网格失败。
                self.card_media_failed = True
                continue
            resolved_paths.append(img_path)

        # 按实际成功加载的图片数量处理，避免失败一张后仍按原数量算尺寸。
        img_count = len(resolved_paths)
        processed_images = []
        for img_path in resolved_paths:
            # 使用装饰器保护的方法，失败会返回 None
            img = await self._load_and_process_grid_image(
                img_path, content_width, img_count
            )
            if img is not None:
                processed_images.append(img)

        if not processed_images:
            return None

        # 计算网格布局
        image_count = len(processed_images)

        if image_count == 1:
            # 单张图片
            cols, rows = 1, 1
        elif image_count in (2, 4):
            # 2张或4张图片，使用2列布局
            cols, rows = 2, (image_count + 1) // 2
        else:
            # 多张图片，使用3列布局（九宫格）
            cols = self.IMAGE_GRID_COLS
            rows = (image_count + cols - 1) // cols

        # 计算高度
        max_img_height = max(img.height for img in processed_images)
        if len(processed_images) == 1:
            # 单张图片
            grid_height = max_img_height
        else:
            # 多张图片：上间距 + (图片 + 间距) * 行数
            grid_height = self.IMAGE_GRID_SPACING + rows * (
                max_img_height + self.IMAGE_GRID_SPACING
            )

        return ImageGridSectionData(
            height=grid_height,
            images=processed_images,
            cols=cols,
            rows=rows,
            has_more=has_more,
            remaining_count=remaining_count,
        )

    @suppress_exception_async
    async def _load_and_process_grid_image(
        self,
        img_path: Path,
        content_width: int,
        img_count: int,
    ) -> PILImage | None:
        """加载并处理网格图片

        Args:
            img_path: 图片路径
            content_width: 内容宽度
            img_count: 图片总数（用于决定处理方式）

        Returns:
            处理后的图片对象，失败返回 None
        """
        if not img_path.exists():
            return None

        with Image.open(img_path) as original_img:
            img = original_img

            # 根据图片数量决定处理方式
            if img_count >= 2:
                # 2张及以上图片，统一为方形
                img = self._crop_to_square(img)

            # 计算图片尺寸
            if img_count == 1:
                # 单张图片，根据卡片宽度调整，与视频封面保持一致
                max_width = content_width
                max_height = min(self.MAX_IMAGE_HEIGHT, content_width)  # 限制最大高度
                if img.width > max_width or img.height > max_height:
                    ratio = min(max_width / img.width, max_height / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    # 如果没有做任何转换，需要 copy 一份
                    img = img.copy()
            else:
                # 多张图片，计算最大尺寸
                if img_count in (2, 4):
                    # 2张或4张图片，使用2列布局
                    num_gaps = 3  # 2列有3个间距
                    max_size = (content_width - self.IMAGE_GRID_SPACING * num_gaps) // 2
                    max_size = min(max_size, self.IMAGE_2_GRID_SIZE)
                else:
                    # 多张图片，使用3列布局
                    num_gaps = self.IMAGE_GRID_COLS + 1
                    max_size = (
                        content_width - self.IMAGE_GRID_SPACING * num_gaps
                    ) // self.IMAGE_GRID_COLS
                    max_size = min(max_size, self.IMAGE_3_GRID_SIZE)

                # 调整多张图片的尺寸
                if img.width > max_size or img.height > max_size:
                    ratio = min(max_size / img.width, max_size / img.height)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size, Image.Resampling.LANCZOS)
                elif img is original_img:
                    # 如果没有做任何转换，需要 copy 一份
                    img = img.copy()

            return img

    def _crop_to_square(self, img: PILImage) -> PILImage:
        """将图片裁剪为方形（上下切割）"""
        width, height = img.size

        if width == height:
            return img

        if width > height:
            # 宽图片，左右切割
            left = (width - height) // 2
            right = left + height
            return img.crop((left, 0, right, height))
        else:
            # 高图片，上下切割
            top = (height - width) // 2
            bottom = top + width
            return img.crop((0, top, width, bottom))

    async def _draw_sections(
        self, ctx: RenderContext, sections: list[SectionData]
    ) -> None:
        """绘制所有内容到画布上"""
        for section in sections:
            match section:
                case HeaderSectionData() as header:
                    await self._draw_header(ctx, header)
                case TitleSectionData() as title:
                    await self._draw_title(ctx, title.lines)
                case CoverSectionData() as cover:
                    self._draw_cover(ctx, cover.cover_img)
                case TextSectionData() as text:
                    await self._draw_text(ctx, text.lines)
                case GraphicsSectionData() as graphics:
                    await self._draw_graphics(ctx, graphics)
                case ExtraSectionData() as extra:
                    await self._draw_extra(ctx, extra.lines)
                case RepostSectionData() as repost:
                    self._draw_repost(ctx, repost)
                case ImageGridSectionData() as image_grid:
                    self._draw_image_grid(ctx, image_grid)

    def _create_avatar_placeholder(self) -> PILImage:
        """创建默认头像占位符"""
        # 头像占位符配置常量
        placeholder_bg_color = (230, 230, 230, 255)
        placeholder_fg_color = (200, 200, 200, 255)
        head_ratio = 0.35  # 头部位置比例
        head_radius_ratio = 1 / 6  # 头部半径比例
        shoulder_y_ratio = 0.55  # 肩部 Y 位置比例
        shoulder_width_ratio = 0.55  # 肩部宽度比例
        shoulder_height_ratio = 0.6  # 肩部高度比例

        placeholder = Image.new(
            "RGBA",
            (self.AVATAR_SIZE, self.AVATAR_SIZE),
            (0, 0, 0, 0),
        )
        draw = ImageDraw.Draw(placeholder)

        # 绘制圆形背景
        draw.ellipse(
            (0, 0, self.AVATAR_SIZE - 1, self.AVATAR_SIZE - 1),
            fill=placeholder_bg_color,
        )

        # 绘制简单的用户图标（圆形头部 + 肩部）
        center_x = self.AVATAR_SIZE // 2

        # 头部圆形
        head_radius = int(self.AVATAR_SIZE * head_radius_ratio)
        head_y = int(self.AVATAR_SIZE * head_ratio)
        draw.ellipse(
            (
                center_x - head_radius,
                head_y - head_radius,
                center_x + head_radius,
                head_y + head_radius,
            ),
            fill=placeholder_fg_color,
        )

        # 肩部
        shoulder_y = int(self.AVATAR_SIZE * shoulder_y_ratio)
        shoulder_width = int(self.AVATAR_SIZE * shoulder_width_ratio)
        shoulder_height = int(self.AVATAR_SIZE * shoulder_height_ratio)
        draw.ellipse(
            (
                center_x - shoulder_width // 2,
                shoulder_y,
                center_x + shoulder_width // 2,
                shoulder_y + shoulder_height,
            ),
            fill=placeholder_fg_color,
        )

        # 创建圆形遮罩确保不超出边界
        mask = Image.new("L", (self.AVATAR_SIZE, self.AVATAR_SIZE), 0)
        mask_draw = ImageDraw.Draw(mask)
        mask_draw.ellipse((0, 0, self.AVATAR_SIZE - 1, self.AVATAR_SIZE - 1), fill=255)

        # 应用遮罩
        placeholder.putalpha(mask)
        return placeholder

    async def _draw_header(
        self, ctx: RenderContext, section: HeaderSectionData
    ) -> None:
        """绘制 header 部分"""
        x_pos = self.PADDING

        # 绘制头像或占位符
        avatar = section.avatar if section.avatar else self._create_avatar_placeholder()
        ctx.image.paste(avatar, (x_pos, ctx.y_pos), avatar)

        # 文字始终从头像位置后面开始
        text_x = self.PADDING + self.AVATAR_SIZE + self.AVATAR_TEXT_GAP

        # 计算文字垂直居中位置（对齐头像中轴）
        avatar_center = ctx.y_pos + self.AVATAR_SIZE // 2
        text_start_y = avatar_center - section.text_height // 2
        text_y = text_start_y

        # 发布者名称（蓝色）
        text_y += await self.text(
            ctx,
            (text_x, text_y),
            section.name_lines,
            self.fontset.name_font,
            fill=self.HEADER_COLOR,
        )

        # 时间 / @ID（灰色，不做链接高亮）
        if section.time_lines:
            text_y += self.NAME_TIME_GAP
            text_y += await self.text(
                ctx,
                (text_x, text_y),
                section.time_lines,
                self.fontset.extra_font,
                fill=self.EXTRA_COLOR,
                highlight=False,
            )

        # 在右侧绘制平台 logo（仅在非转发内容时绘制）
        if ctx.not_repost:
            platform_name = ctx.result.platform.name
            if platform_name in self.platform_logos:
                logo_img = self.platform_logos[platform_name]
                # 计算 logo 位置（右侧对齐）
                logo_x = ctx.image.width - self.PADDING - logo_img.width
                # 垂直居中对齐头像
                logo_y = ctx.y_pos + (self.AVATAR_SIZE - logo_img.height) // 2
                ctx.image.paste(logo_img, (logo_x, logo_y), logo_img)

        ctx.y_pos += section.height + self.SECTION_SPACING

    async def _draw_title(self, ctx: RenderContext, lines: list[TextLine]) -> None:
        """绘制标题"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.title_font,
            self.TEXT_COLOR,
        )

        ctx.y_pos += self.SECTION_SPACING

    def _draw_cover(self, ctx: RenderContext, cover_img: PILImage) -> None:
        """绘制封面"""
        # 封面从左边padding开始，和文字、头像对齐
        x_pos = self.PADDING
        ctx.image.paste(cover_img, (x_pos, ctx.y_pos))

        # 添加视频播放按钮（居中）；单图帖没有视频，不能画播放按钮
        if ctx.result.video_contents:
            button_size = 128  # 固定使用 128x128 尺寸
            button_x = x_pos + (cover_img.width - button_size) // 2
            button_y = ctx.y_pos + (cover_img.height - button_size) // 2
            ctx.image.paste(
                self.video_button_image,
                (button_x, button_y),
                self.video_button_image,
            )

        ctx.y_pos += cover_img.height + self.SECTION_SPACING

    async def _draw_text(self, ctx: RenderContext, lines: list[TextLine]) -> None:
        """绘制文本内容"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.text_font,
            fill=self.TEXT_COLOR,
        )
        ctx.y_pos += self.SECTION_SPACING

    async def _draw_graphics(
        self, ctx: RenderContext, section: GraphicsSectionData
    ) -> None:
        """绘制图文内容"""
        # 绘制文本内容（如果有）
        if section.text_lines:
            ctx.y_pos += await self.text(
                ctx,
                (self.PADDING, ctx.y_pos),
                section.text_lines,
                self.fontset.text_font,
                fill=self.TEXT_COLOR,
            )
            ctx.y_pos += self.SECTION_SPACING  # 文本和图片之间的间距

        # 绘制图片（居中）
        x_pos = self.PADDING + (ctx.content_width - section.image.width) // 2
        ctx.image.paste(section.image, (x_pos, ctx.y_pos))
        ctx.y_pos += section.image.height

        # 绘制 alt 文本（如果有，居中显示）
        if section.alt_text:
            ctx.y_pos += self.SECTION_SPACING  # 图片和alt文本之间的间距
            # 计算文本居中位置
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

    async def _draw_extra(self, ctx: RenderContext, lines: list[TextLine]) -> None:
        """绘制额外信息"""
        ctx.y_pos += await self.text(
            ctx,
            (self.PADDING, ctx.y_pos),
            lines,
            self.fontset.extra_font,
            fill=self.EXTRA_COLOR,
        )

    def _draw_repost(self, ctx: RenderContext, section: RepostSectionData) -> None:
        """绘制转发内容"""
        # 获取缩放后的转发图片
        repost_image = section.scaled_image

        # 转发框占满整个内容区域，左右和边缘对齐
        repost_x = self.PADDING
        repost_y = ctx.y_pos
        repost_width = ctx.content_width  # 转发框宽度等于内容区域宽度
        repost_height = section.height

        # 绘制转发背景（圆角矩形）
        self._draw_rounded_rectangle(
            ctx.image,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BG_COLOR,
            radius=8,
        )

        # 绘制转发边框
        self._draw_rounded_rectangle_border(
            ctx.draw,
            (repost_x, repost_y, repost_x + repost_width, repost_y + repost_height),
            self.REPOST_BORDER_COLOR,
            radius=8,
            width=1,
        )

        # 转发图片在转发容器中居中
        card_x = repost_x + (repost_width - repost_image.width) // 2
        card_y = repost_y + self.REPOST_PADDING

        # 将缩放后的转发图片贴到主画布上
        ctx.image.paste(repost_image, (card_x, card_y))

        ctx.y_pos += repost_height + self.SECTION_SPACING

    def _draw_image_grid(
        self, ctx: RenderContext, section: ImageGridSectionData
    ) -> None:
        """绘制图片网格"""
        images = section.images
        cols = section.cols
        rows = section.rows
        has_more = section.has_more
        remaining_count = section.remaining_count

        if not images:
            return

        # 计算每个图片的尺寸和间距
        available_width = ctx.content_width  # 可用宽度
        img_spacing = self.IMAGE_GRID_SPACING

        # 根据图片数量计算每个图片的尺寸
        if len(images) == 1:
            # 单张图片，使用完整的可用宽度，与视频封面保持一致
            max_img_size = available_width
        else:
            # 多张图片，统一使用间距计算，确保所有间距相同
            num_gaps = cols + 1  # 2列有3个间距，3列有4个间距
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

            # 计算这一行的最大高度
            max_height = max(img.height for img in row_images)

            # 绘制这一行的图片
            for i, img in enumerate(row_images):
                # 统一使用间距计算方式
                img_x = self.PADDING + img_spacing + i * (max_img_size + img_spacing)

                img_y = current_y + img_spacing  # 每行上方都有间距

                # 居中放置图片
                y_offset = (max_height - img.height) // 2
                ctx.image.paste(img, (img_x, img_y + y_offset))

                # 如果是最后一张图片且有更多图片，绘制+N效果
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
        """在图片上绘制+N指示器"""
        draw = ImageDraw.Draw(image)

        # 创建半透明黑色遮罩（透明度 1/4）
        overlay = Image.new("RGBA", (img_width, img_height), (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        overlay_draw.rectangle(
            (0, 0, img_width - 1, img_height - 1), fill=(0, 0, 0, 100)
        )

        # 将遮罩贴到图片上
        image.paste(overlay, (img_x, img_y), overlay)

        # 绘制+N文字
        text = f"+{count}"
        font_info = self.fontset.indicator_font
        # 计算文字位置（居中）
        text_width = font_info.get_text_width(text)
        text_x = img_x + (img_width - text_width) // 2
        text_y = img_y + (img_height - font_info.line_height) // 2

        # 绘制50%透明白色文字
        draw.text((text_x, text_y), text, fill=(255, 255, 255), font=font_info.font)

    def _draw_rounded_rectangle(
        self,
        image: PILImage,
        bbox: tuple[int, int, int, int],
        fill_color: Color,
        radius: int = 8,
    ):
        """绘制圆角矩形"""
        x1, y1, x2, y2 = bbox
        draw = ImageDraw.Draw(image)

        # 绘制主体矩形
        draw.rectangle((x1 + radius, y1, x2 - radius, y2), fill=fill_color)
        draw.rectangle((x1, y1 + radius, x2, y2 - radius), fill=fill_color)

        # 绘制四个圆角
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
        """绘制圆角矩形边框"""
        x1, y1, x2, y2 = bbox

        # 绘制主体边框
        draw.rectangle(
            (x1 + radius, y1, x2 - radius, y1 + width), fill=border_color
        )  # 上
        draw.rectangle(
            (x1 + radius, y2 - width, x2 - radius, y2), fill=border_color
        )  # 下
        draw.rectangle(
            (x1, y1 + radius, x1 + width, y2 - radius), fill=border_color
        )  # 左
        draw.rectangle(
            (x2 - width, y1 + radius, x2, y2 - radius), fill=border_color
        )  # 右

        # 绘制四个圆角边框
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
        self, text: str | None, max_width: int, font_info: FontInfo
    ) -> list[TextLine]:
        """优化的文本自动换行算法，考虑中英文字符宽度相同

        Args:
            text: 要处理的文本
            max_width: 最大宽度（像素）
            font_info: 字体信息对象

        Returns:
            换行后的文本列表，每行保留是否由段落内软折行产生的标记
        """
        if not text:
            return []

        lines: list[TextLine] = []
        paragraphs = text.splitlines()

        def is_punctuation(char: str) -> bool:
            """判断是否为不能为行首的标点符号"""
            return (
                char in "，。！？；：、）】》〉」』〕〗〙〛…—·" or char in ",.;:!?)]}"
            )

        for paragraph in paragraphs:
            if not paragraph:
                lines.append(TextLine("", wrapped_from_prev=False))
                continue

            current_line = ""
            current_line_width = 0
            remaining_text = paragraph
            wrapped = False

            while remaining_text:
                next_char = remaining_text[0]
                char_width = font_info.get_char_width_fast(next_char)
                # 如果当前行为空，直接添加字符
                if not current_line:
                    current_line = next_char
                    current_line_width = char_width
                    remaining_text = remaining_text[1:]
                    continue

                # 如果是标点符号，直接添加到当前行（标点符号不应该单独成行）
                if is_punctuation(next_char):
                    current_line += next_char
                    current_line_width += char_width
                    remaining_text = remaining_text[1:]
                    continue

                # 测试添加下一个字符后的宽度
                test_width = current_line_width + char_width

                if test_width <= max_width:
                    # 宽度合适，继续添加
                    current_line += next_char
                    current_line_width = test_width
                    remaining_text = remaining_text[1:]
                else:
                    # 宽度超限，需要断行
                    lines.append(TextLine(current_line, wrapped_from_prev=wrapped))
                    wrapped = True
                    current_line = next_char
                    current_line_width = char_width
                    remaining_text = remaining_text[1:]

            # 保存最后一行
            if current_line:
                lines.append(TextLine(current_line, wrapped_from_prev=wrapped))

        return lines
