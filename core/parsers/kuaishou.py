import re
from random import choice
from typing import ClassVar, TypeAlias
from urllib.parse import urljoin
from uuid import uuid4

import msgspec
from msgspec import Struct, field

from ..config import PluginConfig
from ..constants import IOS_HEADER
from ..downloaders import AiohttpDownloader
from ..models import Author, Comment, ImageContent, ParseResult, Platform, VideoContent
from ..utils.comments import comment_media_url, fetch_comment_json, parse_comment_count
from ..utils.cookie import CookieJar
from ..utils.redirect import resolve_redirect
from ..utils.url import is_trusted_https_url
from .base import BaseParser, ParseException, handle


class KuaiShouParser(BaseParser):
    """快手解析器"""

    platform: ClassVar[Platform] = Platform(name="kuaishou", display_name="快手")
    PHOTO_URL = "https://m.gifshow.com/fw/photo/"
    PAGE_DOMAINS = ("kuaishou.com", "chenzhongtech.com", "gifshow.com")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.ios_headers = {**IOS_HEADER, "Referer": "https://v.kuaishou.com/"}
        self.mycfg = config.parser.kuaishou
        self.cookiejar = CookieJar(config, self.mycfg, domain="kuaishou.com")
        self._comment_device_id = f"web_{uuid4().hex}"
        self.downloader = AiohttpDownloader(
            config, headers=self.ios_headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    @handle("v.kuaishou", r"v\.kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+")
    @handle("kuaishou", r"(?:www\.)?kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+")
    @handle("chenzhongtech", r"(?:v\.m\.)?chenzhongtech\.com/fw/[A-Za-z\d._?%&+\-=/#]+")
    @handle(
        "m.gifshow.com",
        r"(?<![\w.@/-])(?:https?://)?m\.gifshow\.com/fw/photo/[A-Za-z0-9]+/?"
        r"(?:\?[A-Za-z\d._%&+\-=/]*)?(?=$|[\s#<>\])，。！？])",
    )
    async def _parse_v_kuaishou(self, searched: re.Match[str]) -> ParseResult:
        """Read a shared work and normalize its URL when the work ID is known."""
        url = "https://" + searched[0].removeprefix("https://").removeprefix("http://")
        real_url = await resolve_redirect(
            self.session,
            url,
            headers=self._page_headers(url),
            proxy=self.proxy,
            retries=self.cfg.network.download_retry_times,
        )
        real_url = urljoin(url, real_url)
        if not is_trusted_https_url(real_url, self.PAGE_DOMAINS):
            raise ParseException("Kuaishou redirected outside its share domains")

        # The photo endpoint exposes the same state for long and short videos.
        real_url = real_url.replace("/fw/long-video/", "/fw/photo/")

        async with self.session.get(
            real_url, headers=self._page_headers(real_url)
        ) as resp:
            if resp.status >= 400:
                raise ParseException(f"获取页面失败 {resp.status}")
            response_text = await resp.text()

        pattern = r"window\.INIT_STATE\s*=\s*(.*?)</script>"
        matched = re.search(pattern, response_text, flags=re.DOTALL)

        if not matched:
            raise ParseException("failed to parse video JSON info from HTML")

        json_str = matched.group(1).strip().removesuffix(";")
        init_state = msgspec.json.decode(json_str, type=KuaishouInitState)
        photo = next(
            (d.photo for d in init_state.values() if d.photo is not None), None
        )
        if photo is None:
            raise ParseException("window.init_state don't contains videos or pics")

        contents = []

        if video_url := photo.video_url:
            contents.append(
                VideoContent(
                    self.downloader.download(video_url, default_suffix=".mp4"),
                    cover=self.downloader.download(
                        photo.cover_url, default_suffix=".jpg"
                    )
                    if photo.cover_url
                    else None,
                    duration=(photo.duration or 0) / 1000,
                )
            )

        if (atlas := photo.ext_params and photo.ext_params.atlas) and (
            img_urls := atlas.img_urls
        ):
            sizes = atlas.size
            for index, url in enumerate(img_urls):
                image_size = sizes[index] if len(sizes) == len(img_urls) else {}
                width, height = image_size.get("width"), image_size.get("height")
                contents.append(
                    ImageContent(
                        self.downloader.download(url, default_suffix=".jpg"),
                        dimensions=(width, height)
                        if isinstance(width, int)
                        and isinstance(height, int)
                        and min(width, height) > 0
                        else None,
                    )
                )

        author = Author(
            photo.name,
            avatar=self.downloader.download(photo.head_url, default_suffix=".jpg")
            if photo.head_url
            else None,
        )

        comments = []
        total = None
        limit = self.cfg.rules.max_comments or 0
        if (
            limit > 0
            and photo.photo_id
            and re.fullmatch(r"[A-Za-z0-9]+", photo.photo_id)
        ):
            endpoint = "https://kph8gvfz.m.chenzhongtech.com/rest/wd/photo/comment/list"
            payload = await fetch_comment_json(
                self.session,
                endpoint,
                "POST",
                json={"photoId": photo.photo_id, "count": limit},
                headers=self._page_headers(endpoint),
                cookies={"did": self._comment_device_id},
            )
            if isinstance(rows := payload.get("rootComments"), list):
                total = parse_comment_count(payload.get("commentCount"))
                children = payload.get("subCommentsMap")
                comments = [
                    comment
                    for row in rows[:limit]
                    if (comment := self._read_comment(row, children)) is not None
                ]
        return self.result(
            url=f"{self.PHOTO_URL}{photo.photo_id}"
            if photo.photo_id and re.fullmatch(r"[A-Za-z0-9]+", photo.photo_id)
            else None,
            title=photo.caption,
            author=author,
            contents=contents,
            timestamp=photo.timestamp // 1000,
            comments=comments,
            comment_count=total,
        )

    def _read_comment(self, row: object, children: object = None) -> Comment | None:
        match row:
            case {"content": str(text), "author_name": str(name)} if text.strip():
                pass
            case _:
                return None
        avatar = comment_media_url(
            row.get("headurl"),
            (*self.PAGE_DOMAINS, "kwai.net", "yximgs.com", "kwimgs.com"),
        )
        timestamp = parse_comment_count(row.get("timestamp"))
        group = (
            children.get(str(row.get("comment_id")))
            if isinstance(children, dict)
            else None
        )
        replies = group.get("subComments") if isinstance(group, dict) else None
        return Comment(
            author=name,
            text=text.strip(),
            avatar=self.downloader.download(avatar, default_suffix=".jpg")
            if avatar
            else None,
            timestamp=timestamp // 1000 if timestamp is not None else None,
            like_count=parse_comment_count(row.get("likedCount")),
            reply_count=parse_comment_count(row.get("subCommentCount")),
            location=str(row.get("authorArea") or ""),
            replies=tuple(
                comment
                for child in replies[:5]
                if (comment := self._read_comment(child)) is not None
            )
            if isinstance(replies, list)
            else (),
        )

    def _page_headers(self, url: str) -> dict[str, str]:
        if cookie := self.cookiejar.get_cookie_header_for_url(url):
            return {**self.ios_headers, "Cookie": cookie}
        return self.ios_headers


class CdnUrl(Struct):
    cdn: str
    url: str | None = None


class Atlas(Struct):
    music_cdn_list: list[CdnUrl] = field(name="musicCdnList", default_factory=list)
    cdn_list: list[CdnUrl] = field(name="cdnList", default_factory=list)
    size: list[dict] = field(name="size", default_factory=list)
    img_route_list: list[str] = field(name="list", default_factory=list)

    @property
    def img_urls(self):
        if len(self.cdn_list) == 0 or len(self.img_route_list) == 0:
            return []
        cdn = choice(self.cdn_list).cdn
        return [f"https://{cdn}/{url}" for url in self.img_route_list]


class ExtParams(Struct):
    atlas: Atlas | None = None


class Photo(Struct):
    caption: str
    timestamp: int
    photo_id: str | None = field(default=None, name="photoId")
    duration: int | None = None
    user_name: str = field(default="未知用户", name="userName")
    head_url: str | None = field(default=None, name="headUrl")
    cover_urls: list[CdnUrl] = field(name="coverUrls", default_factory=list)
    main_mv_urls: list[CdnUrl] | None = field(name="mainMvUrls", default=None)
    ext_params: ExtParams | None = None

    @property
    def name(self) -> str:
        return self.user_name.replace("\u3164", "").strip()

    @property
    def cover_url(self):
        return choice(self.cover_urls).url if len(self.cover_urls) != 0 else None

    @property
    def video_url(self):
        return choice(self.main_mv_urls).url if self.main_mv_urls else None


class TusjohData(Struct):
    result: int
    photo: Photo | None = None


KuaishouInitState: TypeAlias = dict[str, TusjohData]
