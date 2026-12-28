"""Render ordered post previews and paginate them to fit the chat."""

import asyncio
import re
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import datetime
from html import unescape
from itertools import groupby, islice
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import blitz_py
from markupsafe import Markup, escape
from PIL import Image, ImageDraw, ImageFilter

from astrbot.api import logger

from ..config import PluginConfig
from ..models import (
    AudioContent,
    Comment,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    MarkdownContent,
    MediaSource,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    Translation,
    VideoContent,
)
from ..utils.chat import (
    format_live_details,
    live_preview,
    reference_heading,
    reply_display_name,
)
from ..utils.counts import format_compact_count, interaction_count_labels
from ..utils.gallery import iter_content_items
from ..utils.markdown import render_markdown
from ..utils.time import format_duration, format_friendly_time
from .images import RenderImage, read_image
from .theme import load_fallback_font, load_theme

if TYPE_CHECKING:
    from ..service import ParserService

type _Block = Markup | TextContent | _ReferenceBlock


@dataclass(frozen=True, slots=True, eq=False)
class _Reference:
    label: str


@dataclass(frozen=True, slots=True)
class _ReferenceBlock:
    reference: _Reference
    body: _Block


class _ImageDescription(TextContent):
    """Visible text associated with an image."""

    __slots__ = ()


class _VideoSummary(TextContent):
    """Video description styled separately from the post body."""

    __slots__ = ()


class _VideoAISummary(_VideoSummary):
    """AI summary with a separate section label."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class RenderedCard:
    """Rendered pages and identities of the text blocks and images they display."""

    paths: tuple[Path, ...]
    images: frozenset[MediaSource]
    content_ids: frozenset[int] = frozenset()
    comment_paths: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class _FittedImage:
    src: str
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class _Asset:
    key: str
    image: RenderImage

    def fit(self, size: tuple[int, int], *, upscale: bool = False) -> _FittedImage:
        scale = min(size[0] / self.image.width, size[1] / self.image.height)
        if not upscale:
            scale = min(1, scale)
        width = max(1, round(self.image.width * scale))
        height = max(1, round(self.image.height * scale))
        return _FittedImage(self.key, width, height)


class PostCardRenderer:
    """Render local chat cards from posts."""

    DEFAULT_CARD_WIDTH = 800
    GALLERY_PREVIEW_COUNT = 9

    CARD_MARGIN = 28
    CARD_RADIUS = 24
    CARD_BACKDROP = (243, 244, 246)
    CARD_THEMES = ("original", "comfortable_rounded")

    _HIGHLIGHT_PATTERN = re.compile(
        r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*[A-Za-z0-9\-_~/#\[\]@$&*+=%]"
        r"|https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
        r"|#[^\s#。，、；：！？（）()【】\[\]《》<>\"“”]+(?:\[话题\])?(?:#(?=$|[\s#。，、；：！？（）()【】\[\]《》<>\"“”.,!?;:'~…—」』]))?"
        r"|@[^\s@#。，、；：！？（）()【】\[\]《》<>\"“”]+"
    )
    _HTML_TAG_PATTERN = re.compile(r"(<[^>]+>)")

    @classmethod
    def _highlight_html(
        cls, text: str, *, spans: Iterable[tuple[int, int]] = ()
    ) -> Markup:
        """Escape plain text and highlight links, #tags, and @mentions.

        When structured highlight ``spans`` (start, end) are provided, they are
        highlighted verbatim using exact boundaries; gaps between them fall back
        to ``_HIGHLIGHT_PATTERN`` so plain links, mentions, and untagged hashtags
        still get colored without mis-splitting adjacent tags inside ``spans``.
        """
        valid_spans: list[tuple[int, int]] = []
        last_end = 0
        for start, end in sorted(spans):
            if start < last_end or start < 0 or end > len(text) or start >= end:
                continue
            valid_spans.append((start, end))
            last_end = end
        if not valid_spans:
            if not text or not cls._HIGHLIGHT_PATTERN.search(text):
                return escape(text)
            parts: list[str] = []
            last = 0
            for match in cls._HIGHLIGHT_PATTERN.finditer(text):
                start, end = match.span()
                if start > last:
                    parts.append(str(escape(text[last:start])))
                parts.append(f'<span class="hl">{escape(match.group(0))}</span>')
                last = end
            if last < len(text):
                parts.append(str(escape(text[last:])))
            return Markup("".join(parts))

        parts = []
        last = 0
        for start, end in valid_spans:
            if start > last:
                parts.append(str(cls._highlight_html(text[last:start])))
            parts.append(f'<span class="hl">{escape(text[start:end])}</span>')
            last = end
        if last < len(text):
            parts.append(str(cls._highlight_html(text[last:])))
        return Markup("".join(parts))

    @classmethod
    def _highlight_markdown_html(
        cls, html: str, *, span_texts: Iterable[str] = ()
    ) -> Markup:
        """Highlight plain links, #tags, and @mentions in markdown text nodes.

        Existing ``<a>``, ``<code>``, and ``<pre>`` subtrees are left untouched so
        structured topic/link anchors keep their exact boundaries. When exact
        ``span_texts`` (from ``highlight_spans``) are supplied, matching
        substrings in text nodes are highlighted with their exact boundaries
        before falling back to ``_HIGHLIGHT_PATTERN`` for the gaps.
        """
        targets = tuple(
            dict.fromkeys(
                sorted((s for s in span_texts if s), key=len, reverse=True)
            )
        )
        span_pattern = (
            re.compile("|".join(re.escape(s) for s in targets)) if targets else None
        )
        if not html or (
            span_pattern is None and not cls._HIGHLIGHT_PATTERN.search(html)
        ):
            return Markup(html)
        parts: list[str] = []
        skip_depth = 0
        for token in cls._HTML_TAG_PATTERN.split(html):
            if not token:
                continue
            if token.startswith("<") and token.endswith(">"):
                lower = token.lower()
                if re.match(r"<(?:a|code|pre)(?:[\s>]|$)", lower):
                    skip_depth += 1
                elif re.match(r"</(?:a|code|pre)\s*>", lower) and skip_depth > 0:
                    skip_depth -= 1
                parts.append(token)
            elif skip_depth > 0:
                parts.append(token)
            else:
                decoded = unescape(token)
                spans = (
                    [m.span() for m in span_pattern.finditer(decoded)]
                    if span_pattern is not None
                    else ()
                )
                parts.append(str(cls._highlight_html(decoded, spans=spans)))
        return Markup("".join(parts))

    @staticmethod
    def _span_texts(text: str, spans: Iterable[tuple[int, int]]) -> tuple[str, ...]:
        """Extract non-empty substrings referenced by valid (start, end) spans."""
        result: list[str] = []
        for start, end in spans:
            if 0 <= start < end <= len(text):
                result.append(text[start:end])
        return tuple(result)

    @staticmethod
    def _slice_spans(
        spans: Iterable[tuple[int, int]], start: int, end: int
    ) -> tuple[tuple[int, int], ...]:
        """Project highlight spans into the slice ``text[start:end]``."""
        sliced: list[tuple[int, int]] = []
        for span_start, span_end in spans:
            clipped_start = max(span_start, start)
            clipped_end = min(span_end, end)
            if clipped_start < clipped_end:
                sliced.append((clipped_start - start, clipped_end - start))
        return tuple(sliced)

    @property
    def card_theme(self) -> str:
        """Return the configured card theme, falling back to the original theme."""
        try:
            theme = self.cfg.send.card_theme
        except (AttributeError, TypeError):
            theme = None
        return theme if theme in self.CARD_THEMES else "original"

    def uses_rounded_theme(self) -> bool:
        """Return whether the comfortable rounded card theme is active."""
        return self.card_theme == "comfortable_rounded"

    @classmethod
    def _apply_card_style(cls, image: Image.Image) -> Image.Image:
        """Add the comfortable rounded theme frame (28px margin, 24px radius, soft shadow)."""
        w, h = image.size
        margin, radius = cls.CARD_MARGIN, cls.CARD_RADIUS
        canvas_w, canvas_h = w + margin * 2, h + margin * 2

        canvas = Image.new("RGBA", (canvas_w, canvas_h), (*cls.CARD_BACKDROP, 255))
        shadow = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            [margin, margin + 6, margin + w, margin + h + 6],
            radius=radius,
            fill=(0, 0, 0, 60),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(10))
        canvas = Image.alpha_composite(canvas, shadow)

        card = image.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, w - 1, h - 1], radius=radius, fill=255
        )
        card.putalpha(mask)
        canvas.paste(card, (margin, margin), card)
        return canvas.convert("RGB")

    async def render_card_styled(
        self,
        post: Post,
        *,
        translations: Mapping[int, Translation] | None = None,
    ) -> RenderedCard | None:
        """Render a card and apply the rounded frame when the rounded theme is active."""
        if translations:
            card = await self.render_card(post, translations=translations)
        else:
            card = await self.render_card(post)
        if card is None or not card.paths or not self.uses_rounded_theme():
            return card
        styled_paths: list[Path] = []
        comment_set = set(card.comment_paths)
        styled_comments: list[Path] = []
        for path in card.paths:
            try:
                out = await asyncio.to_thread(self._style_card_file, path)
            except Exception:
                logger.exception("Failed to apply card style, using the plain card")
                out = path
            styled_paths.append(out)
            if path in comment_set:
                styled_comments.append(out)
        return RenderedCard(
            tuple(styled_paths),
            card.images,
            card.content_ids,
            tuple(styled_comments),
        )

    @classmethod
    def _style_card_file(cls, path: Path) -> Path:
        with Image.open(path) as image:
            styled = cls._apply_card_style(image.convert("RGB"))
        out = path.with_suffix(".jpg")
        styled.save(out, format="JPEG", quality=88, optimize=True)
        return out

    async def style_standalone_image(self, path: Path) -> Path:
        """Wrap a standalone image in the rounded card frame when the theme is active."""
        if not self.uses_rounded_theme():
            return path

        def work() -> Path:
            with Image.open(path) as image:
                styled = self._apply_card_style(image.convert("RGB"))
            out = self.cfg.temp_dir / f"card_{uuid4().hex}.jpg"
            styled.save(out, format="JPEG", quality=88, optimize=True)
            return out

        return await asyncio.to_thread(work)

    def __init__(
        self,
        config: PluginConfig,
        service: "ParserService",
    ) -> None:
        self.cfg = config
        self._service = service
        self._font: bytes | None = None
        self._fallback_font: bytes | None = None
        self._logos: dict[str, bytes] = {}
        self._loaded = False

    def load_resources(self) -> None:
        """Read the template, font and platform logos for card rendering."""
        load_theme(self.cfg.resource_dir, "card", self.card_theme)
        font = self.cfg.font_path.read_bytes()
        fallback = load_fallback_font(self.cfg.font_path)
        logos = {
            path.stem: path.read_bytes() for path in self.cfg.logo_dir.glob("*.png")
        }
        self._font = font
        self._fallback_font = fallback
        self._logos = logos
        self._loaded = True

    async def render_card(
        self,
        post: Post,
        *,
        translations: Mapping[int, Translation] | None = None,
    ) -> RenderedCard | None:
        """Render a post in reading order and return every page.

        Args:
            post: Parsed post and its ordered content.
            translations: Display translations keyed by the ``id()`` of the
                original text component or comment. Originals stay untouched.

        Returns:
            Rendered pages and embedded media, or None on rendering failure.
        """
        try:
            if not self._loaded:
                await asyncio.to_thread(self.load_resources)
            assets = await self._load_assets(post)
            return await asyncio.to_thread(
                self._render, post, assets, dict(translations or {})
            )
        except Exception:
            logger.exception(f"Failed to render card for {post.platform.name}")
            return None

    async def _load_assets(self, post: Post) -> dict[MediaSource, _Asset]:
        sources: dict[MediaSource, bool] = {}
        for related_post in (post, *post.iter_referenced_posts()):
            if related_post.author and related_post.author.avatar:
                sources.setdefault(related_post.author.avatar, True)
            if related_post.cover is not None and (
                not related_post.contents
                or any(
                    isinstance(item, VideoContent) and item.cover is None
                    for item in related_post.contents
                )
            ):
                sources[related_post.cover.source] = False
            for item in related_post.contents or ():
                match item:
                    case GalleryContent(items=items):
                        for entry in items[: self.GALLERY_PREVIEW_COUNT]:
                            if source := self._preview_source(entry):
                                sources[source] = False
                        continue
                    case LiveRoomContent():
                        source = self._preview_source(live_preview(item))
                    case LinkContent(preview=source) | AudioContent(cover=source):
                        pass
                    case StickerContent(source=source):
                        pass
                    case _:
                        source = self._preview_source(item)
                if source is not None:
                    sources[source] = False
            for comment in related_post.comments:
                for row in (comment, *comment.replies):
                    media = (
                        row.avatar,
                        *(
                            part.source
                            for part in iter_content_items(row.contents)
                            if isinstance(part, (ImageContent, StickerContent))
                        ),
                    )
                    for source in media:
                        if source is not None:
                            sources.setdefault(source, True)

        async def load(
            index: int, source: MediaSource, optional: bool
        ) -> tuple[MediaSource, _Asset] | None:
            try:
                async with aclosing(
                    self._service.load_media(
                        sources=(source,), timeout=3 if optional else None
                    )
                ) as updates:
                    path = (await anext(updates)).path
                if path is not None:
                    image = await asyncio.to_thread(
                        read_image, path, (self.DEFAULT_CARD_WIDTH, 920)
                    )
                    return source, _Asset(f"media-{index}.png", image)
            except Exception as error:
                logger.debug(f"Failed to load card image: {error}")
            return None

        loaded = await asyncio.gather(
            *(
                load(index, source, optional)
                for index, (source, optional) in enumerate(sources.items())
            )
        )
        return dict(item for item in loaded if item is not None)

    @staticmethod
    def _preview_source(item: object) -> MediaSource | None:
        match item:
            case ImageContent(source=source) | VideoContent(cover=source):
                return source
            case LivePhotoContent(preview=ImageContent(source=source)):
                return source
        return None

    def _card_translation_mode(self) -> str:
        try:
            settings = getattr(self.cfg, "translate", None)
        except (AttributeError, TypeError):
            settings = None
        mode = getattr(settings, "card_mode", "bilingual")
        return mode if mode in ("original", "translation", "bilingual") else "bilingual"

    def _render(
        self,
        post: Post,
        assets: dict[MediaSource, _Asset],
        translations: dict[int, Translation] | None = None,
    ) -> RenderedCard:
        template, css = load_theme(
            self.cfg.resource_dir, "card", theme=self.card_theme
        )
        # Jinja adds the exported macros as attributes at runtime.
        markup: Any = template.module
        resources = {asset.key: asset.image.data for asset in assets.values()}
        images: set[MediaSource] = set()
        content_ids: set[int] = set()
        translation_map = dict(translations or {})
        mode = self._card_translation_mode() if translation_map else "original"
        blocks = list(
            self._post_blocks(
                replace(post, comments=[]),
                assets,
                resources,
                images,
                content_ids,
                markup,
                translations=translation_map,
                translation_mode=mode,
            )
        )
        comments = list(
            self._comment_blocks(
                post,
                assets,
                markup,
                translations=translation_map,
                translation_mode=mode,
            )
        )

        assert self._font is not None
        fonts = [self._font]
        if self._fallback_font:
            fonts.append(self._fallback_font)
        options = {
            "width": self.DEFAULT_CARD_WIDTH,
            "fonts": fonts,
            "default_font_family": "HYSongYunLangHeiW",
            "resources": resources,
            "css": css,
        }
        height_limit = self.cfg.send.card_page_height
        pages: list[list[_Block]] = []
        comment_pages = 0
        combined = [*blocks, *comments]
        if combined:
            if height_limit <= 0:
                pages.append(combined)
            else:
                layout = blitz_py.Template(
                    self._page_html(
                        combined, markup, translation_map, mode
                    ),
                    height=1,
                    **options,
                )
                _, _, _, height = layout.get_box("page")
                del layout
                if height <= height_limit:
                    pages.append(combined)
                elif blocks and comments:
                    pages = self._paginate(
                        blocks,
                        markup,
                        options,
                        height_limit,
                        translations=translation_map,
                        translation_mode=mode,
                    )
                    split_comments = self._paginate(
                        comments,
                        markup,
                        options,
                        height_limit,
                        translations=translation_map,
                        translation_mode=mode,
                    )
                    comment_pages = len(split_comments)
                    pages.extend(split_comments)
                else:
                    pages = self._paginate(
                        blocks or comments,
                        markup,
                        options,
                        height_limit,
                        translations=translation_map,
                        translation_mode=mode,
                    )

        paths: list[Path] = []
        try:
            for page in pages:
                data = blitz_py.render_png(
                    self._page_html(page, markup, translation_map, mode),
                    **options,
                )
                path = self.cfg.temp_dir / f"card_{uuid4().hex}.png"
                paths.append(path)
                path.write_bytes(data)
        except Exception:
            for path in paths:
                path.unlink(missing_ok=True)
            raise

        return RenderedCard(
            tuple(paths),
            frozenset(images),
            frozenset(content_ids),
            tuple(paths[-comment_pages:]) if comment_pages else (),
        )

    def _paginate(
        self,
        blocks: list[_Block],
        markup: Any,
        options: dict[str, Any],
        height_limit: int,
        *,
        translations: Mapping[int, Translation],
        translation_mode: str = "original",
    ) -> list[list[_Block]]:
        pages: list[list[_Block]] = []
        pending = deque(blocks)
        page: list[_Block] = []
        while pending:
            batch = list(islice(pending, 16))
            layout = blitz_py.Template(
                self._page_html(
                    [*page, *batch], markup, translations, translation_mode
                ),
                height=height_limit,
                **options,
            )
            boxes = layout.boxes()
            del layout
            for index, block in enumerate(batch, len(page)):
                _, y, _, height = boxes[f"block-{index}"]
                # Leave space for spacing and padding below the block.
                if y + height > height_limit - 80:
                    break
                page.append(block)
                pending.popleft()
            else:
                continue
            if page:
                pages.append(page)
                page = []
            elif split := self._split_block(pending.popleft(), translations):
                pending.extendleft(reversed(split))
            else:
                pages.append(batch[:1])
        if page:
            pages.append(page)
        return pages

    def _post_blocks(
        self,
        post: Post,
        assets: dict[MediaSource, _Asset],
        resources: dict[str, bytes],
        images: set[MediaSource],
        content_ids: set[int],
        markup: Any,
        *,
        translations: Mapping[int, Translation] | None = None,
        translation_mode: str = "original",
    ) -> Iterator[_Block]:
        translations = translations or {}
        author = post.author
        avatar = assets.get(author.avatar) if author and author.avatar else None
        logo_key = ""
        if logo := self._logos.get(post.platform.name):
            logo_key = f"logo-{len(resources)}.png"
            resources[logo_key] = logo
        published_at = ""
        if post.timestamp is not None:
            try:
                timestamp = datetime.fromtimestamp(post.timestamp, self.cfg.timezone)
                published_at = f"{timestamp:%Y-%m-%d %H:%M:%S}"
            except (OverflowError, OSError, ValueError):
                pass
        if author or published_at or logo_key:
            yield markup.header(
                author.name if author else None,
                avatar.key if avatar else "",
                published_at,
                logo_key,
            )
        contents = [
            entry
            for item in post.contents or ()
            for entry in (
                item.items
                if isinstance(item, GalleryContent) and len(item.items) == 1
                else (item,)
            )
        ]
        if post.title:
            title_translation = None
            if (
                translation_mode != "original"
                and len(contents) == 1
                and isinstance(item := contents[0], TextContent)
                and not item.markdown
                and item.text.strip() == post.title.strip()
            ):
                title_translation = translations.get(id(item))
            if title_translation is not None and translation_mode == "translation":
                yield markup.title(self._highlight_html(title_translation.text))
            elif title_translation is not None and translation_mode == "bilingual":
                yield markup.title(self._highlight_html(title_translation.text))
            else:
                yield markup.title(self._highlight_html(post.title))
        body = [item for item in contents if not isinstance(item, PostReferenceContent)]
        standalone_video = (
            len(body) == 1
            and isinstance(body[0], VideoContent)
            and not body[0].animated
        )
        if not body and post.summary:
            yield TextContent(post.summary)
        if not body and post.cover and (asset := assets.get(post.cover.source)):
            images.add(post.cover.source)
            yield markup.photo(asset.fit((self.DEFAULT_CARD_WIDTH - 50, 750)), True)
        post_duration = format_duration(post.duration)
        videos = [
            item
            for item in body
            if isinstance(item, VideoContent) and not item.animated
        ]
        duration_video = videos[0] if len(videos) == 1 else None
        duration_cover = self._preview_source(duration_video)
        if standalone_video and duration_cover not in assets and post.cover:
            duration_cover = post.cover.source
        if post_duration and duration_cover not in assets:
            yield markup.metadata(f"时长 {post_duration}")
        inline_end = 0
        for index, item in enumerate(contents):
            if index < inline_end:
                continue
            following = contents[index + 1] if index + 1 < len(contents) else None
            if (
                isinstance(item, StickerContent)
                and not item.block
                or isinstance(item, TextContent)
                and isinstance(following, StickerContent)
                and not following.block
            ):
                parts = []
                translated_parts: list[object] = []
                source_language = ""
                has_translation = False
                inline_end = index
                for part in islice(contents, index, None):
                    if isinstance(part, TextContent):
                        parts.append(
                            self._highlight_html(part.text, spans=part.highlight_spans)
                        )
                        translation = (
                            translations.get(id(part))
                            if translation_mode != "original"
                            else None
                        )
                        if translation is not None:
                            has_translation = True
                            translated_parts.append(
                                self._highlight_html(translation.text)
                            )
                            source_language = (
                                source_language or translation.source_language
                            )
                        else:
                            translated_parts.append(
                                self._highlight_html(
                                    part.text, spans=part.highlight_spans
                                )
                            )
                    elif isinstance(part, StickerContent) and not part.block:
                        if asset := assets.get(part.source):
                            sticker = markup.image(
                                asset.fit((24, 24)), "inline-sticker"
                            )
                        else:
                            sticker = part.alt
                        parts.append(sticker)
                        translated_parts.append(sticker)
                    else:
                        break
                    inline_end += 1
                    content_ids.add(id(part))
                if any(parts):
                    if has_translation:
                        yield markup.copy_parts(
                            parts,
                            translated_parts,
                            source_language,
                            translation_mode,
                        )
                    else:
                        yield markup.copy_parts(parts)
                continue
            match item:
                case PostReferenceContent():
                    label = "" if item.relation == "quote" else reference_heading(item)
                    reference = _Reference(label)
                    children = self._post_blocks(
                        item.post,
                        assets,
                        resources,
                        images,
                        content_ids,
                        markup,
                        translations=translations,
                        translation_mode=translation_mode,
                    )
                    yield _ReferenceBlock(reference, next(children, Markup()))
                    for child in children:
                        yield _ReferenceBlock(reference, child)
                case (
                    MarkdownContent(text=markdown) | TextContent(markdown=markdown)
                ) if markdown:
                    content_ids.add(id(item))
                    span_texts = (
                        self._span_texts(item.text, item.highlight_spans)
                        if isinstance(item, TextContent) and item.highlight_spans
                        else ()
                    )
                    translation = (
                        translations.get(id(item))
                        if translation_mode != "original"
                        else None
                    )
                    if translation is not None and translation_mode == "translation":
                        yield markup.translation_label(translation.source_language)
                        for html in render_markdown(translation.text):
                            yield markup.markdown(self._highlight_markdown_html(html))
                    elif translation is not None and translation_mode == "bilingual":
                        yield markup.translation_label(translation.source_language)
                        for html in render_markdown(translation.text):
                            yield markup.markdown(self._highlight_markdown_html(html))
                        yield markup.translation_divider()
                        for html in render_markdown(markdown):
                            yield markup.markdown(
                                self._highlight_markdown_html(
                                    html, span_texts=span_texts
                                )
                            )
                    else:
                        for html in render_markdown(markdown):
                            yield markup.markdown(
                                self._highlight_markdown_html(
                                    html, span_texts=span_texts
                                )
                            )
                case TextContent(text=text) if text.strip():
                    content_ids.add(id(item))
                    if len(contents) > 1 or text.strip() != post.title.strip():
                        yield item
                case AudioContent() | FileContent():
                    if isinstance(item, AudioContent):
                        if asset := assets.get(item.cover):
                            yield markup.photo(asset.fit((440, 360)), True)
                        details = (item.title, item.description, item.transcript)
                    else:
                        details = (item.description,)
                    if text := "\n\n".join(filter(None, details)):
                        content_ids.add(id(item))
                        yield TextContent(text)
                case LinkContent() | PollContent():
                    content_ids.add(id(item))
                    if isinstance(item, LinkContent) and item.preview:
                        if asset := assets.get(item.preview):
                            images.add(item.preview)
                            yield markup.image(
                                asset.fit((self.DEFAULT_CARD_WIDTH - 52, 720)), "media"
                            )
                    text = (
                        "\n".join(filter(None, (item.title, item.description)))
                        if isinstance(item, LinkContent)
                        else item.plain_text
                    )
                    if text:
                        yield TextContent(text)
                case LiveRoomContent():
                    content_ids.add(id(item))
                    yield TextContent(format_live_details(item))
                    if (preview := live_preview(item)) and (
                        asset := assets.get(preview.source)
                    ):
                        images.add(preview.source)
                        yield markup.photo(
                            asset.fit((self.DEFAULT_CARD_WIDTH - 50, 750)), True
                        )
                case GalleryContent():
                    entries = []
                    for entry in item.items[: self.GALLERY_PREVIEW_COUNT]:
                        source = self._preview_source(entry)
                        asset = assets.get(source) if source is not None else None
                        moving = isinstance(entry, (LivePhotoContent, VideoContent))
                        if moving and asset is not None and source is not None:
                            images.add(source)
                        entries.append((asset.key if asset else "", moving))
                    if entries:
                        yield markup.gallery(entries, len(item.items) - len(entries))
                case StickerContent():
                    if asset := assets.get(item.source):
                        content_ids.add(id(item))
                        yield markup.image(asset.fit((160, 160)), "block-sticker")
                    elif item.alt.strip():
                        content_ids.add(id(item))
                        yield TextContent(item.alt)
                case ImageContent() | VideoContent() | LivePhotoContent():
                    video = isinstance(item, (VideoContent, LivePhotoContent))
                    source = self._preview_source(item)
                    if standalone_video and source not in assets and post.cover:
                        source = post.cover.source
                    if source is not None and (asset := assets.get(source)):
                        content_width = self.DEFAULT_CARD_WIDTH - 50
                        max_height = (
                            min(800, content_width)
                            if isinstance(item, ImageContent)
                            else 800
                        )
                        photo = asset.fit(
                            (content_width, max_height),
                            upscale=standalone_video,
                        )
                        if video:
                            duration = ""
                            if isinstance(item, VideoContent) and not item.animated:
                                if isfinite(item.duration):
                                    duration = format_duration(int(item.duration))
                                if item is duration_video and not duration:
                                    duration = post_duration
                            yield markup.video(photo, duration=duration)
                            if (
                                isinstance(item, VideoContent)
                                and item.title
                                and item.title != post.title
                            ):
                                yield TextContent(item.title)
                        else:
                            yield markup.photo(photo, True)
                        images.add(source)
                    elif video:
                        label = item.title if isinstance(item, VideoContent) else ""
                        yield markup.video(None, label)
                    if isinstance(item, VideoContent):
                        if item.description_markdown:
                            content_ids.add(id(item))
                            span_texts = (
                                self._span_texts(
                                    item.description, item.description_highlight_spans
                                )
                                if item.description_highlight_spans
                                else ()
                            )
                            for html in render_markdown(item.description_markdown):
                                yield markup.markdown(
                                    self._highlight_markdown_html(
                                        html, span_texts=span_texts
                                    )
                                )
                        elif item.description:
                            content_ids.add(id(item))
                            yield _VideoSummary(
                                item.description,
                                highlight_spans=item.description_highlight_spans,
                            )
                        if item.ai_summary:
                            content_ids.add(id(item))
                            yield _VideoAISummary(item.ai_summary)
                    if isinstance(item, ImageContent) and item.description.strip():
                        content_ids.add(id(item))
                        yield _ImageDescription(item.description)
                    elif (
                        isinstance(item, ImageContent)
                        and source not in assets
                        and item.alt
                    ):
                        content_ids.add(id(item))
                        yield _ImageDescription(item.alt)
        labels = interaction_count_labels(post.approximate_counts)
        counts = (
            ("like_count", post.like_count),
            ("favorite_count", post.favorite_count),
            ("share_count", post.share_count),
        )
        has_counts = (
            post.view_count is not None
            or bool(labels)
            or any(count is not None for _, count in counts)
        )
        device = post.device.strip()
        if has_counts or device:
            views = (
                format_compact_count(post.view_count) or f"{post.view_count:,}"
                if post.view_count
                else None
            )
            interactions = [
                (
                    field,
                    None
                    if count == 0
                    else format_compact_count(count) or labels.get(field, count),
                )
                for field, count in (counts if has_counts else ())
            ]
            view_label = "播放量" if standalone_video else "浏览量"
            yield markup.post_stats(views, interactions, view_label, device)
        yield from self._comment_blocks(
            post,
            assets,
            markup,
            translations=translations,
            translation_mode=translation_mode,
        )

    def _comment_blocks(
        self,
        post: Post,
        assets: dict[MediaSource, _Asset],
        markup: Any,
        *,
        translations: Mapping[int, Translation] | None = None,
        translation_mode: str = "original",
    ) -> Iterator[Markup]:
        if not post.comments:
            return
        total = str(post.comment_count) if post.comment_count is not None else ""
        yield markup.comment_heading(total)
        translations = translations or {}
        for index, comment in enumerate(post.comments):
            yield self._comment(
                comment,
                assets,
                markup,
                separated=index > 0,
                translations=translations,
                translation_mode=translation_mode,
            )
            for reply in comment.replies:
                yield self._comment(
                    reply,
                    assets,
                    markup,
                    parent=comment,
                    translations=translations,
                    translation_mode=translation_mode,
                )

    def _comment(
        self,
        comment: Comment,
        assets: dict[MediaSource, _Asset],
        markup: Any,
        *,
        parent: Comment | None = None,
        separated: bool = False,
        translations: Mapping[int, Translation] | None = None,
        translation_mode: str = "original",
    ) -> Markup:
        translation = (
            (translations or {}).get(id(comment))
            if translation_mode != "original"
            else None
        )
        avatar = assets.get(comment.avatar) if comment.avatar else None
        blocks = []
        for is_gallery, group in groupby(
            iter_content_items(comment.contents),
            key=lambda part: isinstance(part, ImageContent),
        ):
            if is_gallery:
                pictures = [
                    assets[part.source]
                    for part in group
                    if isinstance(part, ImageContent) and part.source in assets
                ]
                picture_size = (420, 350) if len(pictures) == 1 else (200, 180)
                if pictures:
                    blocks.append(
                        markup.comment_pictures(
                            [asset.fit(picture_size) for asset in pictures]
                        )
                    )
                continue
            body = []
            for part in group:
                if isinstance(part, TextContent) and part.text:
                    if translation is not None and translation_mode == "translation":
                        continue
                    body.append(
                        self._highlight_html(part.text, spans=part.highlight_spans)
                    )
                elif isinstance(part, StickerContent):
                    if asset := assets.get(part.source):
                        size = (160, 160) if part.block else (24, 24)
                        style = "block-sticker" if part.block else "inline-sticker"
                        body.append(markup.image(asset.fit(size), style))
                    elif part.alt:
                        body.append(part.alt)
            if body:
                blocks.append(markup.comment_body(body))
        if translation is not None:
            translated = markup.comment_translation(
                self._highlight_html(translation.text),
                translation.source_language,
            )
            if translation_mode == "bilingual":
                blocks = [translated, markup.translation_divider(), *blocks]
            else:
                blocks = [translated, *blocks]
        location = re.sub(
            r"^IP\s*属地\s*[:：]\s*", "", comment.location.strip(), flags=re.I
        )
        details = " ".join(
            filter(
                None,
                (
                    format_friendly_time(comment.timestamp, self.cfg.timezone),
                    location,
                    comment.device.strip(),
                    "置顶" if comment.pinned else "",
                    "作者赞过" if comment.author_liked else "",
                    "作者回复过" if comment.author_replied else "",
                    f"{comment.reply_count}条回复" if comment.reply_count else "",
                ),
            )
        )
        name = comment.author
        if target := reply_display_name(comment, parent):
            name += f" 回复 {target}"
        likes = str(comment.like_count) if comment.like_count else ""
        return markup.comment(
            name,
            avatar.key if avatar else "",
            blocks,
            details,
            likes,
            parent is not None,
            separated,
        )

    def _page_html(
        self,
        blocks: list[_Block],
        markup: Any,
        translations: Mapping[int, Translation] | None = None,
        translation_mode: str = "original",
    ) -> Markup:
        translations = translations or {}

        def render(entries: Iterable[tuple[int, _Block]]) -> Iterator[Markup]:
            for reference, group in groupby(
                entries,
                key=lambda entry: (
                    entry[1].reference
                    if isinstance(entry[1], _ReferenceBlock)
                    else None
                ),
            ):
                if reference is None:
                    for index, block in group:
                        assert not isinstance(block, _ReferenceBlock)
                        yield markup.block(
                            index,
                            self._block_html(
                                block, markup, translations, translation_mode
                            ),
                        )
                else:
                    yield markup.reference(
                        reference.label,
                        render(
                            (index, block.body)
                            for index, block in group
                            if isinstance(block, _ReferenceBlock)
                        ),
                    )

        return markup.page(render(enumerate(blocks)))

    @staticmethod
    def _block_html(
        block: Markup | TextContent,
        markup: Any,
        translations: Mapping[int, Translation],
        translation_mode: str = "original",
    ) -> Markup:
        match block:
            case Markup():
                return block
            case _ImageDescription():
                return markup.image_description(block.text)
            case TextContent():
                summary = isinstance(block, _VideoSummary)
                ai_summary = isinstance(block, _VideoAISummary)
                translation = (
                    translations.get(id(block))
                    if translation_mode != "original"
                    else None
                )
                if translation is None:
                    return markup.copy(
                        PostCardRenderer._highlight_html(
                            block.text, spans=block.highlight_spans
                        ),
                        summary,
                        ai_summary,
                    )
                return markup.copy(
                    PostCardRenderer._highlight_html(
                        block.text, spans=block.highlight_spans
                    ),
                    summary,
                    ai_summary,
                    PostCardRenderer._highlight_html(translation.text),
                    translation.source_language,
                    translation_mode,
                )

    def _split_block(
        self,
        block: _Block,
        translations: Mapping[int, Translation] | None = None,
    ) -> tuple[_Block, _Block] | None:
        if isinstance(block, _ReferenceBlock):
            if split := self._split_block(block.body, translations):
                first, second = split
                return replace(block, body=first), replace(block, body=second)
            return None
        if not isinstance(block, TextContent) or len(block.text) < 2:
            return None
        text = block.text
        middle = len(text) // 2
        newline = text.rfind("\n", middle // 2, middle)
        cut = newline + 1 if newline >= 0 else middle
        first = replace(
            block,
            text=text[:cut],
            highlight_spans=self._slice_spans(block.highlight_spans, 0, cut),
        )
        second = replace(
            block,
            text=text[cut:],
            highlight_spans=self._slice_spans(block.highlight_spans, cut, len(text)),
        )
        if (
            isinstance(translations, dict)
            and (translation := translations.get(id(block))) is not None
        ):
            translated = translation.text
            if len(translated) >= 2:
                tmiddle = min(
                    len(translated) - 1,
                    max(1, round(len(translated) * cut / len(text))),
                )
                tnewline = translated.rfind("\n", max(0, tmiddle // 2), tmiddle)
                tcut = tnewline + 1 if tnewline >= 0 else tmiddle
                head = translated[:tcut].rstrip()
                tail = translated[tcut:].lstrip()
                if head:
                    translations[id(first)] = replace(translation, text=head)
                if tail:
                    translations[id(second)] = replace(translation, text=tail)
            else:
                translations[id(first)] = translation
        return first, second
