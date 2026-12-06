from typing import Any

from msgspec import Struct


class AuthorInfo(Struct):
    """作者信息"""

    name: str
    face: str
    mid: int
    pub_time: str
    pub_ts: str | int | float
    # jump_url: str
    # following: bool = False
    # official_verify: dict[str, Any] | None = None
    # vip: dict[str, Any] | None = None
    # pendant: dict[str, Any] | None = None


class VideoArchive(Struct):
    """视频信息"""

    aid: str
    bvid: str
    title: str
    desc: str
    cover: str
    # duration_text: str
    # jump_url: str
    # stat: dict[str, str]
    # badge: dict[str, Any] | None = None


class OpusImage(Struct):
    """图文动态图片信息"""

    url: str
    width: int | None = None
    height: int | None = None
    # size: float
    # aigc: dict[str, Any] | None = None
    # live_url: str | None = None


class OpusSummary(Struct):
    """图文动态摘要"""

    text: str
    # rich_text_nodes: list[dict[str, Any]]


class OpusContent(Struct):
    """图文动态内容"""

    jump_url: str
    pics: list[OpusImage]
    summary: OpusSummary
    title: str | None = None
    # fold_action: list[str] | None = None


class DynamicMajor(Struct):
    """动态主要内容"""

    type: str
    archive: VideoArchive | None = None
    opus: OpusContent | None = None

    @property
    def title(self) -> str | None:
        """Return the title of the linked video or image post."""
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive:
            return self.archive.title
        if self.type == "MAJOR_TYPE_OPUS" and self.opus:
            return self.opus.title
        return None

    @property
    def text(self) -> str | None:
        """获取文本内容"""
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive:
            return self.archive.desc
        elif self.type == "MAJOR_TYPE_OPUS" and self.opus:
            return self.opus.summary.text
        return None

    @property
    def images(self) -> list[OpusImage]:
        """Return the images in the dynamic post."""
        if self.type == "MAJOR_TYPE_OPUS" and self.opus:
            return self.opus.pics
        elif self.type == "MAJOR_TYPE_ARCHIVE" and self.archive and self.archive.cover:
            return [OpusImage(self.archive.cover)]
        return []

    @property
    def cover_url(self) -> str | None:
        """获取封面URL"""
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive:
            return self.archive.cover
        return None


class DynamicBody(Struct):
    """Separate the author's post text from embedded content metadata."""

    desc: OpusSummary | None = None
    major: DynamicMajor | None = None


class DynamicModule(Struct):
    """动态模块"""

    module_author: AuthorInfo
    module_dynamic: DynamicBody | None = None
    module_stat: dict[str, Any] | None = None

    @property
    def author_name(self) -> str:
        """获取作者名称"""
        return self.module_author.name

    @property
    def author_face(self) -> str:
        """获取作者头像URL"""
        return self.module_author.face

    @property
    def pub_ts(self) -> int:
        """获取发布时间戳"""
        try:
            return int(float(self.module_author.pub_ts))
        except (ValueError, TypeError):
            return 0

    @property
    def major(self) -> DynamicMajor | None:
        """Return the embedded content of the post, if present."""
        return self.module_dynamic.major if self.module_dynamic else None


class DynamicInfo(Struct):
    """动态信息"""

    id_str: str
    type: str
    visible: bool
    modules: DynamicModule
    basic: dict[str, Any] | None = None
    orig: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        """获取作者名称"""
        return self.modules.author_name

    @property
    def avatar(self) -> str:
        """获取作者头像URL"""
        return self.modules.author_face

    @property
    def timestamp(self) -> int:
        """获取发布时间戳"""
        try:
            return int(float(self.modules.pub_ts))
        except (ValueError, TypeError):
            return 0

    @property
    def title(self) -> str | None:
        """Return the title of the embedded content."""
        return major.title if (major := self.modules.major) else None

    @property
    def text(self) -> str | None:
        """Prefer the author's post text and fall back to the embedded summary."""
        body = self.modules.module_dynamic
        if body and body.desc and body.desc.text:
            return body.desc.text
        return major.text if (major := self.modules.major) else None

    @property
    def images(self) -> list[OpusImage]:
        """Return the images from the main module."""
        return major.images if (major := self.modules.major) else []

    @property
    def cover_url(self) -> str | None:
        """获取封面URL"""
        return major.cover_url if (major := self.modules.major) else None


class DynamicData(Struct):
    """动态项目"""

    item: DynamicInfo
