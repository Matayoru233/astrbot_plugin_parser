"""全平台长文规则与发送配置字段的测试。"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from data.plugins.astrbot_plugin_parser.core.config import SendConfig
from data.plugins.astrbot_plugin_parser.core.long_text import (
    CARD_TEXT_LIMIT,
    apply_long_text_rule,
    split_card_text,
    split_forward_text,
    truncate_text,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import BaseParser
from data.plugins.astrbot_plugin_parser.core.service import ParserService


def make_result(
    text: str, images: int = 0, *, tmp_path: Path, title: str = ""
) -> ParseResult:
    contents = [
        ImageContent(MediaSource.from_path(tmp_path / f"img{i}.jpg"))
        for i in range(images)
    ]
    return ParseResult(platform=Platform("test", "Test"), title=title, text=text, contents=contents)


def test_short_body_keeps_card_and_media(tmp_path):
    result = make_result("很短的正文", 2, tmp_path=tmp_path)

    assert apply_long_text_rule(result, limit=2000) is False
    assert result.text == "很短的正文"
    assert result.card_truncated is False
    assert result.send_groups == []


def test_long_body_forwards_full_text_and_every_image(tmp_path):
    body = "甲" * 2600
    result = make_result(body, 2, tmp_path=tmp_path)

    assert apply_long_text_rule(result, limit=2000) is True
    assert result.card_truncated is True
    assert "正文共 2600 字" in result.text
    assert len(result.text) < len(body)

    texts = [item for item in result.contents if isinstance(item, TextContent)]
    assert "".join(item.text for item in texts) == body
    assert all(len(item.text) <= 1200 for item in texts)
    assert sum(isinstance(item, ImageContent) for item in result.contents) == 2
    assert result.send_groups[0].forward is True
    assert result.send_groups[0].contents == result.contents


def test_zero_limit_disables_truncation(tmp_path):
    body = "乙" * 2600
    result = make_result(body, 1, tmp_path=tmp_path)

    assert apply_long_text_rule(result, limit=0) is False
    assert result.text == body
    assert result.card_truncated is False


def test_already_truncated_result_is_untouched(tmp_path):
    body = "丙" * 2600
    result = make_result(body, 1, tmp_path=tmp_path)
    result.card_truncated = True

    assert apply_long_text_rule(result, limit=2000) is False
    assert result.text == body


def test_multi_card_result_is_untouched(tmp_path):
    body = "丁" * 2600
    result = make_result(body, 0, tmp_path=tmp_path)
    card = ParseResult(platform=Platform("test", "Test"), title="原文", text="卡片正文")
    result.send_groups = [SendGroup(contents=[], render_card=True, card=card)]

    assert apply_long_text_rule(result, limit=2000) is False
    assert len(result.send_groups) == 1


def test_media_anchored_text_is_truncated_in_document_order(tmp_path):
    """微博文章与 B站图文动态的配文也参与统计，超限时同样截断。"""
    image = GraphicsContent(
        MediaSource.from_path(tmp_path / "p1.jpg"), text="第一段配文" * 200
    )
    trailing = "尾" * 2000
    result = ParseResult(
        platform=Platform("test", "Test"),
        title="标题",
        text=trailing,
        contents=[image],
    )

    # 标题 + 配文 + 文末段落合计超过 2000 字
    assert apply_long_text_rule(result, limit=2000) is True
    assert result.card_truncated is True
    assert "完整内容见下方合并转发" in result.text

    # 卡片预览仍是「标题 + 配文 + 文末」的原文顺序

    # 转发内容里文字与图片都还在，且文字按原文顺序分段
    forwarded = "".join(
        item.text for item in result.contents if isinstance(item, TextContent)
    )
    # 标题只在卡片预览里出现过，转发全文也必须带上
    assert forwarded.startswith("标题")
    assert "第一段配文" in forwarded
    assert trailing in forwarded
    assert sum(isinstance(item, ImageContent) for item in result.contents) == 1
    assert result.send_groups[0].forward is True


def test_graphics_caption_stays_next_to_its_picture(tmp_path):
    """配文摊平后仍紧跟自己的图片，不能全部堆到最前面。"""
    result = ParseResult(
        platform=Platform("test", "Test"),
        title="",
        text="",
        contents=[
            GraphicsContent(
                MediaSource.from_path(tmp_path / "a.jpg"), text="甲" * 1200
            ),
            GraphicsContent(
                MediaSource.from_path(tmp_path / "b.jpg"), text="乙" * 1200
            ),
        ],
    )

    assert apply_long_text_rule(result, limit=2000) is True

    kinds = [type(item).__name__ for item in result.contents]
    assert kinds[0] == "TextContent"
    assert "ImageContent" in kinds
    text_blocks = [
        item.text for item in result.contents if isinstance(item, TextContent)
    ]
    joined = "".join(text_blocks)
    assert joined.index("甲") < joined.index("乙")


def test_title_only_caption_is_truncated(tmp_path):
    """抖音 / 快手 / 视频号等把文案全放 title，text 为空，也必须走长文规则。"""
    caption = "庚" * 2600
    result = ParseResult(
        platform=Platform("test", "Test"),
        title=caption,
        text="",
        contents=[ImageContent(MediaSource.from_path(tmp_path / "a.jpg"))],
    )

    assert apply_long_text_rule(result, limit=2000) is True
    assert result.card_truncated is True
    # 卡片只留预览，标题清空避免重复渲染
    assert result.title == ""
    assert "正文共 2600 字" in result.text

    forwarded = "".join(
        item.text for item in result.contents if isinstance(item, TextContent)
    )
    assert forwarded == caption


def test_title_and_text_are_joined_for_the_limit(tmp_path):
    """标题与正文合计超过上限时，两者都要进转发，顺序是标题在前。"""
    title = "标题" * 400  # 800 字
    body = "正文" * 800  # 1600 字，合计 2400 超过 2000
    result = ParseResult(
        platform=Platform("test", "Test"),
        title=title,
        text=body,
        contents=[ImageContent(MediaSource.from_path(tmp_path / "b.jpg"))],
    )

    assert apply_long_text_rule(result, limit=2000) is True

    forwarded = "".join(
        item.text for item in result.contents if isinstance(item, TextContent)
    )
    assert forwarded.startswith(title)
    assert body in forwarded
    # 分段时换行本身作为切点被 strip 掉，所以是两段正文直接相接
    assert len(forwarded) == len(title) + len(body)


def test_short_title_with_long_text_keeps_title_out_of_forward(tmp_path):
    """标题很短、正文超限时，转发的仍是「标题 + 正文」整段。"""
    body = "辛" * 2600
    result = ParseResult(
        platform=Platform("test", "Test"),
        title="短标题",
        text=body,
        contents=[],
    )

    assert apply_long_text_rule(result, limit=2000) is True
    forwarded = "".join(
        item.text for item in result.contents if isinstance(item, TextContent)
    )
    assert forwarded.startswith("短标题")
    assert body in forwarded


def test_extra_text_group_is_kept(tmp_path):
    body = "戊" * 2600
    result = make_result(body, 1, tmp_path=tmp_path)
    result.send_groups = [
        SendGroup(contents=list(result.contents)),
        SendGroup(contents=[TextContent("蓝色链接提示")]),
    ]

    assert apply_long_text_rule(result, limit=2000) is True
    assert len(result.send_groups) == 2
    assert result.send_groups[0].forward is True
    assert result.send_groups[1].contents[0].text == "蓝色链接提示"


def test_media_only_group_survives_long_text_rewrite(tmp_path):
    """Pixiv 原图/PDF 只在 send_groups 里，长文改写不能把它们丢掉。"""
    body = "壬" * 2600
    cover = ImageContent(MediaSource.from_path(tmp_path / "cover.jpg"))
    originals = [
        ImageContent(MediaSource.from_path(tmp_path / f"page{i}.jpg"))
        for i in range(2)
    ]
    result = ParseResult(
        platform=Platform("pixiv", "Pixiv"),
        text=body,
        contents=[cover],
        send_groups=[SendGroup(contents=originals)],
    )

    assert apply_long_text_rule(result, limit=2000) is True

    assert result.send_groups[0].contents == result.contents
    preserved_media = [
        content
        for group in result.send_groups[1:]
        for content in group.contents
        if isinstance(content, ImageContent)
    ]
    assert preserved_media == originals


def test_media_already_in_contents_is_not_sent_twice(tmp_path):
    """原组里与转发正文相同的封面要去重，只保留额外媒体。"""
    body = "癸" * 2600
    cover = ImageContent(MediaSource.from_path(tmp_path / "cover.jpg"))
    extra = ImageContent(MediaSource.from_path(tmp_path / "extra.jpg"))
    result = ParseResult(
        platform=Platform("test", "Test"),
        text=body,
        contents=[cover],
        send_groups=[SendGroup(contents=[cover, extra])],
    )

    assert apply_long_text_rule(result, limit=2000) is True

    preserved = [
        content
        for group in result.send_groups[1:]
        for content in group.contents
        if isinstance(content, ImageContent)
    ]
    assert preserved == [extra]


def test_empty_card_group_is_dropped(tmp_path):
    body = "己" * 2600
    result = make_result(body, 1, tmp_path=tmp_path)
    result.send_groups = [
        SendGroup(contents=[], render_card=True),
        SendGroup(contents=list(result.contents)),
    ]

    assert apply_long_text_rule(result, limit=2000) is True
    assert len(result.send_groups) == 1
    assert result.send_groups[0].forward is True


def test_split_helpers_share_sentence_boundary_behaviour():
    preview = split_card_text("甲" * 2600, 2000)
    assert preview.startswith("甲" * 2000)

    shown, rest = truncate_text("甲" * 2600, 2000)
    assert shown == "甲" * 2000
    assert rest == "甲" * 600

    assert split_forward_text("甲" * 8 + "\n" + "乙" * 8, 10) == ["甲" * 8, "乙" * 8]


def test_send_schema_matches_config_fields():
    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
            encoding="utf-8-sig"
        )
    )
    declared = set(SendConfig.__annotations__)
    assert set(schema["send"]["items"]) == declared
    assert schema["send"]["items"]["card_text_limit"]["default"] == 2000
    # 分段字数按 QQ 单条消息上限写死，不开放配置
    assert "forward_text_limit" not in schema["send"]["items"]


def test_missing_global_limit_falls_back_to_default(make_parser_config):
    """旧配置没有该字段时对象上是 None，不能当成 0（0 = 不限制）。"""
    body = "庚" * 2600
    config = make_parser_config("test")
    config.send.card_text_limit = None
    service = ParserService(config)
    service._parsers = {}
    result = ParseResult(
        platform=Platform("test", "Test"), title="标题", text=body
    )

    service._apply_long_text(result)

    assert result.card_truncated is True
    assert len(result.text) < len(body)


def test_zero_global_limit_keeps_full_text(make_parser_config):
    body = "辛" * 2600
    config = make_parser_config("test")
    config.send.card_text_limit = 0
    service = ParserService(config)
    service._parsers = {}
    result = ParseResult(
        platform=Platform("test", "Test"), title="标题", text=body
    )

    service._apply_long_text(result)

    assert result.card_truncated is False
    assert result.text == body


def test_platform_limit_overrides_global(make_parser_config):
    body = "壬" * 2600
    config = make_parser_config("test")
    config.send.card_text_limit = 0
    service = ParserService(config)
    service._parsers = {"test": SimpleNamespace(mycfg=SimpleNamespace(card_text_limit=100))}
    result = ParseResult(
        platform=Platform("test", "Test"), title="标题", text=body
    )

    service._apply_long_text(result)

    assert result.card_truncated is True


def test_xiaoheihe_zero_platform_limit_follows_global(make_parser_config):
    """小黑盒配置 0 的语义是跟随全局上限，不能当成不限制。"""
    body = "癸" * 2600
    config = make_parser_config("xiaoheihe")
    config.send.card_text_limit = 2000
    service = ParserService(config)
    service._parsers = {
        "xiaoheihe": SimpleNamespace(mycfg=SimpleNamespace(card_text_limit=0))
    }
    result = ParseResult(
        platform=Platform("xiaoheihe", "小黑盒"), title="标题", text=body
    )

    service._apply_long_text(result)

    assert result.card_truncated is True


@pytest.mark.asyncio
async def test_message_flow_applies_long_text_rule(make_parser_config):
    """QQ 消息入口也必须走长文规则，不能只有 WebUI 生效。"""
    from data.plugins.astrbot_plugin_parser.core.parsers.base import handle

    body = "癸" * 2600

    class FakeParser(BaseParser):
        platform: ClassVar[Platform] = Platform("fakelong", "FakeLong")

        def __init__(self, config):
            self.cfg = config

        @handle("fake.test", r"fake\.test/\d+")
        async def _parse_fake(self, searched):
            return ParseResult(
                platform=self.platform, title="标题", text=body
            )

        async def close_session(self):
            return None

    config = make_parser_config("fakelong")
    config.send.card_text_limit = 2000
    service = ParserService(config)
    parser = FakeParser(config)
    service._parser_map = dict(FakeParser._key_patterns and {
        keyword: parser for keyword, _ in FakeParser._key_patterns
    })
    service._parsers = {"fakelong": parser}
    service._key_patterns = list(FakeParser._key_patterns)

    result = await service.parse_message("fake.test/1", "session")

    assert result is not None
    assert result.card_truncated is True
    assert len(result.text) < len(body)
    assert CARD_TEXT_LIMIT == 2000
