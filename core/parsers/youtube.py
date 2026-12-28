import re
from collections.abc import Iterator
from decimal import Decimal
from typing import ClassVar

import msgspec
from aiohttp import ClientError
from astrbot.api import logger
from msgspec import Struct

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..downloaders.ytdlp import read_subtitle_tracks
from ..exception import ParseException
from ..models import Author, ImageContent, Post, VideoContent
from ..utils.cookie import CookieJar
from ..utils.counts import parse_count
from ..utils.time import parse_duration
from ..utils.url import is_trusted_https_url
from .base import BaseParser, Platform, handle

SUBTITLE_HOSTS = (
    "www.youtube.com",
    "youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "www.youtube-nocookie.com",
)

_VIDEO_FORMAT = "bv*[height<=720]+ba/b[height<=720]"

# The web browse and search endpoints share this InnerTube client context.
_INNERTUBE_CONTEXT = {
    "client": {
        "hl": "zh-HK",
        "gl": "US",
        "deviceMake": "Apple",
        "deviceModel": "",
        "clientName": "WEB",
        "clientVersion": "2.20251002.00.00",
        "osName": "Macintosh",
        "osVersion": "10_15_7",
    },
    "user": {"lockedSafetyMode": False},
    "request": {
        "useSsl": True,
        "internalExperimentFlags": [],
        "consistencyTokenJars": [],
    },
}
# Request video results only.
_VIDEO_FILTER = "EgIQAQ%3D%3D"
_THUMBNAIL_HOSTS = ("ytimg.com", "ggpht.com", "googleusercontent.com")
_VIDEO_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
_CHANNEL_ID_PATTERN = re.compile(r"[\w-]+", re.ASCII)
_VIEW_COUNT_PATTERN = re.compile(
    r"(?:(?:收看|觀看)次數\s*[：:]\s*)?"
    r"(?P<number>[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)\s*"
    r"(?P<unit>[KMB萬万億亿])?\s*(?:次(?:觀看|收看)?|views?)?",
    re.IGNORECASE,
)
_VIEW_COUNT_UNITS = {
    "k": 1_000,
    "m": 1_000_000,
    "b": 1_000_000_000,
    "萬": 10_000,
    "万": 10_000,
    "億": 100_000_000,
    "亿": 100_000_000,
}


class YouTubeParser(BaseParser):
    """油管解析器"""

    platform: ClassVar[Platform] = Platform(name="youtube", display_name="油管")
    BASE_URL: ClassVar[str] = "https://www.youtube.com"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.youtube
        self.headers.update({"Referer": f"{self.BASE_URL}/"})
        self.cookiejar = CookieJar(config, self.mycfg, domain="youtube.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.subtitle_downloader = AiohttpDownloader(
            config,
            headers=self.headers,
            proxy=self.proxy,
            trusted_hosts=SUBTITLE_HOSTS,
            preserve_url_encoding=True,
        )
        self._resources.push_async_callback(self.subtitle_downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    @handle("youtu", r"youtu\.be/[A-Za-z\d\._\?%&\+\-=/#]+")
    @handle(
        "youtube",
        r"youtube\.com/(?:watch|shorts)(?:/[A-Za-z\d_\-]+|\?v=[A-Za-z\d_\-]+)",
    )
    async def _parse_video(self, searched: re.Match[str]):
        return await self.parse_video(searched)

    async def parse_video(self, searched: re.Match[str]):
        url = searched.group(0)

        video_info = await self.ytdlp.extract_info(
            url, cookiefile=self.cookiejar.cookie_file, format=_VIDEO_FORMAT, node=True
        )
        author = (
            await self._fetch_author_info(video_info.channel_id)
            if video_info.channel_id
            else Author(video_info.channel or video_info.uploader or "YouTube")
        )

        video = self.ytdlp.download(
            url,
            cookiefile=self.cookiejar.cookie_file,
            format=_VIDEO_FORMAT,
            node=True,
        )
        video.url = video_info.url
        width, height = video_info.width, video_info.height
        dimensions = (
            (width, height)
            if width is not None and height is not None and min(width, height) > 0
            else None
        )

        return Post(
            platform=self.platform,
            title=video_info.title,
            author=author,
            contents=[
                VideoContent(
                    video,
                    cover=self.downloader.download(
                        video_info.thumbnail, default_suffix=".jpg"
                    )
                    if video_info.thumbnail
                    else None,
                    duration=video_info.duration or 0.0,
                    title=video_info.title,
                    description=video_info.description,
                    dimensions=dimensions,
                    chapters=video_info.chapters,
                    subtitle_tracks=read_subtitle_tracks(
                        video_info.subtitles,
                        video_info.automatic_captions,
                        self.subtitle_downloader,
                        hosts=SUBTITLE_HOSTS,
                    ),
                )
            ],
            duration=round(video_info.duration)
            if video_info.duration is not None
            else None,
            view_count=video_info.view_count,
            comment_count=video_info.comment_count,
            tags=video_info.tags,
            like_count=video_info.like_count,
            timestamp=video_info.timestamp,
            url=video_info.webpage_url or f"https://{url}",
        )

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """按关键词搜索 YouTube 视频。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码。
            count: 期望返回的条数；YouTube 每页最多返回 20 条视频。

        Returns:
            归一化后的视频候选列表，候选的正文内容为 None。

        Raises:
            ParseException: 搜索请求失败或接口响应无效。
        """
        if count < 1:
            return []

        target_page = max(1, page)
        continuation: str | None = None

        for current_page in range(1, target_page + 1):
            payload: dict[str, object] = {"context": _INNERTUBE_CONTEXT}
            if continuation is None:
                payload["query"] = keyword
                payload["params"] = _VIDEO_FILTER
            else:
                payload["continuation"] = continuation

            try:
                data = await self._fetch_search_response(payload)
            except ParseException as exc:
                logger.warning("[parser] %s", exc)
                raise

            if current_page == target_page:
                return self._parse_search_results(data)

            continuation = _continuation_token(data)
            if continuation is None:
                return []

        return []

    async def _fetch_search_response(self, payload: dict[str, object]) -> dict:
        """Fetch one InnerTube search response and report upstream failures."""
        try:
            async with self.session.post(
                f"{self.BASE_URL}/youtubei/v1/search?prettyPrint=false",
                json=payload,
                headers=self.headers,
                proxy=self.proxy,
            ) as resp:
                if resp.status != 200:
                    raise ParseException(f"YouTube search returned HTTP {resp.status}")
                data = msgspec.json.decode(await resp.read())
        except msgspec.DecodeError as exc:
            raise ParseException("YouTube search returned invalid JSON") from exc
        except (ClientError, TimeoutError) as exc:
            raise ParseException(
                f"YouTube search request failed ({type(exc).__name__})"
            ) from exc

        if not isinstance(data, dict):
            raise ParseException("YouTube search returned an invalid response")
        return data

    def _parse_search_results(self, data: dict) -> list[Post]:
        """将搜索响应中的视频条目归一化为候选列表。

        Args:
            data: 搜索接口返回的 JSON 对象。

        Returns:
            按响应顺序去重后的候选列表。
        """
        results: list[Post] = []
        seen: set[str] = set()
        for video in _iter_video_renderers(data):
            post = self._build_search_post(video)
            if post is None or post.source_id in seen:
                continue
            seen.add(post.source_id)
            results.append(post)
        return results

    def _build_search_post(self, video: dict) -> Post | None:
        """将单个 videoRenderer 转换为搜索候选。

        Args:
            video: 搜索响应中的 videoRenderer 对象。

        Returns:
            候选条目；视频 ID 缺失或格式非法时返回 None。
        """
        video_id = video.get("videoId")
        if not isinstance(video_id, str) or not _VIDEO_ID_PATTERN.fullmatch(video_id):
            return None

        endpoint = video.get("navigationEndpoint")
        watch_url = _get_path(endpoint, "commandMetadata", "webCommandMetadata", "url")
        overlays = video.get("thumbnailOverlays")
        if (
            _get_path(endpoint, "reelWatchEndpoint") is not None
            or (isinstance(watch_url, str) and watch_url.startswith("/shorts/"))
            or (
                isinstance(overlays, list)
                and any(
                    _get_path(overlay, "thumbnailOverlayTimeStatusRenderer", "style")
                    == "SHORTS"
                    for overlay in overlays
                )
            )
        ):
            return None

        title = _text(video.get("title")).strip() or "YouTube 视频"
        cover_url = _thumbnail_url(_get_path(video, "thumbnail", "thumbnails"))
        avatar_url = _thumbnail_url(
            _get_path(
                video,
                "channelThumbnailSupportedRenderers",
                "channelThumbnailWithLinkRenderer",
                "thumbnail",
                "thumbnails",
            )
        )
        if not avatar_url:
            avatar_url = _thumbnail_url(
                _get_path(
                    video,
                    "avatar",
                    "decoratedAvatarViewModel",
                    "avatar",
                    "avatarViewModel",
                    "image",
                    "sources",
                )
            )

        author_name = _text(video.get("ownerText")).strip()
        owner_runs = _get_path(video, "ownerText", "runs")
        linked_owners: list[tuple[str, str]] = []
        for run in owner_runs if isinstance(owner_runs, list) else ():
            name = _get_path(run, "text")
            candidate = _get_path(
                run, "navigationEndpoint", "browseEndpoint", "browseId"
            )
            if (
                isinstance(name, str)
                and isinstance(candidate, str)
                and _CHANNEL_ID_PATTERN.fullmatch(candidate)
            ):
                linked_owners.append((name.strip(), candidate))
        channel_id = (
            linked_owners[0][1]
            if len(linked_owners) == 1 and linked_owners[0][0] == author_name
            else None
        )
        author = (
            Author(
                author_name,
                avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
                if avatar_url and is_trusted_https_url(avatar_url, _THUMBNAIL_HOSTS)
                else None,
                source_id=channel_id,
                profile_url=f"{self.BASE_URL}/channel/{channel_id}"
                if channel_id
                else None,
            )
            if author_name
            else None
        )

        summary = _text(
            _get_path(video, "detailedMetadataSnippets", 0, "snippetText")
        ).strip()

        return Post(
            platform=self.platform,
            contents=None,
            source_id=video_id,
            title=title,
            url=f"{self.BASE_URL}/watch?v={video_id}",
            cover=ImageContent(
                self.downloader.download(cover_url, default_suffix=".jpg")
            )
            if cover_url and is_trusted_https_url(cover_url, _THUMBNAIL_HOSTS)
            else None,
            author=author,
            summary=summary,
            duration=parse_duration(_text(video.get("lengthText"))),
            view_count=_search_view_count(_text(video.get("viewCountText"))),
        )

    async def _fetch_author_info(self, channel_id: str):
        url = f"{self.BASE_URL}/youtubei/v1/browse?prettyPrint=false"
        payload = {
            "context": _INNERTUBE_CONTEXT,
            "browseId": channel_id,
        }
        async with self.session.post(
            url,
            json=payload,
            headers=self.headers,
            proxy=self.proxy,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"YouTube browse API {resp.status} {resp.reason}")
            browse = msgspec.json.decode(await resp.read(), type=BrowseResponse)

        return Author(
            browse.name,
            avatar=self.downloader.download(browse.avatar_url, default_suffix=".jpg")
            if browse.avatar_url
            else None,
            description=browse.description,
            source_id=channel_id or None,
            profile_url=f"{self.BASE_URL}/channel/{channel_id}"
            if re.fullmatch(r"[\w-]+", channel_id, re.ASCII)
            else None,
        )


class Thumbnail(Struct):
    url: str


class AvatarInfo(Struct):
    thumbnails: list[Thumbnail]


class ChannelMetadataRenderer(Struct):
    title: str
    description: str
    avatar: AvatarInfo


class Metadata(Struct):
    channelMetadataRenderer: ChannelMetadataRenderer


class Avatar(Struct):
    thumbnails: list[Thumbnail]


class BrowseResponse(Struct):
    metadata: Metadata

    @property
    def name(self) -> str:
        return self.metadata.channelMetadataRenderer.title

    @property
    def avatar_url(self) -> str | None:
        thumbnails = self.metadata.channelMetadataRenderer.avatar.thumbnails
        return thumbnails[0].url if thumbnails else None

    @property
    def description(self) -> str:
        return self.metadata.channelMetadataRenderer.description


def _search_view_count(label: str) -> int | None:
    """Read a numeric YouTube view label, excluding live and premiere audiences."""
    match = _VIEW_COUNT_PATTERN.fullmatch(label.strip())
    if match is None:
        return None

    number = match["number"].replace(",", "")
    unit = match["unit"]
    if unit is None:
        return parse_count(number)
    return int(Decimal(number) * _VIEW_COUNT_UNITS[unit.lower()])


def _text(value: object) -> str:
    """读取 YouTube 文本对象中的纯文本。

    Args:
        value: 含 simpleText 或 runs 的文本对象。

    Returns:
        拼接后的文本；对象无效时返回空字符串。
    """
    if not isinstance(value, dict):
        return ""
    simple_text = value.get("simpleText")
    if isinstance(simple_text, str):
        return simple_text
    runs = value.get("runs")
    if not isinstance(runs, list):
        return ""
    return "".join(
        run["text"]
        for run in runs
        if isinstance(run, dict) and isinstance(run.get("text"), str)
    )


def _get_path(data: object, *keys: str | int) -> object:
    """按路径读取嵌套字典或列表中的值。

    Args:
        data: 待读取的对象。
        *keys: 依次访问的字典键或列表下标。

    Returns:
        路径存在时返回对应值，否则返回 None。
    """
    current = data
    for key in keys:
        if isinstance(key, int):
            if not isinstance(current, list) or not -len(current) <= key < len(current):
                return None
            current = current[key]
        else:
            if not isinstance(current, dict):
                return None
            current = current.get(key)
    return current


def _thumbnail_url(thumbnails: object) -> str:
    """从缩略图列表中选出宽度最大的一项。

    Args:
        thumbnails: 含 url 与 width 字段的缩略图列表。

    Returns:
        最大宽度缩略图的 URL；没有可用缩略图时返回空字符串。
    """
    if not isinstance(thumbnails, list):
        return ""
    best_url = ""
    best_width = -1
    for thumbnail in thumbnails:
        if not isinstance(thumbnail, dict):
            continue
        url = thumbnail.get("url")
        if not isinstance(url, str) or not url:
            continue
        width = thumbnail.get("width")
        width_value = width if isinstance(width, (int, float)) else 0
        if width_value > best_width:
            best_url = url
            best_width = width_value
    return best_url


def _iter_video_renderers(data: object) -> Iterator[dict]:
    """递归遍历搜索响应，依次产出所有 videoRenderer。

    Args:
        data: 搜索响应的任意 JSON 节点。

    Yields:
        响应中出现的 videoRenderer 对象。
    """
    if isinstance(data, dict):
        renderer = data.get("videoRenderer")
        if isinstance(renderer, dict):
            yield renderer
        for value in data.values():
            yield from _iter_video_renderers(value)
    elif isinstance(data, list):
        for item in data:
            yield from _iter_video_renderers(item)


def _continuation_token(data: object) -> str | None:
    """递归查找下一页的 continuation token。

    Args:
        data: 搜索响应的任意 JSON 节点。

    Returns:
        首个 continuationItemRenderer 对应的 token；不存在时返回 None。
    """
    if isinstance(data, list):
        for item in data:
            token = _continuation_token(item)
            if token:
                return token
    elif isinstance(data, dict):
        renderer = data.get("continuationItemRenderer")
        if isinstance(renderer, dict):
            token = _get_path(
                renderer,
                "continuationEndpoint",
                "continuationCommand",
                "token",
            )
            if isinstance(token, str) and token:
                return token
        for value in data.values():
            token = _continuation_token(value)
            if token:
                return token
    return None
