import re
from typing import ClassVar

import msgspec
from aiohttp import ClientError
from msgspec import Struct

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..models import AudioContent, Author, Content, ImageContent, VideoContent
from ..utils.cookie import CookieJar
from .base import BaseParser, Platform, handle

_VIDEO_FORMAT = "bv*[height<=720]+ba/b[height<=720]"
_AUDIO_FORMAT = "bestaudio/best"
_AUDIO_LINK_PATTERN = (
    r"^ym(?P<url>https?://(?:www\.)?(?:youtu\.be/[A-Za-z\d_-]+|"
    r"youtube\.com/(?:watch|shorts)(?:\?v=[A-Za-z\d_-]+|/[A-Za-z\d_-]+)))"
)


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
        author = await self._fetch_author_info(video_info.channel_id)

        contents: list[Content] = []
        if video_info.duration <= self.cfg.max_duration:
            video = self.ytdlp.download_video(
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
            contents.append(
                VideoContent(
                    video,
                    cover=self.downloader.download_img(video_info.thumbnail)
                    if video_info.thumbnail
                    else None,
                    duration=video_info.duration,
                    title=video_info.title,
                    dimensions=dimensions,
                    size=video_info.size,
                    format="mp4",
                )
            )
        else:
            contents.append(
                ImageContent(self.downloader.download_img(video_info.thumbnail))
            )

        return self.result(
            title=video_info.title,
            author=author,
            contents=contents,
            timestamp=video_info.timestamp,
            url=video_info.webpage_url or f"https://{url}",
        )

    # The longer keywords give audio links precedence over the video rules.
    @handle("ymhttps://", _AUDIO_LINK_PATTERN)
    @handle("ymhttp://", _AUDIO_LINK_PATTERN)
    async def ym(self, searched: re.Match[str]):
        """获取油管的音频(需加ym前缀)"""
        url = searched.group("url")
        video_info = await self.ytdlp.extract_info(
            url, cookiefile=self.cookiejar.cookie_file, format=_AUDIO_FORMAT
        )
        author = await self._fetch_author_info(video_info.channel_id)

        cover = self.downloader.download_img(video_info.thumbnail)
        contents: list[Content] = [ImageContent(cover)]

        if video_info.duration <= self.cfg.max_duration:
            audio = self.ytdlp.download_audio(
                url, cookiefile=self.cookiejar.cookie_file, format=_AUDIO_FORMAT
            )
            if video_info.vcodec == "none":
                audio.url = video_info.url
            contents.append(
                AudioContent(
                    audio,
                    duration=video_info.duration,
                    title=video_info.track or "",
                    artists=", ".join(video_info.artists or ())
                    or video_info.artist
                    or "",
                    album=video_info.album or "",
                    cover=cover,
                    size=video_info.size if audio.url else 0,
                    format="flac",
                )
            )

        return self.result(
            title=video_info.title,
            author=author,
            contents=contents,
            timestamp=video_info.timestamp,
            url=video_info.webpage_url or url,
        )

    async def _fetch_author_info(self, channel_id: str):
        url = f"{self.BASE_URL}/youtubei/v1/browse?prettyPrint=false"
        payload = {
            "context": {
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
            },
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
            avatar=self.downloader.download_img(browse.avatar_url)
            if browse.avatar_url
            else None,
            description=browse.description,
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
