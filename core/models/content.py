"""解析结果中的内容组件"""

from dataclasses import dataclass

from .media import MediaSource


class Content:
    """解析内容组件的基类"""

    __slots__ = ()


@dataclass(repr=False, slots=True, eq=False)
class TextContent(Content):
    """文本内容"""

    text: str
    """正文"""

    def __repr__(self) -> str:
        return f"TextContent(text={self.text})"


@dataclass(frozen=True, slots=True)
class StickerContent(Content):
    """行内贴图"""

    source: MediaSource
    """贴图的媒体来源"""
    fallback_text: str
    """贴图无法显示时使用的文字"""


@dataclass(slots=True)
class QuoteContent(Content):
    """引用块"""

    text: str
    """引用正文"""

    @property
    def plain_text(self) -> str:
        """Return the quotation with plain-text quote markers."""
        return "\n".join(
            f"> {line}" if line else ">" for line in self.text.splitlines()
        )


@dataclass(slots=True)
class LinkContent(Content):
    """嵌入链接及其元数据"""

    url: str
    """链接地址"""
    title: str = ""
    """链接标题"""
    description: str = ""
    """链接摘要"""
    preview: MediaSource | None = None
    """预览图的媒体来源"""

    @property
    def plain_text(self) -> str:
        """Return the link information for text-only output."""
        return "\n".join(
            part for part in (self.title, self.description, self.url) if part
        )


@dataclass(frozen=True, slots=True)
class PollOption:
    """投票选项"""

    text: str
    """选项文字"""
    votes: int | None = None
    """选项票数，未知时为空"""


@dataclass(slots=True)
class PollContent(Content):
    """投票及其选项"""

    options: tuple[PollOption, ...]
    """按展示顺序排列的投票选项"""
    total_votes: int | None = None
    """总票数，未知时为空"""
    total_voters: int | None = None
    """参与人数，未知时为空"""
    closed: bool = False
    """投票是否已结束"""
    close_at: str | None = None
    """平台返回的投票截止时间"""

    @property
    def plain_text(self) -> str:
        """Return the choices and published results in display order."""
        lines = ["投票已结束" if self.closed else "投票"]
        lines.extend(
            f"{option.text}  {option.votes:,}票"
            if option.votes is not None
            else option.text
            for option in self.options
        )
        if self.total_votes is not None:
            lines.append(f"共 {self.total_votes:,} 票")
        if self.total_voters is not None:
            lines.append(f"{self.total_voters:,} 人参与")
        if self.close_at and not self.closed:
            lines.append(f"截止 {self.close_at}")
        return "\n".join(lines)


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
    animated: bool = False
    """是否为动图，发送失败时可回退到静态封面"""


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
class LivePhotoContent(Content, MediaSource):
    """实况照片及其预览图"""

    source: MediaSource
    """实况照片中视频片段的媒体来源"""
    preview: ImageContent | None = None
    """实况照片的静态预览图"""
    size: int = 0
    """视频片段大小，单位为字节，未知时为 0"""
    format: str = ""
    """加载后的视频片段格式，小写且不带点，未知时为空"""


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
