"""Migrate an existing plugin config file from v2.2.7-fork.2 to v2.4.4-fork.

AstrBot keeps saved plugin config keys as-is across upgrades. When moving from
v2.2.7-fork.2 to v2.4.4-fork, several settings move to new sections (for example
``rules.source_max_size`` -> ``network.source_max_size`` and
``rules.max_comments`` -> ``collection.max_comments``), new groups such as
``collection`` and ``translate`` are introduced, and new platform entries are
available in ``_conf_schema.json``.

Usage:
    python scripts/migrate_config.py <config.json>          # dry-run preview
    python scripts/migrate_config.py <config.json> --write  # backup + write

The script is idempotent and preserves the UTF-8 BOM used by AstrBot.
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"

# v2.2.7 -> v2.4.4 cross-section key moves: (old_section, old_key, new_section, new_key)
KEY_MOVES: tuple[tuple[str, str, str, str], ...] = (
    ("rules", "source_max_size", "network", "source_max_size"),
    ("rules", "source_max_minute", "network", "source_max_minute"),
    ("rules", "max_comments", "collection", "max_comments"),
    ("search", "result_limit", "collection", "search_count"),
    ("search", "recall_results", "send", "recall_results"),
)

# Deprecated top-level sections / keys removed once migrated
DEPRECATED_TOP_LEVEL: tuple[str, ...] = ("search",)
DEPRECATED_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "send": ("render_card", "audio_to_file"),
    "translate": ("web_on_demand",),
}

# Normalize legacy display-name target languages to BCP 47 tags for v2.4.5+
TARGET_LANGUAGE_MAP: dict[str, str] = {
    "简体中文": "zh",
    "中文": "zh",
    "繁体中文": "zh-Hant",
    "繁體中文": "zh-Hant",
    "粤语": "yue",
    "英文": "en",
    "日文": "ja",
    "韩文": "ko",
}

# Deprecated per-parser keys from v2.2.7-fork.2 (kept harmless if left, cleaned for tidy UI)
DEPRECATED_PARSER_KEYS: dict[str, tuple[str, ...]] = {
    "bilibili": ("video_codecs", "search_count"),
    "douyin": ("search_count",),
    "xiaoheihe": ("show_body_text", "mixed_layout", "card_text_limit", "video_only"),
    "x": ("enable_translate",),
    "zhihu": ("card_text_limit",),
    "allcpp": ("show_work_content", "text_max_length"),
    "pixiv": ("max_page", "enable_translate"),
}


def _schema_section_defaults(schema: dict[str, Any], section: str) -> dict[str, Any]:
    """Read item defaults for one top-level object section from schema."""
    items = schema.get(section, {}).get("items", {})
    return {
        key: copy.deepcopy(meta.get("default"))
        for key, meta in items.items()
        if isinstance(meta, dict) and "default" in meta
    }


def _template_entry(schema: dict[str, Any], key: str) -> dict[str, Any]:
    """Build one parser entry from schema default list or template items."""
    for item in schema.get("parsers_template", {}).get("default", []):
        if isinstance(item, dict) and item.get("__template_key") == key:
            return copy.deepcopy(item)
    template = schema["parsers_template"]["templates"][key]
    entry: dict[str, Any] = {"__template_key": key}
    for name, meta in template.get("items", {}).items():
        if isinstance(meta, dict):
            entry[name] = copy.deepcopy(meta.get("default"))
    return entry


def migrate(config: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Migrate ``config`` in place to v2.4.4-fork format and return change notes."""
    changes: list[str] = []

    # Detect whether any parser previously enabled translation so we auto-enable
    # the new global translate section cleanly.
    parsers_raw = config.get("parsers_template")
    had_legacy_translate = False
    if isinstance(parsers_raw, list):
        had_legacy_translate = any(
            isinstance(entry, dict)
            and entry.get("enable") is True
            and entry.get("enable_translate") is True
            for entry in parsers_raw
        )

    # 1. Cross-section moves (preserve existing values in destination if already migrated)
    for old_sec, old_key, new_sec, new_key in KEY_MOVES:
        src = config.get(old_sec)
        if not isinstance(src, dict) or old_key not in src:
            continue
        dst = config.get(new_sec)
        if not isinstance(dst, dict):
            dst = {}
            config[new_sec] = dst
            changes.append(f"normalize {new_sec} to an object")
        val = src[old_key]
        if new_key not in dst:
            dst[new_key] = val
            src.pop(old_key)
            changes.append(f"{old_sec}.{old_key} -> {new_sec}.{new_key} ({val!r})")
        else:
            src.pop(old_key)
            changes.append(f"remove legacy {old_sec}.{old_key} (kept {new_sec}.{new_key})")

    # 2. Ensure top-level sections exist and fill missing defaults from schema
    for section in ("rules", "collection", "send", "network", "translate"):
        sec_defaults = _schema_section_defaults(schema, section)
        if not sec_defaults:
            continue
        sec_obj = config.get(section)
        created = not isinstance(sec_obj, dict)
        if created:
            sec_obj = {}
            config[section] = sec_obj
        for key, default_val in sec_defaults.items():
            if key not in sec_obj:
                sec_obj[key] = default_val
                changes.append(f"{section}.{key} = {default_val!r}")
        if section == "translate":
            if created and had_legacy_translate:
                sec_obj["enable"] = True
                sec_obj["card_auto"] = True
                sec_obj["card_mode"] = "bilingual"
                sec_obj["target_language"] = "zh"
                changes.append(
                    "translate: enabled global bilingual auto-translate (migrated from legacy enable_translate)"
                )
            elif (
                isinstance(raw_lang := sec_obj.get("target_language"), str)
                and raw_lang.strip() in TARGET_LANGUAGE_MAP
            ):
                mapped = TARGET_LANGUAGE_MAP[raw_lang.strip()]
                sec_obj["target_language"] = mapped
                changes.append(
                    f"translate.target_language: {raw_lang!r} -> {mapped!r}"
                )

    # 3. Clean up deprecated top-level sections / keys
    for old_sec in DEPRECATED_TOP_LEVEL:
        if old_sec in config:
            del config[old_sec]
            changes.append(f"remove legacy section {old_sec}")
    for section, keys in DEPRECATED_SECTION_KEYS.items():
        sec_obj = config.get(section)
        if not isinstance(sec_obj, dict):
            continue
        for key in keys:
            if key in sec_obj:
                del sec_obj[key]
                changes.append(f"remove legacy {section}.{key}")

    # 4. Migrate parsers_template entries (keep all user cookies/settings intact)
    parsers = config.get("parsers_template")
    if isinstance(parsers, list):
        templates = schema.get("parsers_template", {}).get("templates", {})
        defaults = {
            entry.get("__template_key"): entry
            for entry in schema.get("parsers_template", {}).get("default", [])
            if isinstance(entry, dict) and isinstance(entry.get("__template_key"), str)
        }
        present: set[str] = set()
        for entry in parsers:
            if not isinstance(entry, dict):
                continue
            key = entry.get("__template_key")
            if not isinstance(key, str):
                continue
            present.add(key)

            # Fill missing schema defaults for existing platform entries
            tpl_items = templates.get(key, {}).get("items", {})
            default_entry = defaults.get(key, {})
            for item_key, meta in tpl_items.items():
                if isinstance(meta, dict) and item_key not in entry and "default" in meta:
                    entry[item_key] = copy.deepcopy(
                        default_entry.get(item_key, meta["default"])
                    )
                    changes.append(
                        f"parsers_template[{key}].{item_key} = {entry[item_key]!r}"
                    )

            # Remove obsolete fork.2-only keys (never touch cookies/enable/use_proxy)
            for old_key in DEPRECATED_PARSER_KEYS.get(key, ()):
                if old_key in entry:
                    del entry[old_key]
                    changes.append(f"remove legacy parsers_template[{key}].{old_key}")

        # Append all new platforms defined in schema default list (preserving order)
        for default_entry in schema.get("parsers_template", {}).get("default", []):
            if not isinstance(default_entry, dict):
                continue
            key = default_entry.get("__template_key")
            if not isinstance(key, str) or key in present:
                continue
            parsers.append(_template_entry(schema, key))
            present.add(key)
            changes.append(
                f"parsers_template += {key} (enable={default_entry.get('enable')})"
            )

    return changes


def main(argv: list[str]) -> int:
    if not 1 <= len(argv) <= 2 or (len(argv) == 2 and argv[1] != "--write"):
        print(__doc__)
        return 2
    path = Path(argv[0])
    write = len(argv) == 2

    # AstrBot writes this file with a UTF-8 BOM; keep it.
    with path.open(encoding="utf-8-sig") as file:
        config = json.load(file)
    with SCHEMA_PATH.open(encoding="utf-8") as file:
        schema = json.load(file)

    changes = migrate(config, schema)
    if not changes:
        print("配置已是最新，无需改动")
        return 0
    for change in changes:
        print(f"- {change}")
    if not write:
        print("\n未写入。确认后加 --write 应用。")
        return 0

    backup = path.with_name(f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copy2(path, backup)
    with path.open("w", encoding="utf-8-sig") as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print(f"\n已写入 {path}\n备份 {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
