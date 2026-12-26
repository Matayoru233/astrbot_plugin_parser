from collections.abc import Generator
from typing import Any

from msgspec import Struct


class TextNode(Struct, tag="TextNode"):
    """图文动态文本节点"""

    text: str
    """文本内容"""


class ImageNode(Struct, tag="ImageNode"):
    """图文动态图片节点"""

    url: str
    """图片链接"""
    alt: str | None = None
    """图片描述"""
    width: int | None = None
    height: int | None = None
    live_url: str | None = None


class Author(Struct):
    """图文动态作者信息"""

    name: str
    face: str
    mid: int
    pub_time: str
    pub_ts: str | int | float


class Image(Struct):
    """图文动态图片信息"""

    url: str
    width: int | None = None
    height: int | None = None
    live_url: str | None = None
    # size: float


class Pic(Struct):
    """图文动态图片组"""

    pics: list[Image]
    style: int


class Text(Struct):
    """图文动态文本"""

    nodes: list[dict[str, Any]]


class Paragraph(Struct):
    """图文动态段落"""

    para_type: int
    text: Text | None = None
    pic: Pic | None = None
    # align: int = 0
    # format: dict[str, Any] | None = None


class Content(Struct):
    """图文动态内容"""

    paragraphs: list[Paragraph]


class Stat(Struct):
    """图文动态统计"""

    like: dict[str, Any] | None = None
    comment: dict[str, Any] | None = None
    forward: dict[str, Any] | None = None
    favorite: dict[str, Any] | None = None
    coin: dict[str, Any] | None = None


class TopImage(Struct):
    """置顶模块图片信息"""

    url: str
    width: int | None = None
    height: int | None = None
    live_url: str | None = None


class TopAlbum(Struct):
    """置顶模块相簿"""

    pics: list[TopImage]


class TopDisplay(Struct):
    """置顶模块展示信息"""

    album: TopAlbum | None = None


class Top(Struct):
    """置顶模块内容"""

    display: TopDisplay | None = None


class ItemNull(Struct):
    """内容不可见模块（如「请跳转至APP内查看完整内容」）"""

    text: str | None = None


class Module(Struct):
    """图文动态模块"""

    module_type: str
    module_author: Author | None = None
    module_content: Content | None = None
    module_top: Top | None = None
    module_item_null: ItemNull | None = None
    module_stat: dict[str, Any] | None = None


class Basic(Struct):
    """图文动态基本信息"""

    title: str


class Info(Struct):
    """图文动态信息"""

    id_str: str
    type: int
    modules: list[Module]
    basic: Basic | None = None


_PAGE_TITLE_SUFFIX = " - 哔哩哔哩"


class OpusItem(Struct):
    """图文动态项目"""

    item: Info

    @property
    def title(self) -> str | None:
        """图文动态标题（过滤网页页标题样板「{作者}的动态 - 哔哩哔哩」和后缀）"""
        title = self.item.basic.title if self.item.basic else None
        if not title:
            return None
        try:
            name = self.author.name
        except StopIteration:
            return title.removesuffix(_PAGE_TITLE_SUFFIX)
        if title == f"{name}的动态 - 哔哩哔哩":
            return None
        return title.removesuffix(_PAGE_TITLE_SUFFIX)

    @property
    def notice(self) -> str | None:
        """平台在内容不可见时给出的提示（如「请跳转至APP内查看完整内容」）"""
        for module in self.item.modules:
            if module.module_type != "MODULE_TYPE_ITEM_NULL":
                continue
            if module.module_item_null and (
                text := (module.module_item_null.text or "").strip()
            ):
                return text
        return None

    @property
    def author(self) -> Author:
        return next(
            module.module_author for module in self.item.modules if module.module_author
        )

    @property
    def timestamp(self) -> int | None:
        """获取发布时间戳"""
        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_AUTHOR" and module.module_author:
                try:
                    return int(float(module.module_author.pub_ts))
                except (ValueError, TypeError):
                    return None
        return None

    def gen_text_img(
        self,
    ) -> Generator[TextNode | ImageNode | tuple[ImageNode, ...], None, None]:
        """生成图文节点（保持顺序）"""
        has_image = False
        for module in self.item.modules:
            if module.module_type == "MODULE_TYPE_CONTENT" and module.module_content:
                for paragraph in module.module_content.paragraphs:
                    # 处理文本段落
                    if paragraph.text and paragraph.text.nodes:
                        text_content = self._extract_text_from_nodes(
                            paragraph.text.nodes
                        )
                        text_content = text_content.strip()
                        if text_content:
                            yield TextNode(text="\n\n" + text_content)

                    # 处理图片段落
                    if paragraph.pic and paragraph.pic.pics:
                        for pic in paragraph.pic.pics:
                            has_image = True
                            yield ImageNode(
                                url=pic.url,
                                width=pic.width,
                                height=pic.height,
                                live_url=pic.live_url,
                            )

        # 图片动态的图片不在正文段落, 而存放在 MODULE_TYPE_TOP 的相簿中
        if not has_image:
            for module in self.item.modules:
                album = (
                    module.module_top.display.album
                    if module.module_type == "MODULE_TYPE_TOP"
                    and module.module_top
                    and module.module_top.display
                    else None
                )
                if album and album.pics:
                    yield tuple(
                        ImageNode(
                            url=pic.url,
                            width=pic.width,
                            height=pic.height,
                            live_url=pic.live_url,
                        )
                        for pic in album.pics
                    )

    def _extract_text_from_nodes(self, nodes: list[dict[str, Any]]) -> str:
        """从节点列表中提取文本内容"""
        text_content = ""
        for node in nodes:
            node_type = node.get("type")
            if node_type == "TEXT_NODE_TYPE_WORD" and node.get("word"):
                text_content += node["word"].get("words", "")
            elif node_type == "TEXT_NODE_TYPE_RICH" and node.get("rich"):
                rich = node["rich"]
                text_content += rich.get("text") or rich.get("orig_text", "")
        return text_content
