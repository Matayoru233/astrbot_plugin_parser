"""Expose parsing, media and platform login to the plugin view."""

import asyncio
import base64
import hashlib
import json
import tomllib
from collections import OrderedDict
from collections.abc import AsyncGenerator, Hashable, Iterable
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from math import isfinite
from mimetypes import guess_type
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

from astrbot.api import logger
from astrbot.api.star import Context
from astrbot.api.web import (
    error_response,
    file_response,
    json_response,
    request,
    stream_response,
)
from astrbot.core import file_token_service
from astrbot.core.utils.media_utils import MEDIA_MIME_EXTENSIONS

from .cache import PagePosition
from .config import PluginConfig
from .exception import (
    ContentUnavailableError,
    DownloadLimitException,
    LoginRequiredError,
    ParseException,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from .models import (
    AudioContent,
    Comment,
    CommentThread,
    FileContent,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    LoginStatus,
    MarkdownContent,
    MediaContent,
    MediaSource,
    Platform,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .parsers import BaseParser
from .public_api import serialize_post
from .service import ParserService
from .utils.counts import interaction_count_labels
from .utils.gallery import iter_content_items
from .utils.markdown import render_markdown
from .utils.time import get_friendly_time

_PARSE_JOB_TIMEOUT = 180
_SEARCH_THUMBNAIL_TIMEOUT = 5
_MAX_SEARCH_CANDIDATES = 768
_MAX_TRANSLATION_SOURCES = 4096
_MAX_TRANSLATION_KEYS = 64

_MEDIA_TYPES = {
    AudioContent: "audio",
    LivePhotoContent: "video",
    FileContent: "file",
    ImageContent: "image",
    VideoContent: "video",
}
_PREVIEW_KINDS = {"image", "audio", "video"}


@dataclass(slots=True)
class WebAsset:
    """Track one file shared by all view items using the same source."""

    source: MediaSource
    status: str = "pending"
    path: Path | None = None
    error: str | None = None
    size_bytes: int | None = None

    @property
    def name(self) -> str | None:
        """Return the suggested filename for the attachment."""
        return self.source.download_filename or (
            self.path.name if self.path is not None else None
        )


@dataclass(slots=True)
class WebItem:
    """Describe a position in the view's indexed item table."""

    kind: str
    fields: dict[str, object] = field(default_factory=dict)
    cover: int | None = None
    asset: WebAsset | None = None
    preview_url: str | None = None
    preview_failed: bool = False

    @classmethod
    def from_content(
        cls,
        content: TextContent
        | MarkdownContent
        | LinkContent
        | LiveRoomContent
        | MediaContent,
        *,
        cover: int | None = None,
        keyframe: int | None = None,
    ) -> "WebItem":
        """Build the view fields for a parsed component.

        Args:
            content: Component to display.
            cover: Index of the picture used as a preview.
            keyframe: Index of a live room's current frame.

        Returns:
            The display item, ready to associate with an asset if needed.
        """
        if isinstance(content, TextContent):
            if content.markdown:
                return cls(
                    "markdown",
                    {
                        "text": content.text,
                        "html": "".join(render_markdown(content.markdown)),
                    },
                )
            return cls("text", {"text": content.text})
        if isinstance(content, MarkdownContent):
            return cls(
                "markdown",
                {"text": content.text, "html": "".join(render_markdown(content.text))},
            )
        if isinstance(content, LinkContent):
            return cls(
                "link",
                {
                    "title": content.title,
                    "link_url": content.url,
                    "description": content.description,
                },
                cover=cover,
            )
        if isinstance(content, LiveRoomContent):
            return cls(
                "live_room",
                {
                    "live_status": content.status,
                    "viewer_count": content.viewer_count,
                    "viewer_label": content.viewer_label,
                    "categories": content.categories,
                    "tags": content.tags,
                    "keyframe": keyframe,
                },
                cover=cover,
            )

        fields: dict[str, object] = {}
        if (
            isinstance(content, (ImageContent, VideoContent))
            and content.dimensions is not None
        ):
            fields["width"], fields["height"] = content.dimensions
        if isinstance(content, ImageContent):
            fields["alt"] = content.alt
        if isinstance(content, (AudioContent, VideoContent)):
            fields["title"] = content.title
        if isinstance(content, (AudioContent, LivePhotoContent, VideoContent)):
            duration = content.duration
            if duration > 0 and isfinite(duration):
                fields["duration"] = duration
        if isinstance(content, (AudioContent, FileContent, ImageContent, VideoContent)):
            fields["description"] = content.description
        if isinstance(content, AudioContent) and content.transcript:
            fields["transcript"] = content.transcript
        if isinstance(content, VideoContent):
            if content.description_markdown:
                fields["description_html"] = "".join(
                    render_markdown(content.description_markdown)
                )
            if content.chapters:
                fields["chapters"] = [asdict(chapter) for chapter in content.chapters]
            if content.subtitle_tracks:
                fields["subtitle_tracks"] = [
                    {
                        "language": track.language,
                        "format": track.format,
                        "url": track.source.url or None,
                        "automatic": track.automatic,
                        "name": track.name,
                    }
                    for track in content.subtitle_tracks
                ]
            fields["ai_summary"] = content.ai_summary
            if content.view_count is not None:
                fields["view_count"] = content.view_count
        return cls(_MEDIA_TYPES.get(type(content), "file"), fields, cover=cover)

    def can_preview(self, path: Path) -> bool:
        """Check whether a loaded file matches this item's browser preview.

        Args:
            path: The resolved path to the loaded file.

        Returns:
            Whether the file can be exposed through a preview URL.
        """
        if self.asset is None or self.kind not in _PREVIEW_KINDS:
            return False
        suffix = self.asset.source.format
        if suffix == "m4a" and self.kind == "audio":
            return True
        mime = guess_type(f"media.{suffix}" if suffix else path.name)[0]
        if suffix:
            mime = next(
                (
                    media_mime
                    for media_mime, extension in MEDIA_MIME_EXTENSIONS.items()
                    if extension == f".{suffix}"
                    and media_mime.startswith(f"{self.kind}/")
                ),
                mime,
            )
        return bool(
            mime and mime.startswith(f"{self.kind}/") and mime != "image/svg+xml"
        )

    @property
    def preview_status(self) -> str:
        """Report preview availability for this view item."""
        if self.asset is None or self.kind not in _PREVIEW_KINDS:
            return "unavailable"
        if self.asset.status != "ready":
            return self.asset.status
        if self.preview_failed:
            return "failed"
        return "ready" if self.preview_url else "unavailable"

    def to_payload(self) -> dict:
        """Combine the item's display fields with its current file state."""
        asset = self.asset
        ready = asset is not None and asset.status == "ready"
        return {
            "kind": self.kind,
            "text": None,
            "alt": None,
            "status": asset.status if asset is not None else "ready",
            "preview_status": self.preview_status,
            "name": asset.name if asset is not None else None,
            "url": self.preview_url if ready else None,
            "cover": self.cover,
            "error": asset.error if asset is not None else None,
            "title": None,
            "duration": None,
            "width": None,
            "height": None,
            "format": asset.source.format if asset is not None and ready else None,
            "size_bytes": asset.size_bytes if asset is not None else None,
            **self.fields,
        }


@dataclass(slots=True)
class CommentFeed:
    platform: str
    thread: CommentThread
    position: PagePosition | None = None
    positions: set[PagePosition] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)
    batches: set[frozenset[Hashable]] = field(default_factory=set)
    previous: tuple[str, dict] | None = None


@dataclass(slots=True)
class _TranslationSource:
    text: str
    markdown: bool
    language_code: str
    is_comment: bool
    post_body: tuple[str, ...] | None


@dataclass(slots=True)
class ParseJob:
    owner: str | None
    status: str = "parsing"
    result: dict | None = None
    error: str | None = None
    items: list[WebItem] = field(default_factory=list)
    assets: dict[MediaSource, WebAsset] = field(default_factory=dict)
    items_by_source: dict[MediaSource, list[WebItem]] = field(default_factory=dict)
    sticker_indexes: dict[MediaSource, int] = field(default_factory=dict)
    comment_cursors: dict[str, CommentFeed] = field(default_factory=dict)
    comment_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    translation_sources: dict[str, _TranslationSource] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    expires: float = 0

    def add_item(self, item: WebItem, source: MediaSource | None = None) -> int:
        index = len(self.items)
        self.items.append(item)
        if source is not None:
            if (asset := self.assets.get(source)) is None:
                asset = self.assets[source] = WebAsset(source)
            item.asset = asset
            siblings = self.items_by_source.setdefault(source, [])
            if asset.status == "ready":
                item.preview_url = next(
                    (
                        sibling.preview_url
                        for sibling in siblings
                        if sibling.kind == item.kind and sibling.preview_url
                    ),
                    None,
                )
            siblings.append(item)
        return index

    def add_image(self, image: ImageContent | MediaSource | None) -> int | None:
        if isinstance(image, ImageContent):
            return self.add_item(WebItem.from_content(image), image.source)
        return self.add_item(WebItem("image"), image) if image is not None else None

    def add_content_media(self, content: MediaContent) -> int:
        cover = None
        if isinstance(content, (VideoContent, AudioContent)):
            cover = self.add_image(content.cover)
        elif isinstance(content, LivePhotoContent):
            cover = self.add_image(content.preview)
        return self.add_item(WebItem.from_content(content, cover=cover), content.source)


@dataclass(frozen=True, slots=True)
class SearchEntry:
    """Keep a search post available to its owner for preview and selection."""

    owner: str | None
    post: Post
    expires: float


class WebController:
    """Adapt parser results to the AstrBot plugin view."""

    def __init__(self, context: Context, config: PluginConfig, service: ParserService):
        self.config = config
        self.service = service
        self.jobs: dict[str, ParseJob] = {}
        self._search_candidates: OrderedDict[str, SearchEntry] = OrderedDict()
        routes = (
            ("/platforms", self.platforms, ["GET"], "List parsers"),
            (
                "/platforms/config",
                self.save_platform_config,
                ["POST"],
                "Update parser settings",
            ),
            ("/samples", self.samples, ["GET"], "List parser test samples"),
            ("/search", self.search, ["POST"], "Search parser videos"),
            (
                "/search/thumbnail",
                self.search_thumbnail,
                ["GET"],
                "Load a search cover or author avatar",
            ),
            ("/parse", self.parse, ["POST"], "Start link parsing"),
            ("/result", self.result, ["GET"], "Read a parse result"),
            ("/comments", self.comments, ["GET"], "Load a comment page"),
            ("/translate", self.translate, ["POST"], "Translate parsed text"),
            ("/media/download", self.download, ["GET"], "Download parsed media"),
            ("/login", self.login, ["GET"], "Stream platform login status"),
            ("/login/check", self.check_login, ["POST"], "Check platform credentials"),
        )
        for route, handler, methods, description in routes:
            context.register_web_api(
                f"/{config._plugin_name}{route}", handler, methods, description
            )

    async def close(self) -> None:
        tasks = [
            job.task for job in self.jobs.values() if job.task and not job.task.done()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
        self._search_candidates.clear()

    async def platforms(self):
        """List active parsers or the full catalog for platform management.

        Returns:
            Platform metadata and login capabilities for the requested scope.
        """
        platforms = self.service.enabled_platforms()
        enabled_names = {platform.name for platform in platforms}
        include_disabled = request.query.get("include_disabled") == "1"
        if include_disabled:
            catalog = {
                parser.platform.name: parser.platform
                for parser in BaseParser.get_all_subclass()
            }
            order = dict.fromkeys((*self.config.parser.platforms(), *catalog))
            platforms = [catalog[name] for name in order if name in catalog]

        return json_response(
            [
                self._platform_payload(
                    platform, platform.name in enabled_names, include_disabled
                )
                for platform in platforms
            ]
        )

    def _platform_payload(
        self, platform: Platform, enabled: bool, managed: bool
    ) -> dict:
        name = platform.name
        configured = name in self.config.parser.platforms()
        item = getattr(self.config.parser, name) if configured else None
        return {
            **asdict(platform),
            "can_login": any(
                p.name == name for p in self.service.find_login_platforms()
            ),
            "can_check_login": self.service.can_check_login(name),
            "supports_search": any(
                p.name == name for p in self.service.searchable_platforms()
            ),
            "credential_status": self.service.credential_status(name)
            if configured
            else None,
            **(
                {
                    "enabled": enabled,
                    "can_configure": configured,
                    "can_configure_cookies": item is not None
                    and "cookies" in item.raw_data(),
                }
                if managed
                else {}
            ),
        }

    async def save_platform_config(self):
        """Save a platform's enable flag or Cookie and return its public state."""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("invalidInput", status_code=400)
        name = payload.get("platform")
        if not isinstance(name, str) or name not in self.config.parser.platforms():
            return error_response("unsupported", status_code=400)
        parser_type = next(
            (cls for cls in BaseParser.get_all_subclass() if cls.platform.name == name),
            None,
        )
        if parser_type is None:
            return error_response("unsupported", status_code=400)

        try:
            if payload.keys() == {"platform", "enabled"} and isinstance(
                payload["enabled"], bool
            ):
                self.service.set_platform_enabled(parser_type, payload["enabled"])
            elif payload.keys() == {"platform", "cookies"}:
                item = getattr(self.config.parser, name)
                if "cookies" not in item.raw_data():
                    return error_response("unsupported", status_code=400)
                cookies = payload["cookies"]
                if (
                    not isinstance(cookies, str)
                    or not cookies.strip()
                    or len(cookies) > 65536
                ):
                    return error_response("invalidCookie", status_code=400)
                if any(
                    (ord(char) < 32 and char not in "\t\r\n")
                    or ord(char) == 127
                    or 0xD800 <= ord(char) <= 0xDFFF
                    for char in cookies
                ):
                    return error_response("invalidCookie", status_code=400)
                self.service.set_platform_cookies(name, cookies.strip())
            else:
                return error_response("invalidInput", status_code=400)
        except Exception as exc:
            logger.warning(
                "Could not save %s platform settings (%s)", name, type(exc).__name__
            )
            return error_response("platformSaveFailed", status_code=500)

        enabled = any(p.name == name for p in self.service.enabled_platforms())
        return json_response(
            self._platform_payload(parser_type.platform, enabled, managed=True)
        )

    async def search(self):
        """Return search candidates with metadata fields for the view to format."""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("invalidInput", status_code=400)
        platform = payload.get("platform")
        keyword = payload.get("keyword")
        page = payload.get("page", 1)
        if (
            not isinstance(platform, str)
            or not isinstance(keyword, str)
            or not keyword.strip()
            or len(keyword) > 200
            or not isinstance(page, int)
            or isinstance(page, bool)
            or not 1 <= page <= 999999
        ):
            return error_response("invalidInput", status_code=400)
        if platform not in {item.name for item in self.service.searchable_platforms()}:
            return error_response("unsupported", status_code=400)
        count = self.config.collection.search_count
        try:
            posts = await self.service.search(
                platform,
                keyword.strip(),
                page=page,
                count=count,
            )
        except Exception:
            logger.exception("Parser search failed for %s", platform)
            return error_response("requestFailed", status_code=502)
        now = monotonic()
        candidates = self._search_candidates
        while candidates and next(iter(candidates.values())).expires <= now:
            candidates.popitem(last=False)

        items = []
        for post in posts:
            assets = {}
            item = serialize_post(post, assets)
            for asset in assets.values():
                asset["url"] = None
            if len(candidates) >= _MAX_SEARCH_CANDIDATES:
                candidates.popitem(last=False)
            key = uuid4().hex
            candidates[key] = SearchEntry(
                request.username, post, now + self.config.result_ttl
            )
            items.append({**item, "candidate_id": key})
        return json_response(
            {"items": items, "next_page": page + 1 if posts and page < 999999 else None}
        )

    async def search_thumbnail(self):
        """Publish a cover or author avatar from the caller's search results."""
        candidate = self._search_candidates.get(request.query.get("id", ""))
        if (
            candidate is None
            or candidate.owner != request.username
            or candidate.expires <= monotonic()
        ):
            return error_response("expiredResult", status_code=404)

        kind = request.query.get("kind", "cover")
        if kind == "cover":
            cover = candidate.post.cover
            source = cover.source if cover is not None else None
        elif kind == "avatar":
            author = candidate.post.author
            source = author.avatar if author is not None else None
        else:
            return error_response("invalidInput", status_code=400)
        if source is None:
            return error_response("expiredResult", status_code=404)

        try:
            async with aclosing(
                self.service.load_media(
                    sources=(source,),
                    timeout=_SEARCH_THUMBNAIL_TIMEOUT,
                )
            ) as updates:
                update = await anext(updates, None)
            if update is not None and update.path is not None:
                asset = WebAsset(update.source)
                item = WebItem("image", asset=asset)
                await self._publish_asset(asset, [item], update.path, update.size_bytes)
                if item.preview_url:
                    return json_response(
                        {
                            "status": asset.status,
                            "preview_status": item.preview_status,
                            "url": item.preview_url,
                        }
                    )
        except Exception as exc:
            logger.debug(
                "Parser WebUI could not load a search thumbnail (%s)",
                type(exc).__name__,
            )
        return error_response("mediaUnavailable", status_code=404)

    async def parse(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("invalidInput", status_code=400)
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            return error_response("invalidInput", status_code=400)
        platform = payload.get("platform")
        if platform is not None and (
            not isinstance(platform, str)
            or platform not in {item.name for item in self.service.enabled_platforms()}
        ):
            return error_response("unsupported", status_code=400)
        quality = payload.get("quality")
        if quality is not None and (
            not isinstance(quality, str)
            or not quality.isalnum()
            or len(quality) > 16
        ):
            return error_response("invalidInput", status_code=400)

        now = monotonic()
        selection = payload.get("candidate_id")
        candidate = None
        if selection is not None:
            if not isinstance(selection, str):
                return error_response("invalidInput", status_code=400)
            candidate = self._search_candidates.get(selection)
            if candidate is not None and (
                candidate.owner != request.username or candidate.expires <= now
            ):
                candidate = None

        self.jobs = {
            key: job
            for key, job in self.jobs.items()
            if not job.expires or job.expires > now
        }
        if sum(job.status in {"parsing", "media"} for job in self.jobs.values()) >= 4:
            return error_response("busy", status_code=429)
        if len(self.jobs) >= 64:
            oldest = next(key for key, job in self.jobs.items() if job.expires)
            del self.jobs[oldest]

        key = uuid4().hex
        job = ParseJob(owner=request.username)
        self.jobs[key] = job
        job.task = asyncio.create_task(
            self._parse_job(
                job,
                text.strip(),
                platform,
                candidate=candidate.post if candidate else None,
                quality=quality,
            )
        )
        return json_response({"id": key})

    async def samples(self):
        """Return all test cases for each enabled platform."""
        try:
            cases = tomllib.loads(
                await asyncio.to_thread(
                    self.config.sample_file.read_text, encoding="utf-8"
                )
            )
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            logger.warning("Parser view could not read test samples")
            return error_response("requestFailed", status_code=500)

        groups = []
        for platform in self.service.enabled_platforms():
            samples = [
                {
                    "name": name,
                    "desc": case["desc"],
                    "text": case["url"],
                }
                for name, case in cases.get(platform.name, {}).items()
            ]
            if samples:
                groups.append({**asdict(platform), "samples": samples})
        return json_response(groups)

    def _current_job(self) -> ParseJob | None:
        job = self.jobs.get(request.query.get("id", ""))
        if (
            job
            and job.owner == request.username
            and (not job.expires or job.expires > monotonic())
        ):
            return job
        return None

    async def result(self):
        job = self._current_job()
        if job is None:
            return error_response("expiredResult", status_code=404)
        return json_response(
            {
                "status": job.status,
                "result": job.result,
                "error": job.error,
                "media": [item.to_payload() for item in job.items],
                "translation_on_demand": bool(self.config.translate.enable),
            }
        )

    async def comments(self):
        """Read one comment page using the parse job's continuation token."""
        job = self._current_job()
        if job is None:
            return error_response("expiredResult", status_code=404)
        cursor = request.query.get("cursor", "")

        async with job.comment_lock:
            if self._current_job() is not job:
                return error_response("expiredResult", status_code=404)
            feed = job.comment_cursors.get(cursor)
            if feed is None:
                return error_response("invalidInput", status_code=400)
            previous = feed.previous
            if previous is not None and cursor == previous[0]:
                return json_response(
                    {**previous[1], "media": [item.to_payload() for item in job.items]}
                )
            try:
                async with asyncio.timeout(self.config.network.common_timeout):
                    page = await self.service.get_comment_page(
                        feed.platform, feed.thread, feed.position
                    )
                if (
                    page.next_position is not None
                    and page.next_position in feed.positions
                ):
                    raise ParseException("Comment pagination repeated a position")
                batch = frozenset(
                    comment.source_id
                    or (
                        comment.author,
                        comment.timestamp,
                        comment.text,
                        tuple(
                            part.source.url
                            for part in comment.contents
                            if isinstance(part, ImageContent)
                        ),
                    )
                    for comment in page.items
                )
                if page.next_position is not None and batch and batch in feed.batches:
                    raise ParseException("Comment pagination repeated a batch")
            except LoginRequiredError:
                return error_response("loginRequired", status_code=403)
            except Exception as exc:
                logger.debug(
                    "Could not load %s comments (%s)", feed.platform, type(exc).__name__
                )
                return error_response("commentsFailed", status_code=502)

            if self._current_job() is not job:
                return error_response("expiredResult", status_code=404)
            comments = []
            for comment in page.items:
                if comment.source_id:
                    if comment.source_id in feed.seen:
                        continue
                    feed.seen.add(comment.source_id)
                comments.append(comment)

            sources_before = set(job.assets)
            serialized = self._serialize_comments(job, comments)
            sources = tuple(
                source for source in job.assets if source not in sources_before
            )
            if batch:
                feed.batches.add(batch)
            if previous is not None:
                del job.comment_cursors[previous[0]]
            feed.position = page.next_position
            next_cursor = None
            if feed.position is not None:
                feed.positions.add(feed.position)
                next_cursor = uuid4().hex
                job.comment_cursors[next_cursor] = feed
            result = {
                "comments": serialized,
                "next_cursor": next_cursor,
                "comment_count": page.total,
                "first_page_only": page.first_page_only,
                "translation_on_demand": bool(self.config.translate.enable),
            }
            feed.previous = (cursor, result)
            try:
                await self._load_job_assets(
                    job,
                    sources,
                    platform=feed.platform,
                    timeout=self.config.network.common_timeout,
                )
            finally:
                for source in sources:
                    asset = job.assets[source]
                    if asset.status == "pending":
                        asset.status = "failed"
                        asset.error = "mediaUnavailable"
            return json_response(
                {
                    **result,
                    "media": [item.to_payload() for item in job.items],
                }
            )

    def _register_translation(
        self,
        job: ParseJob,
        text: str,
        *,
        markdown: bool = False,
        source_language: str = "",
        comment: bool = False,
        post_body: tuple[str, ...] | None = None,
    ) -> str | None:
        """Register parsed text that the view may translate on demand."""
        settings = self.config.translate
        if (
            not settings.enable
            or not text.strip()
            or len(text) > settings.max_input_chars
        ):
            return None
        translator = self.service.translator
        if post_body is None and not translator.needs_translation(
            text, translator.target_language, source_language=source_language
        ):
            return None
        identity = (text, markdown, source_language, comment, id(post_body))
        digest = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:24]
        if (
            digest not in job.translation_sources
            and len(job.translation_sources) >= _MAX_TRANSLATION_SOURCES
        ):
            return None
        job.translation_sources[digest] = _TranslationSource(
            text, markdown, source_language, comment, post_body
        )
        return digest

    async def translate(self):
        """Translate registered texts for the parse job owner on demand."""
        if not self.config.translate.enable:
            return error_response("translationDisabled", status_code=403)
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("invalidInput", status_code=400)
        job_id = payload.get("id")
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if (
            job is None
            or job.owner != request.username
            or (job.expires and job.expires <= monotonic())
        ):
            return error_response("expiredResult", status_code=404)
        keys = payload.get("keys")
        comment_batch = payload.get("comments", False)
        if not isinstance(comment_batch, bool):
            return error_response("invalidInput", status_code=400)
        max_keys = _MAX_TRANSLATION_SOURCES if comment_batch else _MAX_TRANSLATION_KEYS
        if (
            not isinstance(keys, list)
            or not keys
            or len(keys) > max_keys
            or any(not isinstance(key, str) or len(key) > 64 for key in keys)
        ):
            return error_response("invalidInput", status_code=400)
        sources = {
            key: source
            for key in dict.fromkeys(keys)
            if (source := job.translation_sources.get(key)) is not None
            and (not comment_batch or source.is_comment)
        }
        if not sources:
            return error_response("invalidInput", status_code=400)
        texts = {key: source.text for key, source in sources.items()}
        languages = {key: source.language_code for key, source in sources.items()}
        too_large = False
        translator = self.service.translator
        if comment_batch:
            translations, too_large = await translator.translate_comments(
                texts, source_languages=languages
            )
        else:
            post_bodies = {
                key: source.post_body
                for key, source in sources.items()
                if source.post_body is not None
            }
            translations = await translator.translate_many(
                texts, source_languages=languages, post_bodies=post_bodies
            )
        result = {}
        for key, translation in translations.items():
            if not isinstance(key, str):
                continue
            entry: dict[str, str] = {
                "text": translation.text,
                "language_code": translation.language_code,
            }
            if sources[key].markdown:
                entry["html"] = "".join(render_markdown(translation.text))
            result[key] = entry
        response: dict[str, object] = {"translations": result}
        if too_large:
            response["too_large"] = True
        return json_response(response)

    async def download(self):
        job = self._current_job()
        index = request.query.get("item", -1, type=int)
        if job is None or not 0 <= index < len(job.items):
            return error_response("expiredResult", status_code=404)
        asset = job.items[index].asset
        if asset is None or asset.path is None or not asset.path.is_file():
            return error_response("mediaUnavailable", status_code=404)
        return file_response(asset.path, filename=asset.name or asset.path.name)

    def _serialize_comments(
        self, job: ParseJob, comments: Iterable[Comment]
    ) -> list[dict]:
        now = time()

        def serialize_comment(comment: Comment) -> dict:
            contents = []
            for part in iter_content_items(comment.contents):
                if isinstance(part, StickerContent):
                    source = part.source
                    if (sticker := job.sticker_indexes.get(source)) is None:
                        sticker = job.add_item(WebItem("image"), source)
                        job.sticker_indexes[source] = sticker
                    contents.append(
                        {
                            "text": part.alt,
                            "media": sticker,
                            "layout": "block" if part.block else "inline",
                        }
                    )
                elif isinstance(part, TextContent):
                    contents.append({"text": part.text})
                elif isinstance(part, MediaContent):
                    contents.append({"media": job.add_content_media(part)})
            return {
                "author": comment.author,
                "timestamp": comment.timestamp,
                "timestamp_display": get_friendly_time(
                    comment.timestamp, self.config.timezone, now=now
                ),
                "like_count": comment.like_count,
                "avatar": job.add_image(comment.avatar),
                "contents": contents,
                "replies": [],
                "reply_count": comment.reply_count,
                "location": comment.location,
                "device": comment.device,
                "source_id": comment.source_id,
                "reply_id": comment.reply_id,
                "reply_name": comment.reply_name,
                "pinned": comment.pinned,
                "author_liked": comment.author_liked,
                "author_replied": comment.author_replied,
                "translation_key": self._register_translation(
                    job,
                    comment.text,
                    source_language=comment.language_code,
                    comment=True,
                ),
            }

        return [
            {
                **serialize_comment(comment),
                "replies": [serialize_comment(reply) for reply in comment.replies],
            }
            for comment in comments
        ]

    async def _parse_job(
        self,
        job: ParseJob,
        text: str,
        platform: str | None = None,
        *,
        candidate: Post | None = None,
        quality: str | None = None,
    ) -> None:
        add_item = job.add_item
        add_image = job.add_image
        add_content_media = job.add_content_media
        sources: tuple[MediaSource, ...] = ()

        def serialize_preview(post: Post) -> dict:
            author = None
            if post.author:
                author = {
                    "name": post.author.name,
                    "avatar": add_image(post.author.avatar),
                    "source_id": post.author.source_id,
                    "profile_url": post.author.profile_url,
                }

            indexes = []
            cover_index = None
            translator = self.service.translator
            post_texts = (
                translator.post_texts(post) if self.config.translate.enable else {}
            )
            post_body = tuple(text for text, _ in post_texts.values())
            translate_body = bool(post_body) and translator.needs_translation(
                post_body,
                translator.target_language,
                source_language=post.language_code,
            )
            for content in post.contents or ():
                if isinstance(content, GalleryContent):
                    if not content.items:
                        continue
                    entries = []
                    for entry in content.items:
                        index = add_content_media(entry)
                        entries.append(index)
                        if (
                            cover_index is None
                            and isinstance(entry, ImageContent)
                            and post.cover is not None
                            and entry.source is post.cover.source
                        ):
                            cover_index = index
                    soundtrack = content.background_audio
                    indexes.append(
                        add_item(
                            WebItem(
                                "gallery",
                                {
                                    "items": entries,
                                    "soundtrack": add_item(WebItem("audio"), soundtrack)
                                    if soundtrack is not None
                                    else None,
                                    "background_start": content.background_start
                                    if isfinite(content.background_start)
                                    else 0.0,
                                },
                            )
                        )
                    )
                    continue
                if isinstance(content, PostReferenceContent):
                    indexes.append(
                        add_item(
                            WebItem(
                                "post_reference",
                                {
                                    "relation": content.relation,
                                    "post": serialize_preview(content.post),
                                },
                            )
                        )
                    )
                    continue
                if isinstance(content, (TextContent, MarkdownContent)):
                    index = add_item(WebItem.from_content(content))
                    if translate_body:
                        source_text, markdown = post_texts[content]
                        if key := self._register_translation(
                            job,
                            source_text,
                            markdown=markdown,
                            source_language=post.language_code,
                            post_body=post_body,
                        ):
                            job.items[index].fields["translation_key"] = key
                    indexes.append(index)
                    continue
                if isinstance(content, LinkContent):
                    indexes.append(
                        add_item(
                            WebItem.from_content(
                                content, cover=add_image(content.preview)
                            )
                        )
                    )
                    continue
                if isinstance(content, (PollContent, StickerContent)):
                    text = (
                        content.alt
                        if isinstance(content, StickerContent)
                        else content.plain_text
                    )
                    indexes.append(add_item(WebItem("text", {"text": text})))
                    continue
                if isinstance(content, LiveRoomContent):
                    indexes.append(
                        add_item(
                            WebItem.from_content(
                                content,
                                cover=add_image(content.cover),
                                keyframe=add_image(content.keyframe),
                            )
                        )
                    )
                    continue
                if isinstance(content, MediaContent):
                    index = add_content_media(content)
                    indexes.append(index)
                    if (
                        cover_index is None
                        and isinstance(content, ImageContent)
                        and post.cover is not None
                        and content.source is post.cover.source
                    ):
                        cover_index = index

            if cover_index is None:
                cover_index = add_image(post.cover)

            comment_cursor = None
            comment_state = None
            thread = post.comment_thread
            if thread is not None and thread.state == "preview_only":
                comment_state = "commentPreviewOnly"
            elif thread is not None and thread.state in ("more", "retry_first"):
                comment_cursor = uuid4().hex
                position = thread.next_position
                feed = CommentFeed(post.platform.name, thread, position=position)
                if position is not None:
                    feed.positions.add(position)
                feed.seen.update(
                    comment.source_id for comment in post.comments if comment.source_id
                )
                job.comment_cursors[comment_cursor] = feed

            return {
                "platform": asdict(post.platform),
                "source_id": post.source_id,
                "author": author,
                "title": post.title,
                "timestamp": post.timestamp,
                "updated_at": post.updated_at,
                "tags": list(post.tags),
                "url": post.url,
                "cover": cover_index,
                "items": indexes,
                "comments": self._serialize_comments(job, post.comments),
                "comment_cursor": comment_cursor,
                "comment_state": comment_state,
                "comment_count": post.comment_count,
                "comment_preview_limit": max(0, self.config.collection.max_comments),
                "device": post.device,
                # The WebUI formats these metrics from their numeric values.
                "view_count": post.view_count,
                "like_count": post.like_count,
                "favorite_count": post.favorite_count,
                "share_count": post.share_count,
                "approximate_counts": interaction_count_labels(post.approximate_counts),
            }

        try:
            async with asyncio.timeout(_PARSE_JOB_TIMEOUT):
                if candidate is None:
                    post = await self.service.parse_url(text, platform_name=platform)
                else:
                    post = await self.service.parse_search_result(candidate)
                # Music parsers hand back a quality menu first; the WebUI picks one
                # and asks again, so the first pass must not download any audio.
                prompt = (post.extra or {}).get("quality_prompt")
                chosen = None
                if prompt:
                    keys = [key for key, _ in prompt["options"]]
                    chosen = quality if quality in keys else prompt["default"]
                    post = await prompt["rebuild"](chosen)
                job.result = serialize_preview(post)
                if prompt:
                    job.result["quality"] = {
                        "options": [
                            {"key": key, "label": label}
                            for key, label in prompt["options"]
                        ],
                        "selected": chosen,
                    }
                if sources := tuple(job.assets):
                    job.status = "media"
                    await self._load_job_assets(
                        job, sources, platform=post.platform.name
                    )
                job.status = "done"
        except UnsupportedLinkError:
            job.error = "unsupported"
        except DownloadLimitException:
            job.error = "limit"
        except TimeoutError:
            job.error = "timeout"
        except LoginRequiredError:
            job.error = "loginRequired"
        except VerificationRequiredError:
            job.error = "verificationRequired"
        except ContentUnavailableError:
            job.error = "contentUnavailable"
        except ParseException:
            job.error = "parseFailed"
        except Exception as exc:
            logger.warning(
                "Parser view could not parse the submitted content (%s)",
                type(exc).__name__,
            )
            job.error = "parseFailed"
        finally:
            for source in sources:
                asset = job.assets[source]
                if asset.status == "pending":
                    asset.status = "failed"
                    asset.error = job.error or "mediaUnavailable"
            if job.error:
                job.status = "done" if job.result else "failed"
            job.expires = monotonic() + self.config.result_ttl

    async def _load_job_assets(
        self,
        job: ParseJob,
        sources: tuple[MediaSource, ...],
        *,
        platform: str,
        timeout: float | None = None,
    ) -> None:
        if not sources:
            return
        async with aclosing(
            self.service.load_media(sources=sources, timeout=timeout)
        ) as updates:
            async for update in updates:
                if update.error is not None and not isinstance(
                    update.error, DownloadLimitException
                ):
                    cause = update.error.__cause__ or update.error
                    logger.warning(
                        "Parser WebUI could not load %s media (%s)",
                        platform,
                        type(cause).__name__,
                    )
                asset = job.assets[update.source]
                if update.path is not None:
                    await self._publish_asset(
                        asset,
                        job.items_by_source[update.source],
                        update.path,
                        update.size_bytes,
                    )
                else:
                    asset.status = "failed"
                    asset.error = (
                        "limit"
                        if isinstance(update.error, DownloadLimitException)
                        else "mediaUnavailable"
                    )

    async def _publish_asset(
        self, asset: WebAsset, items: list[WebItem], path: Path, size_bytes: int | None
    ) -> None:
        try:
            path = path.resolve(strict=True)
            if (
                not path.is_relative_to(self.config.temp_dir.resolve())
                or not path.is_file()
            ):
                raise FileNotFoundError
        except Exception as exc:
            logger.warning(
                "Parser WebUI could not publish a media file (%s)",
                type(exc).__name__,
            )
            asset.status = "failed"
            asset.error = "mediaUnavailable"
            return

        try:
            for item in items:
                try:
                    if item.can_preview(path):
                        token = await file_token_service.register_file(
                            str(path),
                            timeout=self.config.result_ttl + 180,
                            single_use=False,
                        )
                        item.preview_url = f"/api/v1/files/tokens/{token}"
                except Exception as exc:
                    logger.warning(
                        "Parser WebUI could not publish %s preview (%s)",
                        item.kind,
                        type(exc).__name__,
                    )
                    item.preview_failed = True
        finally:
            # Publish the file and preview state in the same pollable update.
            asset.path = path
            asset.size_bytes = size_bytes
            asset.status = "ready"

    async def check_login(self):
        """Verify the current platform credentials and return their status."""
        payload = await request.json(default={})
        platform = payload.get("platform") if isinstance(payload, dict) else None
        if not isinstance(platform, str) or not self.service.can_check_login(platform):
            return error_response("loginUnavailable", status_code=404)
        return json_response({"status": await self.service.check_login(platform)})

    async def login(self):
        platform = request.query.get("platform", "")
        if platform not in {item.name for item in self.service.find_login_platforms()}:
            return error_response("loginUnavailable", status_code=404)

        async def events() -> AsyncGenerator[str, None]:
            try:
                async with aclosing(self.service.login(platform)) as updates:
                    async for update in updates:
                        data = {"status": update.status.value}
                        if update.status == LoginStatus.QR_READY and update.qr_code:
                            data["qr"] = base64.b64encode(update.qr_code).decode(
                                "ascii"
                            )
                        yield f"data: {json.dumps(data)}\n\n"
            except Exception:
                yield 'data: {"status":"failed"}\n\n'

        return stream_response(events())
