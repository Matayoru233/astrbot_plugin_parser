import json
import re
from asyncio import to_thread
from typing import Any, ClassVar, TypedDict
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
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    Post,
    StickerContent,
    TextContent,
    VideoContent,
)
from ...utils.comments import (
    comment_media_url,
    parse_comment_count,
    parse_comment_id,
    split_comment_body,
)
from ...utils.cookie import CookieJar
from ...utils.counts import parse_count
from ...utils.live_photo import live_photo
from ...utils.url import is_trusted_https_url
from ..base import BaseParser, ParseException, Platform, handle
from .login import XiaohongshuLoginProvider

_STICKER_PATTERN = re.compile(r"\[(\w{1,24}R)\]")
_TOPIC_MARKER = re.compile(r"#([^#\r\n]+?)\[话题\](?:#(?![^#\r\n]+\[话题\]))?")
# 小红书页面请求会校验 TLS 指纹：aiohttp 常被 302 到验证码页，iOS Safari 指纹可直接拿 SSR。
_PAGE_IMPERSONATE = "safari17_2_ios"
_CHALLENGE_MARKERS = ("/website-login", "website-login/captcha")
_PAGE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
_GROUPED_COUNT = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+")
_ABBREVIATED_COUNT = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([KkMmBb万亿])")
_COUNT_MULTIPLIERS = {
    "K": 1_000,
    "M": 1_000_000,
    "B": 1_000_000_000,
    "万": 10_000,
    "亿": 100_000_000,
}


class _PostInteractions(TypedDict):
    like_count: int | None
    favorite_count: int | None
    share_count: int | None
    approximate_counts: dict[str, str]


def _post_interactions(interactions: dict[str, Any]) -> _PostInteractions:
    approximate_counts: dict[str, str] = {}

    def read_count(source_key: str, post_key: str) -> int | None:
        value = interactions.get(source_key)
        count = parse_count(value)
        if count is not None or not isinstance(value, str):
            return count

        label = value.strip()
        if _GROUPED_COUNT.fullmatch(label):
            return parse_count(label.replace(",", ""))
        if label.endswith("+"):
            minimum = label[:-1].strip()
            if (
                parse_count(minimum) is not None
                or _GROUPED_COUNT.fullmatch(minimum)
                or _ABBREVIATED_COUNT.fullmatch(minimum)
            ):
                approximate_counts[post_key] = value
            return None
        if not (match := _ABBREVIATED_COUNT.fullmatch(label)):
            return None
        number, suffix = match.groups()
        whole, _, fraction = number.partition(".")
        digits = parse_count(whole + fraction)
        if digits is None:
            return None
        count, remainder = divmod(
            digits * _COUNT_MULTIPLIERS[suffix.upper()], 10 ** len(fraction)
        )
        if remainder:
            return None
        approximate_counts[post_key] = value
        return count

    return {
        "like_count": read_count("likedCount", "like_count"),
        "favorite_count": read_count("collectedCount", "favorite_count"),
        "share_count": read_count("shareCount", "share_count"),
        "approximate_counts": approximate_counts,
    }


def _note_topics(note: dict[str, Any]) -> dict[str, str]:
    tags = note.get("tagList")
    if not isinstance(tags, list):
        return {}
    topics = {}
    for tag in tags:
        if (
            not isinstance(tag, dict)
            or not isinstance(name := tag.get("name"), str)
            or not name
        ):
            continue
        url = tag.get("url")
        topic_id = tag.get("id")
        if isinstance(url, str) and is_trusted_https_url(url, ("xiaohongshu.com",)):
            target = url
        elif (
            tag.get("type") in (None, "topic")
            and isinstance(topic_id, str)
            and re.fullmatch(r"[0-9a-fA-F]{24}", topic_id)
        ):
            target = f"https://www.xiaohongshu.com/page/topics/{topic_id}"
        else:
            target = ""
        topics[name] = target if topics.get(name, target) == target else ""
    return topics


def _note_body(description: str, topics: dict[str, str]) -> TextContent:
    parts: list[tuple[str, str, bool]] = []
    start = 0
    for match in _TOPIC_MARKER.finditer(description):
        name = match[1]
        if name not in topics:
            continue
        parts.append((description[start : match.start()], "", False))
        parts.append((f"#{name}", topics[name], True))
        start = match.end()
    if not start:
        return TextContent(description)

    parts.append((description[start:], "", False))
    text_chunks: list[str] = []
    highlight_spans: list[tuple[int, int]] = []
    cursor = 0
    for part, _, is_topic in parts:
        if is_topic and part:
            highlight_spans.append((cursor, cursor + len(part)))
        text_chunks.append(part)
        cursor += len(part)
    text = "".join(text_chunks)
    spans = tuple(highlight_spans)
    if not any(url for _, url, _ in parts):
        return TextContent(text, highlight_spans=spans)

    fragments = []
    for part, url, _ in parts:
        # The source description is literal text. Only matched topics add links.
        escaped = re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", part)
        if url:
            href = quote(url, safe=":/?#[]@!$&'()*+,;=%")
            escaped = f"[{escaped}](<{href}>)"
        fragments.append(escaped)
    markdown = "".join(fragments).replace("\r\n", "\n").replace("\r", "\n")
    markdown = re.sub(r"(?<=\S)[ \t]*\n(?=[^\n])", "  \n", markdown)
    return TextContent(text, markdown=markdown, highlight_spans=spans)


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
        """Fetch a page, retrying with a browser TLS fingerprint when challenged."""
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

        if tokens := parse_qs(urlsplit(explore_url).query).get("xsec_token"):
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
            userId: str | None = None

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
        topics = _note_topics(note_data)
        body = _note_body(note_detail.desc, topics)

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
                        video_format.masterUrl,
                        backup_urls=tuple(video_format.backupUrls or ()),
                        default_suffix=".mp4",
                    ),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                    description=body.text,
                    description_markdown=body.markdown,
                    description_highlight_spans=body.highlight_spans,
                    title=note_detail.title,
                    dimensions=video_format.dimensions,
                )
            )

        # 添加图片内容
        elif gallery := self._build_gallery(note_detail.imageList):
            contents.append(gallery)

        # 构建作者
        author = self._build_author(
            note_detail.nickname, note_detail.avatar_url, note_detail.user.userId
        )

        interactions = note_data.get("interactInfo")
        if not isinstance(interactions, dict):
            interactions = {}
        comments, comment_count = self._read_comments(
            note_entry.get("comments"), "list", interactions
        )
        if body.text and not any(isinstance(item, VideoContent) for item in contents):
            contents.insert(0, body)
        return Post(
            platform=self.platform,
            title=note_detail.title,
            author=author,
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            timestamp=timestamp // 1000
            if (timestamp := parse_count(note_data.get("time")))
            else None,
            updated_at=updated_at // 1000
            if (updated_at := parse_count(note_data.get("lastUpdateTime")))
            else None,
            tags=tuple(topics),
            url=url,
            **_post_interactions(interactions),
        )

    async def parse_discovery(self, url: str, *, share_preview: bool = False) -> Post:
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
            userId: str | None = None

        class NoteData(Struct):
            type: str
            title: str
            desc: str
            user: User
            time: int
            lastUpdateTime: int | None = None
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
                return [
                    item.original_url or item.urlSizeLarge or item.still_url
                    for item in self.imagesList
                ]

        note_data = convert(raw_note, type=NoteData)
        topics = _note_topics(raw_note)
        body = _note_body(note_data.desc, topics)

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
                        video_format.masterUrl,
                        backup_urls=tuple(video_format.backupUrls or ()),
                        default_suffix=".mp4",
                    ),
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if cover_url
                    else None,
                    description=body.text,
                    description_markdown=body.markdown,
                    description_highlight_spans=body.highlight_spans,
                    title=note_data.title,
                    dimensions=video_format.dimensions,
                )
            )
        elif gallery := self._build_gallery(note_data.imageList):
            contents.append(gallery)

        interactions = raw_note.get("interactInfo")
        if not isinstance(interactions, dict):
            interactions = {}
        comments, comment_count = self._read_comments(
            data.get("commentData"), "comments", interactions
        )
        if body.text and not any(isinstance(item, VideoContent) for item in contents):
            contents.insert(0, body)
        return Post(
            platform=self.platform,
            title=note_data.title,
            author=self._build_author(
                note_data.user.nickName, note_data.user.avatar, note_data.user.userId
            ),
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            timestamp=note_data.time // 1000,
            updated_at=note_data.lastUpdateTime // 1000
            if note_data.lastUpdateTime and note_data.lastUpdateTime > 0
            else None,
            tags=tuple(topics),
            url=url,
            **_post_interactions(interactions),
        )

    def _build_author(self, name: str, avatar: str, user_id: str | None) -> Author:
        return Author(
            name,
            avatar=self.downloader.download(avatar, default_suffix=".jpg")
            if avatar
            else None,
            source_id=user_id or None,
            profile_url=f"{self.BASE_URL}/user/profile/{user_id}"
            if user_id and re.fullmatch(r"[a-fA-F0-9]{24}", user_id)
            else None,
        )

    def _read_comments(
        self, section: object, list_key: str, interactions: dict[str, Any]
    ) -> tuple[list[Comment], int | None]:
        total = (
            parse_comment_count(section.get("commentCount"))
            if isinstance(section, dict)
            else None
        )
        if total is None:
            total = parse_comment_count(interactions.get("commentCount"))
        items = section.get(list_key) if isinstance(section, dict) else None
        if not isinstance(items, list):
            return [], total

        comments: list[Comment] = []
        sticker_sources: dict[str, MediaSource] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            comment = self._read_comment(item, sticker_sources)
            if comment is None:
                continue
            comments.append(comment)
        return comments, total

    def _read_comment(
        self,
        item: dict[str, Any],
        sticker_sources: dict[str, MediaSource],
        *,
        reply_authors: dict[str, str] | None = None,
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
        reply_id = None
        reply_name = ""
        target = item.get("targetComment")
        if isinstance(target, dict):
            reply_id = parse_comment_id(target.get("id"))
            target_user = target.get("user")
            name = (
                target_user.get("nickname") if isinstance(target_user, dict) else None
            )
            if not isinstance(name, str) and reply_authors is not None:
                name = reply_authors.get(str(target.get("id")))
            if isinstance(name, str):
                reply_name = name.strip()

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
                and (
                    child := self._read_comment(
                        entry, sticker_sources, reply_authors=authors
                    )
                )
                is not None
            )
        stickers = {}
        for name in dict.fromkeys(_STICKER_PATTERN.findall(message)):
            if (source := sticker_sources.get(name)) is None:
                source = self.downloader.download(
                    f"https://sticker.sokoko.org/assets/rednote/{quote(name, safe='')}",
                    default_suffix=".png",
                    retries=0,
                )
                sticker_sources[name] = source
            token = f"[{name}]"
            stickers[token] = StickerContent(source, token)
        return Comment(
            source_id=parse_comment_id(item.get("id")),
            author=(author.strip() or "匿名用户")
            if isinstance(author, str)
            else "匿名用户",
            contents=(
                *split_comment_body(message, stickers),
                *(ImageContent(source) for source in pictures),
            ),
            timestamp=timestamp // 1000 if timestamp is not None else None,
            like_count=likes,
            avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None,
            replies=replies,
            reply_count=parse_comment_count(item.get("subCommentCount")),
            location=location.strip() if isinstance(location, str) else "",
            reply_id=reply_id,
            reply_name=reply_name,
            pinned=item.get("sticky") is True,
        )

    def _build_gallery(self, images: list["NoteImage"]) -> GalleryContent | None:
        """Pair live clips with stills and retain the original gallery order."""
        items: list[ImageContent | LivePhotoContent] = []
        for image in images:
            preview = None
            if still_url := image.still_url:
                page_url = image.page_url
                preview = ImageContent(
                    self.downloader.download(
                        still_url,
                        backup_urls=(page_url,)
                        if page_url and page_url != still_url
                        else (),
                        default_suffix=".jpg",
                    ),
                    dimensions=image.dimensions,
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
                    items.append(
                        live_photo(
                            self.downloader, urls[0], preview, backup_urls=urls[1:]
                        )
                    )
                    continue
            if preview is not None:
                items.append(preview)
        return GalleryContent(tuple(items)) if items else None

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
        """Prefer the original still derived from its file ID."""
        return self.original_url or self.page_url

    @property
    def original_url(self) -> str:
        """Return the direct image URL when a valid file ID is available."""
        if self.fileId and re.fullmatch(r"[A-Za-z0-9_/-]+", self.fileId):
            return f"https://ci.xiaohongshu.com/{self.fileId}?imageView2/2/w/2160/format/jpg"
        return ""

    @property
    def page_url(self) -> str:
        """Return the best image URL supplied directly by the page."""
        return self.urlDefault or self.url or self.urlSizeLarge or ""

    @property
    def dimensions(self) -> tuple[int, int] | None:
        """Return the still dimensions when both are available."""
        if self.width and self.height and min(self.width, self.height) > 0:
            return self.width, self.height
        return None


class Media(Struct):
    stream: Stream


class VideoConsumer(Struct):
    originVideoKey: str | None = None


class Video(Struct):
    media: Media | None = None
    consumer: VideoConsumer | None = None

    def select_format(self, codecs: tuple[str, ...]) -> VideoFormat | None:
        """Prefer the original video with the selected playback stream as fallback.

        Args:
            codecs: Stream keys in descending order of preference.

        Returns:
            The first usable format, or None when no stream has a URL.
        """
        selected_stream = None
        if self.media:
            selected_stream = next(
                (
                    stream
                    for codec in codecs
                    for stream in getattr(self.media.stream, codec) or ()
                    if stream.masterUrl
                ),
                None,
            )
        key = self.consumer.originVideoKey if self.consumer else None
        if not key or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)*", key):
            return selected_stream
        backup_urls = [f"https://sns-video-bd.xhscdn.com/{key}"]
        if selected_stream and selected_stream.masterUrl:
            backup_urls.append(selected_stream.masterUrl)
        return VideoFormat(
            masterUrl=f"https://sns-video-hw.xhscdn.com/{key}",
            backupUrls=backup_urls,
        )
