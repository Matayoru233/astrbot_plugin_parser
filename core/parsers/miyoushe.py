"""Parse public Miyoushe posts."""

import json
from contextlib import suppress
from re import Match
from typing import ClassVar

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError
from ..models import (
    Author,
    ImageContent,
    ParseResult,
    Platform,
    TextContent,
    VideoContent,
)
from ..utils.article import article_contents
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, read_page_body
from .base import BaseParser, handle


class MiyousheParser(BaseParser):
    """Read public posts with their published images and video attachments."""

    platform: ClassVar[Platform] = Platform("miyoushe", "米游社")
    API_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
    MEDIA_DOMAINS = ("miyoushe.com", "mihoyo.com")

    def __init__(self, config: PluginConfig) -> None:
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "miyoushe.com/",
        r"(?<![\w.@/-])https?://(?:(?:www|m)\.)?miyoushe\.com/"
        r"(?P<game>[a-z0-9-]{1,24})/article/(?P<id>[1-9][0-9]{0,19})/?"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_post(self, searched: Match[str]) -> ParseResult:
        """Fetch the public post and build deferred image and video sources.

        Args:
            searched: The matching post link, including its game and post ID.

        Returns:
            Post metadata, body, and media attachments.

        Raises:
            ContentUnavailableError: The requested post is unavailable.
        """
        post_id = searched["id"]
        url = f"https://www.miyoushe.com/{searched['game']}/article/{post_id}"
        headers = MOBILE_PAGE_HEADERS | {"Referer": url}
        async with self.session.get(
            self.API_URL,
            params={"post_id": post_id},
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ContentUnavailableError("米游社帖子暂不可用")
            try:
                payload = json.loads(await read_page_body(response))
            except (ValueError, RecursionError) as exc:
                raise ContentUnavailableError("米游社帖子数据无效") from exc

        match payload:
            case {"retcode": 0, "data": {"post": {"post": dict(post)} as detail}}:
                if str(post.get("post_id")) != post_id:
                    raise ContentUnavailableError("米游社未返回对应的帖子")
            case _:
                raise ContentUnavailableError("米游社帖子不存在或暂不可访问")

        body = post.get("content") or ""
        # Gallery posts use a JSON description, while articles use HTML.
        if body.lstrip().startswith("{"):
            with suppress(ValueError, RecursionError):
                if isinstance(parsed_body := json.loads(body), dict):
                    body = parsed_body.get("describe") or ""
        contents: list = (
            article_contents(body, url, self.MEDIA_DOMAINS, self.downloader)
            if body.lstrip().startswith("<")
            else [TextContent(body.strip())]
            if body.strip()
            else []
        )
        seen = {item.url for item in contents if isinstance(item, ImageContent)}
        images = post.get("images") or [post.get("cover") or ""]
        for image in images:
            if image not in seen and is_trusted_https_url(image, self.MEDIA_DOMAINS):
                contents.append(
                    ImageContent(
                        self.downloader.download(
                            image, default_suffix=".jpg", headers=headers
                        )
                    )
                )
                seen.add(image)

        title = post.get("subject") or ""
        for video in detail.get("vod_list") or []:
            renditions = tuple(
                dict.fromkeys(
                    item["url"]
                    for item in video.get("resolutions") or []
                    if item.get("format", "").lower() == "mp4"
                    and is_trusted_https_url(item.get("url") or "", self.MEDIA_DOMAINS)
                )
            )
            if not renditions:
                continue
            cover = video.get("cover") or ""
            contents.append(
                VideoContent(
                    self.downloader.download(
                        renditions[0],
                        default_suffix=".mp4",
                        headers=headers,
                        backup_urls=renditions[1:],
                    ),
                    cover=self.downloader.download(
                        cover, default_suffix=".jpg", headers=headers
                    )
                    if is_trusted_https_url(cover, self.MEDIA_DOMAINS)
                    else None,
                    title=title,
                    duration=(video.get("duration") or 0) / 1000,
                    format="mp4",
                )
            )

        user = detail.get("user") or {}
        author = None
        if nickname := user.get("nickname"):
            avatar = user.get("avatar_url") or ""
            author = Author(
                nickname,
                avatar=self.downloader.download(
                    avatar, default_suffix=".jpg", headers=headers
                )
                if is_trusted_https_url(avatar, self.MEDIA_DOMAINS)
                else None,
            )
        return self.result(
            title=title,
            text="\n".join(
                item.text for item in contents if isinstance(item, TextContent)
            ),
            url=url,
            author=author,
            timestamp=post.get("created_at") or None,
            contents=contents,
        )
