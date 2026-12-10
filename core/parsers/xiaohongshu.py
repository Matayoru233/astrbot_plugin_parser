import json
import re
from asyncio import to_thread
from typing import Any, ClassVar
from urllib.parse import urljoin

from curl_cffi import requests as cffi_requests
from msgspec import Struct, convert, field

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER, IOS_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, LoginRequiredError
from ..models import Author, ImageContent, VideoContent
from ..utils.cookie import CookieJar
from .base import BaseParser, ParseException, Platform, handle


_XHS_TOPIC_RE = re.compile(r"#([^\s#]+?)\[话题\]#")

# 小红书的页面请求会被校验 TLS 指纹：aiohttp 的指纹会被 302 到
# /website-login/captcha，而 iOS Safari 的指纹可以直接拿到 SSR 数据。
_PAGE_IMPERSONATE = "safari17_2_ios"
_CHALLENGE_MARKERS = ("/website-login", "website-login/captcha")

# 小红书还会校验 UA：带 `Edg/` 标记的 iOS UA 必被挑战验证码，
# 桌面 UA 只会拿到不含笔记数据的空壳首页，所以统一用纯 Safari UA。
_PAGE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def _clean_xhs_topics(text: str) -> str:
    """小红书正文里的 `#关键词[话题]#` 转为 `#关键词`，去掉 `[话题]#` 尾巴。"""
    return _XHS_TOPIC_RE.sub(r"#\1", text) if text else text


class XiaohongshuParser(BaseParser):
    """小红书解析器"""

    platform: ClassVar[Platform] = Platform(name="xiaohongshu", display_name="小红书")
    BASE_URL: ClassVar[str] = "https://www.xiaohongshu.com"
    VIDEO_CODECS: ClassVar[dict[str, str]] = {"AVC": "h264", "HEV": "h265"}

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.ios_headers = IOS_HEADER.copy()
        self.mycfg = config.parser.xiaohongshu
        codec_list = getattr(self.mycfg, "video_codec_list", None)
        preferred = []
        if isinstance(codec_list, list):
            for codec in codec_list:
                if stream_key := self.VIDEO_CODECS.get(str(codec).strip().upper()):
                    preferred.append(stream_key)
        self.video_codecs = tuple(
            dict.fromkeys([*preferred, "h264", "h265", "av1", "h266"])
        )
        self.cookies = self.mycfg.cookies
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
                )
            }
        )
        self.ios_headers.update(
            {
                "origin": self.BASE_URL,
                "x-requested-with": "XMLHttpRequest",
                "sec-fetch-site": "same-origin",
                "sec-fetch-mode": "cors",
                "sec-fetch-dest": "empty",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="xiaohongshu.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
            self.ios_headers["cookie"] = self.cookiejar.cookies_str
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    def _page_headers(self, headers: dict[str, str] | None) -> dict[str, str]:
        """页面请求只保留 UA 和 Cookie。

        小红书会把「Safari UA + Chrome 风格的 accept / XHR 头」判定为异常客户端并
        挑战验证码，所以这里不沿用平台接口用的那套头，只带最小的导航头。
        """
        source = headers or self.ios_headers
        cookie = source.get("cookie") or source.get("Cookie")
        merged = {"User-Agent": _PAGE_UA}
        if cookie:
            merged["cookie"] = cookie
        return merged

    async def _fetch_page(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ):
        """抓取页面，使用 iOS Safari 的 TLS 指纹。

        小红书的页面请求会校验 TLS 指纹和 UA：aiohttp 会被 302 到验证码页，
        带 `Edg/` 的 UA 也会被挑战，所以这里固定用 curl_cffi + 纯 Safari UA。
        """
        return await to_thread(
            cffi_requests.get,
            url,
            headers=self._page_headers(headers),
            impersonate=_PAGE_IMPERSONATE,
            proxy=self.proxy,
            timeout=self.cfg.network.common_timeout,
            allow_redirects=allow_redirects,
        )

    @staticmethod
    def _check_challenge(url: str, html: str) -> None:
        """被跳到验证码页时抛出可读错误，而不是误报「链接失效」。"""
        if any(marker in (url or "") for marker in _CHALLENGE_MARKERS) or any(
            marker in (html or "")[:4000] for marker in _CHALLENGE_MARKERS
        ):
            raise LoginRequiredError(
                "小红书要求登录验证（触发了验证码），请稍后重试；"
                "若持续出现，请更新小红书 Cookies"
            )

    @handle("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@-]+")
    @handle("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        resp = await self._fetch_page(url, allow_redirects=False)
        self._check_challenge(str(resp.url), resp.text)
        location = resp.headers.get("location") or resp.headers.get("Location")
        target = urljoin(url, location) if location else str(resp.url)
        keyword, matched = self.search_url(target)
        return await self.parse(keyword, matched)

    # https://www.xiaohongshu.com/discovery/item/68e8e3fa00000000030342ec?app_platform=android&ignoreEngage=true&app_version=9.6.0&share_from_user_hidden=true&xsec_source=app_share&type=normal&xsec_token=CBW9rwIV2qhcCD-JsQAOSHd2tTW9jXAtzqlgVXp6c52Sw%3D&author_share=1&xhsshare=QQ&shareRedId=ODs3RUk5ND42NzUyOTgwNjY3OTo8S0tK&apptime=1761372823&share_id=3b61945239ac403db86bea84a4f15124&share_channel=qq
    @handle(
        "xiaohongshu.com",
        r"(explore|discovery/item)/(?P<query>(?P<note_id>[0-9a-zA-Z]+)\?[A-Za-z0-9._%&+=/#@-]+)",
    )
    async def _parse_common(self, searched: re.Match[str]):
        query, note_id = searched.group("query", "note_id")

        try:
            return await self.parse_explore(f"{self.BASE_URL}/explore/{query}", note_id)
        except LoginRequiredError:
            raise
        except Exception as e:
            logger.warning(
                f"parse_explore failed, error: {e}, fallback to parse_discovery"
            )
            return await self.parse_discovery(f"{self.BASE_URL}/discovery/item/{query}")

    async def parse_explore(self, url: str, note_id: str):
        resp = await self._fetch_page(url, headers=self.headers)
        logger.debug(f"url: {resp.url} | status: {resp.status_code}")
        self._check_challenge(str(resp.url), resp.text)

        json_obj = self._extract_initial_state_json(resp.text, str(resp.url))

        # 新版 explore 页面与 discovery 同构，笔记数据直接在顶层 noteData，
        # 不再需要额外请求一次 /discovery/item。
        if json_obj.get("noteData"):
            return self._build_from_discovery_state(json_obj, url)

        note_data = (
            json_obj.get("note", {})
            .get("noteDetailMap", {})
            .get(note_id, {})
            .get("note", {})
        )
        if not note_data:
            raise ParseException("can't find note detail in json_obj")

        class Image(Struct):
            urlDefault: str
            width: int | None = None
            height: int | None = None

        class User(Struct):
            nickname: str
            avatar: str

        class NoteDetail(Struct):
            type: str
            title: str
            desc: str
            user: User
            imageList: list[Image] = field(default_factory=list)
            video: Video | None = None

            @property
            def nickname(self) -> str:
                return self.user.nickname

            @property
            def avatar_url(self) -> str:
                return self.user.avatar

            @property
            def image_urls(self) -> list[str]:
                return [item.urlDefault for item in self.imageList]

        note_detail = convert(note_data, type=NoteDetail)

        contents = []
        # 添加视频内容
        if (
            note_detail.type == "video"
            and (video := note_detail.video)
            and (video_format := video.select_format(self.video_codecs))
            and video_format.masterUrl
        ):
            # 使用第一张图片作为封面
            cover_url = note_detail.image_urls[0] if note_detail.image_urls else None
            contents.append(
                VideoContent(
                    self.downloader.download_video(video_format.masterUrl),
                    cover=self.downloader.download_img(cover_url)
                    if cover_url
                    else None,
                    title=note_detail.title,
                    dimensions=video_format.dimensions,
                    size=max(video_format.size or 0, 0),
                )
            )

        # 添加图片内容
        elif note_detail.imageList:
            contents.extend(
                [
                    ImageContent(
                        self.downloader.download_img(image.urlDefault),
                        dimensions=(image.width, image.height)
                        if image.width
                        and image.height
                        and min(image.width, image.height) > 0
                        else None,
                    )
                    for image in note_detail.imageList
                ]
            )

        # 构建作者
        author = Author(
            note_detail.nickname,
            avatar=self.downloader.download_img(note_detail.avatar_url)
            if note_detail.avatar_url
            else None,
        )

        return self.result(
            title=note_detail.title,
            text=_clean_xhs_topics(note_detail.desc),
            author=author,
            contents=contents,
            url=url,
        )

    async def parse_discovery(self, url: str):
        resp = await self._fetch_page(url, headers=self.ios_headers)
        self._check_challenge(str(resp.url), resp.text)
        json_obj = self._extract_initial_state_json(resp.text, str(resp.url))
        return self._build_from_discovery_state(json_obj, url)

    def _build_from_discovery_state(self, json_obj: dict[str, Any], url: str):
        note_data = json_obj.get("noteData")
        if not note_data:
            raise ParseException("can't find noteData in json_obj")
        preload_data = note_data.get("normalNotePreloadData", {})
        note_data = note_data.get("data", {}).get("noteData", {})
        if not note_data:
            raise ParseException("can't find noteData in noteData.data")

        class Image(Struct):
            url: str
            urlSizeLarge: str | None = None
            width: int | None = None
            height: int | None = None

        class User(Struct):
            nickName: str
            avatar: str

        class NoteData(Struct):
            type: str
            title: str
            desc: str
            user: User
            time: int
            lastUpdateTime: int
            imageList: list[Image] = []  # 有水印
            video: Video | None = None

            @property
            def image_urls(self) -> list[str]:
                return [item.url for item in self.imageList]

        class NormalNotePreloadData(Struct):
            title: str
            desc: str
            imagesList: list[Image] = []  # 无水印, 但只有一只，用于视频封面

            @property
            def image_urls(self) -> list[str]:
                return [item.urlSizeLarge or item.url for item in self.imagesList]

        note_data = convert(note_data, type=NoteData)

        contents = []
        if (
            note_data.type == "video"
            and (video := note_data.video)
            and (video_format := video.select_format(self.video_codecs))
            and video_format.masterUrl
        ):
            if preload_data:
                preload_data = convert(preload_data, type=NormalNotePreloadData)
                img_urls = preload_data.image_urls
            else:
                img_urls = note_data.image_urls
            cover_url = img_urls[0] if img_urls else None
            contents.append(
                VideoContent(
                    self.downloader.download_video(video_format.masterUrl),
                    cover=self.downloader.download_img(cover_url)
                    if cover_url
                    else None,
                    title=note_data.title,
                    dimensions=video_format.dimensions,
                    size=max(video_format.size or 0, 0),
                )
            )
        elif note_data.imageList:
            contents.extend(
                [
                    ImageContent(
                        self.downloader.download_img(image.url),
                        dimensions=(image.width, image.height)
                        if image.width
                        and image.height
                        and min(image.width, image.height) > 0
                        else None,
                    )
                    for image in note_data.imageList
                ]
            )

        return self.result(
            title=note_data.title,
            author=Author(
                note_data.user.nickName,
                avatar=self.downloader.download_img(note_data.user.avatar)
                if note_data.user.avatar
                else None,
            ),
            contents=contents,
            text=_clean_xhs_topics(note_data.desc),
            timestamp=note_data.time // 1000,
            url=url,
        )

    def _extract_initial_state_json(
        self, html: str, final_url: str = ""
    ) -> dict[str, Any]:
        pattern = r"window\.__INITIAL_STATE__=(.*?)</script>"
        matched = re.search(pattern, html)
        if not matched:
            self._check_challenge(final_url, html)
            raise ContentUnavailableError(
                "小红书页面没有返回笔记数据（可能被风控或内容已删除）"
            )

        json_str = matched.group(1).replace("undefined", "null")
        try:
            return json.loads(json_str)
        except ValueError as exc:
            raise ContentUnavailableError("小红书页面数据结构异常") from exc


class VideoFormat(Struct):
    masterUrl: str | None = None
    width: int | None = None
    height: int | None = None
    size: int | None = None

    @property
    def dimensions(self) -> tuple[int, int] | None:
        if self.width and self.height and min(self.width, self.height) > 0:
            return self.width, self.height
        return None


class Stream(Struct):
    h264: list[VideoFormat] | None = None
    h265: list[VideoFormat] | None = None
    av1: list[VideoFormat] | None = None
    h266: list[VideoFormat] | None = None


class Media(Struct):
    stream: Stream


class Video(Struct):
    media: Media

    def select_format(self, codecs: tuple[str, ...]) -> VideoFormat | None:
        """Select the first stream with a URL in codec preference order.

        Args:
            codecs: Stream keys in descending order of preference.

        Returns:
            The first usable format, or None when no stream has a URL.
        """
        for codec in codecs:
            for stream in getattr(self.media.stream, codec) or ():
                if stream.masterUrl:
                    return stream
        return None
