from asyncio import Lock, gather
from contextlib import suppress
from email.utils import parsedate_to_datetime
from html import unescape
from re import Match, compile, sub
from time import monotonic, time
from typing import Any, ClassVar

import msgspec
from aiohttp import ClientError
from bs4 import BeautifulSoup, NavigableString, Tag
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
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    MediaSource,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from ...utils.article import article_contents
from ...utils.comments import (
    catalog_comment_body,
    comment_media_url,
    fetch_comment_json,
    parse_comment_count,
    parse_comment_id,
)
from ...utils.cookie import CookieJar, parse_cookie_header
from ...utils.counts import parse_count
from ...utils.live_photo import live_photo
from ...utils.url import is_trusted_https_url
from ...utils.webpage import MOBILE_PAGE_HEADERS, read_page_body
from ..base import BaseParser, ParseException, Platform, handle
from .login import WeiboLoginProvider
from .search import MOBILE_URL, WeiboSearch

WEB_BASE_URL = "https://weibo.com"


class WeiBoParser(BaseParser):
    """微博解析器"""

    platform: ClassVar[Platform] = Platform(name="weibo", display_name="微博")
    MOBILE_BASE_URL: ClassVar[str] = MOBILE_URL
    VIDEO_BASE_URL: ClassVar[str] = "https://h5.video.weibo.com"
    LIVE_MEDIA_DOMAINS = ("sinaimg.cn", "weibo.com", "weibocdn.com")
    ARTICLE_COMMENTS_URL = "https://card.weibo.com/article/m/aj/comment"
    COMMENT_STICKER_HOSTS = ("face.t.sinajs.cn",)
    COMMENT_STICKER_PATTERN = compile(r"\[[^\[\]\r\n]+\]")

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
        self.sticker_downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=self.COMMENT_STICKER_HOSTS
        )
        self._resources.push_async_callback(self.sticker_downloader.close)
        self._comment_sticker_urls: dict[str, str] = {}
        self._comment_stickers_refresh_at = 0.0
        self._comment_stickers_lock = Lock()
        self._search = WeiboSearch(
            proxy=self.proxy, timeout=config.network.common_timeout
        )
        self._resources.push_async_callback(self._search.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search the mobile site for public Weibo posts.

        Args:
            keyword: Search terms.
            page: One-based page number. Pages after the first require login.
            count: Requested batch size. Weibo returns its default page size.

        Returns:
            Search candidates that can be opened by the Weibo parser.
        """
        if not (keyword := keyword.strip()) or page < 1 or count < 1:
            return []
        account_cookies = []
        if page > 1:
            search_path = "/api/container/getIndex"
            cookie = self.cookiejar.get_cookie_header(
                path=search_path, domain="m.weibo.cn"
            )
            if not cookie and "\t" not in self.cfg.get_cookies(self.platform.name):
                cookie = self.cookiejar.get_cookie_header()
            account_cookies = parse_cookie_header(cookie)
            if "SUB" not in dict(account_cookies) and (
                sub_cookie := self.cookiejar.get(path=search_path).get("SUB")
            ):
                account_cookies.append(("SUB", sub_cookie))
        return await self._search.search(
            keyword,
            page=page,
            account_session=self.session if account_cookies else None,
            account_cookies=account_cookies or None,
            platform=self.platform,
            downloader=self.downloader,
        )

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

    async def parse_article(self, _id: str) -> Post:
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

        def parse_image(node: Tag) -> ImageContent | None:
            if node.name == "img" and isinstance(src := node.get("src"), str) and src:
                alt = node.get("alt")
                return ImageContent(
                    self.downloader.download(src, default_suffix=".jpg"),
                    alt=alt if isinstance(alt, str) else "",
                )
            return None

        contents = article_contents(
            data.content.replace("\u200b", ""),
            data.url,
            (),
            self.downloader,
            markdown=True,
            preserve_links=True,
            parse_special=parse_image,
        )

        author = Author(
            data.userinfo.screen_name,
            avatar=self.downloader.download(
                data.userinfo.profile_image_url, default_suffix=".jpg"
            )
            if data.userinfo.profile_image_url
            else None,
        )

        result = Post(
            platform=self.platform,
            url=data.url,
            title=data.title or "",
            author=author,
            timestamp=data.create_at_unix,
            contents=contents,
        )
        await self._add_comments(result, self.ARTICLE_COMMENTS_URL, {"id": _id})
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
                    description=text,
                    title=title,
                )
            )

        # 时间戳
        timestamp = data.get("real_date")

        if text and not contents:
            contents.append(TextContent(text))
        result = Post(
            platform=self.platform,
            source_id=fid,
            url=f"{WEB_BASE_URL}/tv/show/{fid}",
            title=title,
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
        chain = [weibo_data]
        seen_ids = {weibo_data.bid}
        while True:
            try:
                original = msgspec.json.decode(
                    chain[-1].retweeted_status, type=WeiboData | None
                )
            except msgspec.DecodeError:
                break
            if original is None or (original.bid and original.bid in seen_ids):
                break
            seen_ids.add(original.bid)
            chain.append(original)

        # Keep the existing enrichment requests for the main post and direct repost.
        primary_posts = chain[:2]
        pending_text = [
            self._extend_status_text(status, headers)
            for status in primary_posts
            if status.isLongText
        ]

        needs_details = any(status.needs_photo_details for status in primary_posts)
        if needs_details:
            details, *_ = await gather(
                self._fetch_status_details(weibo_data.bid), *pending_text
            )
        else:
            details = None
            await gather(*pending_text)
        result = self.build_weibo_data(weibo_data, details)
        parent = result
        for original in chain[1:]:
            original_details = None
            if details is not None:
                with suppress(msgspec.DecodeError):
                    candidate = msgspec.json.decode(
                        details.retweeted_status, type=WeiboStatusDetails | None
                    )
                    if candidate is not None and candidate.mblogid == original.bid:
                        original_details = candidate
            original_post = self.build_weibo_data(original, original_details)
            parent.contents.append(
                PostReferenceContent(original_post, relation="repost")
            )
            parent, details = original_post, original_details
        if mid := parse_comment_count(weibo_data.id or weibo_id):
            await self._add_comments(
                result, f"{self.MOBILE_BASE_URL}/comments/hotflow", {"mid": str(mid)}
            )
        return result

    async def _add_comments(
        self, post: Post, endpoint: str, params: dict[str, str]
    ) -> None:
        limit = self.cfg.collection.max_comments
        if limit <= 0:
            return
        if "count" in params:
            params = {**params, "count": str(min(limit, 20))}
        headers = {**self.headers, "accept": "application/json"}
        if endpoint == f"{self.MOBILE_BASE_URL}/comments/hotflow":
            headers.update(MOBILE_PAGE_HEADERS)
            headers["X-Requested-With"] = "XMLHttpRequest"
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
                post.comment_count = total
            data = data.get("data", data.get("comments"))
        if isinstance(data, list):
            sticker_sources: dict[str, MediaSource] = {}
            post.comments = [
                comment
                for row in data
                if (
                    comment := await self._read_comment(
                        row,
                        sticker_sources,
                        include_replies=True,
                        use_sticker_catalog=endpoint == self.ARTICLE_COMMENTS_URL,
                    )
                )
                is not None
            ]

    async def _read_comment(
        self,
        row: object,
        sticker_sources: dict[str, MediaSource],
        *,
        include_replies: bool = False,
        use_sticker_catalog: bool = False,
    ) -> Comment | None:
        if not isinstance(row, dict):
            return None
        html = row.get("text")
        if not isinstance(html, str) or "<img" not in html.lower():
            html = row.get("text_raw") or html
        if not isinstance(html, str):
            return None
        user = row.get("user", row.get("user_info"))
        user = user if isinstance(user, dict) else {}
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.select("script, style, template"):
            tag.decompose()
        sticker_nodes: dict[int, StickerContent] = {}
        for image in soup.find_all("img"):
            fallback = str(image.get("alt") or "")
            node = NavigableString(fallback)
            image.replace_with(node)
            if fallback and (
                url := comment_media_url(image.get("src"), self.COMMENT_STICKER_HOSTS)
            ):
                if (source := sticker_sources.get(url)) is None:
                    source = self.sticker_downloader.download(
                        url, default_suffix=".png"
                    )
                    sticker_sources[url] = source
                sticker_nodes[id(node)] = StickerContent(source, fallback)
        for line_break in soup.find_all("br"):
            line_break.replace_with("\n")
        message = soup.get_text().strip()
        body: list[TextContent | StickerContent] = []
        if sticker_nodes:
            pending_text: list[str] = []
            for node in soup.strings:
                if (sticker := sticker_nodes.get(id(node))) is None:
                    pending_text.append(str(node))
                    continue
                if pending_text:
                    text = "".join(pending_text)
                    if not body:
                        text = text.lstrip()
                    if text:
                        body.append(TextContent(text))
                    pending_text.clear()
                body.append(sticker)
            if text := "".join(pending_text).rstrip():
                body.append(TextContent(text))
        parts = tuple(body)
        if use_sticker_catalog and not parts:
            if tokens := set(self.COMMENT_STICKER_PATTERN.findall(message)):
                parts = catalog_comment_body(
                    message,
                    tokens,
                    await self._get_comment_sticker_urls(),
                    self.sticker_downloader,
                    sticker_sources,
                )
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
        avatars = tuple(
            dict.fromkeys(
                url
                for key in ("avatar_hd", "avatar_large", "profile_image_url")
                if (url := comment_media_url(user.get(key), self.LIVE_MEDIA_DOMAINS))
            )
        )
        timestamp = parse_comment_count(row.get("created_at_unix"))
        if timestamp is None and isinstance(created := row.get("created_at"), str):
            with suppress(ValueError, TypeError, OSError, OverflowError):
                timestamp = int(parsedate_to_datetime(created).timestamp())
        replies = row.get("comments")
        parsed_replies = (
            [
                comment
                for child in replies
                if (
                    comment := await self._read_comment(
                        child, sticker_sources, use_sticker_catalog=use_sticker_catalog
                    )
                )
                is not None
            ]
            if include_replies and isinstance(replies, list)
            else []
        )
        location = row.get("source")
        target = row.get("reply_comment")
        target = target if isinstance(target, dict) else {}
        target_user = target.get("user")
        return Comment(
            reply_id=parse_comment_id(target.get("idstr") or target.get("id")),
            reply_name=str(target_user.get("screen_name") or "")
            if isinstance(target_user, dict)
            else "",
            source_id=parse_comment_id(row.get("idstr") or row.get("id")),
            author=str(user.get("screen_name") or ""),
            contents=(
                *(parts or ((TextContent(message),) if message else ())),
                *(ImageContent(source) for source in pictures),
            ),
            avatar=self.downloader.download(
                avatars[0], default_suffix=".jpg", backup_urls=avatars[1:]
            )
            if avatars
            else None,
            timestamp=timestamp,
            like_count=parse_comment_count(
                row.get("like_count", row.get("like_counts"))
            ),
            reply_count=parse_comment_count(row.get("total_number")),
            location=location.strip() if isinstance(location, str) else "",
            author_liked=row.get("isLikedByMblogAuthor") is True,
            replies=tuple(parsed_replies),
        )

    async def _get_comment_sticker_urls(self) -> dict[str, str]:
        async with self._comment_stickers_lock:
            if monotonic() < self._comment_stickers_refresh_at:
                return self._comment_sticker_urls

            urls = {}
            try:
                async with self.session.get(
                    "https://api.weibo.com/2/emotions.json",
                    params={"source": "1362404091"},
                    headers=COMMON_HEADER,
                    allow_redirects=False,
                ) as response:
                    if response.status == 200:
                        rows = msgspec.json.decode(
                            await read_page_body(response), type=list
                        )
                        for row in rows:
                            match row:
                                case {"phrase": str(token), "url": str(candidate)}:
                                    if url := comment_media_url(
                                        candidate, self.COMMENT_STICKER_HOSTS
                                    ):
                                        urls[token] = url
            except (ClientError, TimeoutError, msgspec.DecodeError, ParseException):
                pass
            self._comment_sticker_urls = urls
            self._comment_stickers_refresh_at = monotonic() + (3600 if urls else 60)
            return urls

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
    ) -> Post:
        """Build a status with its media in the published order.

        Args:
            data: Mobile status response.
            details: Optional photo metadata for the same status.

        Returns:
            The status and its own content.
        """
        media_items: list[ImageContent | LivePhotoContent | VideoContent] = []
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
                media_items.append(content)

        if not media_items:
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
                            media_items.append(video)
                        elif (photo := photos_by_id.pop(media_id, None)) and (
                            content := self._photo_content(photo, photo_details)
                        ) is not None:
                            media_items.append(content)
                    photos = [
                        photo
                        for photo in photos
                        if not (photo_id := photo.pid or photo.pic_id)
                        or photo_id in photos_by_id
                    ]
                else:
                    media_items.append(video)
            for photo in photos:
                if (content := self._photo_content(photo, photo_details)) is not None:
                    media_items.append(content)

        # 构建作者
        author = Author(
            data.display_name,
            avatar=self.downloader.download(
                data.user.profile_image_url, default_suffix=".jpg"
            )
            if data.user.profile_image_url
            else None,
            source_id=str(data.user.id) if data.user.id > 0 else None,
            profile_url=f"{WEB_BASE_URL}/u/{data.user.id}"
            if data.user.id > 0
            else None,
        )
        body = (
            BeautifulSoup(data.text, "html.parser")
            if "<a" in data.text.lower()
            else None
        )
        contents: list[Content]
        if body is not None and body.select_one("a[href]"):
            for icon in body.select("a[href] > .url-icon > img"):
                icon.decompose()
            contents = article_contents(
                body,
                data.url,
                self.LIVE_MEDIA_DOMAINS,
                self.downloader,
                markdown=True,
                preserve_links=True,
            )
        else:
            text = data.text_content
            contents = [TextContent(text)] if text else []
        if len(media_items) > 1:
            contents.append(GalleryContent(tuple(media_items)))
        else:
            contents.extend(media_items)
        return Post(
            platform=self.platform,
            title=data.title or "",
            author=author,
            contents=contents,
            timestamp=data.timestamp,
            url=data.url,
            source_id=str(data.id or data.bid),
            comment_count=parse_count(data.comments_count),
            tags=tuple(
                title
                for topic in data.topic_struct
                if isinstance(topic, dict)
                and isinstance(title := topic.get("topic_title"), str)
                and title
            )
            if isinstance(data.topic_struct, list)
            else (),
            like_count=parse_count(data.attitudes_count),
            share_count=parse_count(data.reposts_count),
        )

    def _photo_content(
        self, photo: "Pic", details: dict[str, "Pic"]
    ) -> ImageContent | LivePhotoContent | VideoContent | None:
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
                cover=preview.source if preview else None,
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
        still = self.original or self.large
        return still.url if still is not None else self.url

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
    retweeted_status: msgspec.Raw = msgspec.Raw(b"null")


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
    attitudes_count: Any = None
    reposts_count: Any = None
    topic_struct: Any = None
    isLongText: bool = False
    pics: list[Pic] | None = None
    pic_infos: dict[str, Pic] | None = None
    pic_ids: list[str] | None = None
    page_info: PageInfo | None = None
    mix_media_info: MixMediaInfo | None = None
    mix_media_ids: list[str] | None = None
    retweeted_status: msgspec.Raw = msgspec.Raw(b"null")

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
