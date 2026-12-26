"""Parse Xiaoheihe posts and game pages."""

import re
from contextlib import suppress
from functools import partial
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader, YtDlpDownloader
from ...exception import (
    ContentUnavailableError,
    DownloadException,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from ...long_text import CARD_TEXT_LIMIT, split_card_text, split_forward_text
from ...models import (
    Author,
    Comment,
    Content,
    ImageContent,
    MediaSource,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from ...utils.comments import comment_media_url, parse_comment_count
from ...utils.live_photo import live_photo
from ...utils.url import is_trusted_https_url
from ..base import BaseParser, handle
from . import game, post
from .constants import API_BASE_URL, POST_IMAGE_HOSTS, V4_DATA, V4_EP
from .guest_signature import guest_query
from .login import XiaoheiheLogin
from .signature import sign_path


class XiaoheiheParser(BaseParser):
    """小黑盒解析器"""

    platform: ClassVar[Platform] = Platform(name="xiaoheihe", display_name="小黑盒")
    BASE_URL: ClassVar[str] = "https://www.xiaoheihe.cn"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.xiaoheihe
        self.headers.update(
            {
                "accept": "application/json, text/plain, */*",
                "referer": f"{self.BASE_URL}/",
                "origin": self.BASE_URL,
            }
        )
        self.login = XiaoheiheLogin(config, self.headers)
        self.login_flow = self.login.run
        self.check_login = self.login.check
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.post_images = AiohttpDownloader(
            config,
            headers=self.headers,
            proxy=self.proxy,
            trusted_hosts=POST_IMAGE_HOSTS,
        )
        self._resources.push_async_callback(self.post_images.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    @property
    def session(self) -> ClientSession:
        """Reuse the parsing session without storing response cookies."""
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.common_timeout),
                cookie_jar=DummyCookieJar(),
            )
        return self._session

    @property
    def _cookie_headers(self) -> dict[str, str]:
        """Read the current Cookie header for authenticated API requests."""
        cookies = self.cfg.get_cookies(self.platform.name).strip()
        if cookies[:7].casefold() == "cookie:":
            cookies = cookies[7:].strip()
        if "\r" in cookies or "\n" in cookies:
            raise LoginRequiredError("Invalid Xiaoheihe Cookie header")
        return {"cookie": cookies} if cookies else {}

    @handle(
        "xiaoheihe.cn/app/bbs/link",
        r"xiaoheihe\.cn/app/bbs/link/(?P<link_id>[0-9a-z]+)",
    )
    async def _parse_bbs_web(self, searched: re.Match[str]):
        return await self._parse_bbs_by_link_id(searched.group("link_id"))

    @handle(
        "xiaoheihe.cn/bbs/post_share",
        r"(?<![\w.@/-])(?:https?://)?(?:www\.)?xiaoheihe\.cn/bbs/post_share"
        r"\?(?:[^&#\s<>\"']*&)*?link_id=(?P<link_id>[0-9A-Za-z]+)"
        r"(?=$|[&#\s<>\"')\]，。！？])",
    )
    @handle(
        "api.xiaoheihe.cn/v3/bbs/app/api/web/share",
        r"api\.xiaoheihe\.cn/v3/bbs/app/api/web/share\?[A-Za-z0-9._%&+=/#@?;-]*link_id=(?P<link_id>[0-9a-z]+)",
    )
    async def _parse_bbs_share(self, searched: re.Match[str]):
        return await self._parse_bbs_by_link_id(searched.group("link_id"))

    @handle(
        "api.xiaoheihe.cn/game/share_game_detail",
        r"api\.xiaoheihe\.cn/game/share_game_detail\?[A-Za-z0-9._%&+=/#@?;-]*appid=(?P<appid>[0-9a-z]+)[A-Za-z0-9._%&+=/#@?;-]*game_type=(?P<game_type>[a-z]+)",
    )
    async def _parse_game_share(self, searched: re.Match[str]):
        return await self._parse_game_by_appid(
            searched.group("appid"), searched.group("game_type")
        )

    @handle(
        "xiaoheihe.cn/app/topic/game",
        r"xiaoheihe\.cn/app/topic/game/(?P<game_type>[a-z]+)/(?P<appid>[0-9a-z]+)",
    )
    async def _parse_game_web(self, searched: re.Match[str]):
        return await self._parse_game_by_appid(
            searched.group("appid"), searched.group("game_type")
        )

    async def _parse_bbs_by_link_id(self, link_id: str):
        cookie_headers = self._cookie_headers
        if cookie_headers:
            request_ctx = await self._build_request_context(cookie_headers["cookie"])
            link = await self._fetch_link_tree(link_id, request_ctx, cookie_headers)
            source_kind = "xiaoheihe_link_tree"
        else:
            link = await self._fetch_guest_link(link_id)
            source_kind = "xiaoheihe_web_view"

        title = post.clean_text(str(link.get("title") or "")) or None
        final_url = f"{self.BASE_URL}/app/bbs/link/{link_id}"
        author = self._build_author(link)

        segments = post.parse_body_segments(
            link.get("text"),
            use_original_image=getattr(self.mycfg, "use_original_image", None)
            is not False,
        )
        body_text = "\n\n".join(
            segment.value for segment in segments if segment.kind == "text"
        ).strip()
        image_urls = [segment.value for segment in segments if segment.kind == "image"]
        video_content = self._build_video_content(link)
        show_body_text = bool(getattr(self.mycfg, "show_body_text", False))
        video_send_mode = self._video_send_mode()
        if video_content is not None and video_send_mode == "none":
            video_content = None

        # 构建发送内容
        # 注意：旧配置缺少这些字段时，ConfigNode 会返回 None 而非触发 getattr 默认值，
        # 因此仅将显式的 False 视为关闭，None（未配置）按默认开启处理。
        mixed_layout = getattr(self.mycfg, "mixed_layout", None) is not False
        card_mode = show_body_text and self.cfg.send.render_card
        truncated = False
        contents: list[Content] = []
        text = ""
        if card_mode:
            # 卡片开启且正文参与发送时，正文由卡片展示；超出上限时卡片只做
            # 预览，完整正文按 1200 字分段，与图片按原文顺序合并转发。
            limit = self._card_text_limit()
            if limit > 0 and len(body_text) > limit:
                text = split_card_text(body_text, limit)
                truncated = True
                contents = self._build_forward_contents(
                    segments, mixed_layout=mixed_layout
                )
            else:
                text = body_text
                contents = [
                    self._build_image_content(segment)
                    for segment in segments
                    if segment.kind == "image"
                ]
        else:
            text = "" if show_body_text else body_text
            trailing_text: list[TextContent] = []
            for segment in segments:
                if segment.kind == "image":
                    contents.append(self._build_image_content(segment))
                elif show_body_text:
                    text_items = contents if mixed_layout else trailing_text
                    text_items.append(TextContent(segment.value))
            if video_content is not None:
                contents.append(video_content)
            contents.extend(trailing_text)
        if card_mode and video_content is not None:
            contents.append(video_content)

        send_groups: list[SendGroup] = []
        primary_contents = [
            cont for cont in contents if not isinstance(cont, VideoContent)
        ]
        video_contents = [cont for cont in contents if isinstance(cont, VideoContent)]
        if primary_contents:
            send_groups.append(
                SendGroup(
                    contents=primary_contents,
                    forward=True if truncated else None,
                    render_card=True,
                )
            )
        for content in video_contents:
            send_groups.append(SendGroup(contents=[content]))

        info_parts: list[str] = []
        if image_urls:
            info_parts.append(f"正文图片 {len(image_urls)} 张")
        if video_content is not None:
            info_parts.append("正文视频 1 个")

        comments = []
        comment_count = parse_comment_count(link.get("comment_num"))
        limit = self.cfg.rules.max_comments or 0
        if limit > 0:
            with suppress(ParseException, ClientError, TimeoutError, RecursionError):
                payload = await self._fetch_post_comments(
                    str(link.get("linkid") or link_id)
                )
                match payload:
                    case {"comment": {"comments": list(rows)}}:
                        for group in rows[:limit]:
                            match group:
                                case {"comment": [root, *replies]}:
                                    comment = self._read_comment(root, replies)
                                    if comment is not None:
                                        comments.append(comment)
                match payload:
                    case {"link": {"stats": {"comment_num": total}}}:
                        if (reported := parse_comment_count(total)) is not None:
                            comment_count = reported
        return self.result(
            title=title or "",
            text=text,
            url=final_url,
            author=author,
            contents=contents,
            send_groups=send_groups,
            card_truncated=truncated,
            comments=comments,
            comment_count=comment_count,
            extra={
                "info": "，".join(info_parts) if info_parts else None,
                "body_image_urls": image_urls,
                "source_kind": source_kind,
                "has_video": bool(link.get("has_video")),
                "video_url": link.get("video_url"),
            },
        )

    def _card_text_limit(self) -> int:
        """Resolve the card body limit for Xiaoheihe posts.

        A zero platform value follows the global send setting; a missing value
        falls back to the shared default instead of disabling truncation.
        """
        platform_limit = getattr(self.mycfg, "card_text_limit", None)
        if platform_limit is None or int(platform_limit) == 0:
            platform_limit = getattr(self.cfg.send, "card_text_limit", None)
        if platform_limit is None:
            platform_limit = CARD_TEXT_LIMIT
        return int(platform_limit)

    def _build_image_content(self, segment: post.BodySegment) -> Content:
        preview = ImageContent(
            self.post_images.download(segment.value, default_suffix=".jpg")
        )
        if segment.clip_url:
            return live_photo(self.post_images, segment.clip_url, preview)
        return preview

    def _build_forward_contents(
        self,
        segments: list[post.BodySegment],
        *,
        mixed_layout: bool,
    ) -> list[Content]:
        """Build the forwarded body with ordered images and chunked text."""
        ordered: list[Content] = []
        images: list[Content] = []
        pending: list[str] = []

        def flush() -> None:
            text = "\n\n".join(pending).strip()
            pending.clear()
            ordered.extend(TextContent(piece) for piece in split_forward_text(text))

        for segment in segments:
            if segment.kind == "image":
                flush()
                image = self._build_image_content(segment)
                images.append(image)
                ordered.append(image)
            elif segment.value.strip():
                pending.append(segment.value.strip())
        flush()

        if mixed_layout:
            return ordered
        return [
            *images,
            *(content for content in ordered if isinstance(content, TextContent)),
        ]

    async def _fetch_post_comments(self, link_id: str) -> dict[str, Any]:
        path = "/bbs/app/link/tree/v2"
        payload = await self._request_post_api(
            path,
            params={
                **guest_query(path, link_id),
                "page": 1,
                "limit": 30,
                "is_first": 1,
                "owner_only": 0,
                "hide_cy": 0,
                "x_client_type": "mobile",
                "channel": "heybox",
                "time_zone": "Asia/Shanghai",
            },
            headers={**self.headers, "referer": "https://api.maxjia.com/"},
        )
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    def _read_comment(self, row: object, replies: list | None = None) -> Comment | None:
        match row:
            case {"text": str(message), "user": dict(user)}:
                pass
            case _:
                return None
        pictures = []
        if isinstance(images := row.get("imgs"), list):
            for image in images:
                match image:
                    case {"url": str(value)} if url := comment_media_url(
                        value, POST_IMAGE_HOSTS
                    ):
                        pictures.append(
                            self.post_images.download(url, default_suffix=".jpg")
                        )
        text = post.clean_text(message)
        if not text and not pictures and not row.get("is_cy"):
            return None
        avatar = comment_media_url(
            user.get("avatar") or user.get("avatar_url"), POST_IMAGE_HOSTS
        )
        return Comment(
            author=str(user.get("username") or ""),
            text=text or "插眼" if row.get("is_cy") else text,
            pictures=tuple(pictures),
            avatar=self.post_images.download(avatar, default_suffix=".jpg")
            if avatar
            else None,
            timestamp=parse_comment_count(row.get("create_at")),
            like_count=parse_comment_count(row.get("up")),
            reply_count=parse_comment_count(row.get("child_num")),
            location=str(row.get("ip_location") or ""),
            replies=tuple(
                comment
                for child in (replies or [])[:5]
                if (comment := self._read_comment(child)) is not None
            ),
        )

    async def _parse_game_by_appid(self, appid: str, game_type: str):
        appid = appid.strip()
        if not appid:
            raise ParseException("无效的小黑盒游戏 appid")

        video_send_mode = self._video_send_mode()
        web_url = self._canonical_game_web_url(appid, game_type)
        cookie_headers = self._cookie_headers
        async with self.session.get(
            web_url,
            headers={**self.headers, **cookie_headers},
            allow_redirects=not cookie_headers,
        ) as response:
            html_text = await response.text()
        game_root = game.extract_game_root(html_text, appid)

        steam_appid = game.pick_steam_appid(game_root, appid)
        intro_root = await self._fetch_game_intro(steam_appid) if steam_appid else {}

        title = game.build_game_title(game_root)
        desc = game.build_game_desc(html_text, game_root, intro_root)
        image_urls = game.extract_game_images(game_root, html_text)
        video_entries = game.extract_game_videos(
            game_root,
            html_text,
            video_send_mode=video_send_mode,
        )

        show_body_text = bool(getattr(self.mycfg, "show_body_text", False))
        card_mode = show_body_text and self.cfg.send.render_card
        truncated = False
        text = "" if show_body_text else desc
        text_content = None
        if card_mode:
            limit = self._card_text_limit()
            if desc and limit > 0 and len(desc) > limit:
                text = split_card_text(desc, limit)
                truncated = True
            else:
                text = desc
        elif show_body_text and desc:
            text_content = TextContent(desc)

        media_contents: list[Content] = []
        if image_urls:
            media_contents.extend(
                [
                    ImageContent(self.downloader.download(url, default_suffix=".jpg"))
                    for url in image_urls
                ]
            )
        contents: list[Content] = []
        if truncated:
            contents.extend(
                TextContent(piece) for piece in split_forward_text(desc)
            )
        contents.extend(media_contents)
        for video_url, video_cover in video_entries:
            contents.append(self._build_video_content_from_url(video_url, video_cover))
        if text_content is not None:
            contents.append(text_content)

        send_groups: list[SendGroup] = []
        primary_contents = [
            cont for cont in contents if not isinstance(cont, VideoContent)
        ]
        video_contents = [cont for cont in contents if isinstance(cont, VideoContent)]
        if primary_contents:
            send_groups.append(
                SendGroup(
                    contents=primary_contents,
                    forward=True if truncated else None,
                    render_card=True,
                )
            )
        for content in video_contents:
            send_groups.append(SendGroup(contents=[content]))

        info_parts: list[str] = []
        if image_urls:
            info_parts.append(f"游戏图片 {len(image_urls)} 张")
        if video_entries:
            info_parts.append(f"游戏视频 {len(video_entries)} 个")

        return self.result(
            title=title,
            text=text,
            url=web_url,
            contents=contents,
            send_groups=send_groups,
            card_truncated=truncated,
            extra={
                "info": "，".join(info_parts) if info_parts else None,
                "body_image_urls": image_urls,
                "source_kind": "xiaoheihe_game_page",
                "game_appid": appid,
                "steam_appid": steam_appid,
                "game_type": game_type,
                "video_url": video_entries[0][0] if video_entries else None,
                "video_urls": [item[0] for item in video_entries],
            },
        )

    async def _build_request_context(self, cookie_header: str) -> dict[str, str]:
        """Resolve the account and device details for a post request.

        Args:
            cookie_header: Cookie header captured when the parse started.

        Returns:
            The account ID, device ID, and device token for the request.
        """
        try:
            cookies = SimpleCookie(cookie_header)
        except CookieError:
            raise LoginRequiredError("Invalid Xiaoheihe Cookie header") from None
        token_cookie = cookies.get("x_xhh_tokenid")
        token = token_cookie.value if token_cookie else None
        device_id = None
        if token and token.startswith("B"):
            device_id = token[1:]

        if not token:
            token, device_id = await self._fetch_xhh_tokenid()

        if not token:
            raise ParseException("获取小黑盒 x_xhh_tokenid 失败")

        return {
            "x_xhh_tokenid": token,
            "device_id": device_id or "",
            "heybox_id": cookies["heybox_id"].value if "heybox_id" in cookies else "",
        }

    @classmethod
    def _canonical_game_web_url(cls, appid: str, game_type: str) -> str:
        return (
            f"{cls.BASE_URL}/app/topic/game/{game_type.strip().lower() or 'pc'}/{appid}"
        )

    async def _fetch_xhh_tokenid(self) -> tuple[str, str | None]:
        device_id = await self._fetch_device_id()
        if not device_id:
            raise ParseException("小黑盒 deviceprofile 未返回 deviceId")
        return f"B{device_id}", device_id

    async def _fetch_device_id(self) -> str | None:
        request_body = {
            "appId": "heybox_website",
            "organization": "0yD85BjYvGFAvHaSQ1mc",
            "ep": V4_EP,
            "data": V4_DATA,
            "os": "web",
            "encode": 5,
            "compress": 2,
        }
        async with self.session.post(
            "https://fp-it.portal101.cn/deviceprofile/v4",
            json=request_body,
            headers=self.headers,
        ) as response:
            try:
                # This endpoint serves JSON as text/plain.
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ParseException("小黑盒 deviceprofile 接口返回非 JSON") from exc
        detail = payload.get("detail") if isinstance(payload, dict) else None
        device_id = detail.get("deviceId") if isinstance(detail, dict) else None
        return str(device_id) if device_id else None

    async def _fetch_game_intro(self, steam_appid: int) -> dict[str, Any]:
        cookie_headers = self._cookie_headers
        async with self.session.get(
            f"{API_BASE_URL}/game/game_introduction/",
            params={"steam_appid": steam_appid, "return_json": 1},
            headers={**self.headers, **cookie_headers},
            allow_redirects=not cookie_headers,
        ) as response:
            try:
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ParseException("小黑盒游戏简介接口返回非 JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            return {}
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    async def _fetch_link_tree(
        self, link_id: str, request_ctx: dict[str, str], cookie_headers: dict[str, str]
    ) -> dict[str, Any]:
        path = "/bbs/app/link/tree"
        params = {
            "os_type": "web",
            "app": "heybox",
            "client_type": "web",
            "version": "999.0.4",
            "web_version": "2.5",
            "x_client_type": "web",
            "x_app": "heybox_website",
            "heybox_id": request_ctx["heybox_id"],
            "x_os_type": "Windows",
            "device_info": "Chrome",
            "device_id": request_ctx.get("device_id", ""),
            "link_id": link_id,
            "owner_only": "1",
            **sign_path(path),
        }

        payload = await self._request_post_api(
            path,
            params=params,
            cookies={"x_xhh_tokenid": request_ctx["x_xhh_tokenid"]},
            headers={**self.headers, **cookie_headers},
        )
        return self._extract_link(payload.get("result"))

    async def _fetch_guest_link(self, link_id: str) -> dict[str, Any]:
        path = "/bbs/app/link/web/view"
        payload = await self._request_post_api(
            path,
            params={**guest_query(path, link_id), "return_json": 1},
            headers=self.headers,
        )
        link = self._extract_link(payload.get("result"))
        if link.get("has_video") and not link.get("video_url"):
            path = "/bbs/app/api/video/info"
            video_id = str(link.get("linkid") or link_id)
            video = await self._request_post_api(
                path,
                params={**guest_query(path, video_id), "x_client_type": "mobile"},
                headers=self.headers,
            )
            nested = video.get("result")
            link["video_url"] = video.get("video_url") or (
                nested.get("video_url") if isinstance(nested, dict) else None
            )
        return {**link, "text": link.get("content"), "user": link.get("poster")}

    async def _request_post_api(
        self,
        path: str,
        *,
        params: dict[str, str | int],
        headers: dict[str, str],
        cookies: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        async with self.session.get(
            f"{API_BASE_URL}{path}",
            params=params,
            cookies=cookies,
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status == 401:
                raise LoginRequiredError("Xiaoheihe requires valid Cookie credentials")
            try:
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ParseException(f"小黑盒 {path} 接口返回非 JSON") from exc
        if not isinstance(payload, dict):
            raise ParseException(f"小黑盒 {path} 接口返回的数据格式无效")
        status = payload.get("status")
        if status == "show_captcha":
            raise VerificationRequiredError("小黑盒要求完成验证码验证后才能访问帖子")
        if status != "ok":
            message = payload.get("msg")
            if isinstance(message, str) and "私密内容" in message:
                raise ContentUnavailableError(message)
            raise ParseException(f"小黑盒 {path} 请求失败: {status}")
        return payload

    def _extract_link(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ParseException("小黑盒帖子结果为空")
        link = payload.get("link")
        if not isinstance(link, dict):
            raise ParseException("小黑盒帖子结果缺少 link 节点")
        return link

    def _build_author(self, link: dict[str, Any]):
        user = link.get("user") or {}
        if not isinstance(user, dict):
            return None
        name = post.clean_text(str(user.get("username") or user.get("nickname") or ""))
        if not name:
            return None
        avatar = str(user.get("avatar") or "")
        desc_parts: list[str] = []
        desc = post.clean_text(str(link.get("description") or ""))
        if desc:
            desc_parts.append(desc)
        return Author(
            name,
            avatar=self.post_images.download(avatar, default_suffix=".jpg")
            if post.is_image_url(avatar)
            else None,
            description=" · ".join(desc_parts),
        )

    def _video_send_mode(self) -> str:
        """Read the normalized video send mode for this parser."""
        return str(getattr(self.mycfg, "video_send_mode", "first") or "first").lower()

    def _build_video_content(self, link: dict[str, Any]):
        if not link.get("has_video"):
            return None
        video_url = str(link.get("video_url") or "").strip()
        # 非 HTTPS 直链会被媒体下载器直接拒绝，提前当作无视频处理。
        if not is_trusted_https_url(video_url, ("max-c.com",)):
            return None
        return self._build_video_content_from_url(video_url, None)

    def _build_video_content_from_url(
        self, video_url: str, cover_url: str | None = None
    ):
        parsed = urlparse(video_url)
        path = (parsed.path or "").lower()
        is_playlist = path.endswith(".m3u8")
        if is_playlist:
            source = MediaSource(
                partial(self._download_playlist, video_url),
                url=video_url,
            )
        else:
            source = self.downloader.download(video_url, default_suffix=".mp4")
        return VideoContent(
            source,
            cover=self.downloader.download(cover_url, default_suffix=".jpg")
            if cover_url
            else None,
            format="mp4" if is_playlist else "",
        )

    async def _download_playlist(self, video_url: str) -> Path:
        """Download an HLS playlist lazily, only when the video is sent."""
        path = await self.ytdlp.download_video_relaxed(video_url)
        if path is None:
            raise DownloadException("yt-dlp 视频下载失败")
        return path
