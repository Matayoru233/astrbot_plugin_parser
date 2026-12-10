"""Parse QQ Zone share links and build messages."""

from __future__ import annotations

import asyncio
from html import unescape
from re import Match
from typing import ClassVar

from aiohttp import ClientError

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ParseException
from ...models import (
    Author,
    Content,
    ImageContent,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from ...utils.cookie import CookieJar
from ..base import BaseParser, handle
from .api import QZoneApiClient
from .link import LinkPreview, inspect_link
from .media import upgrade_post_media
from .share_page import extract_post


class QZoneParser(BaseParser):
    """QQ空间解析器"""

    platform: ClassVar[Platform] = Platform(name="qzone", display_name="QQ空间")
    BLUE_LINK_CONCURRENCY_LIMIT: ClassVar[int] = 3
    extract_post = staticmethod(extract_post)

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.headers.update(
            {
                "user-agent": (
                    "Mozilla/5.0 (Linux; Android 13; Mobile) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
                ),
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,*/*;q=0.8"
                ),
            }
        )
        self._qzone_cookie_jar = CookieJar(config, config.parser.qzone, "qzone.qq.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    def _share_headers(self, url: str) -> dict[str, str]:
        headers = self.headers.copy()
        if cookie := self._qzone_cookie_jar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        return headers

    def _media_headers(
        self, api: QZoneApiClient, media_url: str, page_url: str
    ) -> dict[str, str]:
        return (
            {**self.headers, **api.media_headers(media_url, page_url)}
            if api.available
            else self.headers
        )

    @staticmethod
    def _strip_unmatched_closing_delimiters(value: str) -> str:
        pairs = {")": "(", "]": "[", "}": "{"}
        while value and (opening := pairs.get(value[-1])):
            closing = value[-1]
            if value.count(closing) <= value.count(opening):
                break
            value = value[:-1]
        return value

    @property
    def _send_blue_links(self) -> bool:
        try:
            return bool(self.cfg.parser.qzone.send_blue_links)
        except AttributeError:
            return False

    @classmethod
    async def _inspect_blue_links(cls, urls: list[str]) -> list[LinkPreview]:
        semaphore = asyncio.Semaphore(cls.BLUE_LINK_CONCURRENCY_LIMIT)

        async def inspect_one(url: str) -> LinkPreview:
            async with semaphore:
                try:
                    return await inspect_link(url)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return LinkPreview("访问失败", url)

        return list(await asyncio.gather(*(inspect_one(url) for url in urls)))

    @staticmethod
    def _format_blue_links(previews: list[LinkPreview]) -> str:
        return "\n".join(
            value
            for preview in previews
            for value in (preview.title, preview.url)
            if value != ""
        )

    @handle(
        "h5.qzone.qq.com/ugc/share",
        r"https?://h5\.qzone\.qq\.com/ugc/share/\?[^\s<>\"'，。；！？）】》」』]+",
    )
    @handle(
        "mobile.qzone.qq.com/l",
        r"https?://mobile\.qzone\.qq\.com/l\?[^\s<>\"'，。；！？）】》」』]+",
    )
    async def _parse_share(self, searched: Match[str]):
        url = self._strip_unmatched_closing_delimiters(unescape(searched.group(0)))
        html = await self._fetch_html(url)
        post = self.extract_post(html, url)
        api = QZoneApiClient(self.session, self._qzone_cookie_jar, proxy=self.proxy)
        post = await upgrade_post_media(
            post,
            url,
            api,
            context=getattr(self.cfg, "context", None),
            timeout=self.cfg.network.common_timeout,
        )

        contents: list[Content] = []
        if post.video_url:
            contents.append(
                VideoContent(
                    self.downloader.download(
                        post.video_url,
                        default_suffix=".mp4",
                        headers=self._media_headers(api, post.video_url, url),
                    ),
                    cover=self.downloader.download(
                        post.video_cover_url,
                        default_suffix=".jpg",
                        headers=self._media_headers(api, post.video_cover_url, url),
                    )
                    if post.video_cover_url
                    else None,
                    duration=post.video_duration,
                )
            )
        contents.extend(
            [
                ImageContent(
                    self.downloader.download(
                        image_url,
                        default_suffix=".jpg",
                        headers=self._media_headers(api, image_url, url),
                    )
                )
                for image_url in post.image_urls
            ]
        )

        if not post.text and not contents:
            raise ParseException("QQ空间动态没有可发送的内容")

        extra = {}
        if post.video_unavailable:
            notice = "页面包含视频，但未公开可下载的视频地址"
            extra["info"] = notice
            if not contents and notice not in post.text:
                post.text = f"{post.text}\n\n{notice}".strip()

        author = Author(
            post.author_name,
            avatar=self.downloader.download(post.avatar_url, default_suffix=".jpg")
            if post.avatar_url
            else None,
        )
        result = self.result(
            author=author,
            text=post.text,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            send_groups=[SendGroup(contents=contents, render_card=True)]
            if contents
            else [],
            extra=extra,
        )
        if not self._send_blue_links or not post.link_urls:
            return result

        message = self._format_blue_links(
            await self._inspect_blue_links(post.link_urls)
        )
        if not message:
            return result

        if contents:
            result.send_groups.append(SendGroup(contents=[TextContent(message)]))
        else:
            fallback = "\n".join(
                part for part in (result.header, result.text) if part
            ).strip()
            result.send_groups = [
                SendGroup(contents=[TextContent(fallback)]),
                SendGroup(contents=[TextContent(message)]),
            ]
        return result

    async def _fetch_html(self, url: str) -> str:
        try:
            request_kwargs = {
                "headers": self._share_headers(url),
                "allow_redirects": True,
            }
            if self.proxy:
                request_kwargs["proxy"] = self.proxy
            async with self.session.get(url, **request_kwargs) as response:
                if response.status >= 400:
                    raise ClientError(f"HTTP {response.status} {response.reason}")
                if set_cookies := response.headers.getall("Set-Cookie", []):
                    self._qzone_cookie_jar.update_from_response(set_cookies)
                return await response.text()
        except (ClientError, TimeoutError) as exc:
            raise ParseException(f"QQ空间分享页请求失败: {exc}") from exc
