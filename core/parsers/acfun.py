import json
import re
from datetime import datetime, timedelta
from typing import ClassVar

from aiohttp import ClientError

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..exception import ParseException
from ..models import (
    Author,
    Content,
    ImageContent,
    SearchResult,
    SendGroup,
    VideoContent,
)
from ..utils.cookie import CookieJar
from .base import BaseParser, Platform, handle


class AcfunParser(BaseParser):
    """A站解析器"""

    platform: ClassVar[Platform] = Platform(name="acfun", display_name="A站")
    BASE_URL: ClassVar[str] = "https://www.acfun.cn"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.acfun
        self.headers.update({"referer": f"{self.BASE_URL}/"})
        self.cookiejar = CookieJar(config, self.mycfg, domain="acfun.cn")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self.ytdlp = YtDlpDownloader(config, headers=self.headers, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search AcFun videos and normalize the returned items.

        Args:
            keyword: Text to search for.
            page: One-based result page.
            count: Maximum number of results to return.

        Returns:
            Search results that can be parsed by their video URLs.

        Raises:
            ParseException: The search API returned an unsuccessful response.
        """
        async with self.session.get(
            "https://www.acfun.cn/rest/pc-direct/search/video",
            params={"keyword": keyword, "pCursor": max(1, page)},
            headers=self.headers,
        ) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)

        if not isinstance(payload, dict) or payload.get("result") != 0:
            raise ParseException("AcFun video search failed")

        rows = payload.get("videoList")
        if not isinstance(rows, list):
            raise ParseException("AcFun video search returned an invalid response")

        results = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            content_id = str(row.get("contentId") or row.get("id") or "").strip()
            if not content_id:
                continue

            title = str(row.get("title") or row.get("emTitle") or "").strip()
            author = str(row.get("userName") or "").strip()
            duration = str(row.get("playDuration") or "").strip()
            play_count = row.get("viewCount")
            try:
                play_count = int(play_count or 0)
            except (TypeError, ValueError):
                play_count = 0
            subtitle = " · ".join(
                value
                for value in (
                    author,
                    duration,
                    str(row.get("viewCountInfo") or "").strip(),
                )
                if value
            )
            results.append(
                SearchResult(
                    platform="acfun",
                    item_id=content_id,
                    title=title,
                    url=f"{self.BASE_URL}/v/ac{content_id}",
                    subtitle=subtitle,
                    thumbnail=str(row.get("coverUrl") or "").strip(),
                    author=author,
                    duration=duration,
                    play_count=play_count,
                )
            )
            if len(results) >= count:
                break
        return results

    def search_thumbnail(self, result: SearchResult) -> ImageContent | None:
        if not result.thumbnail:
            return None
        return ImageContent(self.downloader.download_img(result.thumbnail))

    @handle(
        "acfun.cn/communityCircle/moment",
        r"acfun\.cn/communityCircle/moment/(?P<moment_id>\d+)",
    )
    async def _parse_moment(self, searched: re.Match[str]):
        """Parse an AcFun community post.

        Args:
            searched: URL match containing the moment ID.

        Returns:
            The post metadata, text, and pictures.

        Raises:
            ParseException: The post is unavailable or does not contain content.
        """
        moment_id = searched["moment_id"]
        headers = {
            **self.headers,
            "User-Agent": "AcFun/6.79.1 (iPhone; iOS 17.0; Scale/3.00)",
            "acPlatform": "IPHONE",
        }
        async with self.session.get(
            "https://api-ipv6.app.acfun.cn/rest/app/moment/detail",
            params={"momentId": moment_id},
            headers=headers,
        ) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)

        moment = payload.get("moment") if isinstance(payload, dict) else None
        if not isinstance(moment, dict) or not moment:
            raise ParseException("无法获取 AcFun 动态，可能已删除或不可见")

        body = str(moment.get("text") or "").strip()
        image_urls = [
            url
            for image in moment.get("imgs") or []
            if isinstance(image, dict)
            and (url := image.get("expandedUrl") or image.get("originUrl"))
            and isinstance(url, str)
        ]
        if not image_urls:
            for image in moment.get("imgInfos") or []:
                thumbnail = (
                    image.get("thumbnailImage") if isinstance(image, dict) else None
                )
                if isinstance(thumbnail, dict):
                    for entry in thumbnail.get("cdnUrls") or []:
                        if (
                            isinstance(entry, dict)
                            and isinstance(url := entry.get("url"), str)
                            and url
                        ):
                            image_urls.append(url)
                            break
        if not body and not image_urls:
            raise ParseException("AcFun 动态没有可发送的内容")

        user = moment.get("user")
        author = None
        if isinstance(user, dict) and user.get("name"):
            author = Author(
                user["name"],
                avatar=self.downloader.download_img(avatar_url)
                if (avatar_url := user.get("headUrl"))
                else None,
            )
        contents: list[Content] = [
            ImageContent(self.downloader.download_img(url))
            for url in dict.fromkeys(image_urls)
        ]
        groups = []
        if contents:
            groups.append(SendGroup(contents))
        return self.result(
            url=f"https://m.acfun.cn/communityCircle/moment/{moment_id}",
            text=body,
            author=author,
            timestamp=self._parse_timestamp(str(moment.get("createTime") or "")),
            contents=contents,
            send_groups=groups,
        )

    def _parse_timestamp(self, value: str) -> int | None:
        """Convert AcFun timestamps and relative dates using the configured timezone.

        Args:
            value: Timestamp text returned by AcFun.

        Returns:
            Unix seconds, or None if the value is unrecognized.
        """
        value = value.strip()
        now = datetime.now(self.cfg.timezone)
        if value == "刚刚":
            return int(now.timestamp())
        if match := re.fullmatch(r"(\d+)\s*(秒|分钟|小时|天)前", value):
            seconds = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}
            return int(now.timestamp()) - int(match[1]) * seconds[match[2]]
        if match := re.fullmatch(r"(昨天|前天)(?:\s+(\d{1,2}:\d{2}))?", value):
            date = now.date() - timedelta(days=1 if match[1] == "昨天" else 2)
            value = f"{date} {match[2]}" if match[2] else date.isoformat()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return int(
                    datetime.strptime(value, fmt)
                    .replace(tzinfo=self.cfg.timezone)
                    .timestamp()
                )
            except ValueError:
                continue
        return None

    # `/a/ac123` 是文章，不是视频；只排除紧跟在 `/a/` 后面的 /ac。
    @handle("acfun.cn", r"(?:ac=|(?<!/a)/ac)(?P<acid>\d+)")
    async def _parse(self, searched: re.Match[str]):
        acid = int(searched.group("acid"))
        url = f"{self.BASE_URL}/v/ac{acid}"

        (
            m3u8_url,
            title,
            description,
            author_name,
            upload_time,
            avatar_url,
            cover_url,
            dimensions,
        ) = await self.parse_video_info(url)
        author = (
            Author(
                author_name,
                avatar=self.downloader.download_img(avatar_url) if avatar_url else None,
            )
            if author_name
            else None
        )
        video = VideoContent(
            self.ytdlp.download_hls_video(
                m3u8_url,
                video_name=f"acfun_{acid}_remuxed.mp4",
                legacy_cache_name=f"acfun_{acid}.mp4",
            ),
            cover=self.downloader.download_img(cover_url) if cover_url else None,
            title=title,
            dimensions=dimensions,
        )

        return self.result(
            url=url,
            title=title,
            text=description,
            author=author,
            timestamp=self._parse_timestamp(upload_time),
            contents=[video],
            send_groups=[
                SendGroup(contents=[video]),
            ],
        )

    async def parse_video_info(
        self, url: str
    ) -> tuple[str, str, str, str, str, str, str, tuple[int, int] | None]:
        """Read the video metadata from the AcFun page.

        Args:
            url: Video page URL.

        Returns:
            Playlist URL, title, description, author, upload date, avatar, cover,
            and dimensions of the selected representation.
        """

        # 拼接查询参数
        url = f"{url}?quickViewId=videoInfo_new&ajaxpipe=1"

        async with self.session.get(url, headers=self.headers) as resp:
            if resp.status >= 400:
                raise ClientError(f"HTTP {resp.status}")
            raw = await resp.text()

        matched = re.search(r"window\.videoInfo =(.*?)</script>", raw)
        if not matched:
            raise ParseException("解析 acfun 视频信息失败")
        json_str = str(matched.group(1))
        json_str = json_str.replace('\\\\"', '\\"').replace('\\"', '"')
        video_info = json.loads(json_str)

        title = video_info.get("title") or ""
        description = video_info.get("description") or ""
        user = video_info.get("user") or {}
        author = user.get("name") or ""
        upload_time = str(video_info.get("createTime") or "")

        ks_play_json = video_info["currentVideoInfo"]["ksPlayJson"]
        ks_play = json.loads(ks_play_json)
        representations = ks_play["adaptationSet"][0]["representation"]
        playable = [entry for entry in representations if entry.get("url")]
        if not playable:
            raise ParseException("未找到可播放的 AcFun 视频")
        selected = playable[min(3, len(playable) - 1)]
        width, height = selected.get("width"), selected.get("height")
        dimensions = (
            (width, height)
            if isinstance(width, int)
            and isinstance(height, int)
            and min(width, height) > 0
            else None
        )
        return (
            selected["url"],
            title,
            description,
            author,
            upload_time,
            user.get("headUrl") or "",
            video_info.get("coverUrl") or "",
            dimensions,
        )
