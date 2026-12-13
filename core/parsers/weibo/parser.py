from asyncio import gather
from contextlib import suppress
from email.utils import parsedate_to_datetime
from html import unescape
from re import Match, sub
from time import time
from typing import Any, ClassVar

import msgspec
from aiohttp import ClientError
from bs4 import BeautifulSoup, Tag
from msgspec import Struct

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ContentUnavailableError
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    Content,
    GraphicsContent,
    ImageContent,
    ParseResult,
    VideoContent,
)
from ...utils.comments import comment_media_url, fetch_comment_json, parse_comment_count
from ...utils.cookie import CookieJar
from ...utils.live_photo import live_photo
from ...utils.url import is_trusted_https_url
from ...utils.webpage import read_page_body
from ..base import BaseParser, ParseException, Platform, handle
from .login import WeiboLoginProvider

WEB_BASE_URL = "https://weibo.com"


class WeiBoParser(BaseParser):
    """微博解析器"""

    platform: ClassVar[Platform] = Platform(name="weibo", display_name="微博")
    MOBILE_BASE_URL: ClassVar[str] = "https://m.weibo.cn"
    VIDEO_BASE_URL: ClassVar[str] = "https://h5.video.weibo.com"
    LIVE_MEDIA_DOMAINS = ("sinaimg.cn", "weibo.com", "weibocdn.com")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.weibo
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.9"
                ),
                "referer": f"{WEB_BASE_URL}/",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="weibo.com")
        login = QRLogin(config, WeiboLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    # https://weibo.com/tv/show/1034:5007449447661594?mid=5007452630158934
    @handle("weibo.com/tv", r"weibo\.com/tv/show/\d{4}:\d+\?mid=(?P<mid>\d+)")
    async def _parse_weibo_tv(self, searched: Match[str]):
        mid = str(searched.group("mid"))
        weibo_id = self._mid2id(mid)
        return await self.parse_weibo_id(weibo_id)

    # https://video.weibo.com/show?fid=1034:5145615399845897
    @handle("video.weibo", r"video\.weibo\.com/show\?fid=(?P<fid>\d+:\d+)")
    async def _parse_video_weibo(self, searched: Match[str]):
        fid = str(searched.group("fid"))
        return await self.parse_fid(fid)

    # https://m.weibo.cn/status/5234367615996775
    # https://m.weibo.cn/detail/4976424138313924
    # https://m.weibo.cn/{uid}\d+/{wid}[0-9a-zA-Z]+/qq
    @handle("m.weibo.cn", r"weibo\.cn/(?:status|detail|\d+)/(?P<wid>[0-9a-zA-Z]+)")
    # https://weibo.com/7207262816/P5kWdcfDe
    @handle("weibo.com", r"weibo\.com/\d+/(?P<wid>[0-9a-zA-Z]+)")
    async def _parse_m_weibo_cn(self, searched: Match[str]):
        wid = str(searched.group("wid"))
        return await self.parse_weibo_id(wid)

    # https://mapp.api.weibo.cn/fx/233911ddcc6bffea835a55e725fb0ebc.html
    @handle("mapp.api.weibo", r"mapp\.api\.weibo\.cn/fx/[A-Za-z\d]+\.html")
    async def _parse_mapp_api_weibo(self, searched: Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, headers=self.headers)

    # https://weibo.com/ttarticle/p/show?id=2309404962180771742222
    # https://weibo.com/ttarticle/x/m/show#/id=2309404962180771742222
    @handle("weibo.com/ttarticle", r"id=(?P<id>\d+)")
    # https://card.weibo.com/article/m/show/id/2309404962180771742222
    @handle("weibo.com/article", r"/id/(?P<id>\d+)")
    async def _parse_article(self, searched: Match[str]):
        _id = searched.group("id")
        return await self.parse_article(_id)

    async def parse_article(self, _id: str) -> ParseResult:
        """Fetch a Weibo article and preserve the order of text and images.

        Args:
            _id: Weibo article ID extracted from the share URL.

        Returns:
            The article metadata and its ordered contents.

        Raises:
            ClientError: The article endpoint returns an HTTP error.
            ContentUnavailableError: Weibo rejects the article ID.
            ParseException: The article endpoint does not return content.
        """

        class UserInfo(Struct):
            screen_name: str
            profile_image_url: str

        class Data(Struct):
            url: str
            title: str
            content: str
            userinfo: UserInfo
            create_at_unix: int

        class Detail(Struct):
            code: int | str
            msg: str
            data: Any = None

        url = "https://card.weibo.com/article/m/aj/detail"
        headers = self.headers.copy()
        if cookie := self.cookiejar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        async with self.session.get(
            url=url,
            params={"id": _id},
            headers=headers,
            allow_redirects=not cookie,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"article API {resp.status} {resp.reason}")
            detail = msgspec.json.decode(await resp.read(), type=Detail)

        if str(detail.code) == "100002":
            raise ContentUnavailableError("微博文章不存在或无法访问")
        if detail.msg != "success" or detail.data is None:
            raise ParseException("微博文章接口未返回正文")

        data = msgspec.convert(detail.data, Data)

        soup = BeautifulSoup(data.content, "html.parser")
        contents: list[Content] = []
        text_buffer: list[str] = []

        for element in soup.find_all(["p", "img"]):
            if not isinstance(element, Tag):
                continue

            if element.name == "p":
                text = element.get_text(strip=True)
                # 去除零宽空格
                text = text.replace("\u200b", "")
                if text:
                    text_buffer.append(text)
            elif element.name == "img":
                src = element.get("src")
                if isinstance(src, str):
                    text = "\n\n".join(text_buffer)
                    alt = element.get("alt")
                    contents.append(
                        GraphicsContent(
                            self.downloader.download(src, default_suffix=".jpg"),
                            text=text,
                            alt=alt if isinstance(alt, str) else "",
                        )
                    )
                    text_buffer.clear()

        author = Author(
            data.userinfo.screen_name,
            avatar=self.downloader.download(
                data.userinfo.profile_image_url, default_suffix=".jpg"
            )
            if data.userinfo.profile_image_url
            else None,
        )

        end_text = "\n\n".join(text_buffer)

        result = self.result(
            url=data.url,
            title=data.title or "",
            author=author,
            timestamp=data.create_at_unix,
            text=end_text,
            contents=contents,
        )
        await self._add_comments(
            result, "https://card.weibo.com/article/m/aj/comment", {"id": _id}
        )
        return result

    async def parse_fid(self, fid: str):
        """
        解析带 fid 的微博视频
        """

        req_url = f"{self.VIDEO_BASE_URL}/api/component?page=/show/{fid}"
        headers = {
            "Referer": f"{self.VIDEO_BASE_URL}/show/{fid}",
            "Content-Type": "application/x-www-form-urlencoded",
            **self.headers,
        }
        if cookie := self.cookiejar.get_cookie_header_for_url(req_url):
            headers["Cookie"] = cookie
        post_content = 'data={"Component_Play_Playinfo":{"oid":"' + fid + '"}}'

        async with self.session.post(
            req_url,
            data=post_content,
            headers=headers,
            allow_redirects=not cookie,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"video API {resp.status} {resp.reason}")
            json_data = await resp.json()

        data = json_data.get("data", {}).get("Component_Play_Playinfo", {})
        if not data:
            raise ParseException("Component_Play_Playinfo 数据为空")
        # 提取作者
        user = data.get("reward", {}).get("user", {})
        author_name, avatar, description = (
            user.get("name", "未知"),
            user.get("profile_image_url"),
            user.get("description"),
        )
        author = Author(
            author_name,
            avatar=self.downloader.download(avatar, default_suffix=".jpg")
            if avatar
            else None,
            description=description or "",
        )

        # 提取标题和文本
        title, text = data.get("title") or "", data.get("text") or ""
        if text:
            text = sub(r"<[^>]*>", "", text)
            text = text.replace("\n\n", "").strip()

        # 获取封面
        cover_url = data.get("cover_image")
        if cover_url:
            cover_url = "https:" + cover_url

        # 获取视频下载链接
        contents = []
        video_url_dict = data.get("urls")
        if video_url_dict and isinstance(video_url_dict, dict):
            # stream_url码率最低，urls中第一条码率最高
            first_mp4_url: str = next(iter(video_url_dict.values()))
            video_url = "https:" + first_mp4_url
        else:
            video_url = data.get("stream_url")

        if video_url:
            contents.append(
                VideoContent(
                    self.downloader.download(video_url, default_suffix=".mp4"),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                    title=title,
                )
            )

        # 时间戳
        timestamp = data.get("real_date")

        result = self.result(
            title=title,
            text=text,
            author=author,
            contents=contents,
            timestamp=timestamp,
        )
        result.comment_count = parse_comment_count(data.get("comments_count"))
        if mid := parse_comment_count(fid.rsplit(":", 1)[-1]):
            await self._add_comments(
                result,
                f"{WEB_BASE_URL}/ajax/statuses/buildComments",
                {
                    "id": str(mid),
                    "count": "20",
                    "expand_text": "1",
                    "is_show_bulletin": "2",
                },
            )
        return result

    async def parse_weibo_id(self, weibo_id: str):
        """Fetch a post from Weibo's mobile status API.

        Args:
            weibo_id: Post identifier accepted by the mobile API.

        Returns:
            The parsed content and media.
        """
        headers = {
            "accept": "application/json, text/plain, */*",
            "referer": f"{self.MOBILE_BASE_URL}/detail/{weibo_id}",
            "origin": self.MOBILE_BASE_URL,
            "x-requested-with": "XMLHttpRequest",
            "mweibo-pwa": "1",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
            **self.headers,
        }

        # 加时间戳参数，减少被缓存/规则命中的概率
        ts = int(time() * 1000)
        url = f"{self.MOBILE_BASE_URL}/statuses/show?id={weibo_id}&_={ts}"

        cookie = self.cookiejar.get_cookie_header_for_url(url)
        if not cookie and "\t" not in self.cfg.get_cookies(self.platform.name):
            # The mobile API accepts the flat Weibo SSO cookie on its own host.
            cookie = self.cookiejar.get_cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        async with self.session.get(
            url=url,
            headers=headers,
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                if resp.status in (403, 418):
                    raise ParseException(
                        f"被风控拦截（{resp.status}），可尝试更换 UA/Referer 或稍后重试"
                    )
                raise ParseException(f"获取数据失败 {resp.status} {resp.reason}")

            ctype = resp.headers.get("content-type", "")
            if "application/json" not in ctype:
                raise ParseException(
                    f"获取数据失败 content-type is not application/json (got: {ctype})"
                )

            # 用 bytes 更稳，避免编码歧义；必须在响应上下文关闭前读取。
            body = await resp.read()

        weibo_data = msgspec.json.decode(body, type=WeiboResponse).data
        pending_text = []
        status = weibo_data
        while status is not None:
            if status.isLongText:
                pending_text.append(self._extend_status_text(status, headers))
            status = status.retweeted_status

        needs_details = weibo_data.needs_photo_details or (
            weibo_data.retweeted_status
            and weibo_data.retweeted_status.needs_photo_details
        )
        if needs_details:
            details, *_ = await gather(
                self._fetch_status_details(weibo_data.bid), *pending_text
            )
        else:
            details = None
            await gather(*pending_text)
        result = self._with_chat_text(self.build_weibo_data(weibo_data, details))
        result.comment_count = parse_comment_count(weibo_data.comments_count)
        if mid := parse_comment_count(weibo_data.id or weibo_id):
            await self._add_comments(
                result, f"{self.MOBILE_BASE_URL}/comments/hotflow", {"mid": str(mid)}
            )
        return result

    async def _add_comments(
        self, result: ParseResult, endpoint: str, params: dict[str, str]
    ) -> None:
        limit = self.cfg.rules.max_comments or 0
        if limit <= 0:
            return
        headers = {**self.headers, "accept": "application/json"}
        if endpoint == f"{self.MOBILE_BASE_URL}/comments/hotflow":
            headers["referer"] = f"{self.MOBILE_BASE_URL}/detail/{params['mid']}"
        if cookie := self.cookiejar.get_cookie_header_for_url(endpoint):
            headers["Cookie"] = cookie
        payload = await fetch_comment_json(
            self.session, endpoint, params=params, headers=headers
        )
        data = payload.get("data")
        if isinstance(data, dict):
            total = parse_comment_count(data.get("total_number", data.get("total")))
            if total is not None:
                result.comment_count = total
            data = data.get("data", data.get("comments"))
        if isinstance(data, list):
            result.comments = [
                comment
                for row in data[:limit]
                if (comment := self._read_comment(row, include_replies=True))
                is not None
            ]

    def _read_comment(
        self, row: object, *, include_replies: bool = False
    ) -> Comment | None:
        if not isinstance(row, dict):
            return None
        html = row.get("text_raw") or row.get("text")
        if not isinstance(html, str):
            return None
        user = row.get("user", row.get("user_info"))
        user = user if isinstance(user, dict) else {}
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.select("script, style, template"):
            tag.decompose()
        for image in soup.find_all("img"):
            image.replace_with(str(image.get("alt") or ""))
        for line_break in soup.find_all("br"):
            line_break.replace_with("\n")
        message = soup.get_text().strip()
        pictures = []
        if isinstance(photos := row.get("pic_infos"), dict):
            for photo in photos.values():
                match photo:
                    case {"original": {"url": str(source)}} if url := comment_media_url(
                        source, self.LIVE_MEDIA_DOMAINS
                    ):
                        pictures.append(
                            self.downloader.download(url, default_suffix=".jpg")
                        )
        if not message and not pictures:
            return None
        avatar = comment_media_url(
            user.get("profile_image_url"), self.LIVE_MEDIA_DOMAINS
        )
        timestamp = parse_comment_count(row.get("created_at_unix"))
        if timestamp is None and isinstance(created := row.get("created_at"), str):
            with suppress(ValueError, TypeError, OSError, OverflowError):
                timestamp = int(parsedate_to_datetime(created).timestamp())
        replies = row.get("comments")
        return Comment(
            author=str(user.get("screen_name") or ""),
            text=message,
            avatar=self.downloader.download(avatar, default_suffix=".jpg")
            if avatar
            else None,
            pictures=tuple(pictures),
            timestamp=timestamp,
            like_count=parse_comment_count(
                row.get("like_count", row.get("like_counts"))
            ),
            reply_count=parse_comment_count(row.get("total_number")),
            replies=tuple(
                comment
                for child in replies[:5]
                if (comment := self._read_comment(child)) is not None
            )
            if include_replies and isinstance(replies, list)
            else (),
        )

    async def _extend_status_text(
        self, data: "WeiboData", headers: dict[str, str]
    ) -> None:
        url = f"{self.MOBILE_BASE_URL}/statuses/extend"
        try:
            async with self.session.get(
                url,
                params={"id": data.id or data.bid},
                headers={
                    **headers,
                    "referer": f"{self.MOBILE_BASE_URL}/detail/{data.bid}",
                },
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    return
                payload = msgspec.json.decode(await read_page_body(resp))
        except (ClientError, TimeoutError, msgspec.DecodeError, ParseException):
            return
        match payload:
            case {"ok": 1, "data": {"longTextContent": str(text)}} if text.strip():
                data.text = text

    async def _fetch_status_details(self, bid: str) -> "WeiboStatusDetails | None":
        """Fetch optional desktop metadata for photos and mixed media."""
        url = f"{WEB_BASE_URL}/ajax/statuses/show"
        headers = {
            **self.headers,
            "accept": "application/json",
            "x-requested-with": "XMLHttpRequest",
        }
        if cookie := self.cookiejar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        try:
            async with self.session.get(
                url, params={"id": bid}, headers=headers, allow_redirects=False
            ) as resp:
                if resp.status != 200:
                    return None
                details = msgspec.json.decode(
                    await read_page_body(resp), type=WeiboStatusDetails
                )
        except (ClientError, TimeoutError, msgspec.DecodeError, ParseException):
            return None
        return details if details.mblogid == bid else None

    def build_weibo_data(
        self, data: "WeiboData", details: "WeiboStatusDetails | None" = None
    ) -> ParseResult:
        """Build a status with its media in the published order.

        Args:
            data: Mobile status response.
            details: Optional photo metadata for the same status.

        Returns:
            The status, with any embedded repost.
        """
        contents: list[Content] = []
        photo_details = (details.pic_infos if details else None) or data.pic_infos or {}
        mixed = (details.mix_media_info if details else None) or data.mix_media_info
        for item in mixed.items if mixed else ():
            if item.type not in {"pic", "video"}:
                continue
            try:
                media = msgspec.convert(
                    item.data, Pic if item.type == "pic" else PageInfo
                )
            except msgspec.ValidationError:
                continue
            content = (
                self._photo_content(media, photo_details)
                if isinstance(media, Pic)
                else self._video_content(media)
            )
            if content is not None:
                contents.append(content)

        if not contents:
            photos = data.pics or [
                photo_details[pid]
                for pid in (data.pic_ids or photo_details)
                if pid in photo_details
            ]
            if (
                (page := data.page_info) is not None
                and not any(photo.type == "video" for photo in photos)
                and (video := self._video_content(page)) is not None
            ):
                if data.mix_media_ids and page.url_ori in data.mix_media_ids:
                    photos_by_id = {
                        photo_id: photo
                        for photo in photos
                        if (photo_id := photo.pid or photo.pic_id)
                    }
                    for media_id in data.mix_media_ids:
                        if media_id == page.url_ori:
                            contents.append(video)
                        elif (photo := photos_by_id.pop(media_id, None)) and (
                            content := self._photo_content(photo, photo_details)
                        ) is not None:
                            contents.append(content)
                    photos = [
                        photo
                        for photo in photos
                        if not (photo_id := photo.pid or photo.pic_id)
                        or photo_id in photos_by_id
                    ]
                else:
                    contents.append(video)
            for photo in photos:
                if (content := self._photo_content(photo, photo_details)) is not None:
                    contents.append(content)

        # 构建作者
        author = Author(
            data.display_name,
            avatar=self.downloader.download(
                data.user.profile_image_url, default_suffix=".jpg"
            )
            if data.user.profile_image_url
            else None,
        )
        repost = None
        if data.retweeted_status:
            original = details.retweeted_status if details else None
            repost = self.build_weibo_data(
                data.retweeted_status,
                original
                if original and original.mblogid == data.retweeted_status.bid
                else None,
            )

        return self.result(
            title=data.title or "",
            text=data.text_content,
            author=author,
            contents=contents,
            timestamp=data.timestamp,
            url=data.url,
            repost=repost,
        )

    def _photo_content(self, photo: "Pic", details: dict[str, "Pic"]) -> Content | None:
        metadata = details.get(photo.pid or photo.pic_id or "", photo)
        still_url = photo.still_url or metadata.still_url
        preview = (
            ImageContent(self.downloader.download(still_url, default_suffix=".jpg"))
            if still_url
            else None
        )
        if (
            photo.type == "video"
            and (video := photo.videoSrc or photo.video)
            and is_trusted_https_url(video, self.LIVE_MEDIA_DOMAINS)
        ):
            return VideoContent(
                self.downloader.download(video, default_suffix=".mp4"),
                cover=preview,
                format="mp4",
            )
        clip_url = metadata.live_url or photo.live_url
        if clip_url and is_trusted_https_url(clip_url, self.LIVE_MEDIA_DOMAINS):
            return live_photo(self.downloader, clip_url, preview)
        return preview

    def _video_content(self, page: "PageInfo") -> VideoContent | None:
        video_url = page.video_url
        if not video_url:
            return None
        cover_url = (
            page.page_pic.url if isinstance(page.page_pic, PagePic) else page.page_pic
        )
        return VideoContent(
            self.downloader.download(video_url, default_suffix=".mp4"),
            cover=self.downloader.download(cover_url, default_suffix=".jpg")
            if cover_url
            else None,
            title=page.title or page.page_title or "",
            format="mp4",
        )

    def _base62_encode(self, number: int) -> str:
        """将数字转换为 base62 编码"""
        alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        if number == 0:
            return "0"

        result = ""
        while number > 0:
            result = alphabet[number % 62] + result
            number //= 62

        return result

    def _mid2id(self, mid: str) -> str:
        """将微博 mid 转换为 id"""
        from math import ceil

        mid = str(mid)[::-1]  # 反转输入字符串
        size = ceil(len(mid) / 7)  # 计算每个块的大小
        result = []

        for i in range(size):
            # 对每个块进行处理并反转
            s = mid[i * 7 : (i + 1) * 7][::-1]
            # 将字符串转为整数后进行 base62 编码
            s = self._base62_encode(int(s))
            # 如果不是最后一个块并且长度不足4位，进行左侧补零操作
            if i < size - 1 and len(s) < 4:
                s = "0" * (4 - len(s)) + s
            result.append(s)

        result.reverse()  # 反转结果数组
        return "".join(result)  # 将结果数组连接成字符串


class LargeInPic(Struct):
    url: str


class Pic(Struct):
    url: str = ""
    large: LargeInPic | None = None
    original: LargeInPic | None = None
    pid: str | None = None
    pic_id: str | None = None
    type: str | None = None
    video: str | None = None
    videoSrc: str | None = None

    @property
    def still_url(self) -> str:
        """Prefer the original or large still when available."""
        return (
            (self.original or self.large).url
            if self.original or self.large
            else self.url
        )

    @property
    def live_url(self) -> str | None:
        """Return a live photo clip, excluding ordinary animated images."""
        return (self.video or self.videoSrc) if self.type == "livephoto" else None


class MixMediaItem(Struct):
    type: str
    data: Any = None


class MixMediaInfo(Struct):
    items: list[MixMediaItem]


class WeiboStatusDetails(Struct):
    mblogid: str = ""
    pic_infos: dict[str, Pic] | None = None
    mix_media_info: MixMediaInfo | None = None
    retweeted_status: "WeiboStatusDetails | None" = None


class Urls(Struct):
    mp4_720p_mp4: str | None = None
    mp4_hd_mp4: str | None = None
    mp4_ld_mp4: str | None = None

    def get_video_url(self) -> str | None:
        return self.mp4_720p_mp4 or self.mp4_hd_mp4 or self.mp4_ld_mp4 or None


class PagePic(Struct):
    url: str


class VideoInfo(Struct):
    stream_url_hd: str | None = None
    stream_url: str | None = None


class PageInfo(Struct):
    title: str | None = None
    page_title: str | None = None
    urls: Urls | None = None
    page_pic: PagePic | str | None = None
    url_ori: str | None = None
    media_info: VideoInfo | None = None

    @property
    def video_url(self) -> str | None:
        """Return the preferred downloadable video rendition."""
        if self.urls and (url := self.urls.get_video_url()):
            return url
        if self.media_info:
            return self.media_info.stream_url_hd or self.media_info.stream_url
        return None


class User(Struct):
    id: int
    screen_name: str
    """用户昵称"""
    profile_image_url: str
    """头像"""


class WeiboData(Struct):
    user: User
    text: str
    # source: str  # 如 微博网页版
    # region_name: str | None = None

    bid: str
    created_at: str
    """发布时间 格式: `Thu Oct 02 14:39:33 +0800 2025`"""

    status_title: str | None = None
    id: str | int | None = None
    comments_count: int | str | None = None
    isLongText: bool = False
    pics: list[Pic] | None = None
    pic_infos: dict[str, Pic] | None = None
    pic_ids: list[str] | None = None
    page_info: PageInfo | None = None
    mix_media_info: MixMediaInfo | None = None
    mix_media_ids: list[str] | None = None
    retweeted_status: "WeiboData | None" = None  # 转发微博

    @property
    def title(self) -> str | None:
        return (
            (self.page_info.title or self.page_info.page_title)
            if self.page_info
            else None
        )

    @property
    def display_name(self) -> str:
        return self.user.screen_name

    @property
    def text_content(self) -> str:
        text = sub(r"<br\s*/?>", "\n", self.text)
        return unescape(sub(r"<[^>]*>", "", text)).strip()

    @property
    def needs_photo_details(self) -> bool:
        """Check whether the mobile response left photo types unspecified."""
        return (
            not self.mix_media_info
            and not self.pic_infos
            and any(
                (photo.pid or photo.pic_id)
                and (
                    photo.type is None
                    or (photo.type == "livephoto" and not photo.live_url)
                )
                for photo in self.pics or ()
            )
        )

    @property
    def url(self) -> str:
        return f"{WEB_BASE_URL}/{self.user.id}/{self.bid}"

    @property
    def timestamp(self) -> int:
        from time import mktime, strptime

        create_at = strptime(self.created_at, "%a %b %d %H:%M:%S %z %Y")
        return int(mktime(create_at))


class WeiboResponse(Struct):
    ok: int
    data: WeiboData
