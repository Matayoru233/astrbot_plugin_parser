import json
import re
from asyncio import to_thread
from typing import Any, ClassVar
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from curl_cffi import requests as cffi_requests
from msgspec import Struct, convert, field

from astrbot.api import logger

from ...config import PluginConfig
from ...constants import COMMON_HEADER, IOS_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import ContentUnavailableError, LoginRequiredError
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    Content,
    ImageContent,
    ParseResult,
    StickerContent,
    VideoContent,
)
from ...utils.comments import comment_media_url, parse_comment_count, split_comment_body
from ...utils.cookie import CookieJar
from ...utils.live_photo import live_photo
from ...utils.url import is_trusted_https_url
from ..base import BaseParser, ParseException, Platform, handle
from .login import XiaohongshuLoginProvider

_STICKER_PATTERN = re.compile(r"\[(\w{1,24}R)\]")
_XHS_TOPIC_PATTERN = re.compile(r"#([^\s#]+?)\[话题\]#")


def _clean_xhs_topics(text: str) -> str:
    """把小红书正文里的 `#关键词[话题]#` 转成 `#关键词`。

    页面数据里的 `[话题]#` 只是小红书自己的话题标记，卡片和纯文本都不应该显示。
    """
    return _XHS_TOPIC_PATTERN.sub(r"#\1", text) if text else text

# 小红书的页面请求会校验 TLS 指纹：aiohttp 的指纹常被 302 到验证码页，
# 而 iOS Safari 的指纹可以直接拿到 SSR 数据。
_PAGE_IMPERSONATE = "safari17_2_ios"
_CHALLENGE_MARKERS = ("/website-login", "website-login/captcha")

# 小红书还会校验 UA：带 `Edg/` 标记的 iOS UA 必被挑战验证码，
# 桌面 UA 只会拿到不含笔记数据的空壳首页，所以重试时统一用纯 Safari UA。
_PAGE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


class XiaohongshuParser(BaseParser):
    """小红书解析器"""

    platform: ClassVar[Platform] = Platform(name="xiaohongshu", display_name="小红书")
    BASE_URL: ClassVar[str] = "https://www.xiaohongshu.com"
    VIDEO_CODECS: ClassVar[dict[str, str]] = {"AVC": "h264", "HEV": "h265"}
    MEDIA_DOMAINS = ("xiaohongshu.com", "xhscdn.com")
    SHARE_HEADERS: ClassVar[dict[str, str]] = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 16; 2201123C Build/1450000) AppleWebKit/537.36"
            " (KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.71 Safari/537.36 Mobile"
            " Safari/537.36 V1_AND_SQ_9.3.70_16410_YYB_D QQ/9.3.70.41925 AppId/537395443"
        )
    }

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
        login = QRLogin(config, XiaohongshuLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    @staticmethod
    def _is_challenge(url: str, html: str) -> bool:
        """Check whether Xiaohongshu redirected this request to a captcha page."""
        if any(marker in (url or "") for marker in _CHALLENGE_MARKERS):
            return True
        return any(marker in (html or "")[:4000] for marker in _CHALLENGE_MARKERS)

    async def _fetch_page(
        self,
        url: str,
        *,
        headers: dict[str, str],
        allow_redirects: bool = True,
    ) -> str:
        """Fetch a page, retrying with a browser TLS fingerprint when challenged.

        Xiaohongshu checks the TLS fingerprint: aiohttp is often redirected to the
        captcha page, so a challenged response is refetched through curl_cffi with
        an iOS Safari fingerprint.
        """
        async with self.session.get(
            url, headers=headers, allow_redirects=allow_redirects
        ) as resp:
            html = await resp.text()
            logger.debug(f"url: {resp.url} | status: {resp.status}")
            if not self._is_challenge(str(resp.url), html):
                if resp.status >= 400:
                    raise ParseException(f"小红书页面请求失败 HTTP {resp.status}")
                return html

        merged = {"User-Agent": _PAGE_UA}
        if cookie := headers.get("cookie") or headers.get("Cookie"):
            merged["cookie"] = cookie
        resp = await to_thread(
            cffi_requests.get,
            url,
            headers=merged,
            impersonate=_PAGE_IMPERSONATE,
            proxy=self.proxy,
            timeout=self.cfg.network.common_timeout,
            allow_redirects=allow_redirects,
        )
        text = resp.text or ""
        if resp.status_code >= 400 or self._is_challenge(str(resp.url), text):
            raise LoginRequiredError(
                "小红书要求登录验证（触发了验证码），请稍后重试；"
                "若持续出现，请更新小红书 Cookies"
            )
        return text

    @handle("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@-]+")
    @handle("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, self.ios_headers)

    # https://www.xiaohongshu.com/discovery/item/68e8e3fa00000000030342ec?app_platform=android&ignoreEngage=true&app_version=9.6.0&share_from_user_hidden=true&xsec_source=app_share&type=normal&xsec_token=CBW9rwIV2qhcCD-JsQAOSHd2tTW9jXAtzqlgVXp6c52Sw%3D&author_share=1&xhsshare=QQ&shareRedId=ODs3RUk5ND42NzUyOTgwNjY3OTo8S0tK&apptime=1761372823&share_id=3b61945239ac403db86bea84a4f15124&share_channel=qq
    @handle(
        "xiaohongshu.com",
        r"(?<![\w.@/-])(?:https?://)?(?:www\.)?xiaohongshu\.com/"
        r"(?:explore|search_result|discovery/item)/"
        r"(?P<query>(?P<note_id>[0-9a-zA-Z]+)\?[A-Za-z0-9._%&+=/#@-]+)",
    )
    async def _parse_common(self, searched: re.Match[str]):
        query, note_id = searched.group("query", "note_id")
        explore_url = f"{self.BASE_URL}/explore/{query}"
        discovery_url = f"{self.BASE_URL}/discovery/item/{query}"

        if (self.cfg.rules.max_comments or 0) > 0 and (
            tokens := parse_qs(urlsplit(explore_url).query).get("xsec_token")
        ):
            share_query = urlencode(
                {"xsec_token": tokens[0], "xsec_source": "pc_share"}
            )
            share_url = f"{self.BASE_URL}/discovery/item/{note_id}?{share_query}"
            try:
                return await self.parse_discovery(share_url, share_preview=True)
            except Exception as exc:
                logger.warning(
                    "Xiaohongshu share preview failed (%s), falling back to explore",
                    type(exc).__name__,
                )

        try:
            return await self.parse_explore(explore_url, note_id)
        except Exception as e:
            logger.warning(
                f"parse_explore failed, error: {e}, fallback to parse_discovery"
            )
            return await self.parse_discovery(discovery_url)

    async def parse_explore(self, url: str, note_id: str):
        headers = self.headers.copy()
        if cookie := self.cookiejar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        html = await self._fetch_page(
            url, headers=headers, allow_redirects=not cookie
        )

        json_obj = self._extract_initial_state_json(html)

        note_entry = json_obj.get("note", {}).get("noteDetailMap", {}).get(note_id, {})
        note_data = note_entry.get("note", {})
        if not note_data:
            raise ParseException("can't find note detail in json_obj")

        class User(Struct):
            nickname: str
            avatar: str

        class NoteDetail(Struct):
            type: str
            title: str
            desc: str
            user: User
            imageList: list[NoteImage] = field(default_factory=list)
            video: Video | None = None

            @property
            def nickname(self) -> str:
                return self.user.nickname

            @property
            def avatar_url(self) -> str:
                return self.user.avatar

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
            cover_url = (
                note_detail.imageList[0].still_url if note_detail.imageList else None
            )
            contents.append(
                VideoContent(
                    self.downloader.download(
                        video_format.masterUrl, default_suffix=".mp4"
                    ),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                    title=note_detail.title,
                    dimensions=video_format.dimensions,
                    size=max(video_format.size or 0, 0),
                )
            )

        # 添加图片内容
        else:
            contents.extend(self._build_gallery(note_detail.imageList))

        # 构建作者
        author = Author(
            note_detail.nickname,
            avatar=self.downloader.download(
                note_detail.avatar_url, default_suffix=".jpg"
            )
            if note_detail.avatar_url
            else None,
        )

        comments, comment_count = self._read_comments(
            note_entry.get("comments"), "list", note_data
        )
        return self.result(
            title=note_detail.title,
            text=_clean_xhs_topics(note_detail.desc),
            author=author,
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            url=url,
        )

    async def parse_discovery(
        self, url: str, *, share_preview: bool = False
    ) -> ParseResult:
        """Parse a discovery page and its embedded comments.

        Args:
            url: Discovery page URL.
            share_preview: Request the shared preview that can include comments.

        Returns:
            The parsed note, its media, and available comments.
        """
        headers = (self.SHARE_HEADERS if share_preview else self.ios_headers).copy()
        if cookie := self.cookiejar.get_cookie_header_for_url(url):
            headers["Cookie"] = cookie
        html = await self._fetch_page(
            url, headers=headers, allow_redirects=not cookie
        )

        json_obj = self._extract_initial_state_json(html)
        note_data = json_obj.get("noteData")
        if not note_data:
            raise ParseException("can't find noteData in json_obj")
        preload_data = note_data.get("normalNotePreloadData", {})
        data = note_data.get("data", {})
        raw_note = data.get("noteData", {})
        if not raw_note:
            raise ParseException("can't find noteData in noteData.data")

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
            imageList: list[NoteImage] = field(default_factory=list)
            video: Video | None = None

            @property
            def image_urls(self) -> list[str]:
                return [item.still_url for item in self.imageList]

        class NormalNotePreloadData(Struct):
            title: str
            desc: str
            imagesList: list[NoteImage] = field(default_factory=list)

            @property
            def image_urls(self) -> list[str]:
                return [item.urlSizeLarge or item.still_url for item in self.imagesList]

        note_data = convert(raw_note, type=NoteData)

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
                    self.downloader.download(
                        video_format.masterUrl, default_suffix=".mp4"
                    ),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                    title=note_data.title,
                    dimensions=video_format.dimensions,
                    size=max(video_format.size or 0, 0),
                )
            )
        else:
            contents.extend(self._build_gallery(note_data.imageList))

        comments, comment_count = self._read_comments(
            data.get("commentData"), "comments", raw_note
        )
        return self.result(
            title=note_data.title,
            author=Author(
                note_data.user.nickName,
                avatar=self.downloader.download(
                    note_data.user.avatar, default_suffix=".jpg"
                )
                if note_data.user.avatar
                else None,
            ),
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            text=_clean_xhs_topics(note_data.desc),
            timestamp=note_data.time // 1000,
            url=url,
        )

    def _read_comments(
        self, section: object, list_key: str, note: dict[str, Any]
    ) -> tuple[list[Comment], int | None]:
        limit = self.cfg.rules.max_comments or 0
        total = (
            parse_comment_count(section.get("commentCount"))
            if isinstance(section, dict)
            else None
        )
        if total is None and isinstance(interactions := note.get("interactInfo"), dict):
            total = parse_comment_count(interactions.get("commentCount"))
        items = section.get(list_key) if isinstance(section, dict) else None
        if limit <= 0 or not isinstance(items, list):
            return [], total

        comments: list[Comment] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            comment = self._read_comment(item)
            if comment is None:
                continue
            comments.append(comment)
            if len(comments) == limit:
                break
        return comments, total

    def _read_comment(
        self, item: dict[str, Any], *, reply_authors: dict[str, str] | None = None
    ) -> Comment | None:
        raw_text = item.get("content")
        message = raw_text.strip() if isinstance(raw_text, str) else ""
        pictures = []
        if isinstance(items := item.get("pictures"), list):
            for picture in items:
                if not isinstance(picture, dict):
                    continue
                urls = tuple(
                    dict.fromkeys(
                        url
                        for key in ("url", "originUrl")
                        if (
                            url := comment_media_url(
                                picture.get(key), self.MEDIA_DOMAINS
                            )
                        )
                    )
                )
                if urls:
                    pictures.append(
                        self.downloader.download(
                            urls[0], backup_urls=urls[1:], default_suffix=".jpg"
                        )
                    )
        if not message and not pictures:
            return None

        user = item.get("user") or item.get("userInfo")
        author = (
            (user.get("nickname") or user.get("nickName"))
            if isinstance(user, dict)
            else None
        )
        avatar_url = (
            comment_media_url(user.get("image"), self.MEDIA_DOMAINS)
            if isinstance(user, dict)
            else None
        )
        timestamp = parse_comment_count(item.get("time", item.get("createTime")))
        likes = parse_comment_count(item.get("likeViewCount"))
        if likes is None:
            likes = parse_comment_count(item.get("likeCount"))
        location = item.get("ipLocation")
        reply_to = ""
        target = item.get("targetComment")
        if isinstance(target, dict):
            target_user = target.get("user")
            name = (
                target_user.get("nickname") if isinstance(target_user, dict) else None
            )
            if not isinstance(name, str) and reply_authors is not None:
                name = reply_authors.get(str(target.get("id")))
            if isinstance(name, str) and not message.startswith(f"@{name}"):
                reply_to = name.strip()

        replies = ()
        if reply_authors is None and isinstance(items := item.get("subComments"), list):
            authors = {}
            for entry in (item, *items):
                if not isinstance(entry, dict) or not entry.get("id"):
                    continue
                entry_user = entry.get("user") or entry.get("userInfo")
                nickname = (
                    entry_user.get("nickname") if isinstance(entry_user, dict) else None
                )
                if isinstance(nickname, str) and nickname.strip():
                    authors[str(entry["id"])] = nickname.strip()
            replies = tuple(
                child
                for entry in items
                if isinstance(entry, dict)
                and (child := self._read_comment(entry, reply_authors=authors))
                is not None
            )
        stickers = {
            f"[{name}]": StickerContent(
                self.downloader.download(
                    f"https://sticker.sokoko.org/assets/rednote/{quote(name, safe='')}",
                    default_suffix=".png",
                    retries=0,
                ),
                f"[{name}]",
            )
            for name in dict.fromkeys(_STICKER_PATTERN.findall(message))
        }
        return Comment(
            author=(author.strip() or "匿名用户")
            if isinstance(author, str)
            else "匿名用户",
            text=message,
            timestamp=timestamp // 1000 if timestamp is not None else None,
            like_count=likes,
            avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None,
            pictures=tuple(pictures),
            body=split_comment_body(message, stickers) if stickers else (),
            replies=replies,
            reply_count=parse_comment_count(item.get("subCommentCount")),
            location=location.strip() if isinstance(location, str) else "",
            reply_to=reply_to,
            pinned=item.get("sticky") is True,
        )

    def _build_gallery(self, images: list["NoteImage"]) -> list[Content]:
        """Pair live clips with stills and retain the original gallery order."""
        contents: list[Content] = []
        for image in images:
            preview = (
                ImageContent(
                    self.downloader.download(image.still_url, default_suffix=".jpg"),
                    dimensions=image.dimensions,
                )
                if image.still_url
                else None
            )
            if image.livePhoto and image.stream:
                urls = tuple(
                    dict.fromkeys(
                        url
                        for codec in self.video_codecs
                        for variant in getattr(image.stream, codec) or ()
                        for source in (variant.masterUrl, *(variant.backupUrls or ()))
                        if source
                        and is_trusted_https_url(
                            url := re.sub(r"^(?:http:)?//", "https://", source),
                            self.MEDIA_DOMAINS,
                        )
                    )
                )
                if urls:
                    contents.append(
                        live_photo(
                            self.downloader, urls[0], preview, backup_urls=urls[1:]
                        )
                    )
                    continue
            if preview is not None:
                contents.append(preview)
        return contents

    def _extract_initial_state_json(self, html: str) -> dict[str, Any]:
        pattern = r"window\.__INITIAL_STATE__=(.*?)</script>"
        matched = re.search(pattern, html)
        if not matched:
            raise ContentUnavailableError("小红书分享链接失效或内容已删除")

        json_str = matched.group(1).replace("undefined", "null")
        return json.loads(json_str)


class VideoFormat(Struct):
    masterUrl: str | None = None
    backupUrls: list[str] | None = None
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


class NoteImage(Struct):
    urlDefault: str | None = None
    url: str | None = None
    urlSizeLarge: str | None = None
    fileId: str | None = None
    width: int | None = None
    height: int | None = None
    livePhoto: bool | None = None
    stream: Stream | None = None

    @property
    def still_url(self) -> str:
        """Return the still provided by the page or derived from its file ID."""
        if url := self.urlDefault or self.url or self.urlSizeLarge:
            return url
        if self.fileId and re.fullmatch(r"[A-Za-z0-9_/-]+", self.fileId):
            return f"https://ci.xiaohongshu.com/{self.fileId}?imageView2/2/w/2160/format/jpg"
        return ""

    @property
    def dimensions(self) -> tuple[int, int] | None:
        """Return the still dimensions when both are available."""
        if self.width and self.height and min(self.width, self.height) > 0:
            return self.width, self.height
        return None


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
