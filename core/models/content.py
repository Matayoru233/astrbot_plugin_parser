"""Define content components and media sources for parse results."""

from asyncio import Lock
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class Content:
    """解析内容组件的基类"""

    __slots__ = ()


class MediaSource:
    """保存媒体直链，并按需获取本地文件"""

    __slots__ = ("_load", "_lock", "_path", "_url")

    def __init__(
        self,
        load: Callable[[], Awaitable[Path]] | None = None,
        *,
        url: str = "",
        path: Path | None = None,
    ) -> None:
        """创建媒体来源

        Args:
            load: 按需加载媒体并返回本地路径的异步函数
            url: 已知的媒体直链，未知时为空
            path: 已有的本地文件路径

        Raises:
            ValueError: 未提供本地路径和加载函数
        """
        if path is None and load is None:
            raise ValueError("A media source requires a local path or a loader")
        self._url = url
        self._load = load
        self._lock = Lock()
        self._path = path

    def __await__(self) -> Generator[Any, None, Path]:
        return self.get_path().__await__()

    @staticmethod
    def from_path(path: Path) -> "MediaSource":
        """从已有的本地文件创建媒体来源"""

        return MediaSource(path=path)

    @staticmethod
    def from_url(url: str, load: Callable[[], Awaitable[Path]]) -> "MediaSource":
        """从已知的媒体直链创建媒体来源

        Args:
            url: 媒体直链
            load: 按需加载媒体并返回本地路径的异步函数

        Returns:
            可按需加载的媒体来源
        """
        return MediaSource(load, url=url)

    @property
    def origin(self) -> "MediaSource":
        """持有直链和下载状态的原始媒体来源"""
        source: MediaSource | None = getattr(self, "source", None)
        return source.origin if source is not None else self

    @property
    def url(self) -> str:
        """媒体直链，未知时为空"""
        return self.origin._url

    @url.setter
    def url(self, value: str) -> None:
        """记录解析或加载时取得的直链"""
        self.origin._url = value

    @property
    def path(self) -> Path | None:
        """媒体的本地文件路径，尚未获取时为 None"""
        return self.origin._path

    async def get_path(self) -> Path:
        """获取本地文件路径，并发调用共用同一次成功加载的结果"""
        origin = self.origin
        async with origin._lock:
            if origin._path is None:
                assert origin._load is not None
                origin._path = await origin._load()
            return origin._path

    def __repr__(self) -> str:
        if self._path is not None:
            return f"path={self._path.name}"
        return "on-demand media"


@dataclass(repr=False, slots=True, eq=False)
class TextContent(Content):
    """文本内容"""

    text: str
    """正文"""

    def __repr__(self) -> str:
        return f"TextContent(text={self.text})"


@dataclass(slots=True)
class ImageContent(Content, MediaSource):
    """图片及其元数据"""

    source: MediaSource
    """图片的媒体来源"""
    dimensions: tuple[int, int] | None = None
    """图片的宽和高，单位为像素"""
    alt: str = ""
    """图片的替代文本"""
    size: int = 0
    """图片大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的图片格式，小写且不带点，未知时为空"""


@dataclass(slots=True)
class AudioContent(Content, MediaSource):
    """音频及其元数据"""

    source: MediaSource
    """音频的媒体来源"""
    duration: float = 0.0
    """音频时长，单位为秒，未知时为 0"""
    title: str = ""
    """音频标题，如曲名"""
    artists: str = ""
    """艺人名称，多位艺人以逗号分隔"""
    album: str = ""
    """所属专辑的名称"""
    cover: MediaSource | None = None
    """音频封面的媒体来源"""
    transcript: str = ""
    """音频的文字转录"""
    size: int = 0
    """音频大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的音频格式，小写且不带点，未知时为空"""


@dataclass(slots=True)
class VideoContent(Content, MediaSource):
    """视频及其元数据"""

    source: MediaSource
    """视频的媒体来源"""
    cover: MediaSource | None = None
    """视频封面的媒体来源"""
    duration: float = 0.0
    """视频时长，单位为秒，未知时为 0"""
    title: str = ""
    """视频标题，如分集标题"""
    dimensions: tuple[int, int] | None = None
    """视频画面的宽和高，单位为像素"""
    size: int = 0
    """视频大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的视频格式，小写且不带点，未知时为空"""


@dataclass(slots=True)
class FileContent(Content, MediaSource):
    """可下载的文件附件"""

    source: MediaSource
    """附件的媒体来源"""
    name: str = ""
    """用于展示或保存的文件名"""
    size: int = 0
    """文件大小，单位为字节，未知时为 0"""


@dataclass(slots=True)
class DynamicContent(Content, MediaSource):
    """可配有静态预览图的动态片段"""

    source: MediaSource
    """动态片段的媒体来源"""
    preview: ImageContent | None = None
    """与动态片段对应的静态预览图"""
    gif_path: Path | None = None
    """可选的本地 GIF 文件路径"""
    size: int = 0
    """动态片段大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的动态片段格式，小写且不带点，未知时为空"""


@dataclass(slots=True)
class GraphicsContent(Content, MediaSource):
    """由图片和配文组成的图文内容"""

    source: MediaSource
    """配图的媒体来源"""
    text: str = ""
    """随图片一起展示的文字"""
    alt: str = ""
    """图片的替代文本"""
    dimensions: tuple[int, int] | None = None
    """图片的宽和高，单位为像素"""
    size: int = 0
    """图片大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的配图格式，小写且不带点，未知时为空"""
