"""Add the keys of this rebuild to an existing plugin config file.

The rebuilt plugin adds a few config keys: the long-text limit, the music
quality timeout, the music parsers, and the translation switch. AstrBot keeps
an old saved config as it is, so the new keys stay missing until they are added.

Usage:
    python scripts/migrate_config.py <config.json>          # show the changes
    python scripts/migrate_config.py <config.json> --write  # apply them

A backup is written next to the file before it changes.
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"

SEND_DEFAULTS: dict[str, Any] = {"quality_prompt_timeout": 30}
"""Keys added under ``send`` when they are missing."""

TRANSLATE_TARGETS = ("x", "pixiv")
"""Parsers that gained the translation switch."""


def _template_entry(schema: dict[str, Any], key: str) -> dict[str, Any]:
    """Build one parser entry from the schema's template and item defaults."""
    template = schema["parsers_template"]["templates"][key]
    entry: dict[str, Any] = {"__template_key": key}
    for name, item in template.get("items", {}).items():
        entry[name] = item.get("default")
    return entry


def migrate(config: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Add every missing key in place and return a short change list."""
    changes: list[str] = []

    send = config.setdefault("send", {})
    for key, value in SEND_DEFAULTS.items():
        if key not in send:
            send[key] = value
            changes.append(f"send.{key} = {value}")

    parsers = config.get("parsers_template")
    if isinstance(parsers, list):
        present = {
            entry.get("__template_key")
            for entry in parsers
            if isinstance(entry, dict)
        }
        for key in ("ncm", "qqmusic"):
            if key in present:
                continue
            try:
                parsers.append(_template_entry(schema, key))
            except KeyError:
                continue
            changes.append(f"parsers_template += {key}")
        for entry in parsers:
            if not isinstance(entry, dict):
                continue
            if entry.get("__template_key") in TRANSLATE_TARGETS and (
                "enable_translate" not in entry
            ):
                entry["enable_translate"] = True
                changes.append(
                    f"parsers_template[{entry['__template_key']}].enable_translate = True"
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

    backup = path.with_name(
        f"{path.name}.bak-{datetime.now():%Y%m%d-%H%M%S}"
    )
    shutil.copy2(path, backup)
    with path.open("w", encoding="utf-8-sig") as file:
        json.dump(config, file, ensure_ascii=False, indent=4)
        file.write("\n")
    print(f"\n已写入 {path}\n备份 {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
