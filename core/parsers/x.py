"""Parse public X posts through FxTwitter."""

from contextlib import suppress
from datetime import UTC, datetime
from re import Match
from typing import Any, ClassVar
from urllib.parse import urlsplit

from aiohttp import ClientError

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    Content,
    ImageContent,
    LinkContent,
    ParseResult,
    Platform,
    PollContent,
    PollOption,
    VideoContent,
)
from ..utils.comments import parse_comment_count
from ..utils.translate import TranslateMixin
from ..utils.url import is_trusted_https_url
from .base import BaseParser, handle

_FXTWITTER_STATUS_URL = "https://api.fxtwitter.com/2/status"
_MEDIA_DOMAINS = ("twimg.com",)
_POST_DOMAINS = ("x.com", "twitter.com")


def _trusted_media_url(value: object) -> str | None:
    if isinstance(value, str) and is_trusted_https_url(value, _MEDIA_DOMAINS):
        return value
    return None


class XParser(TranslateMixin, BaseParser):
    """Parse X posts and their quoted posts."""

    platform: ClassVar[Platform] = Platform(name="x", display_name="X")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "twitter.com",
        (
            r"(?<![A-Za-z0-9.-])(?:(?:www|mobile)\.)?twitter\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/(?P<id>[0-9]+)"
        ),
    )
    @handle(
        "x.com",
        (
            r"(?<![A-Za-z0-9.-])(?:www\.)?x\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/(?P<id>[0-9]+)"
        ),
    )
    async def _parse(self, searched: Match[str]) -> ParseResult:
        post_id = searched["id"]
        try:
            async with self.session.get(
                f"{_FXTWITTER_STATUS_URL}/{post_id}",
                headers={"Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                code = response.status
                payload = await response.json() if code == 200 else None
        except (ClientError, TimeoutError) as exc:
            raise ParseException("FxTwitter 请求失败") from exc
        except ValueError as exc:
            raise ParseException("FxTwitter 返回了无效的 JSON") from exc

        if isinstance(payload, dict):
            code = payload.get("code", code)
        if code == 429:
            raise ParseException("FxTwitter 接口限流，请稍后重试")
        if code in (401, 403, 404):
            raise ParseException("帖子不存在或不可见")
        if code != 200:
            raise ParseException(f"FxTwitter 请求失败（状态码 {code}）")

        match payload:
            case {"status": {"type": "status", "id": status_id} as post} if (
                status_id == post_id
            ):
                result = await self._build_post(post, f"https://{searched[0]}")
            case {"status": {"type": "tombstone"}}:
                raise ParseException("帖子不存在或不可见")
            case _:
                raise ParseException("FxTwitter 返回了无效的帖子数据")
        if not (result.text or result.contents or result.repost):
            raise ParseException("帖子没有可解析的内容")
        return self._with_chat_text(result)

    async def _build_post(self, post: dict[str, Any], url: str) -> ParseResult:
        author = None
        if isinstance(user := post.get("author"), dict):
            avatar = _trusted_media_url(user.get("avatar_url"))
            author = Author(
                user.get("name") or user.get("screen_name") or "无用户名",
                avatar=self.downloader.download(avatar, default_suffix=".jpg")
                if avatar
                else None,
            )

        timestamp = post.get("created_timestamp")
        if type(timestamp) is not int:
            timestamp = None
            if isinstance(created_at := post.get("created_at"), str):
                with suppress(ValueError):
                    timestamp = int(
                        datetime.strptime(
                            created_at, "%a %b %d %H:%M:%S %z %Y"
                        ).timestamp()
                    )

        repost = None
        match post.get("quote"):
            case {"type": "status", "id": str(quote_id)} as quote if (
                quote_id.isdecimal()
            ):
                quote_url = quote.get("url")
                if not (
                    isinstance(quote_url, str)
                    and is_trusted_https_url(quote_url, _POST_DOMAINS)
                ):
                    quote_url = f"https://x.com/i/web/status/{quote_id}"
                repost = await self._build_post(quote, quote_url)

        text = post.get("text")
        body = text.strip() if isinstance(text, str) else ""
        if body and (translated := await self._translate(body)):
            # 含外文的推文附上译文：译文在上，原文在下
            translation, _lang, label = translated
            body = (
                f"【{label}】\n{translation}\n\n"
                "────────────────────\n\n"
                f"【原文】\n{body}"
            )
        contents = self._parse_media(post.get("media"))
        contents.extend(self._parse_links(post.get("raw_text")))
        if poll := self._parse_poll(post.get("poll")):
            contents.append(poll)
        return self.result(
            text=body,
            author=author,
            timestamp=timestamp,
            url=url,
            contents=contents,
            repost=repost,
        )

    @staticmethod
    def _parse_links(raw_text: object) -> list[LinkContent]:
        if not isinstance(raw_text, dict) or not isinstance(
            facets := raw_text.get("facets"), list
        ):
            return []
        links = []
        seen: set[str] = set()
        for facet in facets:
            if not isinstance(facet, dict) or facet.get("type") != "url":
                continue
            url = facet.get("replacement") or facet.get("original")
            if (
                not isinstance(url, str)
                or url in seen
                or any(char.isspace() or char == "\\" for char in url)
            ):
                continue
            with suppress(ValueError):
                parts = urlsplit(url)
                if (
                    parts.scheme in {"http", "https"}
                    and parts.hostname
                    and parts.username is None
                    and parts.password is None
                ):
                    title = facet.get("display")
                    links.append(
                        LinkContent(
                            url,
                            title if isinstance(title, str) and title != url else "",
                        )
                    )
                    seen.add(url)
        return links

    @staticmethod
    def _parse_poll(payload: object) -> PollContent | None:
        if not isinstance(payload, dict) or not isinstance(
            choices := payload.get("choices"), list
        ):
            return None
        options = tuple(
            PollOption(label.strip(), parse_comment_count(choice.get("count")))
            for choice in choices
            if isinstance(choice, dict)
            and isinstance(label := choice.get("label"), str)
            and label.strip()
        )
        if len(options) < 2:
            return None
        ends_at = payload.get("ends_at")
        closed = payload.get("time_left_en") == "Final results"
        if isinstance(ends_at, str):
            with suppress(ValueError):
                end = datetime.fromisoformat(ends_at)
                closed = closed or (end.tzinfo is not None and end <= datetime.now(UTC))
        return PollContent(
            options,
            total_votes=parse_comment_count(payload.get("total_votes")),
            total_voters=parse_comment_count(payload.get("total_voters")),
            closed=closed,
            close_at=ends_at if isinstance(ends_at, str) and ends_at else None,
        )

    def _parse_media(self, media: object) -> list[Content]:
        if not isinstance(media, dict) or not isinstance(
            entries := media.get("all"), list
        ):
            return []

        contents: list[Content] = []
        for entry in entries:
            match entry:
                case {"type": "photo", "url": photo_url}:
                    if url := _trusted_media_url(photo_url):
                        contents.append(
                            ImageContent(
                                self.downloader.download(url, default_suffix=".jpg"),
                                alt=entry.get("altText") or "",
                            )
                        )
                case {"type": "video" | "gif" as kind}:
                    if not (url := self._pick_video_url(entry)):
                        continue
                    source = self.downloader.download(url, default_suffix=".mp4")
                    thumbnail = _trusted_media_url(entry.get("thumbnail_url"))
                    preview = None
                    if thumbnail:
                        preview = ImageContent(
                            self.downloader.download(thumbnail, default_suffix=".jpg")
                        )
                    duration = entry.get("duration")
                    contents.append(
                        VideoContent(
                            source,
                            cover=preview,
                            duration=duration
                            if kind == "video" and isinstance(duration, (float, int))
                            else 0.0,
                            format="mp4",
                            animated=kind == "gif",
                        )
                    )
        return contents

    @staticmethod
    def _pick_video_url(video: dict[str, Any]) -> str | None:
        best_url = None
        best_bitrate = -1
        if isinstance(formats := video.get("formats"), list):
            for variant in formats:
                if not isinstance(variant, dict):
                    continue
                if not (url := _trusted_media_url(variant.get("url"))):
                    continue
                container = variant.get("container")
                if container != "mp4" and (
                    container or not urlsplit(url).path.lower().endswith(".mp4")
                ):
                    continue
                bitrate = variant.get("bitrate")
                bitrate = bitrate if isinstance(bitrate, (float, int)) else 0
                if bitrate > best_bitrate:
                    best_url, best_bitrate = url, bitrate

        if best_url is not None:
            return best_url
        for key in ("url", "transcode_url"):
            url = _trusted_media_url(video.get(key))
            if url and urlsplit(url).path.lower().endswith(".mp4"):
                return url
        return None
