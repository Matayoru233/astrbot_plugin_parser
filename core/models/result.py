"""Define parser results and related data models."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypedDict

from .content import (
    AudioContent,
    Content,
    DynamicContent,
    FileContent,
    GraphicsContent,
    ImageContent,
    MediaSource,
    TextContent,
    VideoContent,
)


@dataclass(frozen=True, slots=True)
class MediaUpdate:
    """Report the outcome of loading a source from a parse result."""

    source: MediaSource
    path: Path | None = None
    error: Exception | None = None
    size_bytes: int | None = None


@dataclass(slots=True)
class Platform:
    """平台信息"""

    name: str
    """ 平台名称 """
    display_name: str
    """ 平台显示名称 """


class LoginStatus(StrEnum):
    """Status reported by a platform login flow."""

    QR_READY = "qr_ready"
    SCANNED = "scanned"
    SUCCESS = "success"
    EXPIRED = "expired"
    TIMEOUT = "timeout"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class LoginEvent:
    """Login status and the PNG image for a QR-ready event."""

    status: LoginStatus
    qr_code: bytes | None = None


@dataclass(repr=False, slots=True)
class Author:
    """作者信息"""

    name: str
    """作者名称"""
    avatar: MediaSource | None = None
    description: str = ""
    """作者个性签名等"""

    async def get_avatar_path(self) -> Path | None:
        if self.avatar is None:
            return None
        return await self.avatar.get_path()

    def __repr__(self) -> str:
        repr = f"Author(name={self.name}"
        if self.avatar:
            repr += f", avatar={self.avatar!r}"
        if self.description:
            repr += f", description={self.description}"
        return repr + ")"


@dataclass(repr=False, slots=True)
class SendGroup:
    """Ordered delivery batch with optional card and forward overrides.

    Contents may expand into several message chains when sent.
    """

    contents: list[Content] = field(default_factory=list)
    """Content in this delivery batch, in send order."""
    forward: bool | None = None
    """Force or skip merged forwarding, or use the configured threshold when None."""
    render_card: bool | None = None
    """Include or skip the preview card, or use the sender default when None."""
    send_text: bool | None = None
    """是否在消息里补发 ``result.title`` / ``result.text``。

    None 表示沿用默认（只对首组补发）。单曲这类「只发媒体」的分组显式传 False，
    避免卡片关掉后歌名、专辑等元信息被当成正文单独发一条。
    """
    card: "ParseResult | None" = None
    """该组渲染的卡片内容；为空时渲染外层结果。

    用于同一作品需要多张卡片的场景（如 Pixiv 小说的原文卡与译文卡）。
    """


@dataclass(repr=False, slots=True)
class ParseResult:
    """完整的解析结果"""

    platform: Platform
    """平台信息"""
    author: Author | None = None
    """作者信息"""
    title: str = ""
    """标题"""
    text: str = ""
    """文本内容"""
    timestamp: int | None = None
    """发布时间戳, 秒"""
    url: str | None = None
    """来源链接"""
    contents: list[Content] = field(default_factory=list)
    """媒体内容"""
    send_groups: list[SendGroup] = field(default_factory=list)
    """Optional authoritative send order; empty uses contents and repost."""
    extra: dict[str, Any] = field(default_factory=dict)
    """额外信息"""
    repost: "ParseResult | None" = None
    """转发的内容"""
    render_image: Path | None = None
    """渲染图片"""
    card_images: list["ImageContent"] | None = None
    """卡片中展示的图片。

    长文按字数截断时，前段图片只进卡片做缩略图，`contents` 保留完整图文用于转发；
    为 None 时沿用 `contents` 里的图片。
    """
    card_truncated: bool = False
    """正文是否因超出卡片上限被截断。

    为 True 时卡片只是预览，完整正文与全部图片由 `contents` / `send_groups` 转发。
    """

    def iter_media_sources(self) -> Iterator[MediaSource]:
        """Yield sources from the post, its attachments, and any repost."""
        result: ParseResult | None = self
        while result is not None:
            if result.author and result.author.avatar is not None:
                yield result.author.avatar.origin
            for contents in (
                result.card_images or (),
                result.contents,
                *(group.contents for group in result.send_groups),
            ):
                for content in contents:
                    if not isinstance(content, MediaSource):
                        continue
                    if (
                        isinstance(content, (VideoContent, AudioContent))
                        and content.cover is not None
                    ):
                        yield content.cover.origin
                    if (
                        isinstance(content, DynamicContent)
                        and content.preview is not None
                    ):
                        yield content.preview.origin
                    yield content.origin
            result = result.repost

    @property
    def header(self) -> str | None:
        """头信息 仅用于 default render"""
        header = self.platform.display_name
        if self.author:
            header += f" @{self.author.name}"
        if self.title:
            header += f" | {self.title}"
        return header

    @property
    def display_url(self) -> str | None:
        return f"链接: {self.url}" if self.url else None

    @property
    def repost_display_url(self) -> str | None:
        return f"原帖: {self.repost.url}" if self.repost and self.repost.url else None

    @property
    def extra_info(self) -> str | None:
        return self.extra.get("info")

    @property
    def video_contents(self) -> list[VideoContent]:
        return [cont for cont in self.contents if isinstance(cont, VideoContent)]

    @property
    def img_contents(self) -> list[ImageContent]:
        if self.card_images is not None:
            return list(self.card_images)
        return [cont for cont in self.contents if isinstance(cont, ImageContent)]

    @property
    def audio_contents(self) -> list[AudioContent]:
        return [cont for cont in self.contents if isinstance(cont, AudioContent)]

    @property
    def file_contents(self) -> list[FileContent]:
        return [cont for cont in self.contents if isinstance(cont, FileContent)]

    @property
    def dynamic_contents(self) -> list[DynamicContent]:
        return [cont for cont in self.contents if isinstance(cont, DynamicContent)]

    @property
    def graphics_contents(self) -> list[GraphicsContent]:
        return [cont for cont in self.contents if isinstance(cont, GraphicsContent)]

    @property
    def text_contents(self) -> list[TextContent]:
        return [cont for cont in self.contents if isinstance(cont, TextContent)]

    @property
    async def cover_path(self) -> Path | None:
        """卡片封面：优先视频封面，无封面时退用第一张图片。"""
        for cont in self.contents:
            if isinstance(cont, VideoContent) and cont.cover is not None:
                try:
                    return await cont.cover.get_path()
                except Exception:
                    pass
        for cont in self.img_contents:
            try:
                return await cont.get_path()
            except Exception:
                pass
        return None

    def formatted_datetime(self, fmt: str = "%Y-%m-%d %H:%M:%S") -> str | None:
        """格式化时间戳"""
        return (
            datetime.fromtimestamp(self.timestamp).strftime(fmt)
            if self.timestamp is not None
            else None
        )

    def __repr__(self) -> str:
        return (
            f"platform: {self.platform.display_name}, "
            f"timestamp: {self.timestamp}, "
            f"title: {self.title}, "
            f"text: {self.text}, "
            f"url: {self.url}, "
            f"author: {self.author}, "
            f"contents: {self.contents}, "
            f"extra: {self.extra}, "
            f"repost: <<<<<<<{self.repost}>>>>>>, "
            f"render_image: {self.render_image.name if self.render_image else 'None'}"
        )


class ParseResultKwargs(TypedDict, total=False):
    title: str
    text: str
    contents: list[Content]
    send_groups: list[SendGroup]
    timestamp: int | None
    url: str | None
    author: Author | None
    extra: dict[str, Any]
    repost: ParseResult | None
    card_images: list[ImageContent] | None
    card_truncated: bool
