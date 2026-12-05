import asyncio
import json
import re
import time
from pathlib import Path
from typing import ClassVar

import aiofiles
from aiohttp import ClientError, ClientTimeout

from astrbot.api import logger

from ..config import PluginConfig
from ..data import SendGroup
from ..cookie import CookieJar
from ..download import Downloader
from ..exception import DownloadException, ParseException
from ..utils import safe_unlink
from .base import BaseParser, Platform, handle


class AcfunParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="acfun", display_name="A站")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.acfun
        self.headers.update({"referer": "https://www.acfun.cn/"})
        self.cookiejar = CookieJar(config, self.mycfg, domain="acfun.cn")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str

    @handle(
        "acfun.cn/communityCircle/moment",
        r"acfun\.cn/communityCircle/moment/(?P<moment_id>\d+)",
    )
    async def _parse_moment(self, searched: re.Match[str]):
        """AcFun 动态（社区圈子图文）。

        网页端是 SPA 且接口带签名，但 App 接口无需签名：
        api-ipv6.app.acfun.cn/rest/app/moment/detail?momentId=xxx
        """
        moment_id = searched.group("moment_id")
        api = (
            "https://api-ipv6.app.acfun.cn/rest/app/moment/detail"
            f"?momentId={moment_id}"
        )
        headers = {
            **self.headers,
            "User-Agent": "AcFun/6.79.1 (iPhone; iOS 17.0; Scale/3.00)",
            "acPlatform": "IPHONE",
        }
        async with self.session.get(api, headers=headers) as resp:
            if resp.status >= 400:
                raise ClientError(f"[AcFun] 动态接口 HTTP {resp.status}")
            payload = await resp.json(content_type=None)

        moment = payload.get("moment") or {}
        if not moment:
            raise ParseException("无法获取动态内容（可能已删除或仅粉丝可见）")

        text = (moment.get("text") or "").strip()
        user = moment.get("user") or {}
        author = self.create_author(
            user.get("name") or "",
            user.get("headUrl") or None,
            headers=self.headers,
        )
        timestamp = self._parse_relative_time(moment.get("createTime") or "")

        # 优先 expandedUrl：带 imageslim 参数，HEIF 会被 CDN 转成 JPEG；
        # originUrl 可能是 HEIF 格式，Pillow 打不开会导致卡片无图。
        image_urls = [
            img.get("expandedUrl") or img.get("originUrl")
            for img in (moment.get("imgs") or [])
            if isinstance(img, dict)
        ]
        image_urls = [u for u in image_urls if u]
        # 部分动态 imgs 为空，图片藏在 imgInfos（thumbnailImage.cdnUrls）
        if not image_urls:
            for info in moment.get("imgInfos") or []:
                if not isinstance(info, dict):
                    continue
                thumb = info.get("thumbnailImage") or {}
                cdn = thumb.get("cdnUrls") or [] if isinstance(thumb, dict) else []
                if cdn and isinstance(cdn[0], dict) and cdn[0].get("url"):
                    image_urls.append(cdn[0]["url"])
        # 诊断信息：每次解析都会打印，用 debug 级别避免刷屏
        logger.debug(
            f"[AcFun] 动态 moment={moment_id}: text长度={len(text)}, "
            f"momentType={moment.get('momentType')}, imgs={len(moment.get('imgs') or [])}, "
            f"imgInfos={len(moment.get('imgInfos') or [])}, 图片URL数={len(image_urls)}"
        )
        contents = (
            self.create_image_contents(image_urls, headers=self.headers)
            if image_urls
            else []
        )

        card_text = self.card_text_or_placeholder(text, contents, "动态")
        send_groups = []
        if card_text:
            send_groups.append(SendGroup(contents=[], render_card=True))
        if contents:
            send_groups.append(SendGroup(contents=list(contents)))

        return self.result(
            # 动态没有独立标题，不显示标题行（卡片直接以正文开始）
            title=None,
            text=card_text,
            author=author,
            timestamp=timestamp,
            contents=contents,
            send_groups=send_groups,
            url=f"https://m.acfun.cn/communityCircle/moment/{moment_id}",
        )

    @staticmethod
    def _parse_relative_time(value: str) -> int | None:
        """把「18分钟前」「昨天 12:30」这类相对时间转成时间戳"""
        value = (value or "").strip()
        if not value:
            return None
        now = int(time.time())
        if "刚刚" in value:
            return now
        matched = re.match(r"(\d+)\s*(秒|分钟|小时|天)前", value)
        if matched:
            amount = int(matched.group(1))
            unit = matched.group(2)
            seconds = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}[unit]
            return now - amount * seconds
        if value.startswith("昨天"):
            return now - 86400
        if value.startswith("前天"):
            return now - 2 * 86400
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return int(time.mktime(time.strptime(value, fmt)))
            except ValueError:
                continue
        return None

    @handle("acfun.cn", r"(?:ac=|/ac)(?P<acid>\d+)")
    async def _parse(self, searched: re.Match[str]):
        acid = int(searched.group("acid"))
        url = f"https://www.acfun.cn/v/ac{acid}"

        (
            m3u8_url,
            title,
            description,
            author,
            upload_time,
            avatar_url,
            cover_url,
        ) = await self.parse_video_info(url)
        author = (
            self.create_author(author, avatar_url or None, headers=self.headers)
            if author
            else None
        )

        # 2024-12-1 -> timestamp
        try:
            timestamp = int(time.mktime(time.strptime(upload_time, "%Y-%m-%d")))
        except ValueError:
            timestamp = None
        text = f"简介: {description}" if description else None

        # 下载视频
        video_task = asyncio.create_task(self.download_video(m3u8_url, acid))

        video = self.create_video_content(video_task, cover_url or None)

        # 文案走卡片，视频单独发送
        send_groups = [
            SendGroup(contents=[], render_card=True),
            SendGroup(contents=[video], force_merge=False),
        ]

        return self.result(
            title=title,
            text=text,
            author=author,
            timestamp=timestamp,
            contents=[video],
            send_groups=send_groups,
        )

    async def parse_video_info(
        self, url: str
    ) -> tuple[str, str, str, str, str, str, str]:
        """解析acfun链接获取详细信息

        Args:
            url (str): 链接

        Returns:
            tuple: (m3u8_url, title, description, author, upload_time, avatar_url, cover_url)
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

        title = video_info.get("title", "")
        description = video_info.get("description", "")
        user = video_info.get("user", {}) or {}
        author = user.get("name", "")
        avatar_url = user.get("headUrl", "") or ""
        cover_url = video_info.get("coverUrl", "") or ""
        upload_time = video_info.get("createTime", "")

        ks_play_json = video_info["currentVideoInfo"]["ksPlayJson"]
        ks_play = json.loads(ks_play_json)
        representations = ks_play["adaptationSet"][0]["representation"]
        # 这里[d['url'] for d in representations]，从 4k ~ 360，此处默认720p
        m3u8_url = [d["url"] for d in representations][3]

        return (
            m3u8_url,
            title,
            description,
            author,
            upload_time,
            avatar_url,
            cover_url,
        )

    async def download_video(self, m3u8s_url: str, acid: int) -> Path:
        """下载acfun视频

        Args:
            m3u8s_url (str): m3u8链接
            acid (int): acid

        Returns:
            Path: 下载的mp4文件
        """

        m3u8_full_urls = await self._parse_m3u8(m3u8s_url)
        logger.info(f"[AcFun] m3u8 解析出 {len(m3u8_full_urls)} 个分片")
        video_file = self.cfg.cache_dir / f"acfun_{acid}.mp4"
        if video_file.exists():
            return video_file

        async def fetch(url: str) -> bytes:
            # 分片偶发超时，重试两次再放弃
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    async with self.session.get(
                        url,
                        headers=self.headers,
                        timeout=ClientTimeout(total=60),
                    ) as resp:
                        if resp.status >= 400:
                            raise ClientError(f"{resp.status} {resp.reason}")
                        return await resp.read()
                except (ClientError, asyncio.TimeoutError) as exc:
                    last_error = exc
                    if attempt < 2:
                        await asyncio.sleep(1 + attempt)
                        continue
                    raise
            raise DownloadException(f"分片下载失败: {last_error!r}")

        try:
            total = 0
            async with aiofiles.open(video_file, "wb") as f:
                with self.downloader.get_progress_bar(video_file.name) as bar:
                    # 实测该 CDN 带宽约 100KB/s 且单连接已跑满，
                    # 并发过多只会互相抢带宽，反而更慢，这里用 3 路。
                    batch_size = 3
                    for start in range(0, len(m3u8_full_urls), batch_size):
                        batch = m3u8_full_urls[start : start + batch_size]
                        datas = await asyncio.gather(
                            *(fetch(url) for url in batch)
                        )
                        for data in datas:
                            await f.write(data)
                            total += len(data)
                            bar.update(len(data))
                        if total > self.cfg.max_size:  # 大小截断
                            break

        except (ClientError, OSError, DownloadException) as exc:
            await safe_unlink(video_file)
            logger.exception(f"视频下载失败: {exc!r}")
            raise DownloadException(f"视频下载失败: {exc!r}")
        logger.info(
            f"[AcFun] 视频下载完成: {video_file.name} "
            f"({video_file.stat().st_size / 1024 / 1024:.2f} MB)"
        )
        return video_file

    async def _parse_m3u8(self, m3u8_url: str):
        """解析m3u8链接

        Args:
            m3u8_url (str): m3u8链接

        Returns:
            list[str]: 视频链接
        """
        async with self.session.get(m3u8_url, headers=self.headers) as resp:
            if resp.status >= 400:
                raise ClientError(f"{resp.status} {resp.reason}")
            m3u8_file = await resp.text()
        # 分离ts文件链接
        raw_pieces = re.split(r"\n#EXTINF:.{8},\n", m3u8_file)
        # 过滤头部\
        m3u8_relative_links = raw_pieces[1:]

        # 修改尾部 去掉尾部多余的结束符
        patched_tail = m3u8_relative_links[-1].split("\n")[0]
        m3u8_relative_links[-1] = patched_tail

        # 完整链接，直接加 m3u8Url 的通用前缀
        m3u8_prefix = "/".join(m3u8_url.split("/")[0:-1])
        m3u8_full_urls = [f"{m3u8_prefix}/{d}" for d in m3u8_relative_links]

        return m3u8_full_urls
