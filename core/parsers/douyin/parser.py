import re
from asyncio import Lock
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import ClassVar
from urllib.parse import urlparse

import msgspec
from aiohttp import ClientError, ClientTimeout

from astrbot.api import logger

from ...cache import Page, PagePosition
from ...config import PluginConfig
from ...constants import ANDROID_HEADER, COMMON_HEADER, IOS_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ContentUnavailableError, LoginRequiredError
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    CommentThread,
    Content,
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    LiveRoomContent,
    MediaSource,
    Post,
    StickerContent,
    TextContent,
    VideoContent,
)
from ...utils.comments import (
    catalog_comment_body,
    comment_media_url,
    fetch_comment_json,
    parse_comment_count,
    parse_comment_id,
    split_comment_body,
)
from ...utils.cookie import CookieJar
from ...utils.live_photo import live_photo
from ...utils.media_files import generate_file_name
from ...utils.url import is_trusted_https_url
from ...utils.webpage import fetch_public_page, read_page_body
from ..base import BaseParser, ParseException, Platform, handle
from .live import find_live_room
from .login import DouyinLoginProvider
from .mobile import DouyinMobileClient, parse_share_author_uid
from .search import DouyinSearchClient
from .video import (
    RouterData,
    StoryFilteredError,
    VideoData,
    WorkDetail,
    author_identity,
    work_counts,
    work_tags,
)


@dataclass(slots=True)
class ProbedVideo:
    url: str
    size: int
    headers: dict[str, str]


class DouyinParser(BaseParser):
    """抖音解析器"""

    platform: ClassVar[Platform] = Platform(name="douyin", display_name="抖音")
    SHARE_BASE_URL: ClassVar[str] = "https://www.iesdouyin.com"
    WORK_DETAIL_URL: ClassVar[str] = "https://www.douyin.com/aweme/v1/web/aweme/detail/"
    VIDEO_DOMAINS: ClassVar[tuple[str, ...]] = (
        "douyinvod.com",
        "douyin.com",
        "douyinstatic.com",
        "iesdouyin.com",
        "snssdk.com",
    )
    PLAY_RATIOS: ClassVar[tuple[str, ...]] = ("1080p", "720p", "540p", "360p")
    TTWID_REGISTER_URL: ClassVar[str] = (
        "https://ttwid.bytedance.com/ttwid/union/register/"
    )
    COMMENT_STICKER_HOSTS = (
        "p3-pc-sign.douyinpic.com",
        "p9-pc-sign.douyinpic.com",
        "p3-sign.douyinpic.com",
        "p9-sign.douyinpic.com",
        "p11-sign.douyinpic.com",
        "p26-sign.douyinpic.com",
        "p5-ex-gddgtc-sign.douyinpic.com",
    )
    COMMENT_STICKER_PATTERN = re.compile(r"\[[^\[\]\r\n]+\]")
    IMAGE_STICKER_TOKEN = "[图片表情]"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.ios_headers = IOS_HEADER.copy()
        self.android_headers = ANDROID_HEADER.copy()
        self.mycfg = config.parser.douyin
        self.video_resolution_limit = {"720": 720, "1080": 1080}.get(
            getattr(self.mycfg, "video_quality", None)
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="douyin.com")
        login = QRLogin(config, DouyinLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)
        self.search_client = DouyinSearchClient(
            lambda: self.session,
            self.cookiejar,
            retry_times=config.network.download_retry_times,
            platform=self.platform,
            cover_source=self._search_cover_source,
        )
        self.mobile_client = DouyinMobileClient(
            lambda: self.session,
            self.cookiejar,
            device_path=config.cookie_dir / "douyin_mobile_device.json",
        )
        self.sticker_downloader = AiohttpDownloader(
            config,
            proxy=self.proxy,
            trusted_hosts=self.COMMENT_STICKER_HOSTS,
            preserve_url_encoding=True,
        )
        self._resources.push_async_callback(self.sticker_downloader.close)
        self._comment_sticker_urls: dict[str, str] = {}
        self._comment_stickers_refresh_at = 0.0
        self._comment_stickers_lock = Lock()

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search Douyin videos and return normalized parser results.

        Args:
            keyword: Text to search for.
            page: One-based result page.
            count: Requested page size.

        Returns:
            Search results that can be parsed by their video URLs.
        """
        return await self.search_client.search_videos(keyword, page=page, count=count)

    def _search_cover_source(
        self, url: str, *, backup_urls: tuple[str, ...] = ()
    ) -> MediaSource:
        headers = self._sync_headers_for_url(url)
        headers["Referer"] = "https://www.douyin.com/"
        return self.downloader.download(
            url, default_suffix=".jpg", headers=headers, backup_urls=backup_urls
        )

    def _sync_headers_for_url(
        self, url: str, *, base_headers: dict[str, str] | None = None
    ) -> dict[str, str]:
        headers = (base_headers or self.ios_headers).copy()
        cookies_str = self.cookiejar.get_cookie_header_for_url(url)
        if self._is_iesdouyin_url(url):
            if not cookies_str:
                cookies_str = self.cookiejar.get_cookie_header(domain="iesdouyin.com")
            # 配置里的 ttwid 挂在 .douyin.com 下，跨域到分享页浏览器不会自动带上，
            # 这里手动补进去；实测分享页只带这一个 ttwid 也能拿到完整 _ROUTER_DATA。
            if "ttwid=" not in cookies_str and (ttwid := self._find_ttwid()):
                cookies_str = (
                    f"{cookies_str}; ttwid={ttwid}" if cookies_str else f"ttwid={ttwid}"
                )
        if cookies_str:
            headers["Cookie"] = cookies_str
        return headers

    @staticmethod
    def _is_iesdouyin_url(url: str) -> bool:
        hostname = urlparse(url).hostname or ""
        return hostname == "iesdouyin.com" or hostname.endswith(".iesdouyin.com")

    def _find_ttwid(self) -> str:
        """Find an unexpired ttwid for Douyin's share URLs.

        Returns:
            The current ttwid, or an empty string when unavailable.
        """
        for cookie in self.cookiejar.cookies:
            if cookie.name == "ttwid" and cookie.value and not cookie.is_expired():
                return cookie.value
        return ""

    def _has_ttwid(self) -> bool:
        return bool(self._find_ttwid())

    @handle(
        "live.douyin.com/",
        r"(?<![\w.@/-])(?:https?://)?live\.douyin\.com/(?P<id>\d{1,24})(?![\w])",
    )
    @handle(
        "webcast.amemv.com/douyin/webcast/reflow/",
        r"(?<![\w.@/-])(?:https?://)?webcast\.amemv\.com/douyin/webcast/reflow/\d{1,24}(?![\w])(?:\?[^\s<>\"'，。！？]*)?",
    )
    async def _parse_live(self, searched: re.Match[str]) -> "Post":
        """Read a room's public title, status, host, and cover.

        Args:
            searched: Matched live room or share URL.

        Returns:
            A preview of the live room.

        Raises:
            ContentUnavailableError: No room information was available.
        """
        if room_id := searched.groupdict().get("id"):
            url = f"https://live.douyin.com/{room_id}"
        else:
            url = "https://" + searched.group(0).split("://", 1)[-1]
        room = {}
        if room_id:
            try:
                async with self.session.get(
                    "https://live.douyin.com/webcast/room/web/enter/",
                    params={
                        "aid": "6383",
                        "app_name": "douyin_web",
                        "device_platform": "web",
                        "language": "zh-CN",
                        "enter_from": "web_live",
                        "web_rid": room_id,
                    },
                    headers={**self._sync_headers_for_url(url), "Referer": url},
                    allow_redirects=False,
                ) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
                data = payload.get("data") if isinstance(payload, dict) else None
                rooms = data.get("data") if isinstance(data, dict) else data
                if isinstance(rooms, list):
                    room = next((item for item in rooms if isinstance(item, dict)), {})
            except (ClientError, TimeoutError, ValueError):
                pass
        if not room:
            html, url = await fetch_public_page(
                self.session,
                url,
                ("live.douyin.com", "webcast.amemv.com"),
                headers=self.ios_headers,
            )
            room = find_live_room(html)
        if not room:
            raise ContentUnavailableError("抖音未返回直播间信息")
        owner = room.get("owner") or room.get("anchor") or room.get("user")
        nickname = owner.get("nickname") if isinstance(owner, dict) else None
        cover = room.get("cover") or room.get("room_cover") or room.get("roomCover")
        urls = (
            (cover.get("url_list") or cover.get("urlList"))
            if isinstance(cover, dict)
            else [cover]
        )
        image = (
            next(
                (
                    value
                    for value in urls
                    if isinstance(value, str)
                    and is_trusted_https_url(
                        value,
                        ("douyinpic.com", "byteimg.com", "douyincdn.com", "pstatp.com"),
                    )
                ),
                "",
            )
            if isinstance(urls, list)
            else ""
        )
        status = {"0": "offline", "2": "live", "4": "ended"}.get(
            str(room.get("status")), "unknown"
        )
        stats = room.get("room_view_stats")
        display_value = stats.get("display_value") if isinstance(stats, dict) else None
        viewer_count = None
        viewer_label = ""
        for value in (room.get("userCount"), display_value, room.get("user_count_str")):
            if (count := parse_comment_count(value)) is not None:
                viewer_count = count
                break
            if isinstance(value, str) and value.strip() and not viewer_label:
                viewer_label = value.strip()
        return Post(
            platform=self.platform,
            url=url,
            title=str(room.get("title") or "抖音直播间"),
            author=Author(str(nickname)) if nickname else None,
            contents=[
                LiveRoomContent(
                    status=status,
                    viewer_count=viewer_count,
                    viewer_label=viewer_label if viewer_count is None else "",
                    cover=ImageContent(
                        self.downloader.download(image, default_suffix=".jpg")
                    )
                    if image
                    else None,
                )
            ],
        )

    # https://v.douyin.com/_2ljF4AmKL8
    @handle("v.douyin", r"v\.douyin\.com/[a-zA-Z0-9_\-]+")
    @handle("jx.douyin", r"jx\.douyin\.com/[a-zA-Z0-9_\-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url)

    # https://www.douyin.com/video/7521023890996514083
    # https://www.douyin.com/note/7469411074119322899
    @handle("aweme_id", r"aweme_id[=:/\s]+(?P<vid>\d{10,})")
    @handle("aweme", r"aweme/(?P<vid>\d{10,})")
    @handle("douyin", r"douyin\.com/(?P<ty>video|note)/(?P<vid>\d+)")
    @handle("iesdouyin", r"iesdouyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    @handle("m.douyin", r"m\.douyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    # https://jingxuan.douyin.com/m/video/7574300896016862490?app=yumme&utm_source=copy_link
    @handle(
        "jingxuan.douyin",
        r"jingxuan\.douyin.com/m/(?P<ty>slides|video|note)/(?P<vid>\d+)",
    )
    async def _parse_douyin(
        self, searched: re.Match[str], *, author_uid: str | None = None
    ):
        ty = searched.groupdict().get("ty") or "video"
        vid = searched.group("vid")
        logger.debug(f"[抖音] 解析类型: {ty}, ID: {vid}")
        if ty == "slides":
            return await self.parse_slides(vid)

        await self.ensure_ttwid()
        share_url = self._build_iesdouyin_url(ty, vid)
        logger.debug(f"[抖音] 使用 canonical share 页解析: {share_url}")

        try:
            return await self.parse_video(share_url, work_id=vid)
        except StoryFilteredError as e:
            logger.info(f"[抖音] 作品 {vid} 为限时日常（{e}），改用移动端接口解析")
            return await self._parse_story(vid, author_uid)
        except ParseException as e:
            logger.warning(f"[抖音] canonical share 页解析失败 {share_url}, 错误: {e}")
            raise ParseException("分享已删除或资源直链提取失败, 请稍后再试") from e

    async def _parse_story(
        self, work_id: str, author_uid: str | None
    ) -> "Post":
        """Resolve a story work through the mobile API when the web page hides it."""
        if not author_uid:
            raise ParseException(
                "该作品是抖音限时日常，网页分享页不返回内容；请使用抖音 App 分享的短链接再试"
            )
        if not self.mobile_client.has_login():
            raise LoginRequiredError(
                "解析抖音限时日常需要登录态，请先在解析器配置中填写已登录的抖音 Cookie"
            )
        try:
            return await self.parse_story(author_uid, work_id)
        except ParseException as e:
            logger.warning(f"[抖音] 限时日常移动端解析失败 {work_id}, 错误: {e}")
            raise ParseException(f"限时日常解析失败，可能已过期或不可见: {e}") from e

    async def parse_story(self, author_uid: str, work_id: str) -> "Post":
        """Parse a 25-hour story through Douyin's signed mobile story API.

        Args:
            author_uid: Author uid carried by the short-link redirect.
            work_id: Story work id to look up among the author's active stories.

        Returns:
            A Post built from the mobile story item.
        """
        video_data = await self.mobile_client.find_story(author_uid, work_id)
        if video_data is None:
            raise ParseException("未在该用户的限时日常列表中找到该作品（可能已过期）")
        return self._story_result(video_data, work_id=work_id)

    def _story_result(
        self, video_data: VideoData, *, work_id: str | None = None
    ) -> "Post":
        media_headers = self._build_media_headers("https://www.douyin.com/")
        contents: list[Content] = []
        if video_data.images:
            if gallery := self._build_gallery(video_data, media_headers):
                contents.append(gallery)
        elif video_data.video and (video_url := video_data.video_url):
            cover_url = video_data.cover_url
            contents.append(
                VideoContent(
                    self.downloader.download(
                        video_url, default_suffix=".mp4", headers=media_headers
                    ),
                    cover=self.downloader.download(
                        cover_url, default_suffix=".jpg", headers=media_headers
                    )
                    if cover_url
                    else None,
                    duration=max(0, video_data.video.duration) / 1000,
                )
            )
        avatar_url = video_data.author.avatar_url
        author_id, profile_url = author_identity(
            video_data.author.uid, video_data.author.sec_uid
        )
        author = Author(
            video_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=media_headers
            )
            if avatar_url
            else None,
            source_id=author_id,
            profile_url=profile_url,
        )
        wid = work_id or video_data.aweme_id
        return Post(
            platform=self.platform,
            source_id=wid,
            url=f"https://www.douyin.com/video/{wid}" if wid else "",
            title=video_data.desc,
            author=author,
            contents=contents,
            timestamp=video_data.create_time,
            tags=work_tags(video_data.text_extra),
            **work_counts(video_data.statistics),
        )

    @classmethod
    def _build_iesdouyin_url(cls, ty: str, vid: str) -> str:
        return f"{cls.SHARE_BASE_URL}/share/{ty}/{vid}/"

    @staticmethod
    def _build_m_douyin_url(ty: str, vid: str) -> str:
        return f"https://m.douyin.com/share/{ty}/{vid}/"

    async def ensure_ttwid(self) -> None:
        """尽力补齐匿名 ttwid。

        分享页不带 ttwid 也能返回完整 `_ROUTER_DATA`（实测 200，仅正文略短），
        所以注册失败只记一条警告，不再让整条解析报错。
        """
        if self._has_ttwid():
            return

        logger.debug("[抖音] 当前缺少匿名 ttwid，尝试注册")
        headers = self.ios_headers.copy()
        headers.update(
            {
                "Content-Type": "application/json",
                "Referer": f"{self.SHARE_BASE_URL}/",
            }
        )
        payload = {
            "region": "cn",
            "aid": 1768,
            "needFid": False,
            "service": "www.iesdouyin.com",
            "union": True,
            "fid": "",
        }
        try:
            async with self.session.post(
                self.TTWID_REGISTER_URL,
                json=payload,
                headers=headers,
            ) as resp:
                if resp.status >= 400:
                    raise ParseException(f"ttwid register status: {resp.status}")
                set_cookie_headers = resp.headers.getall("Set-Cookie", [])
                self.cookiejar.update_from_response(set_cookie_headers)
                body = await resp.json(content_type=None)
        except Exception as e:
            logger.warning(f"[抖音] ttwid 注册失败，改用现有 Cookie 继续解析: {e}")
            return

        if not isinstance(body, dict):
            logger.warning("[抖音] ttwid 注册返回异常内容，继续解析")
            return

        if callback_url := body.get("redirect_url"):
            callback_headers = self._sync_headers_for_url(callback_url)
            callback_headers["Referer"] = f"{self.SHARE_BASE_URL}/"
            try:
                async with self.session.get(
                    callback_url,
                    headers=callback_headers,
                    allow_redirects=False,
                ) as resp:
                    if resp.status >= 400:
                        raise ParseException(f"ttwid callback status: {resp.status}")
                    set_cookie_headers = resp.headers.getall("Set-Cookie", [])
                    self.cookiejar.update_from_response(set_cookie_headers)
            except Exception as e:
                logger.warning(f"[抖音] ttwid 回调失败，继续解析: {e}")
                return

        if not self._has_ttwid():
            logger.debug("[抖音] ttwid 注册未写回 Cookie，继续用现有身份解析")

    async def parse_with_redirect(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> "Post":
        """Resolve a short link, update cookies, and parse the destination"""
        logger.debug(f"[抖音] 短链重定向请求: {url}")
        async with self.session.get(
            url,
            headers=headers or self._sync_headers_for_url(url),
            allow_redirects=False,
        ) as resp:
            logger.debug(f"[抖音] 短链重定向响应状态码: {resp.status}")
            # 从响应中提取 Set-Cookie 并更新
            set_cookie_headers = resp.headers.getall("Set-Cookie", [])
            self.cookiejar.update_from_response(set_cookie_headers)

            # 只有在状态码是重定向状态码时才获取 Location
            redirect_url = url
            if resp.status in (301, 302, 303, 307, 308):
                redirect_url = resp.headers.get("Location", url)
                logger.debug(f"[抖音] 重定向到: {redirect_url}")

        if redirect_url == url:
            raise ParseException(f"无法重定向 URL: {url}")

        keyword, searched = self.search_url(redirect_url)
        author_uid = parse_share_author_uid(redirect_url)
        if author_uid and keyword == "iesdouyin":
            return await self._parse_douyin(searched, author_uid=author_uid)
        return await self.parse(keyword, searched)

    async def parse_video(self, url: str, *, work_id: str | None = None) -> "Post":
        """Parse a share page and use the work detail to resolve media.

        Args:
            url: Canonical URL of the video or note share page.
            work_id: Work ID from the link, if available.

        Returns:
            The parsed work and its downloadable media.

        Raises:
            ParseException: The share page or its embedded work is unavailable.
        """
        await self.ensure_ttwid()
        share_headers = self._sync_headers_for_url(url)
        async with self.session.get(
            url, headers=share_headers, allow_redirects=False
        ) as resp:
            if resp.status != 200:
                raise ParseException(f"status: {resp.status}")
            text = await resp.text()
            set_cookie_headers = resp.headers.getall("Set-Cookie", [])
            self.cookiejar.update_from_response(set_cookie_headers)

        pattern = re.compile(
            pattern=r"window\._ROUTER_DATA\s*=\s*(.*?)</script>",
            flags=re.DOTALL,
        )
        matched = pattern.search(text)

        if not matched or not matched.group(1):
            logger.debug("[抖音] 未在HTML中找到 window._ROUTER_DATA")
            raise ParseException("can't find _ROUTER_DATA in html")

        logger.debug("[抖音] 成功提取 window._ROUTER_DATA")

        video_data = msgspec.json.decode(
            matched.group(1).strip(), type=RouterData
        ).video_data
        logger.debug(
            f"[抖音] 解析成功 - 作者: {video_data.author.nickname}, 描述: {video_data.desc[:50]}..."
        )
        contents: list[Content] = []
        work_id = work_id or video_data.aweme_id
        detail = None
        gallery_detail = None

        if video_data.images:
            gallery_data, gallery_detail = await self._gallery_with_clips(
                work_id, video_data
            )
            if gallery := self._build_gallery(gallery_data, self.ios_headers):
                contents.append(gallery)
        elif work_id:
            detail = await self._fetch_work_detail(work_id)

        if not contents and (video := await self._build_video(video_data, detail, url)):
            contents.append(video)

        # 构建作者
        avatar_url = video_data.author.avatar_url
        author_id, profile_url = author_identity(
            video_data.author.uid, video_data.author.sec_uid
        )
        author = Author(
            video_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=self.ios_headers
            )
            if avatar_url
            else None,
            source_id=author_id,
            profile_url=profile_url,
        )

        is_note = "/note/" in urlparse(url).path
        work_detail = detail or gallery_detail
        kind = "note" if is_note else "video"
        comments, comment_count, comment_thread = await self._fetch_comments(
            work_id, is_note=is_note
        )
        return Post(
            platform=self.platform,
            source_id=work_id,
            url=f"https://www.douyin.com/{kind}/{work_id}" if work_id else url,
            title=video_data.desc,
            author=author,
            contents=contents,
            timestamp=video_data.create_time,
            tags=work_tags(video_data.text_extra),
            comments=comments,
            comment_thread=comment_thread,
            comment_count=comment_count,
            **work_counts(
                work_detail.statistics if work_detail else None, video_data.statistics
            ),
        )

    async def _build_video(
        self, share: VideoData, detail: VideoData | None, referer: str
    ) -> VideoContent | None:
        headers = self._build_media_headers(referer)
        urls: tuple[str, ...] = ()
        resolution_limit = self.video_resolution_limit
        detail_video = detail.video if detail else None
        if detail_video:
            # Bitrate alone can rank a lower-resolution encoding above a larger one.
            variants = sorted(
                (
                    (
                        (address.width or 0) * (address.height or 0),
                        stream.bit_rate or 0,
                        address,
                    )
                    for stream in detail_video.bit_rate or ()
                    if (address := stream.play_addr)
                ),
                key=lambda variant: (variant[0], variant[1]),
                reverse=True,
            )
            addresses = [detail_video.play_addr, *(variant[2] for variant in variants)]
            urls = tuple(
                dict.fromkeys(
                    url
                    for address in addresses
                    if address and address.fits_resolution_limit(resolution_limit)
                    for url in address.url_list
                    if is_trusted_https_url(url, self.VIDEO_DOMAINS)
                )
            )

        if not urls and share.video and (address := share.video.play_addr):
            # Retain support for works whose detail response has no playable URLs.
            if address.fits_resolution_limit(resolution_limit):
                urls = tuple(
                    url
                    for url in address.url_list
                    if is_trusted_https_url(url, self.VIDEO_DOMAINS)
                )
            if resolution_limit is None and (play_token := share.play_token):
                try:
                    probed = await self.probe_video_url(play_token, referer)
                except ParseException as e:
                    logger.debug("Douyin play probe failed: %s", e)
                else:
                    urls = (probed.url,)
                    headers = probed.headers

        if not urls:
            return None

        cover_url = share.cover_url or (detail.cover_url if detail else None)
        duration_ms = share.video.duration if share.video else 0
        if duration_ms <= 0 and detail_video:
            duration_ms = detail_video.duration
        # The same primary URL can have different mirrors under different limits.
        file_name = (
            f"douyin-{resolution_limit}p-{generate_file_name(urls[0], '.mp4')}"
            if resolution_limit is not None
            else None
        )
        return VideoContent(
            self.downloader.download(
                urls[0],
                file_name=file_name,
                default_suffix=".mp4",
                headers=headers,
                backup_urls=urls[1:],
            ),
            cover=self.downloader.download(
                cover_url, default_suffix=".jpg", headers=headers
            )
            if cover_url
            else None,
            duration=max(0, duration_ms) / 1000,
        )

    @staticmethod
    def _build_play_url(video_id: str, ratio: str) -> str:
        return (
            f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio={ratio}"
        )

    def _build_media_headers(self, referer: str) -> dict[str, str]:
        headers = self.ios_headers.copy()
        headers.pop("Cookie", None)
        headers["Referer"] = referer
        return headers

    async def probe_video_url(self, video_id: str, referer: str) -> ProbedVideo:
        probed_by_size: dict[int, ProbedVideo] = {}

        for ratio in self.PLAY_RATIOS:
            play_url = self._build_play_url(video_id, ratio)
            headers = self._build_media_headers(referer)
            headers["Range"] = "bytes=0-1"
            try:
                async with self.session.get(
                    play_url,
                    headers=headers,
                    allow_redirects=True,
                ) as resp:
                    if resp.status >= 400:
                        logger.debug(
                            f"[抖音] ratio={ratio} 探测失败，状态码: {resp.status}"
                        )
                        continue
                    size = self._extract_response_size(resp.headers)
                    if size <= 0:
                        logger.debug(f"[抖音] ratio={ratio} 未拿到有效文件大小")
                        continue
                    final_url = str(resp.url)
            except (ClientError, TimeoutError) as e:
                logger.debug(f"[抖音] ratio={ratio} 探测请求失败: {e}")
                continue

            probed_by_size.setdefault(
                size, ProbedVideo(final_url, size, self._build_media_headers(referer))
            )

        if not probed_by_size:
            raise ParseException("can't probe play endpoint")

        return max(probed_by_size.values(), key=lambda item: item.size)

    @staticmethod
    def _extract_response_size(headers) -> int:
        if content_range := headers.get("Content-Range"):
            if matched := re.search(r"/(\d+)\s*$", content_range):
                return int(matched.group(1))
        if content_length := headers.get("Content-Length"):
            try:
                return int(content_length)
            except ValueError:
                return 0
        return 0

    async def parse_slides(self, video_id: str):
        url = f"{self.SHARE_BASE_URL}/web/api/v2/aweme/slidesinfo/"
        params = {
            "aweme_ids": f"[{video_id}]",
            "request_source": "200",
        }
        logger.debug(f"[抖音] 请求参数: {params}")
        headers = self._sync_headers_for_url(url, base_headers=self.android_headers)
        async with self.session.get(
            url, params=params, headers=headers, allow_redirects="Cookie" not in headers
        ) as resp:
            logger.debug(f"[抖音] 幻灯片API响应状态码: {resp.status}")
            resp.raise_for_status()
            # 从响应中提取 Set-Cookie 并更新
            set_cookie_headers = resp.headers.getall("Set-Cookie", [])
            self.cookiejar.update_from_response(set_cookie_headers)

            from .slides import SlidesInfo

            response_text = await resp.read()
            logger.debug(f"[抖音] 幻灯片API响应体大小: {len(response_text)} 字节")
            slides_data = msgspec.json.decode(
                response_text, type=SlidesInfo
            ).aweme_details[0]
        gallery_data, detail = await self._gallery_with_clips(video_id, slides_data)
        gallery = self._build_gallery(gallery_data, self.android_headers)

        avatar_url = slides_data.author.avatar_url
        author_id, profile_url = author_identity(
            slides_data.author.uid, slides_data.author.sec_uid
        )
        author = Author(
            slides_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=self.android_headers
            )
            if avatar_url
            else None,
            source_id=author_id,
            profile_url=profile_url,
        )

        comments, comment_count, comment_thread = await self._fetch_comments(
            video_id, is_note=True
        )
        return Post(
            platform=self.platform,
            source_id=video_id,
            url=f"https://www.douyin.com/note/{video_id}",
            title=slides_data.desc,
            author=author,
            contents=[gallery] if gallery is not None else [],
            timestamp=slides_data.create_time,
            tags=work_tags(slides_data.text_extra),
            comments=comments,
            comment_thread=comment_thread,
            comment_count=comment_count,
            **work_counts(
                detail.statistics if detail else None, slides_data.statistics
            ),
        )

    async def _fetch_comments(
        self, work_id: str | None, *, is_note: bool
    ) -> tuple[list[Comment], int | None, CommentThread | None]:
        limit = self.cfg.collection.max_comments
        if limit <= 0 or not work_id or not work_id.isdecimal():
            return [], None, None
        kind = "note" if is_note else "video"
        try:
            page = await self._read_comment_page(kind, work_id, limit)
        except ParseException:
            logger.debug("Douyin did not return comment data for work %s", work_id)
            return [], None, CommentThread(kind, work_id, state="retry_first")
        return (
            list(page.items),
            page.total,
            CommentThread.from_page(kind, work_id, page),
        )

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Read one Douyin comment page using the platform cursor."""
        if position is not None and type(position) is not int:
            raise ParseException("Invalid Douyin comment cursor")
        count = self.cfg.collection.max_comments if position is None else 20
        return await self._read_comment_page(
            thread.kind, thread.source_id, count, cursor=position or 0
        )

    async def _read_comment_page(
        self, kind: str, work_id: str, count: int, *, cursor: int = 0
    ) -> Page[Comment]:
        referer = f"https://www.douyin.com/{kind}/{work_id}"
        payload = await self.search_client.fetch_comments(
            work_id, referer=referer, count=count, cursor=cursor
        )
        rows = payload.get("comments")
        total = parse_comment_count(payload.get("total"))
        if rows is None and total == 0:
            rows = []
        if payload.get("status_code", 0) != 0 or not isinstance(rows, list):
            raise ParseException("Douyin did not return comments")
        media_domains = (
            "douyinpic.com",
            "byteimg.com",
            "douyincdn.com",
            "pstatp.com",
            "douyin.com",
        )
        media_headers = self._build_media_headers(referer)
        sticker_sources: dict[str, MediaSource] = {}

        async def parse_comment(
            row: object, *, include_replies: bool = False
        ) -> Comment | None:
            match row:
                case {"text": str(text), "user": dict(user)}:
                    pass
                case _:
                    return None
            pictures = []
            if isinstance(images := row.get("image_list"), list):
                for image in images:
                    match image:
                        case {"origin_url": {"url_list": list(urls)}}:
                            source = next(
                                (
                                    url
                                    for candidate in urls
                                    if (
                                        url := comment_media_url(
                                            candidate, media_domains
                                        )
                                    )
                                ),
                                None,
                            )
                            if source:
                                pictures.append(
                                    self.downloader.download(
                                        source,
                                        default_suffix=".jpg",
                                        headers=media_headers,
                                    )
                                )
            image_sticker = row.get("sticker")
            if pictures and not isinstance(image_sticker, dict):
                text = text.replace(self.IMAGE_STICKER_TOKEN, "")
            text = text.strip()
            if not text and not pictures:
                return None
            body = ()
            tokens = set(self.COMMENT_STICKER_PATTERN.findall(text)) - {
                self.IMAGE_STICKER_TOKEN
            }
            if tokens:
                body = catalog_comment_body(
                    text,
                    tokens,
                    await self._get_comment_sticker_urls(),
                    self.sticker_downloader,
                    sticker_sources,
                )
            if self.IMAGE_STICKER_TOKEN in text and isinstance(image_sticker, dict):
                candidates = []
                for key in ("animate_url", "static_url"):
                    match image_sticker.get(key):
                        case {"url_list": list(urls)}:
                            candidates.extend(
                                url
                                for value in urls
                                if (
                                    url := comment_media_url(
                                        value, self.COMMENT_STICKER_HOSTS
                                    )
                                )
                            )
                if candidates:
                    primary, *backups = dict.fromkeys(candidates)
                    source = sticker_sources.get(primary)
                    if source is None:
                        source = self.sticker_downloader.download(
                            primary,
                            default_suffix=".png",
                            headers=media_headers,
                            backup_urls=tuple(backups),
                        )
                        sticker_sources[primary] = source
                    stickers = {
                        self.IMAGE_STICKER_TOKEN: StickerContent(
                            source, self.IMAGE_STICKER_TOKEN, block=True
                        )
                    }
                    body = tuple(
                        item
                        for part in body or (TextContent(text),)
                        for item in (
                            split_comment_body(part.text, stickers)
                            if isinstance(part, TextContent)
                            else (part,)
                        )
                    )
            avatar = None
            match user.get("avatar_thumb"):
                case {"url_list": list(urls)}:
                    avatar = next(
                        (
                            url
                            for candidate in urls
                            if (url := comment_media_url(candidate, media_domains))
                        ),
                        None,
                    )
            labels = row.get("label_list")
            author_replied = isinstance(labels, list) and any(
                isinstance(label, dict) and label.get("type") == 21 for label in labels
            )
            replies = []
            if include_replies and isinstance(
                reply_rows := row.get("reply_comment"), list
            ):
                for reply_row in reply_rows:
                    if (
                        isinstance(reply_row, dict)
                        and reply_row.get("label_type") == 1
                        and reply_row.get("label_text") == "作者"
                    ):
                        author_replied = True
                    if (reply := await parse_comment(reply_row)) is not None:
                        replies.append(reply)
            return Comment(
                source_id=parse_comment_id(row.get("cid")),
                reply_id=parse_comment_id(row.get("reply_to_reply_id"))
                or parse_comment_id(row.get("reply_id")),
                author=str(user.get("nickname") or ""),
                contents=(
                    *(body or ((TextContent(text),) if text else ())),
                    *(ImageContent(source) for source in pictures),
                ),
                avatar=self.downloader.download(
                    avatar, default_suffix=".jpg", headers=media_headers
                )
                if avatar
                else None,
                timestamp=parse_comment_count(row.get("create_time")),
                like_count=parse_comment_count(row.get("digg_count")),
                reply_count=parse_comment_count(row.get("reply_comment_total")),
                location=str(row.get("ip_label") or ""),
                author_liked=row.get("is_author_digged") is True,
                author_replied=author_replied,
                replies=tuple(replies),
            )

        comments = []
        for row in rows:
            if (comment := await parse_comment(row, include_replies=True)) is not None:
                comments.append(comment)
        has_more = payload.get("has_more")
        next_position = (
            parse_comment_count(payload.get("cursor")) if has_more in (1, "1") else None
        )
        if has_more in (1, "1") and next_position is None:
            raise ParseException("Douyin did not return a comment cursor")
        return Page(
            tuple(comments),
            next_position=next_position,
            total=total,
            first_page_only=bool(rows) and has_more is None,
        )

    async def _get_comment_sticker_urls(self) -> dict[str, str]:
        async with self._comment_stickers_lock:
            if monotonic() < self._comment_stickers_refresh_at:
                return self._comment_sticker_urls

            payload = await fetch_comment_json(
                self.session,
                "https://www.douyin.com/aweme/v1/web/emoji/list/",
                params={"aid": "6383", "device_platform": "webapp"},
                headers={"User-Agent": self.search_client.USER_AGENT},
            )
            urls = {}
            rows = payload.get("emoji_list")
            if payload.get("status_code") == 0 and isinstance(rows, list):
                for row in rows:
                    match row:
                        case {
                            "display_name": str(token),
                            "emoji_url": {"url_list": list(candidates)},
                        }:
                            for candidate in candidates:
                                if url := comment_media_url(
                                    candidate, self.COMMENT_STICKER_HOSTS
                                ):
                                    urls[token] = url
                                    break
            self._comment_sticker_urls = urls
            self._comment_stickers_refresh_at = monotonic() + (3600 if urls else 60)
            return urls

    async def _fetch_work_detail(self, work_id: str) -> VideoData | None:
        headers = self._sync_headers_for_url(
            self.WORK_DETAIL_URL, base_headers=COMMON_HEADER
        )
        headers.update(
            {"Origin": "https://open.douyin.com", "Referer": "https://open.douyin.com/"}
        )
        try:
            async with self.session.get(
                self.WORK_DETAIL_URL,
                params={"aweme_id": work_id, "aid": "6383"},
                headers=headers,
                allow_redirects=False,
                timeout=ClientTimeout(total=5),
            ) as response:
                if response.status != 200:
                    return None
                detail = msgspec.json.decode(
                    await read_page_body(response), type=WorkDetail
                ).aweme_detail
        except (ClientError, TimeoutError, msgspec.DecodeError, ParseException):
            return None

        return detail if detail and detail.aweme_id == work_id else None

    async def _gallery_with_clips(
        self, work_id: str | None, gallery: VideoData
    ) -> tuple[VideoData, VideoData | None]:
        """Fill in missing gallery media and return any fetched detail."""
        if not work_id or not gallery.images:
            return gallery, None
        if any(image.clip_urls for image in gallery.images) and (
            gallery.music_urls
            or (
                gallery.music
                and (gallery.music.mute_share or gallery.music.is_restricted)
            )
        ):
            return gallery, None

        if not (detail := await self._fetch_work_detail(work_id)):
            return gallery, None

        videos = {
            entry.uri: entry.video
            for entry in detail.images or ()
            if entry.uri and entry.clip_urls
        }
        music = gallery.music
        if not gallery.music_urls and not (
            music and (music.mute_share or music.is_restricted)
        ):
            music = detail.music or music
        gallery = msgspec.structs.replace(
            gallery,
            images=[
                msgspec.structs.replace(image, video=videos[image.uri])
                if not image.clip_urls and image.uri in videos
                else image
                for image in gallery.images
            ],
            music=music,
            image_album_music_info=gallery.image_album_music_info
            or detail.image_album_music_info,
        )
        return gallery, detail

    def _build_gallery(
        self, gallery: VideoData, headers: dict[str, str]
    ) -> GalleryContent | None:
        """Build the ordered gallery and its optional soundtrack and video.

        Args:
            gallery: Gallery entries and music from the page or slides API.
            headers: Headers to use for media downloads.

        Returns:
            The gallery, or None when it has no usable items.
        """
        items: list[ImageContent | LivePhotoContent] = []
        audio = None
        music_start = 0.0
        if music_urls := gallery.music_urls:
            audio = self.downloader.download(
                music_urls[0],
                default_suffix=".mp3",
                headers=self._build_media_headers("https://www.douyin.com/"),
                backup_urls=music_urls[1:],
            )
            if (
                (info := gallery.image_album_music_info)
                and isfinite(info.begin_time)
                and info.begin_time > 0
            ):
                music_start = info.begin_time / 1000
        for image in gallery.images or ():
            preview = None
            if image.url_list:
                width, height = image.width, image.height
                primary, *mirrors = dict.fromkeys(image.url_list)
                preview = ImageContent(
                    self.downloader.download(
                        primary,
                        default_suffix=".jpg",
                        headers=headers,
                        backup_urls=tuple(mirrors),
                    ),
                    dimensions=(width, height)
                    if width and height and min(width, height) > 0
                    else None,
                    alt=image.alt or "",
                )
            if image.video and (urls := image.clip_urls):
                duration_ms = max(0, image.video.duration)
                clip = live_photo(
                    self.downloader,
                    urls[0],
                    preview,
                    headers=headers,
                    backup_urls=urls[1:],
                    duration=duration_ms / 1000,
                )
                items.append(clip)
            elif preview is not None:
                items.append(preview)

        if not items:
            return None
        return GalleryContent(
            tuple(items),
            background_audio=audio,
            background_start=music_start,
        )
