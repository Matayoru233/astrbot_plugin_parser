import re
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

import msgspec
from aiohttp import ClientError, ClientTimeout

from astrbot.api import logger

from ...config import PluginConfig
from ...constants import ANDROID_HEADER, COMMON_HEADER, IOS_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ContentUnavailableError, LoginRequiredError
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    Content,
    ImageContent,
    LivePhotoContent,
    SearchResult,
    SendGroup,
    VideoContent,
)
from ...utils.comments import comment_media_url, parse_comment_count
from ...utils.cookie import CookieJar
from ...utils.live_photo import combine_live_photos, live_photo
from ...utils.url import is_trusted_https_url
from ...utils.webpage import fetch_public_page, read_page_body
from ..base import BaseParser, ParseException, Platform, handle
from .live import find_live_room
from .login import DouyinLoginProvider
from .mobile import DouyinMobileClient, parse_share_author_uid
from .search import DouyinSearchClient
from .video import RouterData, StoryFilteredError, VideoData, WorkDetail

if TYPE_CHECKING:
    from ...models import ParseResult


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
    PLAY_RATIOS: ClassVar[tuple[str, ...]] = ("1080p", "720p", "540p", "360p")
    TTWID_REGISTER_URL: ClassVar[str] = (
        "https://ttwid.bytedance.com/ttwid/union/register/"
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.ios_headers = IOS_HEADER.copy()
        self.android_headers = ANDROID_HEADER.copy()
        self.mycfg = config.parser.douyin
        self.cookiejar = CookieJar(config, self.mycfg, domain="douyin.com")
        login = QRLogin(config, DouyinLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.search_client = DouyinSearchClient(
            lambda: self.session,
            self.cookiejar,
            retry_times=config.network.download_retry_times,
        )
        self.mobile_client = DouyinMobileClient(
            lambda: self.session,
            self.cookiejar,
            device_path=config.cookie_dir / "douyin_mobile_device.json",
        )
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search Douyin videos and return normalized parser results.

        Args:
            keyword: Text to search for.
            page: One-based result page.
            count: Maximum number of results.

        Returns:
            Search results that can be parsed by their video URLs.
        """
        return await self.search_client.search_videos(keyword, page=page, count=count)

    def search_thumbnail(self, result: SearchResult) -> ImageContent | None:
        if not result.thumbnail:
            return None
        headers = self._sync_headers_for_url(result.thumbnail)
        headers["Referer"] = "https://www.douyin.com/"
        return ImageContent(
            self.downloader.download(
                result.thumbnail,
                default_suffix=".jpg",
                headers=headers,
                backup_urls=result.thumbnail_fallbacks,
            )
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
    async def _parse_live(self, searched: re.Match[str]) -> "ParseResult":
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
        status = {"0": "未开播", "2": "直播中", "4": "已结束"}.get(
            str(room.get("status")), "未知"
        )
        stats = room.get("room_view_stats")
        viewers = stats.get("display_value") if isinstance(stats, dict) else None
        viewers = viewers or room.get("userCount") or room.get("user_count_str")
        return self.result(
            url=url,
            title=str(room.get("title") or "抖音直播间"),
            author=Author(str(nickname)) if nickname else None,
            text=f"直播状态 {status}" + (f"\n观看人数 {viewers}" if viewers else ""),
            contents=[
                ImageContent(self.downloader.download(image, default_suffix=".jpg"))
            ]
            if image
            else [],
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
    ) -> "ParseResult":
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

    async def parse_story(self, author_uid: str, work_id: str) -> "ParseResult":
        """Parse a 25-hour story through Douyin's signed mobile story API.

        Args:
            author_uid: Author uid carried by the short-link redirect.
            work_id: Story work id to look up among the author's active stories.

        Returns:
            A result built from the mobile story item.
        """
        video_data = await self.mobile_client.find_story(author_uid, work_id)
        if video_data is None:
            raise ParseException("未在该用户的限时日常列表中找到该作品（可能已过期）")
        return self._story_result(video_data)

    def _story_result(self, video_data: VideoData) -> "ParseResult":
        media_headers = self._build_media_headers("https://www.douyin.com/")
        contents: list[Content] = []
        send_groups: list[SendGroup] = []
        if video_data.images:
            contents, send_groups = self._build_gallery(video_data, media_headers)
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
                    duration=video_data.video.duration,
                )
            )
        avatar_url = video_data.author.avatar_url
        author = Author(
            video_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=media_headers
            )
            if avatar_url
            else None,
        )
        return self.result(
            title=video_data.desc,
            author=author,
            contents=contents,
            send_groups=send_groups,
            timestamp=video_data.create_time,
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
    ) -> "ParseResult":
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

    async def parse_video(self, url: str, *, work_id: str | None = None):
        """Parse a share page and look up clips omitted from its photo gallery."""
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
        send_groups: list[SendGroup] = []

        if video_data.images:
            gallery = await self._gallery_with_clips(
                work_id or video_data.aweme_id, video_data
            )
            contents, send_groups = self._build_gallery(gallery, self.ios_headers)

        # 添加视频内容
        if not contents and video_data.video:
            cover_url = video_data.cover_url
            duration = video_data.video.duration if video_data.video else 0
            logger.debug(f"[抖音] 检测到视频内容，时长: {duration}秒")
            video_headers = self._build_media_headers(url)
            video_url = None
            size = 0
            if play_token := video_data.play_token:
                try:
                    probed = await self.probe_video_url(play_token, url)
                    video_url = probed.url
                    video_headers = probed.headers
                    size = probed.size
                    logger.debug(
                        f"[抖音] play 端点探测成功，文件大小: {probed.size} 字节"
                    )
                except ParseException as e:
                    logger.warning(f"[抖音] play 端点探测失败，回退 play_addr: {e}")
            video_url = video_url or video_data.video_url
            if video_url:
                contents.append(
                    VideoContent(
                        self.downloader.download(
                            video_url, default_suffix=".mp4", headers=video_headers
                        ),
                        cover=self.downloader.download(
                            cover_url, default_suffix=".jpg", headers=video_headers
                        )
                        if cover_url
                        else None,
                        duration=duration,
                        size=size,
                    )
                )

        # 构建作者
        avatar_url = video_data.author.avatar_url
        author = Author(
            video_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=self.ios_headers
            )
            if avatar_url
            else None,
        )

        comments, comment_count = await self._fetch_comments(
            work_id or video_data.aweme_id, is_note="/note/" in urlparse(url).path
        )
        return self.result(
            title=video_data.desc,
            author=author,
            contents=contents,
            send_groups=send_groups,
            timestamp=video_data.create_time,
            comments=comments,
            comment_count=comment_count,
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
        contents, send_groups = self._build_gallery(
            await self._gallery_with_clips(video_id, slides_data),
            self.android_headers,
        )

        avatar_url = slides_data.author.avatar_url
        author = Author(
            slides_data.author.nickname,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=self.android_headers
            )
            if avatar_url
            else None,
        )

        comments, comment_count = await self._fetch_comments(video_id, is_note=True)
        return self.result(
            title=slides_data.desc,
            author=author,
            contents=contents,
            send_groups=send_groups,
            timestamp=slides_data.create_time,
            comments=comments,
            comment_count=comment_count,
        )

    async def _fetch_comments(
        self, work_id: str | None, *, is_note: bool
    ) -> tuple[list[Comment], int | None]:
        limit = self.cfg.rules.max_comments or 0
        if limit <= 0 or not work_id or not work_id.isdecimal():
            return [], None
        kind = "note" if is_note else "video"
        referer = f"https://www.douyin.com/{kind}/{work_id}"
        payload = await self.search_client.fetch_comments(
            work_id, referer=referer, count=limit
        )
        rows = payload.get("comments")
        if payload.get("status_code", 0) != 0 or not isinstance(rows, list):
            logger.debug("Douyin did not return comment data for work %s", work_id)
            return [], None
        media_domains = (
            "douyinpic.com",
            "byteimg.com",
            "douyincdn.com",
            "pstatp.com",
            "douyin.com",
        )
        media_headers = self._build_media_headers(referer)
        comments = []
        for row in rows[:limit]:
            match row:
                case {"text": str(text), "user": dict(user)}:
                    pass
                case _:
                    continue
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
            text = text.replace("[图片表情]", "").strip()
            if not text and not pictures:
                continue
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
            comments.append(
                Comment(
                    author=str(user.get("nickname") or ""),
                    text=text,
                    pictures=tuple(pictures),
                    avatar=self.downloader.download(
                        avatar, default_suffix=".jpg", headers=media_headers
                    )
                    if avatar
                    else None,
                    timestamp=parse_comment_count(row.get("create_time")),
                    like_count=parse_comment_count(row.get("digg_count")),
                    reply_count=parse_comment_count(row.get("reply_comment_total")),
                    location=str(row.get("ip_label") or ""),
                )
            )
        return comments, parse_comment_count(payload.get("total"))

    async def _gallery_with_clips(
        self, work_id: str | None, gallery: VideoData
    ) -> VideoData:
        """Fill in gallery clips and music omitted by the share response."""
        if not work_id or not gallery.images:
            return gallery
        if any(image.clip_urls for image in gallery.images) and (
            gallery.music_urls
            or (
                gallery.music
                and (gallery.music.mute_share or gallery.music.is_restricted)
            )
        ):
            return gallery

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
                    return gallery
                detail = msgspec.json.decode(
                    await read_page_body(response), type=WorkDetail
                ).aweme_detail
        except (ClientError, TimeoutError, msgspec.DecodeError, ParseException):
            return gallery

        if not detail or detail.aweme_id != work_id:
            return gallery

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
        return msgspec.structs.replace(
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

    def _build_gallery(
        self, gallery: VideoData, headers: dict[str, str]
    ) -> tuple[list[Content], list[SendGroup]]:
        """Build gallery items in page order and retain their chat attachments.

        Args:
            gallery: Gallery entries and music from the page or slides API.
            headers: Headers to use for media downloads.

        Returns:
            The ordered gallery and its optional chat send group.
        """
        contents: list[Content] = []
        stills: list[ImageContent] = []
        clips: list[LivePhotoContent] = []
        clip_urls: list[tuple[str, ...]] = []
        images = gallery.images or []
        audio = None
        music_offset_ms = 0.0
        if (music_urls := gallery.music_urls) and any(
            image.clip_urls for image in images
        ):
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
                music_offset_ms = info.begin_time
        music_start = music_offset_ms / 1000
        for image in images:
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
                clip = live_photo(
                    self.downloader,
                    urls[0],
                    preview,
                    headers=headers,
                    backup_urls=urls[1:],
                    background_audio=audio,
                    background_start=music_offset_ms / 1000,
                )
                music_offset_ms += max(0, image.video.duration)
                clip_urls.append(urls)
                clips.append(clip)
                contents.append(clip)
            elif preview is not None:
                stills.append(preview)
                contents.append(preview)

        groups = [SendGroup(contents=[*stills, *clips])] if clips else []
        if audio is not None and len(clips) > 1:
            groups[0].combined_video = combine_live_photos(
                [
                    self.downloader.download(
                        urls[0],
                        default_suffix=".mp4",
                        headers=headers,
                        backup_urls=urls[1:],
                    )
                    for urls in clip_urls
                ],
                cache_dir=self.cfg.temp_dir,
                cover=next(
                    (clip.preview for clip in clips if clip.preview is not None), None
                ),
                background_audio=audio,
                background_start=music_start,
            )
        return contents, groups
