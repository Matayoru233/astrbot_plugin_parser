"""Load bundled templates and styles for the chat renderers."""

from functools import cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, Template, select_autoescape

FALLBACK_FONT_FILENAME = "NotoSans-Regular.ttf"
"""Bundled fallback font (fork.2 rule) for symbols and extended Latin."""

FONT_FAMILY_CHAIN = (
    '"HYSongYunLangHeiW", "Noto Sans", "Segoe UI Emoji", "Apple Color Emoji", '
    '"Noto Color Emoji", "Yu Gothic Medium", "Meiryo", "MS Gothic", '
    '"Arial Unicode MS", sans-serif'
)
"""CSS font-family chain: bundled Noto Sans, color emoji, then Japanese and Unicode system fonts."""

ORIGINAL_FONT_FAMILY_CHAIN = (
    '"HYSongYunLangHeiW", "Noto Sans", "Yu Gothic Medium", "Meiryo", '
    '"MS Gothic", "Arial Unicode MS", sans-serif'
)
"""CSS font-family chain of the author's original card theme."""


def load_fallback_font(font_path: Path) -> bytes | None:
    """Read the bundled fallback font next to the configured main font.

    Args:
        font_path: Path to the configured primary font.

    Returns:
        Font bytes, or None when the optional fallback file is absent.
    """
    try:
        return (font_path.parent / FALLBACK_FONT_FILENAME).read_bytes()
    except OSError:
        return None


@cache
def load_theme(
    resource_dir: Path, name: str, theme: str = "original"
) -> tuple[Template, str]:
    """Load the template and CSS for a card, appending a theme's CSS overlay.

    Args:
        resource_dir: Plugin resources directory.
        name: Base filename shared by the HTML template and stylesheet.
        theme: Card theme key; non-default themes may add
            ``themes/<theme>/<name>.css`` overrides on top of the base styles.

    Returns:
        The compiled template and stylesheet text.
    """
    directory = resource_dir / "themes" / "default"
    environment = Environment(
        loader=FileSystemLoader(directory), autoescape=select_autoescape(("html",))
    )
    css = (directory / f"{name}.css").read_text(encoding="utf-8")
    if theme != "original":
        overlay = resource_dir / "themes" / theme / f"{name}.css"
        if overlay.is_file():
            css += "\n" + overlay.read_text(encoding="utf-8")
    return environment.get_template(f"{name}.html"), css
