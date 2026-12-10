import re
from itertools import chain
from typing import Any, ClassVar

from aiohttp import ClientError
from bs4 import BeautifulSoup, Tag

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    DynamicContent,
    ImageContent,
    ParseResult,
    Platform,
    VideoContent,
)
from ..utils.cookie import CookieJar
from .base import BaseParser, handle


class XParser(BaseParser):
    """X 解析器"""

    platform: ClassVar[Platform] = Platform(name="x", display_name="X")
    XDOWN_BASE_URL: ClassVar[str] = "https://xdown.app"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.x
        self.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.XDOWN_BASE_URL,
                "Referer": f"{self.XDOWN_BASE_URL}/",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="xdown.app")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    async def _req_xdown_api(self, url: str) -> dict[str, Any]:
        async with self.session.post(
            url=f"{self.XDOWN_BASE_URL}/api/ajaxSearch",
            data={"q": url, "lang": "zh-cn"},
            headers=self.headers,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"xdown API {resp.status} {resp.reason}")
            return await resp.json()

    @handle(
        "twitter.com",
        (
            r"(?<![A-Za-z0-9.-])(?:(?:www|mobile)\.)?twitter\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/\d+"
        ),
    )
    @handle(
        "x.com",
        (
            r"(?<![A-Za-z0-9.-])(?:www\.)?x\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/\d+"
        ),
    )
    async def _parse(self, searched: re.Match[str]) -> ParseResult:
        # 从匹配对象中获取原始URL
        url = f"https://{searched.group(0)}"
        resp = await self._req_xdown_api(url)
        if resp.get("status") != "ok":
            raise ParseException("解析失败")

        html_content = resp.get("data")

        if html_content is None:
            raise ParseException("解析失败, 数据为空")

        return self.parse_x_html(html_content, url)

    def parse_x_html(self, html_content: str, url: str | None = None) -> ParseResult:
        """Parse the HTML returned by the X media service.

        Args:
            html_content: The service response containing the media links.
            url: The original X post URL, when available.

        Returns:
            The post title and available media.
        """
        soup = BeautifulSoup(html_content, "html.parser")

        # 初始化数据
        title = ""
        cover_url = None
        video_url = None
        images_urls = []
        dynamic_urls = []

        # 1. 提取缩略图链接
        thumb_tag = soup.find("img")
        if isinstance(thumb_tag, Tag):
            if cover := thumb_tag.get("src"):
                cover_url = str(cover)

        # 2. 提取下载链接
        tw_button_tags = soup.find_all("a", class_="tw-button-dl")
        abutton_tags = soup.find_all("a", class_="abutton")
        for tag in chain(tw_button_tags, abutton_tags):
            if not isinstance(tag, Tag):
                continue
            href = tag.get("href")
            if href is None:
                continue

            href = str(href)
            text = tag.get_text(strip=True)
            if "下载 MP4" in text:
                video_url = href
                break
            elif "下载图片" in text:
                images_urls.append(href)
            elif "下载 gif" in text:
                dynamic_urls.append(href)

        # 3. 提取标题
        title_tag = soup.find("h3")
        if title_tag:
            title = title_tag.get_text(strip=True)

        # 简洁的构建方式
        contents = []

        # 添加视频内容
        if video_url:
            contents.append(
                VideoContent(
                    self.downloader.download(video_url, default_suffix=".mp4"),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                )
            )

        # 添加图片内容
        if images_urls:
            contents.extend(
                [
                    ImageContent(self.downloader.download(url, default_suffix=".jpg"))
                    for url in images_urls
                ]
            )

        # 添加动态内容
        if dynamic_urls:
            contents.extend(
                [
                    DynamicContent(self.downloader.download(url, default_suffix=".mp4"))
                    for url in dynamic_urls
                ]
            )

        return self.result(
            title=title,
            author=Author("无用户名"),
            contents=contents,
            url=url,
        )
