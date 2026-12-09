import asyncio
import hashlib
import html
import json
import re
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    ImageContent,
    MediaSource,
    Platform,
    TextContent,
    VideoContent,
)
from ..utils.cookie import CookieJar
from ..utils.redirect import resolve_redirect
from .base import BaseParser, handle

# gallery-dl 返回的直链中，命中这些后缀的按视频处理（主要出现在 Stories 和混排图集）
_VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v", ".webm", ".mkv")


class _StoryExpired(Exception):
    """内部信号：Stories 已过期。由 _parse 捕获并转为文本提示，不视为解析失败。"""


class InstagramParser(BaseParser):
    """Instagram 解析器"""

    platform: ClassVar[Platform] = Platform(name="instagram", display_name="Instagram")
    BASE_URL: ClassVar[str] = "https://www.instagram.com"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.instagram
        self.headers.update(
            {
                "Origin": self.BASE_URL,
                "Referer": f"{self.BASE_URL}/",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="instagram.com")
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    def _redirect_headers(self, url: str) -> dict[str, str]:
        """Build redirect headers with cookies only for Instagram hosts."""
        headers = dict(self.headers)
        normalized_url = (
            url if url.startswith(("http://", "https://")) else f"https://{url}"
        )
        host = (urlparse(normalized_url).hostname or "").lower()
        if host in {
            "instagram.com",
            "www.instagram.com",
            "instagr.am",
            "www.instagr.am",
        }:
            cookie_header = self.cookiejar.get_cookie_header_for_url(normalized_url)
            if cookie_header:
                headers["Cookie"] = cookie_header
        return headers

    async def _gallery_dl_image_urls(self, url: str) -> list[str]:
        cmd = [sys.executable, "-m", "gallery_dl", "-j"]
        if self.proxy:
            cmd += ["--proxy", self.proxy]
        if self.cookiejar.cookie_file.exists():
            cmd += ["--cookies", str(self.cookiejar.cookie_file)]
        cmd.append(url)

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.cfg.network.common_timeout,
            )
        except TimeoutError as exc:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
            raise ParseException("gallery-dl 解析超时") from exc
        except asyncio.CancelledError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
            raise
        if process.returncode != 0:
            raise ParseException(
                f"gallery-dl 解析失败: {stderr.decode(errors='ignore').strip()}"
            )

        text = stdout.decode(errors="ignore").strip()
        if not text:
            raise ParseException("gallery-dl 输出为空")

        urls: list[str] = []
        errors: list[str] = []

        def handle_item(item: object) -> None:
            if isinstance(item, list):
                if len(item) >= 2 and item[0] == -1 and isinstance(item[1], dict):
                    message = item[1].get("message")
                    if isinstance(message, str):
                        errors.append(message)
                    return
                if len(item) >= 2 and item[0] == 3 and isinstance(item[1], str):
                    source = item[1]
                    if source.startswith("ytdl:"):
                        # Each manifest entry carries its own direct video URL.
                        source = (
                            item[2].get("video_url")
                            if len(item) >= 3 and isinstance(item[2], dict)
                            else None
                        )
                    if isinstance(source, str) and source.startswith(
                        ("http://", "https://")
                    ):
                        urls.append(self._clean_url(source))
                    return
                if len(item) >= 2 and item[0] == 3 and isinstance(item[1], dict):
                    for key in ("url", "display_url"):
                        val = item[1].get(key)
                        if isinstance(val, str):
                            urls.append(self._clean_url(val))
                            return
            if isinstance(item, dict):
                for key in ("url", "display_url"):
                    val = item.get(key)
                    if isinstance(val, str):
                        urls.append(self._clean_url(val))
                        return

        try:
            data = json.loads(text)
            if isinstance(data, list):
                for item in data:
                    handle_item(item)
            else:
                handle_item(data)
        except json.JSONDecodeError:
            for line in text.splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                handle_item(item)

        if not urls:
            if errors:
                first = errors[0]
                lowered = first.lower()
                if "/stories/" in url and (
                    "not found" in lowered or "notfound" in lowered
                ):
                    raise _StoryExpired()
                raise ParseException(f"gallery-dl 解析失败: {first}")
            # 无错误但也无内容：Stories 多数已过期（gallery-dl 返回空数组）
            if "/stories/" in url:
                raise _StoryExpired()
            raise ParseException("gallery-dl 未返回图片链接")
        return urls

    async def _fetch_ytdlp_info(
        self, url: str, max_attempts: int = 3
    ) -> dict[str, Any] | None:
        headers = {**self.headers, "Referer": f"{self.BASE_URL}/"}
        cookie_header = self.cookiejar.get_cookie_header()
        if cookie_header:
            headers["Cookie"] = cookie_header
        for attempt in range(1, max_attempts + 1):
            try:
                return await self.ytdlp.extract_raw(
                    url,
                    headers=headers,
                    cookiefile=self.cookiejar.cookie_file,
                )
            except Exception as exc:
                logger.warning(
                    "Instagram yt-dlp extract_info error (%s/%s): %s",
                    attempt,
                    max_attempts,
                    exc,
                )
            if attempt < max_attempts:
                await asyncio.sleep(min(2 * attempt, 5))
        return None

    @staticmethod
    def _iter_entries(info: dict[str, Any]) -> list[dict[str, Any]]:
        if info.get("_type") == "playlist":
            entries = info.get("entries") or []
            return [e for e in entries if isinstance(e, dict)]
        return [info]

    @staticmethod
    def _clean_url(url: str) -> str:
        return html.unescape(url)

    @staticmethod
    def _extract_shortcode(url: str) -> str | None:
        path = urlparse(url).path
        if matched := re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)/?", path):
            return matched.group(1)
        return None

    @staticmethod
    def _entry_identity(entry: dict[str, Any], fallback: str) -> str:
        for key in ("id", "display_id", "shortcode"):
            val = entry.get(key)
            if val:
                return str(val)
        return fallback

    @staticmethod
    def _entry_video_url(entry: dict[str, Any]) -> str | None:
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            return None
        ext = entry.get("ext")
        mime_type = entry.get("mime_type")
        vcodec = entry.get("vcodec")
        if vcodec not in (None, "none"):
            return url
        if isinstance(ext, str) and ext.lower() in {"mp4", "m4v", "webm"}:
            return url
        if isinstance(mime_type, str) and mime_type.startswith("video/"):
            return url
        if ".mp4" in url or ".m4v" in url or ".webm" in url:
            return url
        return None

    @staticmethod
    def _codec_is_none(codec: Any) -> bool:
        return codec in (None, "none", "audio only", "video only")

    @staticmethod
    def _format_url_with_protocol(fmt: dict[str, Any]) -> str | None:
        url = fmt.get("url")
        if not isinstance(url, str) or not url:
            return None
        protocol = fmt.get("protocol")
        if isinstance(protocol, str) and not protocol.startswith("http"):
            return None
        return url

    def _best_video_format(
        self, formats: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        candidates: list[dict[str, Any]] = []
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            if self._format_url_with_protocol(fmt) is None:
                continue
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            if self._codec_is_none(vcodec):
                continue
            if not self._codec_is_none(acodec):
                continue
            candidates.append(fmt)
        if not candidates:
            return None

        def sort_key(fmt: dict[str, Any]) -> tuple[int, int, int]:
            vcodec = fmt.get("vcodec") or ""
            prefer_avc = (
                1
                if isinstance(vcodec, str) and ("avc" in vcodec or "h264" in vcodec)
                else 0
            )
            height = fmt.get("height")
            tbr = fmt.get("tbr")
            return (
                prefer_avc,
                int(height) if isinstance(height, int) else 0,
                int(tbr) if isinstance(tbr, int | float) else 0,
            )

        return max(candidates, key=sort_key)

    @classmethod
    def _best_audio_format(cls, formats: list[dict[str, Any]]) -> dict[str, Any] | None:
        candidates: list[dict[str, Any]] = []
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            url = fmt.get("url")
            if not isinstance(url, str) or not url:
                continue
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            if cls._codec_is_none(acodec):
                continue
            if not cls._codec_is_none(vcodec):
                continue
            protocol = fmt.get("protocol")
            if isinstance(protocol, str) and not protocol.startswith("http"):
                continue
            candidates.append(fmt)
        if not candidates:
            return None

        def sort_key(fmt: dict[str, Any]) -> tuple[int, int]:
            abr = fmt.get("abr")
            tbr = fmt.get("tbr")
            return (
                int(abr) if isinstance(abr, int | float) else 0,
                int(tbr) if isinstance(tbr, int | float) else 0,
            )

        return max(candidates, key=sort_key)

    def _best_av_format(self, formats: list[dict[str, Any]]) -> dict[str, Any] | None:
        candidates: list[dict[str, Any]] = []
        for fmt in formats:
            if not isinstance(fmt, dict):
                continue
            if self._format_url_with_protocol(fmt) is None:
                continue
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            if self._codec_is_none(vcodec) or self._codec_is_none(acodec):
                continue
            candidates.append(fmt)
        if not candidates:
            return None

        def sort_key(fmt: dict[str, Any]) -> tuple[int, int, int]:
            vcodec = fmt.get("vcodec") or ""
            prefer_avc = (
                1
                if isinstance(vcodec, str) and ("avc" in vcodec or "h264" in vcodec)
                else 0
            )
            height = fmt.get("height")
            tbr = fmt.get("tbr")
            return (
                prefer_avc,
                int(height) if isinstance(height, int) else 0,
                int(tbr) if isinstance(tbr, int | float) else 0,
            )

        return max(candidates, key=sort_key)

    def _select_media_urls(self, info: dict[str, Any]) -> tuple[str | None, str | None]:
        formats = info.get("formats")
        if isinstance(formats, list) and formats:
            video_fmt = self._best_video_format(formats)
            audio_fmt = self._best_audio_format(formats)
            if video_fmt and audio_fmt:
                logger.info(
                    "Instagram selected formats v=%s a=%s",
                    video_fmt.get("format_id"),
                    audio_fmt.get("format_id"),
                )
                return video_fmt["url"], audio_fmt["url"]
            if video_fmt and not audio_fmt:
                logger.warning("Instagram audio format not found, fallback to combined")
            combined_fmt = self._best_av_format(formats)
            if combined_fmt:
                logger.warning("Instagram using combined format for download")
                return combined_fmt["url"], None

        direct_url = self._entry_video_url(info)
        if direct_url:
            logger.warning("Instagram formats missing, using direct URL download")
            return direct_url, None
        return None, None

    def _merged_output_path(self, v_url: str, a_url: str) -> Path:
        digest = hashlib.md5(f"{v_url}|{a_url}".encode()).hexdigest()[:16]
        return self.cfg.temp_dir / f"{digest}.mp4"

    @handle(
        "instagram.com",
        r"https?://(?:www\.)?instagram\.com/(?:p|reel|reels|tv|share|stories)/[A-Za-z0-9._?%&=+\-/#]+",
    )
    @handle(
        "instagr.am",
        r"https?://(?:www\.)?instagr\.am/(?:p|reel|reels|tv)/[A-Za-z0-9._?%&=+\-/#]+",
    )
    async def _parse(self, searched: re.Match[str]):
        url = searched.group(0)
        # Stories 链接本身即最终地址，无需再跟随重定向：
        # Instagram 对未登录访问会 302 到首页，跟到底只会得到 404。
        if "/stories/" in url:
            final_url = (
                url if url.startswith(("http://", "https://")) else f"https://{url}"
            )
        else:
            # 机房 IP 访问 Instagram 常被 302 到登录页或直接 429。
            # 重定向请求必须带上 Cookie，否则配了登录态也会被当成游客。
            final_url = await resolve_redirect(
                self.session,
                url,
                headers=self._redirect_headers(url),
                proxy=self.proxy,
                retries=2,
                follow_redirects=True,
            )
        if matched := re.search(r"/(p|reel|reels|tv)/", final_url):
            kind = matched.group(1)
        else:
            kind = ""
        is_video_url = kind in {"reel", "reels", "tv"}
        shortcode = self._extract_shortcode(final_url) or self._extract_shortcode(url)
        base_prefix = f"ig_{shortcode}" if shortcode else "ig"
        # Stories 只支持用 gallery-dl 抓取：yt-dlp 的 story extractor 会要求
        # 额外的登录校验，而 gallery-dl 用同一份 cookie 即可拿到媒体直链。
        is_image_carousel = not is_video_url and (
            "img_index=" in final_url
            or "img_index=" in url
            or "/stories/" in final_url
            or "/stories/" in url
        )
        info = None if is_image_carousel else await self._fetch_ytdlp_info(final_url)
        contents = []
        if info is None:
            if not is_video_url:
                try:
                    gallery_urls = await self._gallery_dl_image_urls(final_url)
                except _StoryExpired:
                    # 过期属于正常生命周期结束，回一条文本说明，不当作解析失败。
                    return self.result(
                        contents=[
                            TextContent(
                                "Instagram 故事已过期或不存在"
                                "（故事仅在发布后 24 小时内可见）"
                            )
                        ],
                        url=final_url,
                    )
                for idx, image_url in enumerate(gallery_urls, start=1):
                    # Stories / 图集里可能混有视频，按直链后缀分流：
                    # 视频交给视频下载器，其余走图片下载器。
                    if urlparse(image_url).path.lower().endswith(_VIDEO_SUFFIXES):
                        contents.append(
                            VideoContent(self.downloader.download_video(image_url))
                        )
                        continue
                    image_name = (
                        f"{base_prefix}_{idx}{Path(urlparse(image_url).path).suffix}"
                        if shortcode
                        else None
                    )
                    image_task = self.downloader.download_img(
                        image_url, img_name=image_name
                    )
                    contents.append(ImageContent(image_task))
                return self.result(contents=contents, url=final_url)
            source = self.ytdlp.download_video(
                final_url,
                cookiefile=self.cookiejar.cookie_file,
                format="best[height<=720]/bestvideo[height<=720]+bestaudio/best",
            )
            contents.append(VideoContent(source, format="mp4"))
            return self.result(contents=contents, url=final_url)
        entries = self._iter_entries(info)
        single_entry = len(entries) == 1

        meta_entry: dict[str, Any] | None = None
        fallback_video_tried = False
        for entry in entries:
            formats = entry.get("formats")
            video_url, audio_url = self._select_media_urls(entry)
            if not video_url and isinstance(formats, list) and formats:
                video_fmt = self._best_av_format(formats)
                if video_fmt:
                    video_url = video_fmt.get("url")
            duration = float(entry.get("duration") or 0)
            if not video_url:
                continue
            title = entry.get("title")
            thumbnail = entry.get("thumbnail")
            cover = (
                self.downloader.download_img(thumbnail)
                if isinstance(thumbnail, str)
                and thumbnail.startswith(("https://", "http://"))
                else None
            )
            if not audio_url and single_entry:
                v_url, a_url = self._select_media_urls(info)
                if v_url and a_url:
                    video_url, audio_url = v_url, a_url

            media_format = (
                next(
                    (
                        fmt
                        for fmt in formats
                        if isinstance(fmt, dict) and fmt.get("url") == video_url
                    ),
                    None,
                )
                if isinstance(formats, list)
                else None
            )
            width, height = (
                (media_format.get("width"), media_format.get("height"))
                if media_format is not None
                else (entry.get("width"), entry.get("height"))
            )
            dimensions = (
                (width, height)
                if isinstance(width, int)
                and isinstance(height, int)
                and min(width, height) > 0
                else None
            )
            size = 0
            if audio_url:
                output_path = self._merged_output_path(video_url, audio_url)
                if output_path.exists():
                    video_source = MediaSource.from_path(output_path)
                else:
                    video_source = self.downloader.download_av_and_merge(
                        video_url, audio_url, output_path=output_path
                    )
            else:
                direct_format = media_format or entry
                is_combined_direct = video_url.startswith(
                    ("https://", "http://")
                ) and (
                    (
                        media_format is not None
                        and not self._codec_is_none(media_format.get("acodec"))
                        and not self._codec_is_none(media_format.get("vcodec"))
                    )
                    or (
                        self._entry_video_url(entry) == video_url
                        and not entry.get("requested_formats")
                        and direct_format.get("acodec") not in ("none", "video only")
                    )
                )
                if is_combined_direct:
                    # 这条格式本身已经带音轨，直接用直链下载；不要再让 yt-dlp
                    # 对整个帖子下一遍，否则多视频图集会重复下载同一个帖子。
                    video_source = self.downloader.download_video(video_url)
                    video_source.url = video_url
                    filesize = direct_format.get("filesize")
                    if isinstance(filesize, int) and filesize > 0:
                        size = filesize
                else:
                    fallback_video_tried = True
                    video_source = self.ytdlp.download_video(
                        final_url,
                        cookiefile=self.cookiejar.cookie_file,
                        format=(
                            "best[height<=720]/"
                            "bestvideo[height<=720]+bestaudio/best"
                        ),
                    )
            contents.append(
                VideoContent(
                    video_source,
                    cover=cover,
                    duration=duration,
                    title=title if isinstance(title, str) else "",
                    dimensions=dimensions,
                    size=size,
                    format="mp4",
                )
            )
            if meta_entry is None:
                meta_entry = entry

        meta = meta_entry or info
        if not contents:
            fallback_url = meta.get("webpage_url") or final_url
            if is_video_url and not fallback_video_tried:
                if isinstance(fallback_url, str) and fallback_url:
                    source = self.ytdlp.download_video(
                        fallback_url,
                        cookiefile=self.cookiejar.cookie_file,
                        format="best[height<=720]/bestvideo[height<=720]+bestaudio/best",
                    )
                    contents.append(
                        VideoContent(
                            source,
                            duration=float(meta.get("duration") or 0),
                            format="mp4",
                        )
                    )
            if not contents and not is_video_url:
                gallery_urls = await self._gallery_dl_image_urls(final_url)
                for idx, image_url in enumerate(gallery_urls, start=1):
                    image_name = (
                        f"{base_prefix}_{idx}{Path(urlparse(image_url).path).suffix}"
                        if shortcode
                        else None
                    )
                    image_task = self.downloader.download_img(
                        image_url, img_name=image_name
                    )
                    contents.append(ImageContent(image_task))
            if not contents:
                raise ParseException("未找到可下载的视频")
        author_name = None
        for key in ("uploader", "uploader_id", "channel"):
            val = meta.get(key)
            if isinstance(val, str) and val:
                author_name = val
                break
        author = Author(author_name) if author_name else None
        title = meta.get("title") or info.get("title") or ""
        timestamp = meta.get("timestamp") or info.get("timestamp")

        return self.result(
            title=title,
            author=author,
            contents=contents,
            timestamp=timestamp,
            url=final_url,
        )
