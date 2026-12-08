"""旧版扁平配置迁移到 v2 分组的测试。"""

import json
from pathlib import Path

from data.plugins.astrbot_plugin_parser.core.config import migrate_flat_config

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_flat_config_moves_into_groups():
    config = {
        "whitelist": [],
        "blacklist": [],
        "arbiter": True,
        "require_at_in_group": False,
        "enable_reply_parse": True,
        "debounce_interval": 3,
        "source_max_size": 320,
        "source_max_minute": 30,
        "single_heavy_render_card": True,
        "forward_threshold": 3,
        "audio_to_file": True,
        "show_download_fail_tip": True,
        "quality_prompt_timeout": 30,
        "common_timeout": 30,
        "download_timeout": 120,
        "download_retry_times": 2,
        "proxy": "",
        "parsers_template": [],
    }

    migrated = migrate_flat_config(config)

    assert set(migrated) == {"send", "rules", "network"}
    # 旧开关映射到新名字，且保持原值（卡片不能因为升级被关掉）
    assert config["send"]["render_card"] is True
    assert "single_heavy_render_card" not in config
    assert config["send"]["forward_threshold"] == 3
    assert config["rules"]["source_max_size"] == 320
    assert config["network"]["download_retry_times"] == 2
    # 音质超时也并入发送设置
    assert config["send"]["quality_prompt_timeout"] == 30
    assert "quality_prompt_timeout" not in config
    assert config["parsers_template"] == []


def test_existing_group_is_kept():
    """新结构已存在时不能被旧键覆盖。"""
    config = {
        "send": {"render_card": False, "forward_threshold": 5},
        "single_heavy_render_card": True,
        "forward_threshold": 3,
    }

    migrate_flat_config(config)

    assert config["send"]["render_card"] is False
    assert config["send"]["forward_threshold"] == 5


def test_partial_migration_fills_missing_groups():
    config = {"send": {"render_card": True}, "common_timeout": 30, "proxy": ""}

    migrated = migrate_flat_config(config)

    assert migrated == ["network"]
    assert config["network"]["common_timeout"] == 30


def test_empty_config_is_noop():
    config: dict = {}
    assert migrate_flat_config(config) == []
    assert config == {}


def test_quality_timeout_belongs_to_send_group():
    """音质超时应放在「发送设置」里，而不是顶层单独一项。"""
    schema = json.loads(
        (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8-sig")
    )

    assert "quality_prompt_timeout" in schema["send"]["items"]
    assert "quality_prompt_timeout" not in schema


def test_missing_search_group_is_filled_before_first_use():
    """旧配置没有 search 组时，必须在构造期补齐。

    渲染器与选择等待都会读 cfg.search，缺了会抛 TypeError 让插件加载失败。
    """
    from data.plugins.astrbot_plugin_parser.core.config import ensure_search_defaults

    legacy = {"rules": {}, "send": {}, "network": {}, "parsers_template": []}

    assert ensure_search_defaults(legacy) is True
    assert set(legacy["search"]) == {
        "result_limit",
        "cards_per_row",
        "timeout",
        "recall_results",
    }
    assert legacy["search"]["timeout"] > 0

    # 已有该组时不覆盖用户设置
    legacy["search"]["timeout"] = 15
    assert ensure_search_defaults(legacy) is False
    assert legacy["search"]["timeout"] == 15
