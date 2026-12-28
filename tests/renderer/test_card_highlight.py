"""卡片蓝字高亮、外圆角阴影样式、双语译文在上布局与配置迁移回归测试。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.models import (
    Platform,
    Post,
    TextContent,
    Translation,
)
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.scripts.migrate_config import migrate


def test_highlight_html_colors_links_tags_and_mentions():
    rendered = str(
        PostCardRenderer._highlight_html("看 https://a.com/x。和 #话题 以及 @某人")
    )

    assert '<span class="hl">https://a.com/x</span>。' in rendered
    assert '<span class="hl">#话题</span>' in rendered
    assert '<span class="hl">@某人</span>' in rendered


def test_highlight_html_escapes_html_and_highlights_tags():
    rendered = str(PostCardRenderer._highlight_html("<b>原文</b> #标签"))

    assert "&lt;b&gt;原文&lt;/b&gt;" in rendered
    assert '<span class="hl">#标签</span>' in rendered


@pytest.mark.asyncio
async def test_bilingual_card_places_translation_above_original(
    make_parser_config, plugin_dir: Path
):
    config = make_parser_config("x")
    config.font_path = plugin_dir / "resources" / "HYSongYunLangHeiW-1.ttf"
    config.logo_dir = plugin_dir / "views" / "parser" / "logos"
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
