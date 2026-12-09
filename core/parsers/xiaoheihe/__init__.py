"""Parse Xiaoheihe posts and game pages."""

import re
from typing import Any, ClassVar
from urllib.parse import urlparse

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader, YtDlpDownloader
from ...exception import ParseException
from ...models import (
    Author,
    Content,
    ImageContent,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from ..base import BaseParser, handle
from . import game, post
from .card import find_split, split_card_text, split_forward_text
from .constants import V4_DATA, V4_EP
from .signature import sign_path


class XiaoheiheParser(BaseParser):
    """小黑盒解析器"""

    platform: ClassVar[Platform] = Platform(name="xiaoheihe", display_name="小黑盒")
    BASE_URL: ClassVar[str] = "https://www.xiaoheihe.cn"
    API_BASE_URL: ClassVar[str] = "https://api.xiaoheihe.cn"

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
        self._cookie_headers = (
            {"cookie": self.mycfg.cookies} if self.mycfg.cookies else {}
        )
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    @handle(
        "xiaoheihe.cn/app/bbs/link",
        r"xiaoheihe\.cn/app/bbs/link/(?P<link_id>[0-9a-z]+)",
    )
    async def _parse_bbs_web(self, searched: re.Match[str]):
        return await self._parse_bbs_by_link_id(searched.group("link_id"))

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
        request_ctx = await self._build_request_context()
        payload = await self._fetch_link_tree(link_id, request_ctx)
        link = self._extract_link(payload)

        title = post.clean_text(str(link.get("title") or "")) or None
        final_url = f"{self.BASE_URL}/app/bbs/link/{link_id}"
        author = self._build_author(link)

        segments = post.parse_body_segments(
            link.get("text"),
            use_original_image=getattr(self.mycfg, "use_original_image", None)
            is not False,
        )
        body_text = "\n\n".join(
            value for kind, value in segments if kind == "text"
        ).strip()
        image_urls = [value for kind, value in segments if kind == "image"]
        video_content = self._build_video_content(link)
        show_body_text = bool(getattr(self.mycfg, "show_body_text", False))

        # 构建发送内容
        # 注意：旧配置缺少这些字段时，ConfigNode 会返回 None 而非触发 getattr 默认值，
        # 因此仅将显式的 False 视为关闭，None（未配置）按默认开启处理。
        mixed_layout = getattr(self.mycfg, "mixed_layout", None) is not False

        # 卡片开启且正文参与发送时，走「卡片显示前 N 字 + 完整图文合并转发」；
        # 正文没超限时卡片已含全文，只补发原图；否则沿用旧排版，避免卡片关闭时丢正文。
        card_mode = show_body_text and self.cfg.send.render_card
        card_text = body_text
        card_images: list[ImageContent] | None = None
        truncated = False
        contents: list[Content] = []

        if card_mode:
            # 平台单独配置优先；未配置时跟随全局 card_text_limit，不能再写死 2000。
            limit = getattr(self.mycfg, "card_text_limit", None)
            if limit is None:
                limit = self.cfg.send.card_text_limit
            card_text, cut = split_card_text(body_text, limit)
            truncated = cut < len(body_text)
            if truncated:
                split_index, _ = find_split(segments, cut)
                card_images = [
                    ImageContent(self.downloader.download_img(value))
                    for index, (kind, value) in enumerate(segments)
                    if kind == "image" and index < split_index
                ]
                # 卡片只是预览：完整正文与全部图片按原文顺序进合并转发
                contents = self._build_forward_contents(
                    segments, mixed_layout=mixed_layout
                )
            else:
                contents = [
                    ImageContent(self.downloader.download_img(value))
                    for kind, value in segments
                    if kind == "image"
                ]
        elif mixed_layout:
            # 图文混排：文字块与图片块按原文顺序交错
            for kind, value in segments:
                if kind == "image":
                    contents.append(ImageContent(self.downloader.download_img(value)))
                elif kind == "text" and show_body_text:
                    contents.append(TextContent(value))
        else:
            # 旧排版：先发完全部图片（含视频），再统一发文字
            for kind, value in segments:
                if kind == "image":
                    contents.append(ImageContent(self.downloader.download_img(value)))
            if show_body_text:
                for kind, value in segments:
                    if kind == "text":
                        contents.append(TextContent(value))

        if video_content is not None:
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
                )
            )
        for content in video_contents:
            send_groups.append(SendGroup(contents=[content]))

        info_parts: list[str] = []
        if image_urls:
            info_parts.append(f"正文图片 {len(image_urls)} 张")
        if video_content is not None:
            info_parts.append("正文视频 1 个")

        return self.result(
            title=title or "",
            text=card_text if card_mode else ("" if show_body_text else body_text),
            url=final_url,
            author=author,
            contents=contents,
            send_groups=send_groups,
            card_images=card_images,
            card_truncated=truncated,
            extra={
                "info": "，".join(info_parts) if info_parts else None,
                "body_image_urls": image_urls,
                "source_kind": "xiaoheihe_link_tree",
                "has_video": bool(link.get("has_video")),
                "video_url": link.get("video_url"),
            },
        )

    async def _parse_game_by_appid(self, appid: str, game_type: str):
        appid = appid.strip()
        if not appid:
            raise ParseException("无效的小黑盒游戏 appid")

        web_url = self._canonical_game_web_url(appid, game_type)
        async with self.session.get(
            web_url, headers={**self.headers, **self._cookie_headers}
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
            video_send_mode=getattr(self.mycfg, "video_send_mode", "first"),
        )

        show_body_text = bool(getattr(self.mycfg, "show_body_text", False))
        text_content = TextContent(desc) if show_body_text and desc else None

        contents: list[Content] = []
        if image_urls:
            contents.extend(
                [ImageContent(self.downloader.download_img(url)) for url in image_urls]
            )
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
            send_groups.append(SendGroup(contents=primary_contents))
        for content in video_contents:
            send_groups.append(SendGroup(contents=[content]))

        info_parts: list[str] = []
        if image_urls:
            info_parts.append(f"游戏图片 {len(image_urls)} 张")
        if video_entries:
            info_parts.append(f"游戏视频 {len(video_entries)} 个")

        return self.result(
            title=title,
            text="" if show_body_text else desc,
            url=web_url,
            contents=contents,
            send_groups=send_groups,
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

    async def _build_request_context(self) -> dict[str, str]:
        token = self._extract_xhh_tokenid_from_cookies()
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
        }

    def _extract_xhh_tokenid_from_cookies(self) -> str | None:
        cookie_header = self._cookie_headers.get("cookie", "")
        if not cookie_header:
            return None
        matched = re.search(r"(?:^|;\s*)x_xhh_tokenid=([^;]+)", cookie_header)
        if matched:
            return matched.group(1)
        return None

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
        async with self.session.get(
            f"{self.API_BASE_URL}/game/game_introduction/",
            params={"steam_appid": steam_appid, "return_json": 1},
            headers={**self.headers, **self._cookie_headers},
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
        self, link_id: str, request_ctx: dict[str, str]
    ) -> dict[str, Any]:
        sig = sign_path("/bbs/app/link/tree")
        params = {
            "os_type": "web",
            "app": "heybox",
            "client_type": "web",
            "version": "999.0.4",
            "web_version": "2.5",
            "x_client_type": "web",
            "x_app": "heybox_website",
            "heybox_id": "",
            "x_os_type": "Windows",
            "device_info": "Chrome",
            "device_id": request_ctx.get("device_id", ""),
            "link_id": link_id,
            "owner_only": "1",
            **sig,
        }

        async with self.session.get(
            f"{self.API_BASE_URL}/bbs/app/link/tree",
            params=params,
            cookies={"x_xhh_tokenid": request_ctx["x_xhh_tokenid"]},
            headers={**self.headers, **self._cookie_headers},
        ) as response:
            try:
                payload = await response.json(content_type=None)
            except ValueError as exc:
                raise ParseException("小黑盒 link/tree 接口返回非 JSON") from exc
        if not isinstance(payload, dict):
            raise ParseException("小黑盒 link/tree 接口返回的数据格式无效")
        status = payload.get("status")
        if status != "ok":
            raise ParseException(f"小黑盒 link/tree 请求失败: {status}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ParseException("小黑盒 link/tree 结果为空")
        return result

    def _extract_link(self, payload: dict[str, Any]) -> dict[str, Any]:
        link = payload.get("link")
        if not isinstance(link, dict):
            raise ParseException("小黑盒 link/tree 缺少 link 节点")
        return link

    def _build_author(self, link: dict[str, Any]):
        user = link.get("user") or {}
        if not isinstance(user, dict):
            return None
        name = post.clean_text(str(user.get("username") or user.get("nickname") or ""))
        if not name:
            return None
        avatar = str(user.get("avatar") or "") or None
        desc_parts: list[str] = []
        desc = post.clean_text(str(link.get("description") or ""))
        if desc:
            desc_parts.append(desc)
        return Author(
            name,
            avatar=self.downloader.download_img(avatar) if avatar else None,
            description=" · ".join(desc_parts),
        )

    def _build_forward_contents(
        self,
        segments: list[tuple[str, str]],
        *,
        mixed_layout: bool,
    ) -> list[Content]:
        """Build the forwarded body with ordered images and chunked text.

        Args:
            segments: Ordered text and image segments.
            mixed_layout: Whether to keep text and images interleaved.

        Returns:
            Contents to send after the card, in document order.
        """
        ordered: list[Content] = []
        images: list[ImageContent] = []
        pending: list[str] = []

        def flush() -> None:
            text = "\n\n".join(pending).strip()
            pending.clear()
            for chunk in split_forward_text(text):
                ordered.append(TextContent(chunk))

        for kind, value in segments:
            if kind == "image":
                flush()
                image = ImageContent(self.downloader.download_img(value))
                images.append(image)
                ordered.append(image)
            elif value.strip():
                pending.append(value.strip())
        flush()

        if mixed_layout:
            return ordered
        return [
            *images,
            *(content for content in ordered if isinstance(content, TextContent)),
        ]

    def _build_video_content(self, link: dict[str, Any]):
        if not link.get("has_video"):
            return None
        video_url = str(link.get("video_url") or "").strip()
        if not video_url:
            return None
        return self._build_video_content_from_url(video_url, None)

    def _build_video_content_from_url(
        self, video_url: str, cover_url: str | None = None
    ):
        parsed = urlparse(video_url)
        path = (parsed.path or "").lower()
        is_playlist = path.endswith(".m3u8")
        if is_playlist:
            source = self.ytdlp.download_video_relaxed(video_url)
            source.url = video_url
        else:
            source = self.downloader.download_video(video_url)
        return VideoContent(
            source,
            cover=self.downloader.download_img(cover_url) if cover_url else None,
            format="mp4" if is_playlist else "",
        )
