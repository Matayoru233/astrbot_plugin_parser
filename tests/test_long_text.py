"""长文 2000 字截断 + 合并转发 + 超 5000 字附发 Markdown 回归测试。"""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import File, Image, Nodes, Plain
from astrbot.core.platform.astr_message_event import AstrMessageEvent

import data.plugins.astrbot_plugin_parser.core.sender as sender_module
from data.plugins.astrbot_plugin_parser.core.long_text import (
    FORWARD_TEXT_LIMIT,
    build_forwarded_contents,
    build_truncated_card_post,
    extract_post_body,
    split_card_text,
    split_forward_text,
    truncate_text,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.renderer import (
    PostCardRenderer,
    RenderedCard,
)
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService


def _make_sender(config) -> MessageSender:
    service = ParserService(config)
    renderer = PostCardRenderer(config, service)
    return MessageSender(config, service, renderer)


class _FakeAioEvent:
    def __init__(self) -> None:
        self.sent: list[list] = []
        self.track_temporary_local_file = Mock()

    def chain_result(self, segments):
        return segments

    def get_self_id(self) -> str:
        return "10001"

    async def send(self, chain) -> None:
        self.sent.append(list(chain))


def test_truncate_text_prefers_sentence_end_and_disables_on_zero():
    text = "第一句。" + ("甲" * 18) + "。第二句。" + ("乙" * 30)
    shown, rest = truncate_text(text, 25)
    assert shown.endswith("。")
    assert len(shown) <= 25
    assert rest.startswith("第二句。")

    full, empty = truncate_text(text, 0)
    assert full == text
    assert empty == ""


def test_split_card_text_adds_hint_only_when_over_limit():
    short = "短正文"
    assert split_card_text(short, 2000) == short

    long_text = "这是一段正文。" * 400
    preview = split_card_text(long_text, 2000)
    assert f"正文共 {len(long_text)} 字，完整内容见下方合并转发" in preview
    assert preview.index("…\n\n正文共") <= 2000


def test_split_forward_text_chunks_under_1200_and_prefers_newlines():
    para = ("行内容" * 50) + "\n"
    text = para * 20
    chunks = split_forward_text(text)
    assert len(chunks) >= 2
    assert all(len(chunk) <= FORWARD_TEXT_LIMIT for chunk in chunks)
    assert "".join(chunk.replace("\n", "") for chunk in chunks) == text.replace("\n", "")


def test_extract_and_forward_preserve_image_caption_order(tmp_path: Path):
    pic = tmp_path / "p.png"
    pic.write_bytes(b"img")
    img = ImageContent(MediaSource.from_path(pic), description="配图说明文字")
    post = Post(
        Platform("weibo", "Weibo"),
        title="标题",
        contents=[TextContent("开篇段"), img, TextContent("结尾段")],
    )
    assert extract_post_body(post, post.contents) == "标题\n\n开篇段\n\n配图说明文字\n\n结尾段"

    forwarded = build_forwarded_contents(post, post.contents)
    assert len(forwarded) == 3
    assert isinstance(forwarded[0], TextContent)
    assert forwarded[0].text == "标题\n\n开篇段"
    assert isinstance(forwarded[1], ImageContent)
    assert forwarded[1].description == "配图说明文字"
    assert isinstance(forwarded[2], TextContent) and forwarded[2].text == "结尾段"

    preview_post = build_truncated_card_post(post, post.contents, limit=10)
    assert preview_post.title == ""
    assert isinstance(preview_post.contents[0], TextContent)
    assert "完整内容见下方合并转发" in preview_post.contents[0].text
    assert isinstance(preview_post.contents[1], ImageContent)
    assert preview_post.contents[1].description == ""


def test_forward_expands_quoted_post_and_keeps_gallery_soundtrack(tmp_path: Path):
    pic = tmp_path / "p.png"
    pic.write_bytes(b"img")
    quoted_pic = tmp_path / "q.png"
    quoted_pic.write_bytes(b"q")
    quoted = Post(
        Platform("weibo", "Weibo"),
        title="被引用的帖子",
        contents=[
            TextContent("QUOTED_TEXT_SHOULD_APPEAR"),
            ImageContent(MediaSource.from_path(quoted_pic), description="引用配图说明"),
        ],
    )
    soundtrack = MediaSource.from_path(tmp_path / "bgm.mp3")
    gallery = GalleryContent(
        (
            ImageContent(MediaSource.from_path(pic), description="图集说明"),
            ImageContent(MediaSource.from_path(pic)),
        ),
        background_audio=soundtrack,
        background_start=3.5,
    )
    post = Post(
        Platform("weibo", "Weibo"),
        title="主帖",
        contents=[
            TextContent("主帖正文"),
            PostReferenceContent(quoted, relation="quote"),
            gallery,
        ],
    )

    forwarded = build_forwarded_contents(post, post.contents)

    texts = [item.text for item in forwarded if isinstance(item, TextContent)]
    joined = "\n".join(texts)
    assert "引用原帖" in joined
    assert "QUOTED_TEXT_SHOULD_APPEAR" in joined
    quoted_images = [item for item in forwarded if isinstance(item, ImageContent)]
    assert len(quoted_images) == 1
    assert quoted_images[0].description == "引用配图说明"
    galleries = [item for item in forwarded if isinstance(item, GalleryContent)]
    assert len(galleries) == 1
    assert galleries[0].background_audio is soundtrack
    assert galleries[0].background_start == 3.5
    assert galleries[0].items[0].description == "图集说明"
    assert galleries[0].items[1].description == ""


@pytest.mark.asyncio
async def test_over_2000_forward_keeps_gallery_captions_after_each_image(
    make_parser_config, monkeypatch, tmp_path: Path
):
    config = make_parser_config("lofter")
    config.send.card_text_limit = 2000
    config.send.markdown_threshold = 5000
    config.send.forward_threshold = 10
    sender = _make_sender(config)
    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", _FakeAioEvent)

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer,
        "render_card_styled",
        AsyncMock(return_value=RenderedCard((card_path,), frozenset())),
    )
    first = tmp_path / "first.png"
    first.write_bytes(b"first")
    second = tmp_path / "second.png"
    second.write_bytes(b"second")
    gallery = GalleryContent(
        (
            ImageContent(MediaSource.from_path(first), description="图注 A"),
            ImageContent(MediaSource.from_path(second), description="图注 B"),
        )
    )
    post = Post(
        Platform("lofter", "LOFTER"),
        title="长文标题",
        contents=[TextContent("正文内容。" * 700), gallery],
    )
    event = _FakeAioEvent()

    assert await sender.send_post(cast(AstrMessageEvent, event), post)

    nodes = event.sent[1][0].nodes
    order = []
    for node in nodes:
        for segment in node.content:
            if isinstance(segment, Image):
                order.append("image")
            elif isinstance(segment, Plain) and segment.text.strip() in {
                "图注 A",
                "图注 B",
            }:
                order.append(segment.text.strip())
    assert order == ["image", "图注 A", "image", "图注 B"]


@pytest.mark.asyncio
async def test_over_2000_under_5000_sends_single_card_then_merged_forward_without_md(
    make_parser_config, monkeypatch, tmp_path: Path
):
    config = make_parser_config("zhihu")
    config.send.card_text_limit = 2000
    config.send.markdown_threshold = 5000
    config.send.forward_threshold = 10  # 即使低于阈值，超 2000 字仍强制合并转发
    sender = _make_sender(config)
    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", _FakeAioEvent)

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    photo_path = tmp_path / "photo.png"
    photo_path.write_bytes(b"photo")
    rendered_posts: list[Post] = []

    async def fake_render(post: Post, **kwargs):
        rendered_posts.append(post)
        return RenderedCard((card_path,), frozenset())

    monkeypatch.setattr(sender.renderer, "render_card_styled", fake_render)

    long_body = ("这是用来测试长文截断的段落内容。" * 200)  # 3000 字
    post = Post(
        Platform("zhihu", "Zhihu"),
        title="三千字长文",
        contents=[TextContent(long_body), ImageContent(MediaSource.from_path(photo_path))],
    )
    event = _FakeAioEvent()

    assert await sender.send_post(cast(AstrMessageEvent, event), post)

    # 1) 单张预览卡，且正文被自然截断并带合并转发提示
    assert len(rendered_posts) == 1
    card_text = rendered_posts[0].contents[0].text
    assert "完整内容见下方合并转发" in card_text
    assert len(card_text) < 2100

    # 2) 发送顺序：第 1 条单张预览卡，第 2 条合并转发（无 .md 文件）
    assert len(event.sent) == 2
    assert len(event.sent[0]) == 1 and isinstance(event.sent[0][0], Image)
    assert len(event.sent[1]) == 1 and isinstance(event.sent[1][0], Nodes)

    nodes = event.sent[1][0].nodes
    text_chunks = [
        seg.text
        for node in nodes
        for seg in node.content
        if isinstance(seg, Plain)
    ]
    image_segs = [
        seg
        for node in nodes
        for seg in node.content
        if isinstance(seg, Image)
    ]
    assert len(text_chunks) >= 3  # 3000 字按 1200 字切至少 3 段
    assert all(len(chunk) <= FORWARD_TEXT_LIMIT for chunk in text_chunks)
    assert "三千字长文" in text_chunks[0]
    assert len(image_segs) == 1
    assert not any(isinstance(seg, File) for chain in event.sent for seg in chain)


@pytest.mark.asyncio
async def test_over_5000_sends_card_then_merged_forward_then_markdown_file(
    make_parser_config, monkeypatch, tmp_path: Path
):
    config = make_parser_config("cnblogs")
    config.send.card_text_limit = 2000
    config.send.markdown_threshold = 5000
    config.send.forward_threshold = 10
    sender = _make_sender(config)
    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", _FakeAioEvent)

    card_path = tmp_path / "card.jpg"
    card_path.write_bytes(b"card")
    monkeypatch.setattr(
        sender.renderer,
        "render_card_styled",
        AsyncMock(return_value=RenderedCard((card_path,), frozenset())),
    )

    body_text = "这是一段用于测试超过五千字的文章正文。" * 320  # 5760 字
    post = Post(
        Platform("cnblogs", "CNBlogs"),
        title="超长技术长文",
        contents=[TextContent(body_text)],
    )
    event = _FakeAioEvent()

    assert await sender.send_post(cast(AstrMessageEvent, event), post)

    # 顺序严格为：1) 单张 2000 字预览卡 → 2) 完整正文合并转发 → 3) 独立 .md 文件
    assert len(event.sent) == 3
    assert isinstance(event.sent[0][0], Image)
    assert isinstance(event.sent[1][0], Nodes)
    assert isinstance(event.sent[2][0], File)
    md_file: File = event.sent[2][0]
    assert md_file.name == "超长技术长文.md"

    # 合并转发中仍包含完整正文（按 1200 字分段）
    nodes = event.sent[1][0].nodes
    forwarded_plain = "".join(
        seg.text for node in nodes for seg in node.content if isinstance(seg, Plain)
    )
    assert body_text in forwarded_plain
    assert all(
        len(seg.text) <= FORWARD_TEXT_LIMIT
        for node in nodes
        for seg in node.content
        if isinstance(seg, Plain)
    )

    # 附发的 .md 文件内容也包含标题和完整正文
    md_path = Path(await md_file.get_file())
    md_content = md_path.read_text(encoding="utf-8")
    assert "# 超长技术长文" in md_content
    assert body_text in md_content
