"""Define posts, authors, and comments."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from .content import (
    Content,
    ImageContent,
    PostReferenceContent,
    StickerContent,
    TextContent,
    Translation,
)
from .media import MediaSource

if TYPE_CHECKING:
    from ..cache import Page


@dataclass(slots=True)
class Platform:
    """平台信息"""

    name: str
    """平台标识"""
    display_name: str
    """平台显示名称"""


@dataclass(repr=False, slots=True)
class Author:
    """作者信息"""

    name: str
    """作者显示名称"""
    avatar: MediaSource | None = None
    """作者头像的媒体来源"""
    description: str = ""
    """作者简介或个性签名"""
    source_id: str | None = None
    """平台内的作者标识"""
    profile_url: str | None = None
    """作者公开主页"""

    def __repr__(self) -> str:
        repr = f"Author(name={self.name}"
        if self.avatar:
            repr += f", avatar={self.avatar!r}"
        if self.description:
            repr += f", description={self.description}"
        return repr + ")"


@dataclass(frozen=True, slots=True)
class Comment:
    """内容下的评论或回复"""

    author: str
    """评论者显示名称"""
    avatar: MediaSource | None = None
    """评论者头像的媒体来源"""
    contents: tuple[Content, ...] = ()
    """按原顺序排列的正文组件"""
    source_id: str | None = None
    """平台内的评论标识"""
    reply_id: str | None = None
    """被回复评论的标识"""
    reply_name: str = ""
    """被回复者的显示名称"""
    replies: tuple["Comment", ...] = ()
    """一级评论的楼中楼回复，按原顺序排列"""
    pinned: bool = False
    """评论是否置顶"""
    timestamp: int | None = None
    """评论发布时间，单位为秒"""
    reply_count: int | None = None
    """平台返回的回复总数"""
    like_count: int | None = None
    """平台返回的点赞数"""
    location: str = ""
    """平台展示的评论者属地"""
    author_liked: bool = False
    """原内容作者是否点过赞"""
    device: str = ""
    """平台展示的评论设备名称"""
    author_replied: bool = False
    """原内容作者是否回复过这条评论"""
    translation: Translation | None = None
    """Machine translation for display; set on presentation copies only."""
    language_code: str = ""
    """Source language tag supplied for this comment."""

    @property
    def text(self) -> str:
        """Return comment text with stickers represented by their alternative text."""
        return "".join(
            part.alt if isinstance(part, StickerContent) else part.text
            for part in self.contents
            if isinstance(part, (TextContent, StickerContent))
        )


@dataclass(frozen=True, slots=True)
class CommentThread:
    """Platform resource and continuation state for primary comments."""

    kind: str
    source_id: str
    state: Literal["more", "end", "preview_only", "retry_first"]
    next_position: int | str | None = None

    def __post_init__(self) -> None:
        if (self.state == "more") != (self.next_position is not None):
            raise ValueError(
                "A next comment position is required only in the 'more' state"
            )

    @classmethod
    def from_page(
        cls, kind: str, source_id: str, page: "Page[Comment]"
    ) -> "CommentThread":
        """Describe how to continue after a successful initial request.

        Args:
            kind: The parser's resource type.
            source_id: The resource identifier used by the parser.
            page: The initial page, including the platform's continuation.

        Returns:
            The thread and its initial continuation state.
        """
        if page.next_position is not None:
            return cls(kind, source_id, state="more", next_position=page.next_position)
        return cls(
            kind, source_id, state="preview_only" if page.first_page_only else "end"
        )


@dataclass(slots=True, kw_only=True)
class Post:
    """A post with its metadata and ordered content."""

    platform: Platform = field(kw_only=False)
    """来源平台"""
    source_id: str | None = None
    """平台内的帖子标识"""
    url: str | None = None
    """原帖链接"""
    title: str = ""
    """帖子标题"""
    summary: str = ""
    """帖子摘要或简短说明"""
    cover: ImageContent | None = None
    """原帖封面"""
    author: Author | None = None
    """作者信息"""
    timestamp: int | None = None
    """发布时间的 Unix 时间戳，单位为秒"""
    updated_at: int | None = None
    """最近更新时间的 Unix 时间戳，单位为秒"""
    tags: tuple[str, ...] = ()
    """平台提供的作品标签，按来源顺序排列"""
    language_code: str = ""
    """Source language tag supplied for the post body."""
    contents: list[Content] | None = field(default_factory=list, repr=False)
    """按原顺序排列的正文，None 表示尚未加载"""
    duration: int | None = None
    """整帖时长，单位为秒"""
    view_count: int | None = None
    """平台报告的整帖观看量，可对应浏览、阅读或播放量"""
    device: str = ""
    """平台展示的帖子发布设备或客户端名称"""
    like_count: int | None = None
    """平台返回的点赞量"""
    favorite_count: int | None = None
    """平台返回的收藏量"""
    share_count: int | None = None
    """平台返回的分享或转发量"""
    approximate_counts: dict[str, str] = field(default_factory=dict)
    """互动量的原始近似值，按 Post 字段名索引"""
    comment_count: int | None = None
    """平台报告的评论总数，缺失时为 None。"""
    comments: list[Comment] = field(default_factory=list, repr=False)
    """按原顺序排列的一级评论"""
    comment_thread: CommentThread | None = None
    """评论区的续载描述"""
    extra: dict[str, Any] = field(default_factory=dict, repr=False)
    """解析器保留的备用信息"""

    def iter_referenced_posts(self) -> Iterator["Post"]:
        """Yield references in content order.

        Yields:
            Referenced posts and their embedded works.
        """
        for content in self.contents or ():
            if isinstance(content, PostReferenceContent):
                yield content.post
                yield from content.post.iter_referenced_posts()
