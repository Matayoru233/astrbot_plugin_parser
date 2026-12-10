"""Read metadata from Douyin's public live pages."""

import json
import re
from collections.abc import Iterator
from typing import Any


def find_live_room(html: str) -> dict[str, Any]:
    """Look for a room object in the live page's embedded React data.

    Args:
        html: Public web live page or share reflow page.

    Returns:
        The first room object found, or an empty dictionary.
    """
    scripts: Iterator[re.Match[str]] = re.finditer(
        r"self\.__(?:rsc|pace)_f\.push\((.*?)\)</script>", html, re.DOTALL
    )
    for script in scripts:
        try:
            pending = [json.loads(script[1])]
        except (ValueError, RecursionError):
            continue
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                data = value.get("data")
                if isinstance(data, dict) and isinstance(data.get("room"), dict):
                    return data["room"]
                pending.extend(reversed(value.values()))
            elif isinstance(value, list):
                pending.extend(reversed(value))
            elif isinstance(value, str):
                try:
                    pending.append(
                        json.loads(value.partition(":")[2] if ":" in value else value)
                    )
                except (ValueError, RecursionError):
                    continue
    return {}
