"""Expose parsing, media and platform login to the plugin view."""

import asyncio
import base64
import json
import tomllib
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from math import isfinite
from mimetypes import guess_type
from pathlib import Path
from time import monotonic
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
    FileContent,
    GraphicsContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LoginStatus,
    MediaSource,
    ParseResult,
    Platform,
    PollContent,
    QuoteContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .parsers import BaseParser
from .service import ParserService

_PARSE_JOB_TIMEOUT = 180

_MEDIA_TYPES = {
    AudioContent: "audio",
    LivePhotoContent: "video",
    FileContent: "file",
    GraphicsContent: "image",
    ImageContent: "image",
    VideoContent: "video",
}


@dataclass(slots=True)
class WebMedia:
    """Track the publication state of a content item in the plugin view."""

    kind: str
    content: TextContent | MediaSource
    status: str = "pending"
    preview_url: str | None = None
    path: Path | None = None
    cover: int | None = None
    error: str | None = None
    size_bytes: int | None = None

    @property
    def name(self) -> str | None:
        """Return the attachment name or the name of the published file."""
        name = self.content.name if isinstance(self.content, FileContent) else None
        return self.path.name if self.path is not None and not name else name

    def to_payload(self) -> dict:
        """Serialize the item for the plugin view."""
        content = self.content
        dimensions = (
            content.dimensions
            if isinstance(content, (ImageContent, GraphicsContent, VideoContent))
            else None
        )
        playback = (
            content if isinstance(content, (AudioContent, VideoContent)) else None
        )
        duration = playback.duration if playback is not None else 0
        return {
            "kind": self.kind,
            "text": content.text
            if isinstance(content, (TextContent, GraphicsContent))
            else None,
            "alt": content.alt
            if isinstance(content, (ImageContent, GraphicsContent))
            else None,
            "status": self.status,
            "name": self.name,
            "url": self.preview_url,
            "cover": self.cover,
            "error": self.error,
            "title": playback.title if playback is not None else None,
            "duration": duration if duration > 0 and isfinite(duration) else None,
            "width": dimensions[0] if dimensions is not None else None,
            "height": dimensions[1] if dimensions is not None else None,
            "artists": content.artists if isinstance(content, AudioContent) else None,
            "album": content.album if isinstance(content, AudioContent) else None,
            "size_bytes": self.size_bytes,
        }


@dataclass(slots=True)
class ParseJob:
    owner: str | None
    status: str = "parsing"
    result: dict | None = None
    error: str | None = None
    media: list[WebMedia] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    expires: float = 0


class WebController:
    """Adapt parser results to the AstrBot plugin view."""

    def __init__(self, context: Context, config: PluginConfig, service: ParserService):
        self.config = config
        self.service = service
        self.jobs: dict[str, ParseJob] = {}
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
            ("/parse", self.parse, ["POST"], "Start link parsing"),
            ("/result", self.result, ["GET"], "Read a parse result"),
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
                self.config.set_cookies(name, cookies.strip())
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
            or page < 1
        ):
            return error_response("invalidInput", status_code=400)
        if platform not in {item.name for item in self.service.searchable_platforms()}:
            return error_response("unsupported", status_code=400)
        try:
            results = await self.service.search(
                platform, keyword.strip(), page=page, count=12
            )
        except Exception:
            logger.exception("Parser search failed for %s", platform)
            return error_response("requestFailed", status_code=502)
        return json_response([result.to_dict() for result in results])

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
            self._parse_job(job, text.strip(), platform, quality)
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
                "media": [item.to_payload() for item in job.media],
            }
        )

    async def download(self):
        job = self._current_job()
        index = request.query.get("item", -1, type=int)
        if job is None or not 0 <= index < len(job.media):
            return error_response("expiredResult", status_code=404)
        item = job.media[index]
        if item.path is None or not item.path.is_file():
            return error_response("mediaUnavailable", status_code=404)
        return file_response(item.path, filename=item.name or item.path.name)

    async def _parse_job(
        self,
        job: ParseJob,
        text: str,
        platform: str | None = None,
        quality: str | None = None,
    ) -> None:
        media_by_source: dict[MediaSource, list[WebMedia]] = {}

        def add_media(item: WebMedia) -> int:
            index = len(job.media)
            job.media.append(item)
            if item.status == "pending" and isinstance(item.content, MediaSource):
                media_by_source.setdefault(item.content.origin, []).append(item)
            return index

        def serialize_comment(comment: Comment) -> dict:
            body = []
            for part in comment.body:
                if isinstance(part, StickerContent):
                    sticker = add_media(WebMedia("image", part.source.origin))
                    body.append({"text": part.fallback_text, "image": sticker})
                else:
                    body.append({"text": part.text})
            return {
                "author": comment.author,
                "text": comment.text,
                "timestamp": comment.timestamp,
                "like_count": comment.like_count,
                "avatar": add_media(WebMedia("image", comment.avatar.origin))
                if comment.avatar is not None
                else None,
                "pictures": [
                    add_media(WebMedia("image", picture.origin))
                    for picture in comment.pictures
                ],
                "body": body,
                "replies": [serialize_comment(reply) for reply in comment.replies],
                "location": comment.location,
                "reply_to": comment.reply_to,
                "pinned": comment.pinned,
                "author_liked": comment.author_liked,
            }

        async def serialize(result: ParseResult) -> dict:
            replacements: dict[int, WebMedia] = {}
            for group in result.send_groups:
                video = group.combined_video
                if video is None:
                    continue
                # Leave part of the job's deadline for loading the individual clips.
                timeout = min(
                    self.config.network.download_timeout, _PARSE_JOB_TIMEOUT / 2
                )
                async with aclosing(
                    self.service.load_media(result, sources=(video,), timeout=timeout)
                ) as updates:
                    combined = await anext(updates)
                if combined.path is None:
                    continue
                item = WebMedia("video", video)
                await self._publish_media(item, combined.path, combined.size_bytes)
                if item.preview_url:
                    replacements.update(
                        (id(clip), item)
                        for clip in group.contents
                        if isinstance(clip, LivePhotoContent)
                    )

            author = None
            if result.author:
                author = {
                    "name": result.author.name,
                    "avatar": (
                        add_media(WebMedia("image", result.author.avatar.origin))
                        if result.author.avatar is not None
                        else None
                    ),
                }

            indexes = []
            added: set[int] = set()
            for content in result.contents:
                if (replacement := replacements.get(id(content))) is not None:
                    if id(replacement) not in added:
                        video = replacement.content
                        if isinstance(video, VideoContent) and video.cover is not None:
                            replacement.cover = add_media(
                                WebMedia("image", video.cover)
                            )
                        indexes.append(add_media(replacement))
                        added.add(id(replacement))
                    continue
                if isinstance(content, TextContent):
                    indexes.append(add_media(WebMedia("text", content, status="ready")))
                    continue
                if isinstance(
                    content, (LinkContent, PollContent, QuoteContent, StickerContent)
                ):
                    text = (
                        content.fallback_text
                        if isinstance(content, StickerContent)
                        else content.plain_text
                    )
                    if isinstance(content, LinkContent) and content.preview is not None:
                        indexes.append(
                            add_media(
                                WebMedia(
                                    "image", GraphicsContent(content.preview, text=text)
                                )
                            )
                        )
                    else:
                        indexes.append(
                            add_media(
                                WebMedia("text", TextContent(text), status="ready")
                            )
                        )
                    continue
                if not isinstance(content, MediaSource):
                    continue
                item = WebMedia(_MEDIA_TYPES.get(type(content), "file"), content)
                if isinstance(content, (VideoContent, AudioContent)):
                    if content.cover is not None:
                        item.cover = add_media(WebMedia("image", content.cover.origin))
                if (
                    isinstance(content, LivePhotoContent)
                    and content.preview is not None
                ):
                    item.cover = add_media(WebMedia("image", content.preview))
                indexes.append(add_media(item))

            return {
                "platform": asdict(result.platform),
                "author": author,
                "title": result.title,
                "text": result.text,
                "timestamp": result.timestamp,
                "url": result.url,
                "items": indexes,
                "repost": await serialize(result.repost) if result.repost else None,
                "comments": [serialize_comment(comment) for comment in result.comments],
                "comment_count": result.comment_count,
            }

        try:
            async with asyncio.timeout(_PARSE_JOB_TIMEOUT):
                result = await self.service.parse_url(text, platform_name=platform)
                # Music parsers hand back a quality menu first; the WebUI picks one
                # and asks again, so the first pass must not download any audio.
                prompt = (result.extra or {}).get("quality_prompt")
                chosen = None
                if prompt:
                    keys = [key for key, _ in prompt["options"]]
                    chosen = quality if quality in keys else prompt["default"]
                    result = await prompt["rebuild"](chosen)
                job.result = await serialize(result)
                if prompt:
                    job.result["quality"] = {
                        "options": [
                            {"key": key, "label": label}
                            for key, label in prompt["options"]
                        ],
                        "selected": chosen,
                    }
                if media_by_source:
                    job.status = "media"
                    async with aclosing(
                        self.service.load_media(result, sources=media_by_source)
                    ) as updates:
                        async for update in updates:
                            if update.error is not None and not isinstance(
                                update.error, DownloadLimitException
                            ):
                                cause = update.error.__cause__ or update.error
                                logger.warning(
                                    "Parser WebUI could not load %s media (%s)",
                                    result.platform.name,
                                    type(cause).__name__,
                                )
                            for item in media_by_source[update.source]:
                                if update.path is not None:
                                    await self._publish_media(
                                        item, update.path, update.size_bytes
                                    )
                                else:
                                    item.status = "failed"
                                    item.error = (
                                        "limit"
                                        if isinstance(
                                            update.error, DownloadLimitException
                                        )
                                        else "mediaUnavailable"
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
            for item in job.media:
                if item.status == "pending":
                    item.status = "failed"
                    item.error = job.error or "mediaUnavailable"
            if job.error:
                job.status = "done" if job.result else "failed"
            job.expires = monotonic() + self.config.result_ttl

    async def _publish_media(
        self, item: WebMedia, path: Path, size_bytes: int | None
    ) -> None:
        try:
            path = path.resolve(strict=True)
            if (
                not path.is_relative_to(self.config.temp_dir.resolve())
                or not path.is_file()
            ):
                raise FileNotFoundError
            mime = guess_type(path.name)[0] or ""
            if (
                item.kind in {"image", "audio", "video"}
                and mime.startswith(f"{item.kind}/")
                and mime != "image/svg+xml"
            ):
                token = await file_token_service.register_file(
                    str(path), timeout=self.config.result_ttl + 180, single_use=False
                )
                item.preview_url = f"/api/v1/files/tokens/{token}"
            item.path = path
            item.size_bytes = size_bytes
            item.status = "ready"
        except Exception as exc:
            logger.warning(
                "Parser WebUI could not publish %s media (%s)",
                item.kind,
                type(exc).__name__,
            )
            item.status = "failed"
            item.error = "mediaUnavailable"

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
