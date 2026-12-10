import re
from html import unescape
from typing import ClassVar

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..models import Author, ImageContent, Platform, VideoContent
from ..utils.cookie import CookieJar
from ..utils.media_files import generate_file_name
from ..utils.redirect import resolve_redirect
from .base import BaseParser, handle


class TikTokParser(BaseParser):
    """TikTop 解析器"""

    platform: ClassVar[Platform] = Platform(name="tiktok", display_name="TikTok")
    BASE_URL: ClassVar[str] = "https://www.tiktok.com"
    VIDEO_CODECS: ClassVar[dict[str, str]] = {
        "AVC": "best[vcodec=h264]/best[vcodec^=avc]",
        "HEV": "best[vcodec=h265]/best[vcodec^=hev]/best[vcodec^=hvc]",
    }

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.headers.update({"Origin": self.BASE_URL, "Referer": f"{self.BASE_URL}/"})
        self.mycfg = config.parser.tiktok
        codec_list = getattr(self.mycfg, "video_codec_list", None)
        formats = []
        if isinstance(codec_list, list):
            for codec in codec_list:
                if selector := self.VIDEO_CODECS.get(str(codec).strip().upper()):
                    formats.append(selector)
        self.video_format = f"{'/'.join(formats) or self.VIDEO_CODECS['AVC']}/best"
        self.cookiejar = CookieJar(config, self.mycfg, "tiktok.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    async def _parse_photo_tikwm(self, url: str):
        """通过 TikWM API 专门解析 TikTok 的图文/照片集"""
        try:
            async with self.session.get(
                "https://www.tikwm.com/api/", params={"url": url}
            ) as resp:
                res = await resp.json()
            if res.get("code") == 0 and "data" in res:
                data = res["data"]
                title = unescape(data.get("title", "TikTok 图文") or "").strip()
                author_name = (
                    data.get("author", {}).get("nickname")
                    or data.get("author", {}).get("unique_id")
                    or "TikTok User"
                )
                timestamp = data.get("create_time", 0)
                if images := data.get("images"):
                    contents: list = [
                        ImageContent(
                            self.downloader.download(url=img_url, default_suffix=".jpg")
                        )
                        for img_url in images
                    ]
                    return self.result(
                        title=title,
                        author=Author(name=author_name),
                        contents=contents,
                        timestamp=timestamp,
                        url=url,
                    )
        except Exception:
            pass
        return None

    @handle("tiktok.com", r"(www|vt|vm)\.tiktok\.com/[A-Za-z0-9._?%&+\-=/#@]*")
    async def _parse(self, searched: re.Match[str]):
        # 从匹配对象中获取原始URL
        url, prefix = searched.group(0), searched.group(1)

        if not url.startswith("http"):
            url = f"https://{url}"

        # 修复点：只要是 vt/vm 短链或包含 /t/ 路径的分享短链，一律先还原为最终跳转后的长链接
        if prefix in ("vt", "vm") or "/t/" in url:
            redirected_url = await resolve_redirect(
                self.session,
                url,
                proxy=self.proxy,
                retries=self.cfg.network.download_retry_times,
            )
            if redirected_url:
                url = redirected_url

        # 1. 跳转后的实际链接若包含 /photo/，使用图文接口解析
        if "/photo/" in url:
            photo_result = await self._parse_photo_tikwm(url)
            if photo_result:
                return photo_result

        # 2. 普通视频解析逻辑
        try:
            video_info = await self.ytdlp.extract_info(
                url, cookiefile=self.cookiejar.cookie_file, format=self.video_format
            )

            # 下载封面和视频
            cover = self.downloader.download(
                url=video_info.thumbnail, default_suffix=".jpg"
            )
            cache_key = f"{url}#{self.video_format}"
            video = self.ytdlp.download(
                url,
                file_name=f"tiktok-{generate_file_name(cache_key, '.mp4')}",
                cookiefile=self.cookiejar.cookie_file,
                format=self.video_format,
            )
            video.url = video_info.url

            width, height = video_info.width, video_info.height
            dimensions = (
                (width, height)
                if width is not None and height is not None and min(width, height) > 0
                else None
            )
            return self.result(
                title=video_info.title,
                author=Author(name=video_info.channel),
                contents=[
                    VideoContent(
                        video,
                        cover,
                        duration=video_info.duration,
                        title=video_info.title,
                        dimensions=dimensions,
                        size=video_info.size,
                        format="mp4",
                    )
                ],
                timestamp=video_info.timestamp,
                url=video_info.webpage_url or url,
            )

        except Exception:
            # 3. 如果 yt-dlp 提取失败，降级尝试图文解析兜底
            photo_result = await self._parse_photo_tikwm(url)
            if photo_result:
                return photo_result
            raise
