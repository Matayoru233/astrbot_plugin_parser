"""分享卡片链接提取的回归用例。"""

import json

from data.plugins.astrbot_plugin_parser.core.utils.share import extract_json_url


def test_music_card_prefers_page_url_over_direct_link():
    """音乐卡片同时带 jumpUrl 与 musicUrl 时，不能拿直链去跳过音质选择。"""
    card = {
        "app": "com.tencent.structmsg",
        "meta": {
            "music": {
                "title": "BRAVE JEWEL",
                "jumpUrl": "https://music.163.com/song?id=1234567",
                "musicUrl": (
                    "https://music.163.com/song/media/outer/url?id=1234567.mp3"
                ),
            }
        },
    }

    assert extract_json_url(json.dumps(card)) == (
        "https://music.163.com/song?id=1234567"
    )


def test_music_card_keeps_direct_link_as_last_resort():
    """卡片只有直链时仍要能用，不能直接丢弃。"""
    card = {
        "meta": {
            "music": {
                "musicUrl": "https://music.163.com/song/media/outer/url?id=999.mp3"
            }
        }
    }

    assert extract_json_url(json.dumps(card)) == (
        "https://music.163.com/song/media/outer/url?id=999.mp3"
    )


def test_nested_fallback_skips_direct_media():
    """字段结构不认识时，扫描结果里优先返回页面地址而不是 .mp3 直链。"""
    card = {
        "app": "com.example.unknown",
        "meta": {"detail": {"extra": "https://cdn.example.com/a.mp3"}},
        "extra": {"page": "https://music.163.com/song?id=42"},
    }

    assert extract_json_url(json.dumps(card)) == "https://music.163.com/song?id=42"


def test_bilibili_card_still_preferred():
    card = {
        "meta": {
            "detail_1": {
                "qqdocurl": "https://b23.tv/abcdefg",
                "url": "https://example.com/other",
            }
        }
    }

    assert extract_json_url(json.dumps(card)) == "https://b23.tv/abcdefg"
