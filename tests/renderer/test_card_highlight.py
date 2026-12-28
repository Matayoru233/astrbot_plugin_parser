"""卡片蓝字高亮、外圆角阴影样式、双语译文在上布局与配置迁移回归测试。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import blitz_py
import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    Comment,
    Platform,
    Post,
    TextContent,
    Translation,
)
from data.plugins.astrbot_plugin_parser.core.parsers.xiaohongshu.parser import (
    _note_body,
)
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.scripts.migrate_config import migrate


def test_plain_text_markdown_links_links_tags_and_mentions():
    rendered = str(
        PostCardRenderer._inline_markdown("看 https://a.com/x。和 #话题 以及 @某人")
    )

    assert (
        rendered
        == '看 <a href="https://a.com/x">https://a.com/x</a>。和 '
        '<a href="#">#话题</a> 以及 <a href="#">@某人</a>'
    )
    assert 'class="hl"' not in rendered


def test_plain_text_markdown_escapes_html_and_literal_markdown():
    rendered = str(
        PostCardRenderer._inline_markdown("<b>原文</b> *原样* #标签")
    )

    assert "&lt;b&gt;原文&lt;/b&gt; *原样*" in rendered
    assert '<a href="#">#标签</a>' in rendered


def test_plain_text_markdown_handles_adjacent_and_punctuated_hashtags():
    adjacent = str(PostCardRenderer._inline_markdown("#搞笑#开心#动图#视频#"))
    assert adjacent == (
        '<a href="#">#搞笑</a>'
        '<a href="#">#开心</a>'
        '<a href="#">#动图</a>'
        '<a href="#">#视频#</a>'
    )

    closed = str(PostCardRenderer._inline_markdown("#搞笑#，然后#开心!"))
    assert '<a href="#">#搞笑#</a>，然后' in closed
    assert '<a href="#">#开心!</a>' in closed

    with_emoji = str(PostCardRenderer._inline_markdown("#搞笑#😊"))
    assert with_emoji == '<a href="#">#搞笑</a><a href="#">#😊</a>'


def test_plain_text_markdown_handles_cjk_punctuation_and_trailing_close():
    assert str(PostCardRenderer._inline_markdown("#搞笑#。")) == '<a href="#">#搞笑#</a>。'
    assert str(PostCardRenderer._inline_markdown("#搞笑#，")) == '<a href="#">#搞笑#</a>，'
    assert str(PostCardRenderer._inline_markdown("#搞笑#！")) == '<a href="#">#搞笑#</a>！'
    assert str(PostCardRenderer._inline_markdown("#搞笑#、#开心#")) == (
        '<a href="#">#搞笑#</a>、<a href="#">#开心#</a>'
    )
    assert str(PostCardRenderer._inline_markdown("#搞笑#…")) == '<a href="#">#搞笑#</a>…'
    assert str(PostCardRenderer._inline_markdown("#搞笑#」")) == '<a href="#">#搞笑#</a>」'
    assert str(PostCardRenderer._inline_markdown("#搞笑#!")) == '<a href="#">#搞笑#</a>!'
    assert str(PostCardRenderer._inline_markdown("#搞笑#.")) == '<a href="#">#搞笑#</a>.'


def test_markdown_blocks_linkify_text_nodes_and_skip_links_and_code():
    markdown = (
        "[#好物分享](https://www.xiaohongshu.com/page/topics/1)"
        " #睡眠 #日常 `#代码里不变` https://example.com/a @某人"
    )
    rendered = "".join(PostCardRenderer._markdown_blocks(markdown))

    assert (
        '<a href="https://www.xiaohongshu.com/page/topics/1">#好物分享</a>'
        in rendered
    )
    assert rendered.count("<a ") == 5
    assert '<a href="#">#睡眠</a>' in rendered
    assert '<a href="#">#日常</a>' in rendered
    assert "<code>#代码里不变</code>" in rendered
    assert '<a href="https://example.com/a">https://example.com/a</a>' in rendered
    assert '<a href="#">@某人</a>' in rendered
    assert 'class="hl"' not in rendered


def test_xiaohongshu_note_body_builds_markdown_without_highlight_spans():
    plain_body = _note_body(
        "#搞笑[话题]##Poppin Party[话题]#后面正文",
        {"搞笑": "", "Poppin Party": ""},
    )
    assert plain_body.text == "#搞笑#Poppin Party后面正文"
    assert not hasattr(plain_body, "highlight_spans")
    plain_html = "".join(PostCardRenderer._markdown_blocks(plain_body.markdown))
    assert '<a href="#">#搞笑</a><a href="#">#Poppin Party</a>后面正文' in plain_html

    mixed_body = _note_body(
        "#好物分享[话题]##睡眠[话题]# #Poppin Party[话题]#正文",
        {
            "好物分享": "https://www.xiaohongshu.com/page/topics/6a1234567890abcdef123456",
            "睡眠": "",
            "Poppin Party": "",
        },
    )
    assert mixed_body.text == "#好物分享#睡眠 #Poppin Party正文"
    assert mixed_body.markdown
    mixed_html = "".join(PostCardRenderer._markdown_blocks(mixed_body.markdown))
    assert (
        '<a href="https://www.xiaohongshu.com/page/topics/6a1234567890abcdef123456">'
        "#好物分享</a>"
    ) in mixed_html
    assert '<a href="#">#睡眠</a>' in mixed_html
    assert '<a href="#">#Poppin Party</a>' in mixed_html
    assert "正文" in mixed_html


@pytest.mark.asyncio
async def test_comment_body_highlights_links_tags_and_mentions(
    make_parser_config, plugin_dir: Path, monkeypatch
):
    config = make_parser_config("bilibili")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    post = Post(
        platform=Platform("bilibili", "Bilibili"),
        contents=[TextContent("Body")],
        comments=[
            Comment(
                "Reader",
                contents=(
                    TextContent(
                        "【用户说我前端再开发不好，就炒了我】 https://b23.tv/Rd3t4ee "
                        "#话题 @某人"
                    ),
                ),
            )
        ],
    )
    captured: list[str] = []
    render_png = blitz_py.render_png

    def capture_markup(markup, **options):
        captured.append(markup)
        return render_png(markup, **options)

    monkeypatch.setattr(blitz_py, "render_png", capture_markup)
    rendered = await renderer.render_card(post)

    assert rendered is not None
    (markup,) = captured
    assert (
        '<a href="https://b23.tv/Rd3t4ee">https://b23.tv/Rd3t4ee</a>' in markup
    )
    assert '<a href="#">#话题</a>' in markup
    assert '<a href="#">@某人</a>' in markup
    assert 'class="hl"' not in markup


@pytest.mark.asyncio
async def test_bilingual_card_places_translation_above_original(
    make_parser_config, plugin_dir: Path
):
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
    config.send.card_theme = "comfortable_rounded"
    config.translate.enable = True
    config.translate.card_auto = True
    config.translate.card_mode = "bilingual"
    renderer = PostCardRenderer(config, ParserService(config))
    renderer.load_resources()
    body = TextContent("Original body #tag")
    post = Post(
        platform=Platform("x", "X"),
        title="Original Title",
        contents=[body],
    )

    rendered = await renderer.render_card_styled(
        post,
        translations={
            id(body): Translation("中文正文 #话题", source_language="英文")
        },
    )

    assert rendered is not None
    assert len(rendered.paths) == 1
    with Image.open(rendered.paths[0]) as image:
        assert image.format == "JPEG"
        # Outer background margin (28px) should be soft gray-white (#f0f2f5) at corner
        r, g, b = image.getpixel((0, 0))
        assert 235 <= r <= 255 and 235 <= g <= 255 and 235 <= b <= 255


def test_migrate_config_moves_keys_enables_translate_and_is_idempotent(
    plugin_dir: Path,
):
    schema_path = plugin_dir / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    legacy = {
        "rules": {
            "whitelist": ["g1"],
            "blacklist": [],
            "arbiter": True,
            "require_at_in_group": False,
            "enable_reply_parse": False,
            "quote_card_no_wake": True,
            "search_card_fallback": True,
            "debounce_interval": 30,
            "source_max_size": 320,
            "source_max_minute": 20,
            "max_comments": 3,
        },
        "search": {
            "result_limit": 18,
            "cards_per_row": 3,
            "timeout": 60,
            "recall_results": True,
        },
        "send": {
            "render_card": True,
            "forward_threshold": 3,
            "audio_to_file": True,
            "show_download_fail_tip": True,
            "card_text_limit": 2000,
            "quality_prompt_timeout": 30,
        },
        "network": {
            "common_timeout": 15,
            "download_timeout": 600,
            "download_retry_times": 3,
            "proxy": "http://127.0.0.1:7897",
        },
        "parsers_template": [
            {
                "__template_key": "bilibili",
                "enable": True,
                "use_proxy": False,
                "cookies": "SESSDATA=keepme",
                "video_codec_list": ["AVC", "AV1", "HEV"],
                "video_quality": "_720P",
                "block_pcdn": True,
                "video_codecs": "AVC",
                "search_count": 18,
            },
            {
                "__template_key": "x",
                "enable": True,
                "use_proxy": True,
                "cookies": "",
                "enable_translate": True,
            },
            {
                "__template_key": "pixiv",
                "enable": True,
                "use_proxy": True,
                "cookies": "PHPSESSID=keep_pixiv",
                "allow_r18": True,
                "enable_translate": True,
            },
        ],
    }

    changes = migrate(legacy, schema)

    assert changes
    assert legacy["network"]["source_max_size"] == 320
    assert legacy["network"]["source_max_minute"] == 20
    assert legacy["collection"]["max_comments"] == 3
    assert legacy["collection"]["search_count"] == 18
    assert legacy["send"]["recall_results"] is True
    assert legacy["send"]["card_page_height"] == 5000
    assert legacy["send"]["card_text_limit"] == 2000
    assert legacy["send"]["markdown_threshold"] == 5000
    assert legacy["send"]["quality_prompt_timeout"] == 30
    assert legacy["translate"]["enable"] is True
    assert legacy["translate"]["card_auto"] is True
    assert legacy["translate"]["card_mode"] == "bilingual"
    assert legacy["translate"]["target_language"] == "zh"
    assert "web_on_demand" not in legacy["translate"]
    assert "search" not in legacy

    by_key = {e["__template_key"]: e for e in legacy["parsers_template"]}
    assert by_key["bilibili"]["cookies"] == "SESSDATA=keepme"
    assert by_key["pixiv"]["cookies"] == "PHPSESSID=keep_pixiv"
    assert by_key["pixiv"]["allow_r18"] is True
    assert "lofter" in by_key and "coolapk" in by_key and "telegram" in by_key
    assert by_key["telegram"]["enable"] is False
    assert "ncm" in by_key and "qqmusic" in by_key

    # Second run must be a pure no-op
    snapshot = copy.deepcopy(legacy)
    assert migrate(legacy, schema) == []
    assert legacy == snapshot


def test_migrate_config_only_infers_translation_from_enabled_legacy_parser(
    plugin_dir: Path,
):
    schema = json.loads((plugin_dir / "_conf_schema.json").read_text(encoding="utf-8"))
    legacy = {
        "parsers_template": [
            {"__template_key": "x", "enable": False, "enable_translate": True},
            {"__template_key": "pixiv", "enable": True, "enable_translate": True},
        ]
    }

    migrate(legacy, schema)

    assert legacy["translate"]["enable"] is True
    assert legacy["translate"]["card_auto"] is True

    explicit = {
        "translate": {"enable": False, "card_auto": False},
        "parsers_template": [
            {"__template_key": "x", "enable": False, "enable_translate": True}
        ],
    }
    migrate(explicit, schema)
    assert explicit["translate"]["enable"] is False
    assert explicit["translate"]["card_auto"] is False


def test_migrate_config_uses_initial_platform_defaults_for_missing_fields(
    plugin_dir: Path,
):
    schema = json.loads((plugin_dir / "_conf_schema.json").read_text(encoding="utf-8"))
    legacy = {
        "parsers_template": [
            {"__template_key": "pixiv", "cookies": "keep"},
            {"__template_key": "github"},
        ]
    }

    migrate(legacy, schema)

    by_key = {entry["__template_key"]: entry for entry in legacy["parsers_template"]}
    assert by_key["pixiv"]["enable"] is False
    assert by_key["github"]["use_proxy"] is True


def test_migrate_config_normalizes_null_destination_group(plugin_dir: Path):
    schema = json.loads((plugin_dir / "_conf_schema.json").read_text(encoding="utf-8"))
    legacy = {"rules": {"max_comments": 3}, "collection": None}

    changes = migrate(legacy, schema)

    assert legacy["collection"]["max_comments"] == 3
    assert legacy["rules"].get("max_comments") is None
    assert any("normalize collection" in change for change in changes)
